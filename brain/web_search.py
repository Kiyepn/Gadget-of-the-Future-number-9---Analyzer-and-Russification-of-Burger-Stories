# brain/web_search.py
"""Интернет-доступ через DuckDuckGo для локальной нейросети.

Когда локальная модель встречает неизвестное слово или имя, этот модуль
ищет его в DuckDuckGo и возвращает короткий контекст, который добавляется
в промпт перевода. Результаты кэшируются в data/web_cache.json, чтобы не
долбить интернет по одним и тем же именам.
"""
import html
import json
import os
import re
import tempfile
import threading
import time

import requests
from concurrent.futures import ThreadPoolExecutor

from brain.common_words import FREQUENT_ENGLISH
from brain.paths import data_file, ensure_data_dir


def cache_path():
    """Путь к кэшу поиска (вычисляется лениво: папку data выбирает brain.paths)."""
    return data_file('web_cache.json')

_HEADERS = {
    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
                  '(KHTML, like Gecko) Chrome/120.0 Safari/537.36'
}

# Если сети нет — не стучимся в DuckDuckGo на каждый кадр, а делаем паузу.
_OFFLINE_UNTIL = 0.0
_OFFLINE_PAUSE = 60.0
#: Сериализует чтение/запись web_cache.json между потоками (лор/термины).
_CACHE_LOCK = threading.RLock()

# Частотные английские слова, которые НЕ считаем неизвестными терминами.
_COMMON_WORDS = {
    'the', 'a', 'an', 'and', 'or', 'but', 'if', 'then', 'so', 'for', 'nor',
    'yet', 'as', 'at', 'of', 'in', 'on', 'to', 'from', 'by', 'with', 'about',
    'against', 'between', 'into', 'through', 'during', 'before', 'after',
    'above', 'below', 'up', 'down', 'out', 'off', 'over', 'under', 'again',
    'further', 'once', 'here', 'there', 'when', 'where', 'why', 'how', 'all',
    'any', 'both', 'each', 'few', 'more', 'most', 'other', 'some', 'such',
    'no', 'not', 'only', 'own', 'same', 'than', 'too', 'very', 'just', 'now',
    'is', 'am', 'are', 'was', 'were', 'be', 'been', 'being', 'have', 'has',
    'had', 'do', 'does', 'did', 'will', 'would', 'shall', 'should', 'can',
    'could', 'may', 'might', 'must', 'i', 'you', 'your', 'yours', 'we', 'our',
    'ours', 'us', 'me', 'my', 'mine', 'he', 'him', 'his', 'she', 'her', 'hers',
    'it', 'its', 'they', 'them', 'their', 'theirs', 'this', 'that', 'these',
    'those', 'who', 'whom', 'whose', 'what', 'which', 'one', 'two', 'three',
    'first', 'last', 'next', 'time', 'day', 'thing', 'way', 'lot', 'bit',
    'still', 'back', 'good', 'bad', 'new', 'old', 'big', 'small', 'long',
    'short', 'able', 'also', 'always', 'never', 'ever', 'said', 'say', 'says',
    'like', 'know', 'think', 'want', 'see', 'look', 'come', 'go', 'get', 'got',
    'make', 'let', 'lets', 'right', 'ok', 'okay', 'oh', 'ah', 'uh', 'um',
    'hey', 'hmm', 'huh', 'yeah', 'nope', 'yes', 'please', 'thanks', 'thank',
    'sorry', 'sure', 'really', 'dont', 'cant', 'wont', 'im', 'ive', 'id',
    'ill', 'youre', 'youve', 'youd', 'well', 'scan', 'pay', 'code', 'payment',
    'complete', 'wait', 'minute', 'minutes', 'ago', 'course', 'everything',
    'something', 'nothing', 'anything', 'anyone', 'someone', 'everyone',
    'because', 'while', 'although', 'though', 'even', 'without', 'since',
    'until', 'later', 'early', 'soon', 'today', 'tomorrow', 'yesterday',
    'night', 'morning', 'evening', 'afternoon', 'tell', 'told', 'going',
    'gonna', 'wanna', 'gotta', 'else', 'much', 'many', 'little', 'great',
    'around', 'away', 'together', 'perhaps', 'maybe', 'probably', 'actually',
    'sometimes', 'usually', 'often', 'finally', 'suddenly', 'true', 'false',
}

