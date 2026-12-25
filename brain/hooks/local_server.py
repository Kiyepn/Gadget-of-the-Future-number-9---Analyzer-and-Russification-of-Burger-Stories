# brain/hooks/local_server.py
"""Общий локальный JSON-приёмник хуков: сокет 127.0.0.1 + общий токен.

Клиент (мод Ren'Py, будущие хуки других движков) присылает по одному
JSON-сообщению на строку: приветствие ``{"type": "hello", ...}`` и события
``{"v": 1, "token": "...", "type": "line", "speaker": "...", "text": "...",
"kind": "dialogue|narration|choice", "engine": "renpy", "meta": {...}}``.

Сервер слушает ТОЛЬКО loopback (127.0.0.1), проверяет токен через
``hmac.compare_digest``, складывает события в очередь и отдаёт их как
``TextEvent``. Дальше текст чистит и склеивает ``CleaningPipeline``.

Ren'Py-источник (``renpy_server.RenpyHookServer``) — тонкая обёртка над этим
классом: задаёт имя/источник/движок и сохраняет прежний публичный контракт.

Почему отдельный поток на соединение: клиент открывает новый короткий сокет
на каждое сообщение; поток на соединение не блокирует accept и не мешает
остальным. Все потоки — daemon, сокеты с таймаутами, поэтому ``stop()``
завершается быстро и не оставляет висящих ресурсов.
"""

from __future__ import annotations

import hmac
import json
import logging
import os
import queue
import socket
import threading
import time

from .base import (
    KIND_CHOICE,
    KIND_DIALOGUE,
    KIND_NARRATION,
    TextEvent,
    TextSource,
    normalize_kind,
)

__all__ = [
    "LocalJsonHookServer",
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
]

#: Имя логгера — по нему сообщения хука видны в общем журнале.
LOGGER = logging.getLogger("brain.hooks.local_server")

#: Слушаем только loopback; любой другой host игнорируется.
DEFAULT_HOST = "127.0.0.1"
DEFAULT_MAX_MESSAGE_BYTES = 65536
#: Разумные пределы для одного события (защита от гигантских сообщений).
MAX_TEXT_CHARS = 16000
MAX_SPEAKER_CHARS = 200
MAX_ENGINE_CHARS = 64
#: Ограничения на необязательные метаданные движка (meta).
MAX_META_KEYS = 16
MAX_META_KEY_CHARS = 64
MAX_META_VALUE_CHARS = 256
MAX_META_JSON_CHARS = 4096
AUTH_LOG_INTERVAL = 5.0
HELLO_LOG_INTERVAL = 5.0
#: Таймаут accept и recv: позволяет потокам просыпаться и проверять stop.
ACCEPT_POLL_SECONDS = 0.2
CLIENT_POLL_SECONDS = 0.5
#: Сколько ждать потоки при остановке.
ACCEPT_JOIN_SECONDS = 2.0
CLIENT_JOIN_SECONDS = 0.6
#: Максимальный размер буфера чтения, если клиент шлёт строку без \n.
_READ_CHUNK = 4096

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1", ""})

#: Какие значения ``type`` (транспортный тип строки) допустимы.
_LINE_TYPES = frozenset({"line", "dialogue", "narration", "choice", None, ""})


def _coerce_port(value, label="хука"):
    """Порт 0..65535 (0 — эфемерный, для тестов); иначе ValueError."""
    try:
        port = int(value)
    except (TypeError, ValueError):
        raise ValueError("Некорректный порт %s: %r" % (label, value))
    if port < 0 or port > 65535:
        raise ValueError("Порт %s вне диапазона 0..65535: %r" % (label, value))
    return port


def _simple_meta_value(value):
    """Оставляет только простые JSON-значения; иначе None (пропускаем)."""
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        # NaN/Inf не сериализуются в строгий JSON — отбрасываем.
        if value != value or value in (float("inf"), float("-inf")):
            return None
        return value
    if isinstance(value, str):
        return value[:MAX_META_VALUE_CHARS]
    return None


