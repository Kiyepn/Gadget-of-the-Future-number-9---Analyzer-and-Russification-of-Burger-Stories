# brain/hooks/cleaning.py
"""Слой очистки текста для hook-режима.

Задачи слоя (в порядке v1.7.0):
  1. нормализация: убрать разметку Ren'Py, лишние пробелы, пустые строки;
  2. фильтры: пустой/слишком короткий текст, уже русский текст, служебные
     сообщения Ren'Py, подписи интерфейса, ссылки/почта/пути/код;
  3. задержка склейки (debounce): несколько быстрых обновлений одного и того
     же текста (набор текста в OCR, пропуск реплик) схлопываются в последний
     вариант; перевод стартует, когда текст стабилен;
  4. удаление дублей: та же реплика от того же говорящего не переводится
     повторно в пределах окна ``dedupe_window``.

Для OCR-источника задержка больше (``screen_stable_seconds``): текст должен
не меняться, иначе это ещё недопечатанная реплика.
"""

from __future__ import annotations

import difflib
import re
import time
from dataclasses import dataclass

from .base import (
    KIND_CHOICE,
    KIND_DIALOGUE,
    KIND_NARRATION,
    SOURCE_RENPY,
    SOURCE_SCREEN,
    TextEvent,
    normalize_kind,
)
from ..text_utils import strip_outer_quotes

#: Причины, по которым событие не попало в перевод (для журнала и тестов).
REASON_EMPTY = "empty"
REASON_TOO_SHORT = "too_short"
REASON_TOO_LONG = "too_long"
REASON_NO_LETTERS = "no_letters"
REASON_RUSSIAN = "already_russian"
REASON_SERVICE = "system_notice"
REASON_UI = "ui_label"
REASON_FOREIGN = "foreign_data"
REASON_OWN_UI = "own_ui"
REASON_DUPLICATE = "duplicate"

REASON_LABELS = {
    REASON_EMPTY: "пустой текст",
    REASON_TOO_SHORT: "слишком короткий",
    REASON_TOO_LONG: "слишком длинный",
    REASON_NO_LETTERS: "нет букв",
    REASON_RUSSIAN: "уже по-русски",
    REASON_SERVICE: "служебное сообщение Ren'Py",
    REASON_UI: "подпись интерфейса",
    REASON_FOREIGN: "похоже на посторонние данные",
    REASON_OWN_UI: "текст интерфейса гаджета",
    REASON_DUPLICATE: "повтор реплики",
}

_TAG_RE = re.compile(r"\{[^{}]*\}")
_MULTI_SPACE_RE = re.compile(r"[ \t\u00a0]+")
_LETTERS_RE = re.compile(r"[^\W\d_]", re.UNICODE)
_CYRILLIC_RE = re.compile(r"[\u0400-\u04ff]")
_LATIN_RE = re.compile(r"[A-Za-z]")

_WHITESPACE_FOR_KEY_RE = re.compile(r"\s+")
_PUNCT_FOR_KEY_RE = re.compile(r"[\s\"'«»“”„`.,!?;:…—–-]+")

_VOICING_RE = re.compile(
    r"^(?:clipboard\s+voicing|self[-\s]?voicing|screen\s+reader\s+voicing)\b"
    r"|^voicing\s+(?:enabled|disabled)\b",
    re.IGNORECASE,
)
_VOICING_PRESS_RE = re.compile(
    r"press\s+['\"](?:shift\+)?[a-z]['\"]\s+to\s+disable", re.IGNORECASE
)

#: Подписи кнопок, которые Ren'Py в clipboard-режиме копирует в буфер.
#: Удаляем только точные совпадения (и строки, целиком состоящие из них):
#: это защищает от «Back / History / Skip» при наведении мыши, но не трогает
#: обычные короткие реплики вроде «No.», «Yes.», «Continue.».
UI_LABELS = frozenset({
    "back", "history", "skip", "auto", "save", "q.save", "q.load",
    "prefs", "preferences", "settings", "options", "quick save", "quick load",
    "quicksave", "quickload", "load", "main menu", "new game", "start",
    "start game", "quit", "return", "title", "title screen", "menu",
    "fullscreen", "window", "display", "help", "about", "gallery",
    "music room", "replay", "save game", "load game",
})
_UI_WORDS = frozenset(
    word
    for label in UI_LABELS
    for word in label.split()
)
_UI_WORD_RE = re.compile(r"[a-z]+(?:\.[a-z]+)?")

