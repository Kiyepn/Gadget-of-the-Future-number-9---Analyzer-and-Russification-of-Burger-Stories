# brain/llm_engine.py
import logging
import time
import requests
import json
import os
import threading
import re
from brain.paths import config_path as app_config_path
from brain.paths import data_file, ensure_data_dir, load_config
from brain.memory_engine import (
    DEFAULT_CHARACTER_CARD,
    format_memory_for_prompt,
    save_memory,
    format_characters_for_prompt,
    get_character_card,
    normalize_character_card,
    save_character,
    load_characters,
)
from brain import web_search
from brain.settings import load_settings
from brain.text_utils import strip_outer_quotes
from brain.translation_result import TranslationError
from brain.providers import (
    DEEPSEEK_BASE_URL,
    PROVIDERS,
    ProviderError,
    RateLimitError,
    make_provider,
    ollama_native_base,
)

log = logging.getLogger(__name__)

# config.py лежит РЯДОМ с приложением (не внутри .exe) и грузится динамически.
config = load_config()


def glossary_path():
    """Путь к глоссарию (папку data выбирает brain.paths, возможно LocalAppData)."""
    return data_file('glossary.json')


# Обратная совместимость: до 1.6.0 это была отдельная константа модуля.
# Теперь адреса провайдеров живут в brain/providers.py.
DEEPSEEK_URL = f"{DEEPSEEK_BASE_URL}/chat/completions"

# Жёсткие правила против галлюцинаций (выдуманные имена и обработка "Me:")
ANTI_HALLUCINATION_RULES = """8. NO INVENTED NAMES: Never invent or insert any names (for example "Denis", "Denis:") that are NOT present in the original text. Translate only what is actually written; do not add speaker names that do not exist in the source.
9. "Me:" HANDLING: If the text begins with "Me:" or "Me ", translate that part strictly as "Я:" — "Me" is the first-person narrator/inner voice, not a character name."""

def load_glossary():
    ensure_data_dir()
    path = glossary_path()
    if not os.path.exists(path):
        with open(path, 'w', encoding='utf-8') as f:
            f.write("{}")
        return {}
    try:
        with open(path, 'r', encoding='utf-8') as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}

def format_glossary_for_prompt():
    glossary = load_glossary()
    if not glossary:
        return ""
    context = "GLOSSARY (Always use these exact translations for names/terms):\n"
    for eng, rus in glossary.items():
        context += f"- {eng} -> {rus}\n"
    return context

def _resolve_ollama_model(settings):
    """Модель Ollama из настроек; пустая/отсутствующая — config.MODEL_NAME."""
    try:
        model = str((settings or {}).get("ollama_model") or "").strip()
    except Exception:
        model = ""
    return model or config.MODEL_NAME


def _unknown_terms_from_model(text, settings=None):
    """Спрашивает модель, какие слова ей неизвестны (JSON-массив).

    Необязательный шаг: включается через config.USE_MODEL_UNKNOWN_CHECK.
    Таймаут короткий — это подсказка, а не то, ради чего стоит ждать кадр.
    Имеет смысл только для локальной Ollama: у DeepSeek «неизвестных слов» в
    этом смысле нет, а запрос стоит денег.

    ``settings`` — настройки перевода (provider/ollama_model). Если не переданы
    (прямой вызов), читаем settings.json; недоступные настройки и пустая
    модель откатываются на config.MODEL_NAME.
    """
    if settings is None:
        try:
            settings = load_settings()
        except Exception:
            # Настройки недоступны: работаем как с Ollama по умолчанию.
            settings = {}
    try:
        if _selected_provider_name(settings) != "ollama":
            return []
    except Exception:
        return []

    model = _resolve_ollama_model(settings)

    prompt = (
        "You are a translation engine for English visual novels. "
        "Read the OCR text below. List ONLY the words, names or terms that you do NOT "
        "recognize or cannot confidently translate without external help "
        "(proper nouns, unusual terms, acronyms, broken OCR fragments). "
        "Output ONLY a JSON array of strings, for example: [\"Jia Xichun\"]. "
        "If you understand every word, output an empty array: []\n\n"
        "Text:\n\"" + text + "\""
    )
    timeout = float(getattr(config, "UNKNOWN_CHECK_TIMEOUT", 10) or 10)
    try:
        with make_provider(
            "ollama", {"ollama_model": model}, timeout=timeout
        ) as provider:
            raw = provider.generate(
                prompt, max_tokens=60, temperature=0.0, timeout=timeout
            ).strip()
    except Exception:
        return []

    raw = raw.replace('```json', '').replace('```', '').strip()
    start, end = raw.find('['), raw.rfind(']')
    if start == -1 or end <= start:
        return []
    try:
        arr = json.loads(raw[start:end + 1])
    except Exception:
        return []
    return [str(x).strip() for x in arr if str(x).strip()]