def sanitize_meta(raw, max_keys=MAX_META_KEYS, max_json_chars=MAX_META_JSON_CHARS):
    """Безопасно ограничивает ``meta``: словарь простых значений.

    Строковые ключи и значения обрезаются, вложенные структуры и прочие
    типы отбрасываются. Итоговый словарь не больше ``max_keys`` ключей и
    ``max_json_chars`` байт JSON. При любой проблеме возвращается ``{}``.
    """
    if not isinstance(raw, dict):
        return {}
    result = {}
    try:
        for key, value in raw.items():
            if len(result) >= max_keys:
                break
            if not isinstance(key, str):
                continue
            clean_key = key.strip()[:MAX_META_KEY_CHARS]
            if not clean_key:
                continue
            clean_value = _simple_meta_value(value)
            if clean_value is None and value is not None:
                continue
            result[clean_key] = clean_value
    except Exception:
        return {}
    if not result:
        return {}
    try:
        encoded = json.dumps(result, ensure_ascii=True, sort_keys=True)
    except Exception:
        return {}
    if len(encoded) > max_json_chars:
        # Обрезаем по одному ключу, пока не уложимся в лимит.
        for key in list(result):
            result.pop(key, None)
            try:
                encoded = json.dumps(result, ensure_ascii=True, sort_keys=True)
            except Exception:
                return {}
            if len(encoded) <= max_json_chars:
                break
    return result