_URL_RE = re.compile(r"(?:https?://|www\.)\S+", re.IGNORECASE)
_EMAIL_RE = re.compile(r"[^\s@]+@[^\s@]+\.[A-Za-z]{2,}")
_WIN_PATH_RE = re.compile(r"(?:[A-Za-z]:\\|\\\\[A-Za-z0-9_.-]+\\|/[\w.-]+/[\w.-]+/)")
_FILE_LINE_RE = re.compile(
    r"^(?:traceback\b|file \"|line \d+, in |exception\b|\w+error:|"
    r"\s*(?:def|class)\s+\w+|import\s+\w+|from\s+\w+\s+import\b|"
    r"#include\b|function\s+\w+\(|const\s+\w+\s*=)",
    re.IGNORECASE,
)
_CODE_SYMBOLS_RE = re.compile(r"[{};`]|(?:->|=>|::|</?[a-z][^>]*>)", re.IGNORECASE)
_HTML_TAG_RE = re.compile(r"</?[a-z][a-z0-9]*(?:\s[^<>]*)?>", re.IGNORECASE)
_OWN_UI_LINE_RE = re.compile(
    r"gadget[._-]?log|запустить переводчик|хук-режим|"
    r"win\+shift\+s\s*[—–-]|"
    r"f6\s*[—–-]\s*повтор|f7\s*[—–-]\s*скрыть|"
    r"f8\s*[—–-]\s*пауз|f9\s*[—–-]\s*очист|"
    r"гаджет\s+будущего|лаунчер\s+v\d|нейросеть\s+думает|"
    r"авто-ocr\s+област",
    re.IGNORECASE,
)
#: Хвостовой «мусор» OCR после закрывающей кавычки/знака конца предложения:
#: одиночная буква (``"Um, sure." O`` / ``"Um, sure."C`` / ``Yes. O``).
#: В AQUA это, например, мигающий индикатор «далее», который OCR читает как
#: O/C/U; из-за него одна и та же короткая реплика получала новый ключ.
_OCR_TAIL_NOISE_RE = re.compile(
    r'(?:(?<=["\'»”’])\s*[A-Za-z]|(?<=[.!?…])\s+[A-Za-z])\s*$'
)


def strip_renpy_markup(text):
    """Убирает текстовые теги Ren'Py: ``{w}``, ``{i}``, ``{color=#fff}`` и т.п.

    Экранированные фигурные скобки ``{{``/``}}`` сохраняются как обычные.
    """
    if not text:
        return ""
    value = str(text)
    value = value.replace("{{", "\x00LBRACE\x00").replace("}}", "\x00RBRACE\x00")
    value = _TAG_RE.sub("", value)
    value = value.replace("\x00LBRACE\x00", "{").replace("\x00RBRACE\x00", "}")
    return value


def normalize_text(text):
    """Схлопывает пробелы, убирает пустые строки и нормализует переводы строк."""
    if text is None:
        return ""
    value = str(text)
    value = value.replace("\ufeff", "").replace("\u200b", "")
    value = value.replace("\r\n", "\n").replace("\r", "\n")
    value = value.replace("\t", " ").replace("\u00a0", " ")
    lines = []
    for line in value.split("\n"):
        line = _MULTI_SPACE_RE.sub(" ", line).strip()
        if line:
            lines.append(line)
    return "\n".join(lines).strip()


def is_mostly_cyrillic(text):
    """True, если текст уже в основном русский — его не надо переводить."""
    value = str(text or "")
    cyrillic = len(_CYRILLIC_RE.findall(value))
    latin = len(_LATIN_RE.findall(value))
    if cyrillic == 0:
        return False
    if latin == 0:
        return cyrillic >= 2
    return cyrillic >= 3 and cyrillic >= latin * 2.5


def has_letters(text):
    return bool(_LETTERS_RE.search(str(text or "")))