def _get_web_context(text, settings=None):
    """Ищет в DuckDuckGo неизвестные термины и возвращает контекст.

    Кандидаты берутся из эвристики (заглавные в середине фразы). Модель
    спрашиваем только если это явно включено (USE_MODEL_UNKNOWN_CHECK) И
    эвристика уже нашла кандидатов — иначе мы платили бы 10–30 с за пустой
    ответ на каждой реплике. ``settings`` прокидываются в проверку модели,
    чтобы она шла выбранной в настройках ollama_model.
    """
    if not config.ENABLE_WEB_SEARCH:
        return ""

    glossary = load_glossary()
    limit = int(getattr(config, "MAX_SEARCH_TERMS", 2) or 2)
    terms = web_search.extract_candidate_terms(text, limit=limit)

    if config.USE_MODEL_UNKNOWN_CHECK:
        # Флаг включают ради жаргона в нижнем регистре — эвристика такое не
        # найдёт, поэтому при включённом флаге модель спрашиваем всегда.
        terms += _unknown_terms_from_model(text, settings=settings)

    # Дедипликация с сохранением порядка
    seen = set()
    unique = []
    for t in terms:
        key = t.lower()
        if key not in seen:
            seen.add(key)
            unique.append(t)

    if not unique:
        return ""

    unique = unique[:limit]
    context_map, newly, stats = web_search.lookup_terms(
        unique,
        known=glossary,
        timeout=config.SEARCH_TIMEOUT,
        budget_seconds=getattr(config, "WEB_BUDGET_SECONDS", 3),
        request_timeout_max=getattr(config, "WEB_REQUEST_TIMEOUT_MAX", 2),
        min_request_seconds=getattr(config, "WEB_MIN_REQUEST_SECONDS", 0.5),
    )
    log.info(
        "[Веб-поиск] веб: %d/%d кандидатов за %.1f с",
        stats["searched"],
        len(unique),
        stats["elapsed"],
    )
    if newly:
        log.info(f"[Веб-поиск] Найдено в интернете: {', '.join(newly)}")
    return web_search.format_context(context_map)


# Имя говорящего в OCR-строке: «Name:», «Me:» и «I ...» — внутренний голос.
_SPEAKER_RE = re.compile(r"^([A-Za-z]{2,15}(?:\s[A-Z][a-z]+)?):")
_GARBAGE_NAMES = {"surprisingly", "suddenly", "however"}


def speaker_from_text(text):
    """Определяет говорящего по строке OCR. Возвращает имя или None.

    «Me:» и строки от первого лица («I ...») — это внутренний голос, он
    переводится как «Я:» и хранится в лоре под именем «Я».
    """
    value = str(text or "").strip()
    if not value:
        return None

    lowered = value.lower()
    if lowered.startswith("me ") or lowered.startswith("me:") or lowered.startswith("i "):
        return "Я"

    match = _SPEAKER_RE.match(value)
    if not match:
        return None

    name = match.group(1).strip()
    if not name or len(name) > 20 or name.lower() in _GARBAGE_NAMES:
        return None
    return name


def _format_speaker_card(name, card):
    """Блок «карточка говорящего» для промпта перевода.

    Манера речи попадает в промпт только если она есть в карточке: с 1.6.1
    фоновый лор её не запрашивает, и писать модели «манера не указана» незачем.
    """
    card = normalize_character_card(card)
    address_label = "ты" if card["address"] == "ty" else "вы"
    manner = card.get("manner") or ""

    lines = [
        "SPEAKER CARD (обязательно учитывай при переводе):",
        f"- Говорящий: {name or 'неизвестен'}",
        f"- Пол: {card['gender']}",
        f"- Обращение к собеседнику: {address_label} ({card['address']})",
    ]
    if manner:
        lines.append(f"- Манера речи: {manner}")

    rules = [
        "1. Строго используй род из карточки (male — «он сказал», female — «она сказала»).",
        "2. Строго используй обращение: ty — «ты», vy — «вы».",
    ]
    if manner:
        rules.append("3. Учитывай манеру речи при выборе слов и интонации.")
    rules.append(
        f"{len(rules) + 1}. Если пол unknown — не выдумывай род: по возможности "
        "избегай форм прошедшего времени, требующих рода."
    )
    lines.append("Правила карточки:")
    lines.extend(rules)
    return "\n".join(lines)


def _system_prompt_for_mode(prompt_mode="ocr"):
    """Системный промпт под источник: OCR или точный текст хука/буфера.

    ``config.SYSTEM_PROMPT`` написан под OCR и велит «чинить битые слова».
    Для точного текста Ren'Py/Textractor/clipboard это вредно: модель может
    додумывать несуществующие ошибки. Для ``prompt_mode="exact"`` убираем
    OCR-инструкцию и добавляем явное указание переводить текст как есть.
    """
    prompt = str(getattr(config, "SYSTEM_PROMPT", "") or "").strip()
    mode = str(prompt_mode or "ocr").strip().lower()
    if mode != "exact":
        return prompt
    lines = [
        line for line in prompt.splitlines()
        if not re.match(r"^\s*\d+\.\s*INPUT ANALYSIS\b", line)
    ]
    exact = "\n".join(lines).strip()
    note = (
        "EXACT INPUT: The text comes from a game hook or clipboard as exact "
        "game text, not from screen recognition. Do not guess, reconstruct or "
        "'fix' words; translate the given text as written. Keep names and "
        "punctuation."
    )
    return (exact + "\n\n" + note) if exact else note