# Термины интерфейса/меню: это не имена и не термины мира игры. Искать их в
# интернете бессмысленно, а место в промпте они занимают (см. лог 1.6.0:
# «Найдено в интернете: Upload», «Continue», «Welcome»).
_UI_STOPWORDS = {
    'upload', 'continue', 'welcome', 'start', 'settings', 'options',
    'option', 'yes', 'no', 'ok', 'okay', 'back', 'save', 'load', 'quit', 'exit',
    'pause', 'menu', 'cancel', 'apply', 'close', 'open', 'next', 'resume',
    'retry', 'play', 'select', 'confirm', 'accept', 'decline', 'skip', 'done',
    'enter', 'return', 'previous', 'default', 'custom', 'language', 'audio',
    'video', 'graphics', 'controls', 'credits', 'tutorial', 'help', 'about',
    # приветствия/подписи строк — не термины
    'hello', 'hi', 'bye', 'goodbye', 'greetings',
    # предупреждения и служебные заголовки
    'attention', 'warning', 'notice', 'note', 'chapter', 'episode', 'press',
    'click', 'tap',
    # игровые надписи и клавиши управления
    'mash', 'ctrl', 'shift', 'alt', 'tab', 'esc', 'escape', 'space', 'key',
    'keys', 'hold', 'aim', 'shoot', 'jump', 'wasd', 'mouse', 'drag', 'scroll',
    'button', 'buttons', 'arrow', 'arrows', 'backspace', 'delete', 'skip',
    'cmon',
}

#: Символы, после которых слово считается началом фразы (не именем).
_SENTENCE_BOUNDARY = set(".!?:;\"'«»„“”—–-\n\r\t")

#: Все слова, которые не бывают терминами для поиска.
_STOPWORDS = _COMMON_WORDS | _UI_STOPWORDS

#: Однословный кандидат длиннее — почти наверняка склейка OCR («Killerneeded»).
#: 11 выбрано так, чтобы отсечь склейку в 12 букв, но не терять длинные имена
#: (Bartholomew, Christopher — 11).
_MAX_SINGLE_WORD_LEN = 11

#: Суффиксы форм обычных слов: «Causing» -> «cause», «needed» -> «need».
_INFLECTION_SUFFIXES = ("ing", "ed")


def _is_english_inflection(word):
    """True, если слово — форма частого английского слова, а не имя.

    «Causing» -> основа «cause» (есть в словаре), «needed» -> «need».
    Имена на -ed/-ing не страдают: «Ahmed» -> «Ahm»/«Ahme» в словаре нет.
    """
    w = (word or "").lower()
    for suffix in _INFLECTION_SUFFIXES:
        if len(w) >= len(suffix) + 3 and w.endswith(suffix):
            stem = w[: -len(suffix)]
            if stem in FREQUENT_ENGLISH or (stem + "e") in FREQUENT_ENGLISH:
                return True
    return False

#: Служебные слова, которые могут начинать настоящее имя («New York»,
#: «Saint Petersburg») — их из начала термина не срезаем.
_NAME_PREFIXES = {
    'new', 'north', 'south', 'east', 'west', 'saint', 'st', 'san', 'los',
    'las', 'hong', 'port', 'mount', 'lake', 'fort', 'cape', 'old', 'little',
}


def _normalize(word):
    return re.sub(r'[^a-z]', '', (word or '').lower())


def is_valid_search_term(term):
    """Пропускает к поиску только имена собственные и сложные термины/аббревиатуры.

    Отсекает: одиночные слова короче 4 букв, стандартные английские слова,
    термины интерфейса (Upload, Continue, Settings...) и банальные фразы.
    """
    t = (term or '').strip()
    if not t:
        return False

    words = t.split()
    norm_words = [_normalize(w) for w in words]

    # 1. Фразы целиком из частых/служебных/UI-слов — не ищем.
    if all(n in _STOPWORDS for n in norm_words):
        return False

    # 2. Одиночное слово: служебное/UI — не ищем; короче 4 букв — не ищем;
    #    и оно должно быть именем собственным (с заглавной буквы).
    if len(words) == 1:
        if norm_words[0] in _STOPWORDS:
            return False
        if len(words[0]) < 4:
            return False
        if not words[0][0].isupper():
            return False
        # Частые английские слова — не имена («Approach», «Excellent»).
        if norm_words[0] in FREQUENT_ENGLISH:
            return False
        # Формы обычных слов («Causing», «needed») — тоже не имена.
        if _is_english_inflection(norm_words[0]):
            return False
        # Склейка OCR вроде «Killerneeded» (13 символов) — не термин.
        if len(words[0]) > _MAX_SINGLE_WORD_LEN:
            return False
        return True

    # 3. Сложный термин ("N Corp", "Jia Xichun", "New York"):
    #    каждое слово должно начинаться с заглавной буквы.
    for w in words:
        if not w[0].isupper():
            return False
    # «Causing Distractions», «Killer Needed» — формы обычных слов, не имя.
    if any(_is_english_inflection(n) for n in norm_words):
        return False
    if len(words[0]) > _MAX_SINGLE_WORD_LEN:
        return False
    return True