def is_system_notice(text):
    """Служебные фразы Ren'Py self-voicing / clipboard voicing."""
    value = str(text or "").strip()
    if not value:
        return False
    if _VOICING_RE.search(value):
        return True
    if _VOICING_PRESS_RE.search(value):
        return True
    # Фразы Accessibility-меню, которые тоже могут попасть в буфер.
    lowered = value.lower()
    return lowered.startswith(
        (
            "self-voicing settings reset",
            "self-voicing support is limited",
            "accessibility menu",
        )
    )


def is_ui_label(text):
    """True для типичных подписей кнопок Ren'Py (Back, History, Skip, ...)."""
    value = str(text or "").strip().lower()
    if not value:
        return False
    compact = _WHITESPACE_FOR_KEY_RE.sub(" ", value).strip(" .!…:;,-—")
    if compact in UI_LABELS:
        return True
    # Бывает, что TTS склеивает несколько подписей быстрого меню в одну строку:
    # «Back History Skip Auto Save Q.Save Q.Load Prefs».
    words = _UI_WORD_RE.findall(compact)
    rest = _UI_WORD_RE.sub("", compact).strip(" .,!?:;|-—")
    if len(words) >= 2 and not rest and all(word in _UI_WORDS for word in words):
        return True
    return False


def looks_like_foreign_data(text):
    """Ссылки, почта, пути, код, трейсбеки — не текст новеллы."""
    value = str(text or "").strip()
    if not value:
        return False
    if _URL_RE.search(value) or _EMAIL_RE.search(value) or _WIN_PATH_RE.search(value):
        return True
    if _FILE_LINE_RE.search(value):
        return True
    if _HTML_TAG_RE.search(value):
        return True
    # Много «программных» символов при малом количестве слов.
    letters = len(_LETTERS_RE.findall(value))
    symbols = len(_CODE_SYMBOLS_RE.findall(value))
    if symbols >= 3 and letters < symbols * 4:
        return True
    return False


def strip_own_ui_lines(text):
    """Убирает строки, похожие на интерфейс/журнал самого гаджета.

    Запасная защита после маски окон: если область авто-OCR всё же захватила
    лаунчер или оверлей, их текст не должен уходить в перевод. Удаляются только
    строки с явными маркерами нашей оболочки; остальной текст остаётся.
    """
    value = str(text or "")
    lines = [line for line in value.split("\n") if not _OWN_UI_LINE_RE.search(line)]
    return "\n".join(lines).strip()


def strip_ocr_tail_noise(text):
    """Убирает одиночную букву-«дрожание» OCR в конце реплики.

    Срабатывает только после закрывающей кавычки (``"..." O`` / ``"..."C``)
    или после знака конца предложения с пробелом (``Yes. O``). Обычный текст,
    имя говорящего после кавычек и короткие ответы без такого хвоста не
    затрагиваются.
    """
    value = str(text or "").rstrip()
    previous = None
    while value and value != previous:
        previous = value
        value = _OCR_TAIL_NOISE_RE.sub("", value).rstrip()
    return value


def text_key(speaker, text):
    """Ключ для склейки/дедупликации: «Имя: текст» без пунктуации и регистра.

    Ключ строится по итоговой строке (имя + реплика), поэтому одна и та же
    реплика из Ren'Py-мода («Bree: Hello») и из буфера обмена («Bree: Hello»)
    считается дублем, даже если в одном случае имя пришло отдельным полем.
    """
    speaker = str(speaker or "").strip()
    text = str(text or "").strip()
    if speaker and text:
        if text.lower().startswith(speaker.lower() + ":"):
            combined = text
        else:
            combined = f"{speaker}: {text}"
    else:
        combined = speaker or text
    combined = str(combined).lower()
    combined = _PUNCT_FOR_KEY_RE.sub(" ", combined)
    return _WHITESPACE_FOR_KEY_RE.sub(" ", combined).strip()


def is_continuation(previous, current):
    """True, если ``current`` — продолжение/уточнение ``previous`` (OCR-набор)."""
    if not previous or not current:
        return False
    prev = previous.display_text()
    cur = current.display_text()
    if prev == cur:
        return False
    if cur.startswith(prev) or prev.startswith(cur):
        return True
    # OCR иногда меняет пробелы/переносы в начале строки.
    prev_flat = _WHITESPACE_FOR_KEY_RE.sub(" ", prev).strip()
    cur_flat = _WHITESPACE_FOR_KEY_RE.sub(" ", cur).strip()
    return bool(prev_flat) and (
        cur_flat.startswith(prev_flat) or prev_flat.startswith(cur_flat)
    )