def _build_translation_prompt(
    text, speaker=None, settings=None, kind="dialogue", prompt_mode="ocr"
):
    """Собирает системную и пользовательскую части промпта перевода.

    ``speaker`` — имя говорящего, если источник текста знает его точно
    (Ren'Py-хук присылает имя отдельным полем). Для OCR/буфера имя по-прежнему
    определяется по префиксу «Имя:» в самой строке.

    ``settings`` — настройки перевода: из них берётся модель для проверки
    неизвестных слов (см. _get_web_context). ``kind="choice"`` добавляет
    инструкцию переводить пункты меню построчно, сохраняя разбивку.
    ``prompt_mode`` — ``"ocr"`` (по умолчанию, можно чинить битые OCR-слова)
    или ``"exact"`` (точный текст хука/буфера: переводить как есть).
    """
    # Карточки читаем один раз на кадр: их используют и блок говорящего, и лор.
    characters = load_characters()

    context = format_memory_for_prompt()
    lore = format_characters_for_prompt(characters)
    glossary = format_glossary_for_prompt()
    web_context = _get_web_context(text, settings=settings)

    speaker = str(speaker or "").strip() or speaker_from_text(text)
    card = (
        get_character_card(speaker, characters)
        if speaker
        else dict(DEFAULT_CHARACTER_CARD)
    )
    speaker_block = _format_speaker_card(speaker, card)

    kind = str(kind or "dialogue").strip().lower()
    mode = "exact" if kind == "choice" else str(
        prompt_mode or "ocr"
    ).strip().lower()
    if mode not in ("ocr", "exact"):
        mode = "ocr"
    choice_note = ""
    if kind == "choice":
        choice_note = (
            "CHOICE MENU: The text below is a list of selectable game-menu "
            "options, one per line. Translate every option naturally and keep "
            "the same line breaks; do not merge or reorder options.\n\n"
        )
    system = f"{_system_prompt_for_mode(mode)}\n\n{ANTI_HALLUCINATION_RULES}"
    user = (
        f"{speaker_block}\n\n"
        f"{glossary}\n\n"
        f"{web_context}\n\n"
        f"{lore}\n\n"
        f"{context}\n\n"
        f"{choice_note}"
        f'Text to process:\n"{text}"'
    )
    return system, user


def _selected_provider_name(settings=None):
    """Имя провайдера из настроек. Неизвестное значение — откат на Ollama."""
    if settings is None:
        try:
            settings = load_settings()
        except Exception:
            # Настройки недоступны — не роняем перевод, работаем как с Ollama.
            return "ollama"
    name = str((settings or {}).get("provider") or "ollama").strip().lower()
    return name if name in PROVIDERS else "ollama"


def _translation_options():
    """Параметры генерации из config.OPTIONS в именах OpenAI-совместимого API."""
    options = getattr(config, "OPTIONS", None) or {}
    max_tokens = options.get("num_predict", 512)
    temperature = options.get("temperature", 0.0)
    top_p = options.get("top_p")
    presence_penalty = options.get("presence_penalty")
    return {
        "max_tokens": int(max_tokens) if max_tokens else 512,
        "temperature": float(temperature) if temperature is not None else 0.0,
        "top_p": float(top_p) if top_p is not None else None,
        "presence_penalty": (
            float(presence_penalty) if presence_penalty is not None else None
        ),
    }


