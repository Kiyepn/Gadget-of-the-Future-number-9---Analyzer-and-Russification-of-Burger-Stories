# brain/hooks/__init__.py
"""Автоматический захват текста (hook-режим) — v1.7.0.

Пакет намеренно не импортирует тяжёлые модули (winrt, easyocr, tkinter):
лаунчер и тесты могут брать отсюда только интерфейс и слой очистки.

Состав:
  * base.py        — общий интерфейс TextSource и событие TextEvent;
  * cleaning.py    — нормализация, фильтры, склейка и удаление дублей;
  * clipboard.py   — буфер обмена (Ren'Py Shift+C / Ctrl+C) с защитой;
  * renpy_mod.py   — установка/удаление Python-мода в Ren'Py-игру;
  * renpy_server.py — локальный сокет 127.0.0.1 с токеном;
  * screen.py      — авто-OCR выбранной области экрана;
  * region_select.py — окно выбора области;
  * manager.py / runtime.py — сборка источников и цикл опроса.
"""

from .base import (
    SOURCE_CLIPBOARD,
    SOURCE_LABELS,
    SOURCE_RENPY,
    SOURCE_SCREEN,
    SOURCE_SCREENSHOT,
    TextEvent,
    TextSource,
)
from .cleaning import CleaningConfig, CleaningPipeline

__all__ = [
    "CleaningConfig",
    "CleaningPipeline",
    "SOURCE_CLIPBOARD",
    "SOURCE_LABELS",
    "SOURCE_RENPY",
    "SOURCE_SCREEN",
    "SOURCE_SCREENSHOT",
    "TextEvent",
    "TextSource",
]