_SPECIAL_KEY_PREFIXES = (KIND_CHOICE + "|", KIND_NARRATION + "|")


def _same_event_key(existing, key):
    """Одинаковое ли это событие для дедупликации.

    Для обычных реплик работает OCR-сходство (``same_utterance_key``). Выборы
    и наррация сравниваются только точно: разные пункты меню не должны
    схлопываться из-за похожего текста, а диалог и наррация с одинаковыми
    словами — это разные события (kind входит в ключ).
    """
    if str(existing).startswith(_SPECIAL_KEY_PREFIXES) or str(key).startswith(
        _SPECIAL_KEY_PREFIXES
    ):
        return existing == key
    return same_utterance_key(existing, key)


def same_utterance_key(first, second):
    """True, если два ключа — одна реплика с OCR-шумом, а не новый текст.

    Windows OCR на статичном кадре периодически «дрожит»: меняет регистр,
    приписывает/теряет хвост (имя говорящего, ``...?``), обрезает последнюю
    строку. Раньше дедупликация сравнивала ключи точно, поэтому каждая такая
    вариация считалась новой репликой и заново переводилась (см. журнал:
    ``"But in this case..."O Rintaro`` / ``C Rintaro`` / ``U Rintaro``).

    Правила намеренно осторожные:
      * точное совпадение ключей;
      * один ключ — префикс другого (OCR потерял/вернул хвост), причём короткий
        вариант не короче 12 символов и не меньше 60% длинного;
      * для длинных текстов (от 24 символов) — сходство SequenceMatcher ≥ 0.90.
    Короткие реплики вроде «Yes.»/«No.» сравниваются только точно, чтобы не
    склеивать разные короткие ответы.
    """
    if not first or not second:
        return False
    if first == second:
        return True
    if first.startswith(second) or second.startswith(first):
        short, long = (first, second) if len(first) <= len(second) else (second, first)
        if len(short) >= 12 and len(short) >= 0.6 * len(long):
            return True
    if min(len(first), len(second)) < 24:
        return False
    return (
        difflib.SequenceMatcher(None, first, second, autojunk=False).ratio()
        >= 0.90
    )


@dataclass(frozen=True)
class CleaningConfig:
    """Настройки очистки (собираются из settings.json в runtime.py)."""

    min_chars: int = 2
    max_chars: int = 4000
    merge_delay: float = 0.15
    screen_stable_seconds: float = 0.7
    dedupe_window: float = 15.0
    strip_renpy_tags: bool = True
    language_filter: bool = True
    ui_filter: bool = True
    foreign_filter: bool = True

    @classmethod
    def from_settings(cls, settings):
        settings = settings or {}

        def _num(key, default, low, high):
            try:
                value = float(settings.get(key, default))
            except (TypeError, ValueError):
                value = default
            return max(low, min(high, value))

        def _int(key, default, low, high):
            try:
                value = int(settings.get(key, default))
            except (TypeError, ValueError):
                value = default
            return max(low, min(high, value))

        return cls(
            min_chars=_int("hook_min_chars", cls.min_chars, 1, 50),
            max_chars=_int("hook_max_chars", cls.max_chars, 100, 20000),
            merge_delay=_num("hook_merge_delay", cls.merge_delay, 0.0, 2.0),
            screen_stable_seconds=_num(
                "hook_screen_stable_seconds", cls.screen_stable_seconds, 0.1, 5.0
            ),
            dedupe_window=_num("hook_dedupe_window", cls.dedupe_window, 0.0, 300.0),
        )

    def delay_for(self, source):
        if source == SOURCE_SCREEN:
            return self.screen_stable_seconds
        return self.merge_delay