def _load_cache_unlocked():
    ensure_data_dir()
    path = cache_path()
    if not os.path.exists(path):
        return {}
    try:
        with open(path, 'r', encoding='utf-8') as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _load_cache():
    with _CACHE_LOCK:
        return _load_cache_unlocked()


def _save_cache(cache):
    """Атомарная запись кэша: уникальный tmp, lock и merge с диском.

    * ``_CACHE_LOCK`` защищает read-modify-write от одновременных потоков;
    * ``mkstemp`` даёт уникальный временный файл (раньше все писали в один
      ``web_cache.json.tmp`` и могли перетереть друг друга);
    * перед записью перечитываем диск и дополняем его новыми ключами, чтобы
      параллельный поиск терминов и лора не терял чужие результаты.
    """
    with _CACHE_LOCK:
        ensure_data_dir()
        path = cache_path()
        merged = _load_cache_unlocked()
        if isinstance(cache, dict):
            merged.update(cache)
        tmp_path = None
        try:
            directory = os.path.dirname(path) or "."
            fd, tmp_path = tempfile.mkstemp(
                prefix=".web_cache-", suffix=".tmp", dir=directory
            )
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(merged, f, ensure_ascii=False, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_path, path)
            tmp_path = None
        except Exception:
            pass
        finally:
            if tmp_path:
                try:
                    os.remove(tmp_path)
                except Exception:
                    pass


def _clean(text):
    text = html.unescape(text or '')
    text = re.sub(r'<[^>]+>', ' ', text)
    text = re.sub(r'\s+', ' ', text)
    return text.strip()


def _instant_answer(query, timeout=8):
    """Бесплатный DuckDuckGo Instant Answer API (без ключа).

    Сетевые ошибки и таймауты (``requests.RequestException``) пробрасываются
    наверх: только по ним search_duckduckgo включает оффлайн-паузу. Ошибки
    разбора ответа (битый JSON, неожиданная структура) — пустой результат:
    сеть при этом работала, пауза не нужна.
    """
    try:
        resp = requests.get(
            'https://api.duckduckgo.com/',
            params={'q': query, 'format': 'json', 'no_html': 1, 'skip_disambig': 1},
            headers=_HEADERS,
            timeout=timeout,
        )
    except requests.RequestException:
        raise
    except Exception:
        return ''
    try:
        data = resp.json()
    except ValueError:
        # requests.exceptions.JSONDecodeError — подкласс и ValueError, и
        # RequestException; битый JSON — это не сетевая ошибка.
        return ''
    except requests.RequestException:
        raise
    except Exception:
        return ''
    try:
        parts = []
        if data.get('AbstractText'):
            parts.append(data['AbstractText'])
        elif data.get('Abstract'):
            parts.append(data['Abstract'])
        for topic in data.get('RelatedTopics', [])[:3]:
            if isinstance(topic, dict) and topic.get('Text'):
                parts.append(_clean(topic['Text']))
        if data.get('Definition'):
            parts.append(data['Definition'])
        return _clean(' '.join(parts))
    except Exception:
        return ''


def _html_search(query, timeout=8):
    """Парсинг HTML-выдачи DuckDuckGo без BeautifulSoup (только requests + regex).

    Как и _instant_answer, сетевые ошибки (``requests.RequestException``)
    пробрасывает наверх — по ним search_duckduckgo ставит оффлайн-паузу.
    """
    try:
        resp = requests.get(
            'https://html.duckduckgo.com/html/',
            params={'q': query},
            headers=_HEADERS,
            timeout=timeout,
        )
    except requests.RequestException:
        raise
    except Exception:
        return ''
    try:
        body = resp.text
    except requests.RequestException:
        raise
    except Exception:
        return ''
    try:
        snippets = re.findall(r'class="result__snippet"[^>]*>(.*?)</a>', body, re.S)
        parts = [_clean(s) for s in snippets[:3]]
        return ' '.join(p for p in parts if p)
    except Exception:
        return ''