def translation_timeout(text):
    """Таймаут перевода по длине текста (см. константы в config.py).

    Формула: BASE + длина/STEP_CHARS * STEP_SECONDS, но не меньше FLOOR
    (запас на холодный запуск модели) и не больше MAX.
    """
    length = len(str(text or ""))
    base = float(getattr(config, "TRANSLATION_TIMEOUT_BASE", 45) or 45)
    floor = float(getattr(config, "TRANSLATION_TIMEOUT_FLOOR", 60) or 60)
    cap = float(getattr(config, "TRANSLATION_TIMEOUT_MAX", 180) or 180)
    step_chars = int(getattr(config, "TRANSLATION_TIMEOUT_STEP_CHARS", 500) or 500)
    step_seconds = float(getattr(config, "TRANSLATION_TIMEOUT_STEP_SECONDS", 10) or 10)

    calculated = base + (length // max(step_chars, 1)) * step_seconds
    return int(min(cap, max(floor, calculated)))


# --- приоритет перевода над фоновыми запросами ----------------------------- #
# Ollama обрабатывает запросы последовательно, поэтому фоновый лор, начатый во
# время активного скриншотирования, заставляет следующий перевод ждать. Лор
# стартует только после LORE_IDLE_SECONDS простоя без новых кадров.
_ACTIVITY_LOCK = threading.Lock()
_LAST_ACTIVITY = 0.0
#: Сколько переводов сейчас в работе. Пока счётчик > 0, лор ждёт: иначе после
#: долгого кадра отметка «последней активности» врёт и лор бьёт прямо в Ollama.
_INFLIGHT_TRANSLATIONS = 0


def note_activity():
    """Отмечает, что пришёл кадр перевода (перевод всегда важнее лора)."""
    global _LAST_ACTIVITY
    with _ACTIVITY_LOCK:
        _LAST_ACTIVITY = time.monotonic()


def _begin_translation():
    """Кадр принят в работу: отмечаем активность и занимаем слот перевода."""
    global _LAST_ACTIVITY, _INFLIGHT_TRANSLATIONS
    with _ACTIVITY_LOCK:
        _LAST_ACTIVITY = time.monotonic()
        _INFLIGHT_TRANSLATIONS += 1


def _end_translation():
    """Кадр завершён (в т.ч. с ошибкой): слот свободен, отсчёт простоя с нуля."""
    global _LAST_ACTIVITY, _INFLIGHT_TRANSLATIONS
    with _ACTIVITY_LOCK:
        _INFLIGHT_TRANSLATIONS = max(0, _INFLIGHT_TRANSLATIONS - 1)
        _LAST_ACTIVITY = time.monotonic()


def _seconds_since_activity():
    with _ACTIVITY_LOCK:
        last = _LAST_ACTIVITY
        inflight = _INFLIGHT_TRANSLATIONS
    if inflight > 0:
        return 0.0
    if not last:
        return float("inf")
    return time.monotonic() - last


def _wait_for_idle(poll=0.05, max_wait=None):
    """Ждёт паузу в кадрах. Возвращает, сколько секунд прождали.

    ``max_wait`` ограничивает ожидание: если кадры идут без пауз, лор не должен
    ждать вечно — по истечении срока он запускается принудительно.
    """
    idle_seconds = float(getattr(config, "LORE_IDLE_SECONDS", 1.0) or 0.0)
    started = time.monotonic()
    while True:
        waited = _seconds_since_activity()
        if waited >= idle_seconds:
            return time.monotonic() - started
        elapsed = time.monotonic() - started
        if max_wait is not None and elapsed >= float(max_wait):
            return elapsed
        time.sleep(min(max(poll, 0.01), max(idle_seconds - waited, 0.01)))


def translate(
    text, provider=None, settings=None, system_prompt=None, speaker=None,
    kind="dialogue", prompt_mode="ocr",
):
    """Единая точка входа перевода — для Ollama, DeepSeek и любого нового провайдера.

    ``provider`` — готовый OpenAICompatibleProvider. main.py создаёт его один раз
    (и пересоздаёт только при смене настроек в лаунчере) и передаёт сюда: так
    запросы идут через одно соединение, а добавление провайдера не требует
    правок этого модуля.

    Если ``provider`` не передан, он строится по настройкам. Это сохраняет
    прежний вызов ``translate(text)`` и удобно для тестов.

    ``kind="choice"`` — пункты меню: они переводятся и показываются, но не
    пишутся в память диалога (и main не запускает по ним лор).

    ``prompt_mode="exact"`` — для точного текста Ren'Py-хука, TextractorCLI и
    буфера: из системного промпта убирается OCR-инструкция «чинить битые
    слова». Для OCR/скриншотов остаётся ``"ocr"`` (по умолчанию).
    """
    kind = str(kind or "dialogue").strip().lower()
    enqueued_at = time.perf_counter()

    owns_provider = provider is None
    if provider is None:
        if settings is None:
            # Прежний вызов translate(text) не принимал настроек — читаем их сами,
            # иначе провайдер получился бы с моделью по умолчанию и без ключа.
            try:
                settings = load_settings()
            except Exception as exc:
                log.error("[Перевод] Не удалось прочитать настройки: %s", exc)
                settings = None
        try:
            provider = make_provider(_selected_provider_name(settings), settings)
        except (PermissionError, ValueError) as exc:
            log.error("[Перевод] Не удалось создать провайдера: %s", exc)
            return TranslationError(f"[Ошибка: {exc}]")

    # Кадр пришёл: фоновый лор не должен занимать модель, пока идёт перевод.
    # Начинаем счётчик только после успешного создания провайдера и строго
    # внутри try/finally: иначе ранний return при ошибке make_provider()
    # оставлял бы _INFLIGHT_TRANSLATIONS > 0 навсегда, и лор ждал бы
    # LORE_IDLE_MAX_WAIT (60 с) перед каждым анализом.
    _begin_translation()
    try:
        system, user = _build_translation_prompt(
            text, speaker=speaker, settings=settings, kind=kind,
            prompt_mode=prompt_mode,
        )
        if system_prompt:
            system = system_prompt

        label = provider.label
        try:
            result = provider.generate(
                user,
                system_prompt=system,
                timeout=translation_timeout(text),
                enqueued_at=enqueued_at,
                **_translation_options(),
            )
        except RateLimitError:
            # Ровно то же сообщение, что было в 1.5.2.
            return TranslationError(
                f"[Ошибка {label}: превышен лимит запросов (429). "
                "Подожди немного и повтори.]"
            )
        except PermissionError as exc:
            log.error("[Ошибка %s] %s", label, exc)
            return TranslationError(f"[Ошибка {label}: {exc}]")
        except requests.Timeout:
            return TranslationError(f"[Ошибка: {label} не отвечает]")
        except ProviderError as exc:
            log.error("[Ошибка %s] %s", label, exc)
            return TranslationError(f"[Ошибка {label}: {exc}]")
        except Exception as exc:
            log.error("[Ошибка %s] %s", label, exc)
            return TranslationError(f"[Ошибка {label}: {exc}]")

        result = strip_outer_quotes(result)
        if not result or result.lower() == "none":
            return TranslationError("[Модель не смогла перевести]")

        if kind != "choice":
            save_memory(text, result)
        return result
    finally:
        # Кадр завершён: слот перевода свободен, простой считается с этого
        # момента (а не с начала долгого перевода).
        _end_translation()
        # Провайдер, созданный здесь, закрываем: иначе на каждом кадре оставался
        # бы незакрытый requests.Session. Переданный снаружи провайдер живёт
        # дольше и закрывается своим владельцем.
        if owns_provider:
            try:
                provider.close()
            except Exception:
                pass


# ============ лор персонажей ============
# Раньше фоллбэк лора жёстко считался на gemma2:9b (config.ANALYZE_MODEL_NAME).
# Из-за этого требовалась модель, которой нет в лаунчере, а в режиме DeepSeek
# запрос всё равно уходил в локальную Ollama. Теперь лор считает та же модель,
# что выбрана для перевода.

_LEGACY_ANALYZE_WARNED = False
_LEGACY_CONFIG_RE = re.compile(r"^[ \t]*ANALYZE_MODEL_NAME[ \t]*=.*(?:\r?\n)?", re.MULTILINE)

# Защита от повторного анализа одного и того же персонажа:
# * _LORE_INFLIGHT — имя уже в работе (два кадра подряд до записи в characters.json);
# * _LORE_LAST_ATTEMPT — недавняя неудачная попытка (чтобы не дёргать модель
#   каждый кадр, если лор так и не нашёлся).
_LORE_INFLIGHT = set()
_LORE_LAST_ATTEMPT = {}
#: Короткий кулдаун для конкретного имени (когда ответ обрезан по длине).
_LORE_RETRY_OVERRIDE = {}
_LORE_LOCK = threading.Lock()
_LORE_RETRY_SECONDS = 600.0


def _migrate_legacy_config(path=None):
    """Убирает устаревшую ANALYZE_MODEL_NAME из config.py рядом с приложением.

    Нужно тем, кто обновил программу, но оставил старый config.py: иначе
    предупреждение «константа больше не используется» появлялось бы в журнале
    при каждом запуске. Удаляем только строку с этой константой, с бэкапом и
    проверкой компиляции: при любой проблеме файл не трогаем.

    Возвращает True, если файл действительно поправлен.
    """
    path = path or app_config_path()
    try:
        if not path or not os.path.exists(path):
            return False
        with open(path, "r", encoding="utf-8") as stream:
            original = stream.read()
        if "ANALYZE_MODEL_NAME" not in original:
            return False

        updated = _LEGACY_CONFIG_RE.sub("", original)
        if updated == original:
            return False

        compile(updated, path, "exec")  # проверка, что config.py остался валидным

        backup = f"{path}.bak-{time.strftime('%Y%m%d-%H%M%S')}"
        with open(backup, "w", encoding="utf-8") as stream:
            stream.write(original)
        with open(path, "w", encoding="utf-8") as stream:
            stream.write(updated)
    except Exception as exc:
        log.warning(
            "[Лор] Не удалось убрать устаревшую ANALYZE_MODEL_NAME из config.py: %s. "
            "Её можно удалить вручную — она больше не используется.",
            exc,
        )
        return False

    log.info(
        "[Лор] Убрал устаревшую константу ANALYZE_MODEL_NAME из config.py "
        "(бэкап: %s). Лор считает модель, выбранная для перевода.",
        os.path.basename(backup),
    )
    return True


def _lore_fold(name):
    """Имя персонажа для сравнения без учёта регистра (OCR: «ALICE»/«Alice»)."""
    return str(name or "").strip().casefold()


def _lore_matching_key(name, keys):
    """Первый ключ из ``keys``, совпавший с ``name`` без учёта регистра."""
    folded = _lore_fold(name)
    for key in keys:
        if _lore_fold(key) == folded:
            return key
    return None


def _lore_should_skip(name):
    """True, если персонажа уже анализируют или анализировали только что.

    Сравнение регистронезависимое: OCR может отдать «ALICE: ...», хотя в
    characters.json сохранён «Alice».
    """
    folded = _lore_fold(name)
    now = time.monotonic()
    with _LORE_LOCK:
        if any(_lore_fold(key) == folded for key in _LORE_INFLIGHT):
            log.debug("[Лор] «%s» уже анализируется — новый запрос не нужен.", name)
            return True
        last_key = _lore_matching_key(name, _LORE_LAST_ATTEMPT)
        if last_key is None:
            return False
        last = _LORE_LAST_ATTEMPT[last_key]
        retry_key = _lore_matching_key(name, _LORE_RETRY_OVERRIDE)
        retry_seconds = (
            _LORE_RETRY_OVERRIDE[retry_key]
            if retry_key is not None
            else _LORE_RETRY_SECONDS
        )
        if (now - last) < retry_seconds:
            log.debug(
                "[Лор] «%s» проверяли %.0f с назад — повторю позже.",
                name,
                now - last,
            )
            return True
    return False


def _lore_mark_inflight(name):
    with _LORE_LOCK:
        if _lore_matching_key(name, _LORE_INFLIGHT) is None:
            _LORE_INFLIGHT.add(name)


def _lore_release(name, retry_seconds=None):
    folded = _lore_fold(name)
    with _LORE_LOCK:
        for key in [key for key in _LORE_INFLIGHT if _lore_fold(key) == folded]:
            _LORE_INFLIGHT.discard(key)
        # Сохраняем исходное написание ключа, если запись уже была (тесты и
        # старые данные читают _LORE_LAST_ATTEMPT["Alice"]), иначе — как дали.
        last_key = _lore_matching_key(name, _LORE_LAST_ATTEMPT) or name
        _LORE_LAST_ATTEMPT[last_key] = time.monotonic()
        for key in [key for key in _LORE_RETRY_OVERRIDE if _lore_fold(key) == folded]:
            _LORE_RETRY_OVERRIDE.pop(key, None)
        if retry_seconds is not None:
            _LORE_RETRY_OVERRIDE[last_key] = float(retry_seconds)


def _ollama_base_url():
    """Корень Ollama (http://host:port) для нативных запросов вроде /api/tags.

    Адрес по-прежнему выводится из config.OLLAMA_URL, но разбор вынесен в
    brain/providers.py — там же, где строится OpenAI-совместимый /v1.
    """
    return ollama_native_base()


def _normalize_model_name(name):
    """«qwen2.5» -> («qwen2.5», «latest»); нужно для сравнения тегов Ollama."""
    raw = (name or "").strip().lower()
    if not raw:
        return "", ""
    if ":" in raw:
        base, tag = raw.rsplit(":", 1)
        return base, (tag or "latest")
    return raw, "latest"


def _same_model(left, right):
    return _normalize_model_name(left) == _normalize_model_name(right)


def lore_model_config(settings=None):
    """Модель и провайдер для лора = те же, что выбраны для перевода.

    Возвращает словарь {"provider", "model", "api_key"}. Ключ нужен только
    для DeepSeek.
    """
    global _LEGACY_ANALYZE_WARNED

    if not _LEGACY_ANALYZE_WARNED:
        _LEGACY_ANALYZE_WARNED = True
        # Сначала пробуем починить старый config.py, а не просто предупреждать.
        if not _migrate_legacy_config():
            legacy = getattr(config, "ANALYZE_MODEL_NAME", None)
            if legacy:
                log.info(
                    "[Лор] config.ANALYZE_MODEL_NAME (%s) больше не используется: "
                    "лор считает модель, выбранная для перевода.",
                    legacy,
                )

    settings = settings or load_settings()
    provider = str(settings.get("provider") or "ollama").strip().lower()
    if provider == "deepseek":
        model = str(settings.get("deepseek_model") or "").strip() or "deepseek-chat"
    else:
        provider = "ollama"
        model = str(settings.get("ollama_model") or "").strip() or config.MODEL_NAME

    return {
        "provider": provider,
        "model": model,
        "api_key": str(settings.get("api_key") or "").strip(),
    }


def _ollama_model_ready(model, timeout=2.5):
    """Проверяет, что Ollama запущена и нужная модель скачана.

    Возвращает (True, "") или (False, причина) — чтобы в журнале была понятная
    причина, а не голый таймаут.
    """
    try:
        response = requests.get(f"{_ollama_base_url()}/api/tags", timeout=timeout)
        if response.status_code != 200:
            return False, f"Ollama ответила HTTP {response.status_code}"
        payload = response.json() or {}
        names = [
            str(item.get("name") or item.get("model") or "")
            for item in (payload.get("models") or [])
        ]
    except Exception as exc:
        return False, f"Ollama недоступна ({exc})"

    if not any(_same_model(name, model) for name in names):
        # Модель может быть не скачана — это не ошибка сети, но лор не получится.
        return False, f"модель «{model}» не найдена в Ollama (скачайте её в лаунчере)"
    return True, ""


#: Системная инструкция для лора — одна для всех провайдеров.
#: До 1.6.0 она передавалась только в DeepSeek, а Ollama получала голый промпт.
_LORE_SYSTEM_PROMPT = (
    "Ты описываешь персонажей визуальных новелл. "
    "Отвечай только валидным JSON-объектом на русском языке."
)
_LORE_MAX_TOKENS = 60
_LORE_TEMPERATURE = 0.1

#: Состояние последнего лор-запроса в ЭТОМ потоке: был ли ответ обрезан по
#: длине (finish_reason=length). Нужно, чтобы обрезанный JSON не блокировал
#: персонажа на 10 минут, а повторялся через короткий кулдаун.
_LORE_CALL_STATE = threading.local()


def _lore_max_tokens():
    """Сколько токенов разрешать лору. Значение из config, иначе константа."""
    value = getattr(config, "LORE_MAX_TOKENS", None)
    if value is None:
        return _LORE_MAX_TOKENS
    try:
        return max(1, int(value))
    except (TypeError, ValueError):
        return _LORE_MAX_TOKENS


def _lore_completion(prompt, model_config, timeout=60, enqueued_at=None):
    """Запрос к выбранной модели через общий провайдер. Возвращает текст или None.

    ``enqueued_at`` — момент постановки задачи, по нему в лог пойдёт
    ``queue_wait`` (сколько лор ждал простоя и веб-поиска).

    None означает «провайдер недоступен/не настроен» — в этом случае лор
    остаётся пустым, а приложение продолжает работать. Ошибки транспорта
    (429, 401, таймауты) обрабатывает brain/providers.py, здесь — только
    лор-специфичная реакция на них.
    """
    provider_name = (model_config or {}).get("provider") or "ollama"
    model = (model_config or {}).get("model") or config.MODEL_NAME
    api_key = (model_config or {}).get("api_key") or ""
    _LORE_CALL_STATE.truncated = False

    if provider_name == "deepseek" and not api_key:
        log.warning("[Лор] Выбран DeepSeek, но API-ключ не задан — лор не будет сохранён.")
        return None

    # Для Ollama заранее проверяем, что модель скачана: иначе в журнале будет
    # понятная причина, а не 404 от /v1 или таймаут.
    if provider_name == "ollama":
        ready, reason = _ollama_model_ready(model)
        if not ready:
            log.warning("[Лор] Локальная модель недоступна: %s — лор не будет сохранён.", reason)
            return None

    settings = {
        "ollama_model": model,
        "deepseek_model": model,
        "api_key": api_key,
    }
    try:
        provider = make_provider(provider_name, settings, model=model, timeout=timeout)
    except (PermissionError, ValueError) as exc:
        log.warning("[Лор] Не удалось создать провайдера: %s — лор не сохранён.", exc)
        return None

    label = provider.label
    started = time.monotonic()
    try:
        content = provider.generate(
            prompt,
            system_prompt=_LORE_SYSTEM_PROMPT,
            max_tokens=_lore_max_tokens(),
            temperature=_LORE_TEMPERATURE,
            enqueued_at=enqueued_at,
        )
        # Ответ мог упереться в лимит токенов — тогда JSON обрежется, и это
        # не повод блокировать персонажа на 10 минут (см. background_analyze).
        _LORE_CALL_STATE.truncated = (
            getattr(provider, "last_finish_reason", None) == "length"
        )
    except RateLimitError as exc:
        # Старый формат строки сохранён; «сервер просит подождать N с» пишем
        # только если сервер реально прислал Retry-After.
        wait_hint = (
            f", сервер просит подождать {exc.retry_after:.0f} с"
            if exc.retry_after is not None
            else ""
        )
        log.warning(
            "[Лор] %s: превышен лимит запросов (429 Too Many Requests)%s "
            "— лор не сохранён, попробую позже.",
            label,
            wait_hint,
        )
        return None
    except PermissionError as exc:
        log.warning("[Лор] %s: доступ запрещён — %s. Лор не сохранён.", label, exc)
        return None
    except Exception as exc:
        log.warning("[Лор] Провайдер %s недоступен: %s", label, exc)
        return None
    finally:
        provider.close()

    elapsed = time.monotonic() - started
    log.info("[Лор] Модель %s ответила за %.2f с.", model, elapsed)
    return content or None


# Модели любят вернуть сам шаблон из промпта вместо описания.
_LORE_PLACEHOLDERS = {
    "описание на русском",
    "описание на русском.",
    "короткое описание на русском.",
    "краткое описание",
    "описание",
    "description",
    "описание персонажа",
}
# qwen2.5:3b иногда подмешивает китайские/японские символы в русский ответ —
# такое описание лучше не сохранять, чем потом показывать в лоре.
_CJK_RE = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af]")