def clean_event(event, config=None):
    """Нормализует и фильтрует одно событие.

    Возвращает ``(очищенное_событие_или_None, причина)``. Причина — пустая
    строка, если событие прошло фильтры.
    """
    config = config or CleaningConfig()
    source = event.source or ""
    text = event.text or ""
    speaker = event.speaker or ""
    kind = normalize_kind(event.kind)
    is_choice = kind == KIND_CHOICE

    if config.strip_renpy_tags and source == SOURCE_RENPY:
        text = strip_renpy_markup(text)
        speaker = strip_renpy_markup(speaker)

    text = normalize_text(text)
    speaker = normalize_text(speaker).replace("\n", " ")
    if speaker:
        # Некоторые игры кладут имя в what или используют «Имя:» в who.
        speaker = speaker.rstrip(":").strip()

    if source == SOURCE_SCREEN:
        # Мигающий индикатор «далее» OCR читает как O/C/U после кавычки:
        # "Um, sure. I guess so." O / C / O. Это не часть реплики.
        text = strip_ocr_tail_noise(text)

    # Внешние кавычки: OCR/Textractor/буфер часто отдают реплику как
    # «"Hello"» или «「こんにちは」», а модель — перевод в кавычках. Снимаем
    # только парную обёртку всего текста; для выбора — построчно, чтобы
    # кавычки разных пунктов не считались одной парой.
    if is_choice:
        text = "\n".join(
            strip_outer_quotes(line) for line in text.split("\n")
        ).strip()
    else:
        text = strip_outer_quotes(text)

    if not text:
        return None, REASON_EMPTY
    if source != SOURCE_RENPY and not is_choice:
        filtered = strip_own_ui_lines(text)
        if not filtered:
            return None, REASON_OWN_UI
        text = filtered
    # Выборы/меню — это тоже игровой UI: среди них бывают «Back», «Start»,
    # «No» и короткие пункты, которые обычные фильтры реплик выбросили бы.
    # Для kind="choice" пропускаем UI- и own-UI-фильтры, min_chars и служебные
    # уведомления; язык/ссылки/код по-прежнему отсеиваются.
    if not is_choice and len(text) < config.min_chars:
        return None, REASON_TOO_SHORT
    if len(text) > config.max_chars:
        return None, REASON_TOO_LONG
    if not has_letters(text):
        return None, REASON_NO_LETTERS
    if config.language_filter and is_mostly_cyrillic(text):
        return None, REASON_RUSSIAN
    if not is_choice and (
        is_system_notice(text) or (speaker and is_system_notice(speaker))
    ):
        return None, REASON_SERVICE
    if not is_choice and config.ui_filter and is_ui_label(text):
        return None, REASON_UI
    if config.foreign_filter and looks_like_foreign_data(text):
        return None, REASON_FOREIGN

    return event.with_text(text, speaker=speaker), ""