def search_duckduckgo(query, timeout=8, deadline=None):
    """Возвращает короткий контекст по запросу из DuckDuckGo (или '').

    ``deadline`` — момент ``time.perf_counter()``, после которого новые
    HTTP-запросы не начинаем. Нужен, потому что один поиск делает до двух
    запросов (Instant Answer + HTML), и без общего дедлайна бюджет кадра
    растягивался вдвое-втрое.
    """
    global _OFFLINE_UNTIL
    query = (query or '').strip()
    if not query:
        return ''
    if time.time() < _OFFLINE_UNTIL:
        return ''

    def _left():
        if deadline is None:
            return timeout
        return deadline - time.perf_counter()

    left = _left()
    if left <= 0.05:
        return ''

    network_error = False
    try:
        combined = _instant_answer(query, timeout=min(timeout, left))
    except requests.RequestException:
        # Сеть/таймаут: ставим паузу и не тратим бюджет на второй запрос.
        network_error = True
        combined = ''
    except Exception:
        # Любая другая ошибка — просто пустой результат, без оффлайн-паузы.
        combined = ''

    if not network_error and len(combined) < 40:
        left = _left()
        if left > 0.05:
            try:
                fallback = _html_search(query, timeout=min(timeout, left))
            except requests.RequestException:
                network_error = True
                fallback = ''
            except Exception:
                fallback = ''
            combined = _clean((combined + ' ' + fallback).strip())
        else:
            # Бюджет кадра исчерпан — второй запрос не стартуем.
            combined = _clean(combined)

    if network_error:
        # Пауза только при реальной сетевой ошибке. Пустой ответ без исключения
        # (0 результатов) не должен глушить fallback-запросы fetch_character_lore.
        _OFFLINE_UNTIL = time.time() + _OFFLINE_PAUSE
    return combined[:600]


def _first_sentences(text, n=3):
    """Берёт первые n предложений из очищенного текста."""
    text = _clean(text)
    if not text:
        return ''
    parts = re.split(r'(?<=[.!?])\s+', text)
    return ' '.join(parts[:n]).strip()


def fetch_character_lore(name, timeout=10):
    """Ищет описание персонажа визуальной новеллы в DuckDuckGo.

    Пробует запросы «"Имя" visual novel wiki», «"Имя" fandom» и возвращает
    первые 2-3 предложения сниппета. При отсутствии сети или ошибке возвращает
    пустую строку (никогда не кидает исключение наружу).
    """
    name = (name or '').strip()
    if not name:
        return ''

    queries = [
        f'"{name}" visual novel wiki',
        f'"{name}" fandom',
        f'"{name}" visual novel character',
    ]

    for query in queries:
        try:
            snippet = search_duckduckgo(query, timeout=timeout)
        except Exception:
            snippet = ''
        lore = _first_sentences(snippet, n=3)
        if lore:
            return lore

    return ''


def _is_sentence_initial(text, index):
    """True, если слово с позиции ``index`` стоит в начале фразы."""
    i = index - 1
    while i >= 0 and text[i] in " \t":
        i -= 1
    if i < 0:
        return True
    return text[i] in _SENTENCE_BOUNDARY


def _is_speaker_label(text, match):
    """True, если сразу за словом идёт ':': это подпись говорящего.

    Такие имена покрывают карточки персонажей и лор, в веб-поиске они лишние.
    """
    i = match.end()
    while i < len(text) and text[i] in " \t":
        i += 1
    return i < len(text) and text[i] == ':'