def _extract_json_dict(raw):
    """Достаёт JSON-объект из ответа модели (учитывает ```json-обёртку)."""
    if not raw:
        return None
    cleaned = str(raw).replace("```json", "").replace("```", "").strip()
    start, end = cleaned.find("{"), cleaned.rfind("}")
    if start == -1 or end <= start:
        return None
    try:
        data = json.loads(cleaned[start:end + 1])
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _parse_character_cards(raw, expected_name=""):
    """Достаёт {имя: карточка} из ответа модели.

    Понимает и старый формат значения-строки — она становится ``description``,
    остальные поля получают значения по умолчанию.
    """
    data = _extract_json_dict(raw)
    if data is None:
        return {}

    result = {}
    for char_name, value in data.items():
        char_name = str(char_name).strip()
        if not char_name:
            continue

        card = normalize_character_card(value)
        desc = card["description"]
        if not desc or desc in ("{}", "[]", "null", "None"):
            continue
        if desc.lower() in _LORE_PLACEHOLDERS or len(desc) < 6:
            log.info("[Лор] Ответ модели похож на заглушку (%r) — пропускаю.", desc[:40])
            continue
        if _CJK_RE.search(desc):
            log.info("[Лор] В описании китайские/японские символы — пропускаю (%r).", desc[:40])
            continue

        # Мусорную манеру выбрасываем, но карточку из-за неё не теряем.
        if _CJK_RE.search(card.get("manner") or ""):
            log.info("[Лор] В манере речи китайские/японские символы — очищаю.")
            card["manner"] = ""

        result[char_name] = card
    return result


