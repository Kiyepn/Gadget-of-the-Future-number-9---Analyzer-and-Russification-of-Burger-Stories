# brain/hooks/renpy_server.py
"""Локальный приёмник Ren'Py-хука: тонкая обёртка над local_server.

Мод (``brain/hooks/renpy_mod.py``) присылает по одному JSON-сообщению на
строку: приветствие ``{"type": "hello", ...}`` и реплики
``{"v": 1, "token": "...", "type": "line", "speaker": "...", "text": "...",
"engine": "renpy", "kind": "dialogue|narration|choice", "meta": {...}}``.

Вся сетевая часть (loopback 127.0.0.1, проверка токена через
``hmac.compare_digest``, очередь, лимиты, таймауты, потоки) живёт в
``local_server.LocalJsonHookServer``; здесь остаются только имя источника,
движок по умолчанию и исторические константы модуля.
"""

from __future__ import annotations

import logging

from .base import SOURCE_RENPY
from .local_server import (
    ACCEPT_JOIN_SECONDS,
    ACCEPT_POLL_SECONDS,
    AUTH_LOG_INTERVAL,
    CLIENT_JOIN_SECONDS,
    CLIENT_POLL_SECONDS,
    DEFAULT_HOST,
    DEFAULT_MAX_MESSAGE_BYTES,
    HELLO_LOG_INTERVAL,
    MAX_ENGINE_CHARS,
    MAX_META_JSON_CHARS,
    MAX_META_KEY_CHARS,
    MAX_META_KEYS,
    MAX_META_VALUE_CHARS,
    MAX_SPEAKER_CHARS,
    MAX_TEXT_CHARS,
    LocalJsonHookServer,
)

__all__ = [
    "RenpyHookServer",
    "LOGGER",
    "DEFAULT_HOST",
    "DEFAULT_MAX_MESSAGE_BYTES",
    "MAX_TEXT_CHARS",
    "MAX_SPEAKER_CHARS",
    "MAX_META_KEYS",
    "MAX_META_KEY_CHARS",
    "MAX_META_VALUE_CHARS",
    "MAX_META_JSON_CHARS",
    "MAX_ENGINE_CHARS",
    "AUTH_LOG_INTERVAL",
    "HELLO_LOG_INTERVAL",
    "ACCEPT_POLL_SECONDS",
    "CLIENT_POLL_SECONDS",
    "ACCEPT_JOIN_SECONDS",
    "CLIENT_JOIN_SECONDS",
]

#: Имя логгера — по нему сообщения хука видны в общем журнале.
LOGGER = logging.getLogger("brain.hooks.renpy_server")


class RenpyHookServer(LocalJsonHookServer):
    """Ren'Py-источник: ``source="renpy"``, ``engine="renpy"`` по умолчанию.

    Сохраняет прежний конструктор
    ``RenpyHookServer(token, port, host=..., max_message_bytes=..., clock=..., log=...)``;
    ``stop()``/``poll()``/``reset()`` и остальные свойства наследуются.
    """

    name = "Ren'Py-хук"
    source = SOURCE_RENPY
    engine = "renpy"

    def __init__(
        self,
        token,
        port,
        host=DEFAULT_HOST,
        max_message_bytes=DEFAULT_MAX_MESSAGE_BYTES,
        clock=None,
        log=None,
    ):
        LocalJsonHookServer.__init__(
            self,
            token,
            port,
            host=host,
            max_message_bytes=max_message_bytes,
            clock=clock,
            log=log or LOGGER,
            name=self.name,
            source=self.source,
            engine=self.engine,
        )