class LocalJsonHookServer(TextSource):
    """TextSource поверх локального TCP-сокета с построчным JSON.

    Параметры:
      * ``token`` — общий секрет (пустой → start() вернёт False);
      * ``port`` — порт на 127.0.0.1; ``0`` — выбрать свободный (тесты);
      * ``host`` — принимается для совместимости, но всегда используется
        только 127.0.0.1;
      * ``max_message_bytes`` — лимит длины одной JSON-строки;
      * ``clock`` — функция времени (для rate-limit журнала в тестах);
      * ``log`` — логгер (по умолчанию ``brain.hooks.local_server``);
      * ``name``, ``source``, ``engine`` — подпись/источник/движок по
        умолчанию (подклассы задают их атрибутами класса).
    """

    name = "Локальный JSON-хук"
    source = "local"
    engine = ""

    def __init__(
        self,
        token,
        port,
        host=DEFAULT_HOST,
        max_message_bytes=DEFAULT_MAX_MESSAGE_BYTES,
        clock=None,
        log=None,
        name=None,
        source=None,
        engine=None,
    ):
        self._token = str(token or "").strip()
        self._token_bytes = self._token.encode("utf-8", "replace")
        self._requested_port = _coerce_port(port)
        self._port = self._requested_port
        self._host = DEFAULT_HOST
        self._requested_host = str(host or "").strip().lower()
        self._max_message_bytes = self._coerce_limit(max_message_bytes)
        self._clock = clock or time.monotonic
        self._log = log or LOGGER
        if name is not None:
            self.name = str(name)
        if source is not None:
            self.source = str(source)
        if engine is not None:
            self.engine = str(engine)
        self._source = self.source
        self._engine = self.engine

        self._queue = queue.Queue()
        self._lock = threading.Lock()
        self._lifecycle_lock = threading.Lock()
        self._running = False
        self._hellos = 0
        self._warn_at = {}
        self._sock = None
        self._accept_thread = None
        self._client_threads = set()
        self._connections = set()
        self._stop_event = None

    def _label(self):
        """Подпись для журнала (например, «Ren'Py-хук»)."""
        return self.name or self.source or self.__class__.__name__

    @staticmethod
    def _coerce_limit(value):
        try:
            limit = int(value)
        except (TypeError, ValueError):
            return DEFAULT_MAX_MESSAGE_BYTES
        if limit <= 0:
            return DEFAULT_MAX_MESSAGE_BYTES
        return limit

    # --- свойства ---------------------------------------------------------

    @property
    def address(self):
        """Адрес прослушивания ``(host, port)``; host всегда 127.0.0.1."""
        return (self._host, self._port)

    @property
    def port(self):
        """Фактический порт (после start() с port=0 — выбранный системой)."""
        return self._port

    @property
    def hellos(self):
        """Сколько приветствий ``hello`` получено (всего за время жизни)."""
        with self._lock:
            return self._hellos

    @property
    def running(self):
        return self._running

    # --- жизненный цикл ---------------------------------------------------

    def start(self):
        """Открывает сокет и запускает приём. True при успехе, False при сбое."""
        with self._lifecycle_lock:
            if self._running:
                return True
            if not self._token:
                self._log.error(
                    "%s: не задан токен — сервер не запущен.", self._label()
                )
                return False
            if self._requested_host not in _LOOPBACK_HOSTS:
                self._log.warning(
                    "%s слушает только 127.0.0.1 (запрошен host=%r).",
                    self._label(),
                    self._requested_host,
                )
            sock = None
            try:
                sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                if os.name != "nt":
                    # На POSIX помогает перезапуску на том же порту; на Windows
                    # SO_REUSEADDR разрешил бы перехват порта — не ставим.
                    try:
                        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                    except OSError:
                        pass
                sock.bind((DEFAULT_HOST, self._requested_port))
                sock.listen(8)
                sock.settimeout(ACCEPT_POLL_SECONDS)
            except OSError as exc:
                self._log.error(
                    "%s: не удалось открыть порт 127.0.0.1:%s: %s",
                    self._label(),
                    self._requested_port,
                    exc,
                )
                if sock is not None:
                    try:
                        sock.close()
                    except OSError:
                        pass
                return False

            stop_event = threading.Event()
            self._stop_event = stop_event
            self._sock = sock
            try:
                self._port = int(sock.getsockname()[1])
            except (OSError, TypeError, ValueError):
                self._port = self._requested_port
            self._running = True
            accept_thread = threading.Thread(
                target=self._accept_loop,
                args=(sock, stop_event),
                name="%s-accept" % self.__class__.__name__,
            )
            accept_thread.daemon = True
            self._accept_thread = accept_thread
            accept_thread.start()
            self._log.info("%s: слушаю 127.0.0.1:%s", self._label(), self._port)
            return True

    def stop(self):
        """Закрывает сокет, будит потоки и дожидается их завершения."""
        with self._lifecycle_lock:
            was_running = self._running or self._sock is not None
            sock = self._sock
            self._sock = None
            self._running = False
            stop_event = self._stop_event
            if stop_event is not None:
                stop_event.set()
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass
            with self._lock:
                connections = list(self._connections)
                accept_thread = self._accept_thread
                self._accept_thread = None
            # Закрываем активные соединения, чтобы recv в клиентских потоках
            # не ждал таймаута.
            for conn in connections:
                try:
                    conn.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                try:
                    conn.close()
                except OSError:
                    pass
            with self._lock:
                workers = list(self._client_threads)

        current = threading.current_thread()
        if accept_thread is not None and accept_thread is not current:
            accept_thread.join(timeout=ACCEPT_JOIN_SECONDS)
        for worker in workers:
            if worker is not current:
                worker.join(timeout=CLIENT_JOIN_SECONDS)
        with self._lock:
            self._client_threads.clear()
            self._connections.clear()
        if was_running:
            self._log.info("%s остановлен.", self._label())

    # --- приём ------------------------------------------------------------

    def _accept_loop(self, sock, stop_event):
        while not stop_event.is_set():
            try:
                conn, _addr = sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                conn.settimeout(CLIENT_POLL_SECONDS)
            except OSError:
                try:
                    conn.close()
                except OSError:
                    pass
                continue
            worker = threading.Thread(
                target=self._client_loop,
                args=(conn, stop_event),
                name="%s-client" % self.__class__.__name__,
            )
            worker.daemon = True
            with self._lock:
                self._client_threads.add(worker)
                self._connections.add(conn)
            try:
                worker.start()
            except Exception:
                with self._lock:
                    self._client_threads.discard(worker)
                    self._connections.discard(conn)
                try:
                    conn.close()
                except OSError:
                    pass

    def _client_loop(self, conn, stop_event):
        max_bytes = self._max_message_bytes
        buffer = b""
        try:
            while not stop_event.is_set():
                try:
                    chunk = conn.recv(_READ_CHUNK)
                except socket.timeout:
                    continue
                except OSError:
                    break
                if not chunk:
                    break
                buffer += chunk
                while True:
                    index = buffer.find(b"\n")
                    if index < 0:
                        break
                    line = buffer[:index]
                    buffer = buffer[index + 1:]
                    self._handle_line(conn, line)
                if len(buffer) > max_bytes:
                    # Строка без перевода строки длиннее лимита: сообщаем об
                    # ошибке и закрываем соединение, чтобы не копить буфер.
                    self._send_ack(conn, False)
                    self._log.debug(
                        "%s: сообщение без перевода строки длиннее "
                        "лимита (%d байт) — соединение закрыто.",
                        self._label(),
                        max_bytes,
                    )
                    break
            # Если в буфере осталась строка без \n (клиент закрыл сокет),
            # считаем её завершённой только при разумном размере.
            if buffer and len(buffer) <= max_bytes:
                self._handle_line(conn, buffer)
        finally:
            try:
                conn.close()
            except OSError:
                pass
            with self._lock:
                self._connections.discard(conn)
                self._client_threads.discard(threading.current_thread())

    def _token_matches(self, token):
        if not isinstance(token, str):
            return False
        try:
            candidate = token.encode("utf-8", "replace")
        except Exception:
            return False
        try:
            return hmac.compare_digest(candidate, self._token_bytes)
        except Exception:
            return False

    @staticmethod
    def _kind_from_message(message, msg_type):
        """kind из сообщения; неизвестное/отсутствующее — dialogue.

        Если kind не передан, но транспортный type — choice/narration,
        используем его; иначе dialogue (обратная совместимость с v1).
        """
        raw_kind = message.get("kind")
        if raw_kind is None or str(raw_kind).strip() == "":
            fallback = KIND_DIALOGUE
            if msg_type == "choice":
                fallback = KIND_CHOICE
            elif msg_type == "narration":
                fallback = KIND_NARRATION
            return normalize_kind(msg_type if msg_type in ("choice", "narration") else None, fallback)
        return normalize_kind(raw_kind, KIND_DIALOGUE)

    def _engine_from_message(self, message):
        raw = message.get("engine")
        if raw is None:
            return self._engine
        if not isinstance(raw, str):
            raw = str(raw)
        engine = raw.strip().lower()[:MAX_ENGINE_CHARS]
        return engine or self._engine

    def _handle_line(self, conn, line):
        raw = line.rstrip(b"\r")
        if not raw.strip():
            return
        if len(raw) > self._max_message_bytes:
            self._send_ack(conn, False)
            self._log.debug(
                "%s: сообщение длиннее лимита (%d > %d байт) — отклонено.",
                self._label(),
                len(raw),
                self._max_message_bytes,
            )
            return
        try:
            text_line = raw.decode("utf-8")
        except UnicodeDecodeError:
            self._send_ack(conn, False)
            self._log.debug("%s: сообщение не в UTF-8 — отклонено.", self._label())
            return
        try:
            message = json.loads(text_line)
        except (ValueError, TypeError):
            self._send_ack(conn, False)
            self._log.debug("%s: некорректный JSON — отклонено.", self._label())
            return
        if not isinstance(message, dict):
            self._send_ack(conn, False)
            return

        token = message.get("token")
        if not self._token_matches(token):
            # Сначала журнал, потом ack: получив {"ok": false}, клиент/тест
            # уже гарантированно видит предупреждение в логе.
            self._warn_every(
                "auth",
                AUTH_LOG_INTERVAL,
                "%s: отклонено сообщение с неверным или отсутствующим "
                "токеном. Переустановите хук в лаунчере.",
                self._label(),
            )
            self._send_ack(conn, False)
            return

        msg_type = message.get("type")
        if msg_type == "hello":
            with self._lock:
                self._hellos += 1
            self._warn_every(
                "hello", HELLO_LOG_INTERVAL, "%s подключился.", self._label()
            )
            self._send_ack(conn, True)
            return

        if msg_type not in _LINE_TYPES:
            self._send_ack(conn, False)
            self._log.debug(
                "%s: неизвестный тип сообщения %r — отклонено.",
                self._label(),
                msg_type,
            )
            return

        if msg_type in (None, "") and "text" not in message:
            self._send_ack(conn, False)
            return

        text = message.get("text")
        if text is None:
            text = ""
        elif not isinstance(text, str):
            text = str(text)
        speaker = message.get("speaker")
        if speaker is None:
            speaker = ""
        elif not isinstance(speaker, str):
            speaker = str(speaker)

        text = text[:MAX_TEXT_CHARS]
        speaker = speaker[:MAX_SPEAKER_CHARS]
        if not text.strip():
            # Пустую реплику не отдаём, но подтверждаем приём.
            self._send_ack(conn, True)
            return

        event = TextEvent(
            text=text,
            speaker=speaker,
            source=self._source,
            raw=text_line,
            kind=self._kind_from_message(message, msg_type),
            engine=self._engine_from_message(message),
            meta=sanitize_meta(message.get("meta")),
        )
        self._queue.put(event)
        self._send_ack(conn, True)

    def _send_ack(self, conn, ok):
        payload = b'{"ok":true}\n' if ok else b'{"ok":false}\n'
        try:
            conn.sendall(payload)
        except OSError:
            pass

    def _warn_every(self, key, interval, message, *args):
        """Пишет warning не чаще раза в ``interval`` секунд на ключ."""
        now = self._clock()
        last = self._warn_at.get(key)
        if last is not None and 0.0 <= (now - last) < interval:
            return
        self._warn_at[key] = now
        try:
            self._log.warning(message, *args)
        except Exception:
            pass

    # --- TextSource -------------------------------------------------------

    def poll(self, timeout=0.0):
        """Возвращает накопленные события; при пустой очереди ждёт до timeout."""
        try:
            wait = float(timeout)
        except (TypeError, ValueError):
            wait = 0.0
        if wait < 0.0:
            wait = 0.0
        events = []
        try:
            if wait > 0.0:
                try:
                    events.append(self._queue.get(timeout=wait))
                except queue.Empty:
                    return events
            while True:
                try:
                    events.append(self._queue.get_nowait())
                except queue.Empty:
                    break
        except Exception:
            pass
        return events

    def reset(self):
        """Забывает накопленные, но ещё не забранные события."""
        while True:
            try:
                self._queue.get_nowait()
            except queue.Empty:
                break
            except Exception:
                break