def _parse_lore_json(raw, expected_name=""):
    """Совместимость: достаёт {имя: описание} (старый контракт 1.5.2)."""
    cards = _parse_character_cards(raw, expected_name=expected_name)
    return {name: card["description"] for name, card in cards.items()}


def _build_lore_prompt(name, text):
    # Фоновый запрос: без manner — он самый длинный и меньше всего влияет на
    # перевод, а короткий ответ быстрее освобождает модель для кадра.
    # Строчка «answer {} if not a person» отсекает числа, кнопки и звуки.
    return f'''The line below is spoken by the character "{name}" in a visual novel.
Based only on this line, extract the following information about {name}:
- gender: "male" | "female" | "unknown" (infer from context, default to "unknown")
- pronouns: "he/him" | "she/her" | "they/them" (infer from gender)
- address: "ty" | "vy" (how they address the listener: informal "ты" or formal "вы")
- description: ONE short sentence in RUSSIAN describing their personality or role

Reply with ONLY a JSON object in this exact format:
{{
  "{name}": {{
    "gender": "female",
    "pronouns": "she/her",
    "address": "ty",
    "description": "Хранительница маяка"
  }}
}}
Answer {{}} ONLY if "{name}" is clearly not a person (an object, a number, a UI button or a sound).
Line: "{text}"'''