def extract_candidate_terms(text, limit=2):
    """Достаёт потенциально неизвестные термины: имена, названия, аббревиатуры.

    Кандидат — слово с заглавной буквы, кроме:
    * слов из стоп-словаря (UI-кнопки, служебные слова, частые начала фраз:
      The, Then, And, He, She...);
    * подписи говорящего («Alice: ...» — это карточка персонажа, не термин).
    Многословные имена («Vaelith Dorn», «New York») собираются вместе.
    Не больше ``limit`` кандидатов на кадр.
    """
    if not text:
        return []
    text = str(text)
    matches = list(re.finditer(r"[A-Za-z][A-Za-z']*", text))
    words = [m.group(0) for m in matches]

    candidates = []
    seen = set()
    max_terms = max(1, int(limit or 2))
    i = 0
    while i < len(words):
        match = matches[i]
        word = words[i]
        if not word[0].isupper() or _is_speaker_label(text, match):
            i += 1
            continue

        norm = _normalize(word)
        next_word = words[i + 1] if i + 1 < len(words) else ""
        # «New York», «Saint Petersburg» начинаются со служебного слова.
        name_prefix = (
            norm in _NAME_PREFIXES and bool(next_word) and next_word[0].isupper()
        )
        if norm in _STOPWORDS and not name_prefix:
            i += 1
            continue

        seq = [word]
        j = i + 1
        while j < len(words):
            nxt_match = matches[j]
            nxt = words[j]
            if _is_speaker_label(text, nxt_match):
                break
            # Не склеиваем слова через границу фразы: «... Simulator! Yandere ...»
            if _is_sentence_initial(text, nxt_match.start()):
                break
            if nxt[0].isupper() and _normalize(nxt) not in _STOPWORDS:
                seq.append(nxt)
                j += 1
            else:
                break

        term = ' '.join(seq)
        i = j
        if not is_valid_search_term(term):
            continue
        key = term.lower()
        if key in seen:
            continue
        seen.add(key)
        candidates.append(term)
        if len(candidates) >= max_terms:
            break

    return candidates


def lookup_terms(terms, known=None, timeout=8, max_workers=3, budget_seconds=None,
                 request_timeout_max=2.0, min_request_seconds=0.5):
    """Для каждого термина берёт кэш или ищет в DuckDuckGo.

    ``budget_seconds`` ограничивает ОБЩЕЕ время HTTP-поиска за кадр: попадание
    в кэш бюджет не тратит, перед каждым запросом проверяется остаток, запрос
    короче ``min_request_seconds`` не стартует — переводим с тем, что успели
    собрать. Возвращает ``(термин -> контекст, список новых, статистика)``.
    """
    cache = _load_cache()
    known = {_normalize(k) for k in (known or {})}

    to_search = []
    result = {}
    candidates = 0
    for term in terms:
        # Жёсткий фильтр: не ищем мусор/обычные слова, даже если их вернула модель.
        if not is_valid_search_term(term):
            continue
        candidates += 1
        key = term.lower()
        if _normalize(term) in known:
            continue
        if key in cache and cache[key]:
            result[term] = cache[key]  # кэш — не сеть, бюджет не тратит
        else:
            to_search.append(term)

    newly = []
    searched = 0
    started = time.perf_counter()
    if budget_seconds is None:
        if to_search:
            def _run(t):
                return t, search_duckduckgo(t, timeout=timeout)

            with ThreadPoolExecutor(max_workers=min(max_workers, len(to_search))) as ex:
                for term, ctx in ex.map(_run, to_search):
                    searched += 1
                    if ctx:
                        cache[term.lower()] = ctx
                        result[term] = ctx
                        newly.append(term)
    else:
        deadline = started + max(0.0, float(budget_seconds))
        for term in to_search:
            remaining = deadline - time.perf_counter()
            if remaining < min_request_seconds:
                break  # бюджет кадра кончился — переводим с тем, что есть
            per_timeout = min(
                remaining, float(request_timeout_max), float(timeout)
            )
            # Дедлайн передаём внутрь: один поиск = до двух HTTP-запросов.
            ctx = search_duckduckgo(term, timeout=per_timeout, deadline=deadline)
            searched += 1
            if ctx:
                cache[term.lower()] = ctx
                result[term] = ctx
                newly.append(term)

    elapsed = time.perf_counter() - started
    if searched:
        _save_cache(cache)
    stats = {
        "candidates": candidates,
        "searched": searched,
        "new": len(newly),
        "elapsed": elapsed,
    }
    return result, newly, stats


def format_context(term_context):
    if not term_context:
        return ''
    lines = ['WEB CONTEXT (found via DuckDuckGo; use it to translate unknown terms correctly):']
    for term, ctx in term_context.items():
        lines.append(f'- {term}: {ctx}')
    return '\n'.join(lines)
