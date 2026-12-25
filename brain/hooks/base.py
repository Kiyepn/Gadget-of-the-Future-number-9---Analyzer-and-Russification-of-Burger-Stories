# brain/hooks/base.py
"""Общий контракт источников текста для hook-режима.

Любой источник (Ren'Py-мод, буфер обмена, авто-OCR области) умеет:
  * start() / stop() — включить и выключить;
  * poll(timeout) — неблокирующе вернуть список новых TextEvent;
  * reset() — забыть накопленное состояние (пауза/продолжение).

Источник отдаёт «сырой» текст, а нормализацию, фильтры, задержку склейки и
удаление дублей делает CleaningPipeline (brain/hooks/cleaning.py). Так
поведение одинаково для всех источников и легко тестируется.
"""

from __future__ import annotations

import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field

SOURCE_RENPY = "renpy"
SOURCE_CLIPBOARD = "clipboard"
SOURCE_SCREEN = "screen"
SOURCE_SCREENSHOT = "screenshot"
SOURCE_TEXTTRACTOR = "textractor"

SOURCE_LABELS = {
    SOURCE_RENPY: "Ren'Py-хук",
    SOURCE_CLIPBOARD: "буфер обмена",
    SOURCE_SCREEN: "авто-OCR области",
    SOURCE_SCREENSHOT: "Win+Shift+S",
    SOURCE_TEXTTRACTOR: "Textractor",
}

#: Тип реплики. Выборы/меню не должны попадать в память диалога и лор как
#: обычные реплики; narration — текст без говорящего (его сохраняем в памяти,
#: но лор по нему не запускаем).
KIND_DIALOGUE = "dialogue"
KIND_CHOICE = "choice"
KIND_NARRATION = "narration"
KINDS = (KIND_DIALOGUE, KIND_CHOICE, KIND_NARRATION)

#: Движок/источник движка. Значения не ограничиваем жёстко: новые движки
#: (rpgmaker, unity и т.п.) смогут присылать свои имена; известные — константы.
ENGINE_RENPY = "renpy"
ENGINE_TEXTTRACTOR = "textractor"
ENGINE_RPGMAKER = "rpgmaker"
ENGINE_UNITY = "unity"


def normalize_kind(value, default=KIND_DIALOGUE):
    """Приводит kind к одному из KINDS; неизвестное значение — default."""
    name = str(value or "").strip().lower()
    return name if name in KINDS else default


@dataclass(frozen=True)
class TextEvent:
    """Одно событие источника: реплика (и, если известен, говорящий).

    ``text`` — текст реплики без имени говорящего; ``speaker`` — имя говорящего
    (пустая строка, если источник его не знает). Для Ren'Py-мода имя приходит
    отдельным полем, для OCR/буфера — обычно пустое.
    """

    text: str
    speaker: str = ""
    source: str = ""
    raw: str = ""
    received_at: float = field(default_factory=time.monotonic)
    #: "dialogue" | "choice" | "narration" (см. KIND_*).
    kind: str = KIND_DIALOGUE
    #: "renpy" | "textractor" | "rpgmaker" | "unity" | "" (неизвестно/OCR).
    engine: str = ""
    #: Необязательные метаданные движка, например {"mode": "nvl"}.
    meta: dict = field(default_factory=dict)

    def display_text(self):
        """Текст для перевода и карточки: «Имя: реплика» (если имя известно)."""
        text = str(self.text or "").strip()
        speaker = str(self.speaker or "").strip()
        if not speaker:
            return text
        if not text:
            return speaker
        # Если в тексте уже есть имя (так бывает у OCR и буфера), не дублируем.
        if text.lower().startswith(speaker.lower() + ":"):
            return text
        return f"{speaker}: {text}"

    def with_text(self, text, speaker=None):
        """Копия события с новым текстом/говорящим (после очистки)."""
        return TextEvent(
            text=text,
            speaker=self.speaker if speaker is None else speaker,
            source=self.source,
            raw=self.raw,
            received_at=self.received_at,
            kind=self.kind,
            engine=self.engine,
            meta=dict(self.meta or {}),
        )

    @property
    def is_choice(self):
        return self.kind == KIND_CHOICE


class TextSource(ABC):
    """Интерфейс источника текста.

    ``poll()`` должен возвращать быстро: его вызывают в цикле захвата. Если
    источник умеет ждать, ``timeout`` ограничивает ожидание (по умолчанию 0 —
    не ждать вовсе). Исключения из источников ловит HookManager, поэтому
    сбой одного источника не должен ронять переводчик.
    """

    name = "base"
    source = "base"

    @abstractmethod
    def start(self):
        """Запускает источник. Возвращает True при успехе (или None)."""

    @abstractmethod
    def stop(self):
        """Останавливает источник и освобождает ресурсы."""

    @abstractmethod
    def poll(self, timeout=0.0):
        """Возвращает список новых TextEvent (может быть пустым)."""

    def reset(self):
        """Забывает накопленные события (например, при паузе)."""

    @property
    def running(self):
        return False

    @property
    def target_process(self):
        """Имя exe игры, если источник знает его (для защиты буфера)."""
        return ""

    def describe(self):
        return self.name or self.source or self.__class__.__name__