class CleaningPipeline:
    """Склейка + дедупликация + задержка перед выдачей текста в перевод.

    Вход — события от источников (``ingest``), выход — готовые события
    (``poll``). Держим только один «кандидат»: если за время задержки пришло
    новое событие, побеждает последнее (так не переводятся недопечатанные
    реплики и промежуточные кадры при быстром пропуске). Дубликаты последней
    выданной реплики подавляются в пределах ``dedupe_window`` секунд.
    """

    def __init__(self, config=None, clock=None):
        self._config = config or CleaningConfig()
        self._clock = clock or time.monotonic
        self._pending = None
        self._pending_key = None
        self._pending_at = 0.0
        self._last_emit_key = None
        self._last_emit_at = 0.0
        self._last_emit_text = ""
        self._last_reason = ""
        #: Варианты последней выданной реплики (OCR-дрожание). Пока на экране
        #: та же строка, её новые варианты не должны запускать перевод заново.
        self._current_keys = []
        #: Варианты текущего кандидата (чтобы после выдачи помнить их все).
        self._pending_variants = []

    @property
    def config(self):
        return self._config

    @property
    def pending_text(self):
        return self._pending.display_text() if self._pending is not None else ""

    @property
    def last_emitted_text(self):
        return self._last_emit_text

    @property
    def last_reason(self):
        return self._last_reason

    def ingest(self, event, now=None):
        """Добавляет событие. Возвращает причину отказа или ``""``."""
        now = self._clock() if now is None else float(now)
        cleaned, reason = clean_event(event, self._config)
        if cleaned is None:
            self._last_reason = reason
            return reason

        source = cleaned.source or event.source or ""
        key = text_key(cleaned.speaker, cleaned.text)
        kind = normalize_kind(cleaned.kind)
        if kind != KIND_DIALOGUE:
            # kind входит в ключ: выбор/наррация с тем же текстом, что и
            # реплика, — другое событие, а не дубль.
            key = f"{kind}|{key}"
        if not key:
            self._last_reason = REASON_EMPTY
            return REASON_EMPTY

        # --- Дедупликация текущей реплики (включая OCR-вариации) ------------
        # Для OCR-источника совпадение с текущей репликой считается дублем
        # независимо от возраста: строка может висеть на экране минуту, и
        # каждый её «дрожащий» вариант не должен переводиться заново. Для
        # хука/буфера сохраняем временное окно (повтор той же реплики позже —
        # это уже новое событие).
        duplicate = False
        if self._current_keys:
            matches_current = any(
                _same_event_key(existing, key)
                for existing in self._current_keys
            )
            if matches_current:
                if source == SOURCE_SCREEN:
                    duplicate = self._config.dedupe_window > 0
                else:
                    duplicate = (
                        now - self._last_emit_at
                    ) < self._config.dedupe_window
        if duplicate:
            self._remember_current_key(key)
            self._last_reason = REASON_DUPLICATE
            return REASON_DUPLICATE

        # --- Склейка кандидата ----------------------------------------------
        # Тот же текст уже ждёт своей очереди: обновляем данные, но не сбрасываем
        # таймер стабильности (иначе бесконечные повторы не дадут перевести).
        if self._pending_key == key:
            self._pending = cleaned
            self._last_reason = ""
            return ""

        # OCR-вариация того же кандидата: не считаем её новой репликой.
        # Оставляем более полный вариант (длиннее), а таймер стабильности
        # сбрасываем только при существенном удлинении — это уже набор текста,
        # а не восстановление потерянного хвоста.
        if self._pending_key is not None and _same_event_key(
            self._pending_key, key
        ):
            self._add_pending_variant(key)
            old_key = self._pending_key
            if len(key) > len(old_key):
                growth = len(key) - len(old_key)
                self._pending = cleaned
                self._pending_key = key
                if growth >= max(8, int(len(old_key) * 0.15)):
                    self._pending_at = now
            self._last_reason = ""
            return ""

        # Новый текст (в том числе продолжение набора OCR) заменяет кандидата и
        # запускает задержку заново: переводим только устоявшийся вариант.
        self._pending = cleaned
        self._pending_key = key
        self._pending_at = now
        self._pending_variants = [key]
        self._last_reason = ""
        return ""

    def poll(self, now=None):
        """Возвращает готовое событие, если кандидат устоялся, иначе None."""
        if self._pending is None:
            return None
        now = self._clock() if now is None else float(now)
        delay = self._config.delay_for(self._pending.source)
        if (now - self._pending_at) < delay:
            return None
        return self._emit(now)

    def flush(self, now=None):
        """Выдаёт кандидата немедленно (при остановке/смене режима)."""
        if self._pending is None:
            return None
        now = self._clock() if now is None else float(now)
        return self._emit(now)

    def reset(self, clear_dedupe=False):
        """Сбрасывает кандидата. История дублей по умолчанию сохраняется."""
        self._pending = None
        self._pending_key = None
        self._pending_at = 0.0
        self._pending_variants = []
        if clear_dedupe:
            self._last_emit_key = None
            self._last_emit_at = 0.0
            self._last_emit_text = ""
            self._current_keys = []

    def _emit(self, now):
        event = self._pending
        self._last_emit_key = self._pending_key
        self._last_emit_at = now
        self._last_emit_text = event.display_text()
        self._current_keys = list(self._pending_variants) or [self._pending_key]
        self._pending = None
        self._pending_key = None
        self._pending_at = 0.0
        self._pending_variants = []
        self._last_reason = ""
        return event

    def _remember_current_key(self, key):
        if not key or key in self._current_keys:
            return
        self._current_keys.append(key)
        if len(self._current_keys) > 24:
            del self._current_keys[:-24]

    def _add_pending_variant(self, key):
        if not key or key in self._pending_variants:
            return
        self._pending_variants.append(key)
        if len(self._pending_variants) > 24:
            del self._pending_variants[:-24]