def background_analyze(name, text, model_config=None):
    """Ищет лор в DuckDuckGo; при неудаче — спрашивает модель перевода."""
    started = time.monotonic()
    # queue_wait в логе провайдера = от этого момента до старта запроса
    # (веб-поиск + ожидание простоя).
    queued_at = time.perf_counter()
    config_used = dict(model_config or lore_model_config())
    #: Короткий кулдаун, если ответ модели оказался обрезан по длине.
    retry_after = None

    try:
        try:
            lore = web_search.fetch_character_lore(name, timeout=config.SEARCH_TIMEOUT)
        except Exception as exc:
            log.warning("[Лор] Ошибка веб-поиска: %s", exc)
            lore = ""
        search_elapsed = time.monotonic() - started

        if lore:
            save_character(name, lore)
            log.info(
                "[Лор] Записан: %s — %s (DuckDuckGo, %.2f с)",
                name,
                lore,
                search_elapsed,
            )
            return

        log.info(
            "[Лор] DuckDuckGo не нашёл %s за %.2f с. Фоллбэк на %s (провайдер: %s).",
            name,
            search_elapsed,
            config_used.get("model"),
            config_used.get("provider"),
        )
        # Фон не должен занимать модель во время активного перевода: ждём
        # паузу в кадрах. Если кадры идут непрерывно — не ждём вечно, а
        # запускаемся принудительно по капу.
        max_wait = float(getattr(config, "LORE_IDLE_MAX_WAIT", 60) or 60)
        idle_wait = _wait_for_idle(max_wait=max_wait)
        if idle_wait >= max_wait - 0.01:
            log.info(
                "[Лор] %s: простой не наступил за %.0f с — запускаю принудительно.",
                name,
                max_wait,
            )
        elif idle_wait >= 0.1:
            log.info(
                "[Лор] %s: ждал простоя %.2f с перед запросом к модели.",
                name,
                idle_wait,
            )
        raw = _lore_completion(
            _build_lore_prompt(name, text), config_used, enqueued_at=queued_at
        )
        total_elapsed = time.monotonic() - started
        parsed = _parse_character_cards(raw, expected_name=name)
        if not parsed:
            truncated = bool(getattr(_LORE_CALL_STATE, "truncated", False))
            if raw is not None and truncated:
                retry_after = float(
                    getattr(config, "LORE_TRUNCATED_RETRY_SECONDS", 30) or 30
                )
                log.info(
                    "[Лор] %s: ответ модели обрезан по длине — повторю через %.0f с.",
                    name,
                    retry_after,
                )
            log.info(
                "[Лор] Модель %s не дала описания для «%s» — пропускаю (всего %.2f с).",
                config_used.get("model"),
                name,
                total_elapsed,
            )
            return

        for char_name, card in parsed.items():
            save_character(char_name, card=card)
            log.info(
                "[Лор] Записан: %s — %s (пол: %s, обращение: %s, модель %s, всего %.2f с)",
                char_name,
                card["description"],
                card["gender"],
                card["address"],
                config_used.get("model"),
                total_elapsed,
            )
    finally:
        _lore_release(name, retry_after)


def _character_is_known(name, characters):
    """True, если персонаж уже сохранён (сравнение без учёта регистра)."""
    folded = _lore_fold(name)
    if not folded:
        return False
    return any(_lore_fold(known) == folded for known in (characters or {}))


def analyze_character(text, settings=None):
    """Ищет имена только с двоеточием или четко определяет внутренний голос."""
    name = speaker_from_text(text)
    if not name:
        return

    chars = load_characters()
    # Если мы еще не знаем этого персонажа, запускаем анализ. get_character_card
    # ищет без учёта регистра, поэтому и здесь «ALICE» = «Alice».
    if _character_is_known(name, chars):
        return

    # Не анализируем повторно: имя уже в работе или проверяли недавно.
    if _lore_should_skip(name):
        return

    # Модель для лора = модель перевода (см. lore_model_config).
    try:
        model_config = lore_model_config(settings)
    except Exception as exc:
        log.warning("[Лор] Не удалось определить модель для лора: %s", exc)
        model_config = None

    log.info(
        "[Лор] Обнаружен новый персонаж: %s. Ищу описание (модель: %s)...",
        name,
        (model_config or {}).get("model", "неизвестно"),
    )
    _lore_mark_inflight(name)
    try:
        thread = threading.Thread(
            target=background_analyze, args=(name, text, model_config), daemon=True
        )
        thread.start()
    except Exception:
        _lore_release(name)
        raise
