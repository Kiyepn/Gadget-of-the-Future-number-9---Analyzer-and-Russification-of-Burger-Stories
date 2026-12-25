# tests/test_local_server.py
"""Тесты общего loopback JSON-сервера (local_server) и новых полей TextEvent.

Запуск:
    python -m unittest tests.test_local_server -v
"""

import json
import os
import socket
import sys
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from brain.hooks.base import (  # noqa: E402
    KIND_CHOICE,
    KIND_DIALOGUE,
    KIND_NARRATION,
    SOURCE_RENPY,
)
from brain.hooks.local_server import (  # noqa: E402
    LocalJsonHookServer,
    sanitize_meta,
)
from brain.hooks.renpy_server import RenpyHookServer  # noqa: E402

TOKEN = "local-server-token-123"


class _Log:
    def __init__(self):
        self.records = []

    def _add(self, level, message, args):
        try:
            text = message % args if args else str(message)
        except Exception:
            text = "%s %r" % (message, args)
        self.records.append((level, text))

    def debug(self, message, *args, **kwargs):
        self._add("debug", message, args)

    def info(self, message, *args, **kwargs):
        self._add("info", message, args)

    def warning(self, message, *args, **kwargs):
        self._add("warning", message, args)

    def error(self, message, *args, **kwargs):
        self._add("error", message, args)

    def messages(self, level=None):
        return [
            text for lvl, text in self.records if level is None or lvl == level
        ]


class _Client:
    def __init__(self, sock):
        self.sock = sock
        self.reader = sock.makefile("rb")

    def send(self, payload):
        data = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        self.sock.sendall(data)

    def send_raw(self, data):
        self.sock.sendall(data)

    def ack(self):
        line = self.reader.readline()
        if not line:
            return None
        return json.loads(line.decode("utf-8"))

    def close(self):
        for target in (self.reader, self.sock):
            try:
                target.close()
            except Exception:
                pass


class _CustomServer(LocalJsonHookServer):
    name = "Тестовый движок"
    source = "custom"
    engine = "unity"


class LocalJsonHookServerTests(unittest.TestCase):
    def setUp(self):
        self._servers = []
        self._clients = []
        self.log = _Log()

    def tearDown(self):
        for client in self._clients:
            client.close()
        for server in self._servers:
            try:
                server.stop()
            except Exception:
                pass

    # --- помощники --------------------------------------------------------

    def _server(self, cls=LocalJsonHookServer, token=TOKEN, start=True, **kwargs):
        kwargs.setdefault("log", self.log)
        server = cls(token, 0, **kwargs)
        self._servers.append(server)
        if start:
            self.assertTrue(server.start(), "сервер не запустился")
        return server

    def _client(self, server):
        deadline = time.monotonic() + 2.0
        last_error = None
        while time.monotonic() < deadline:
            try:
                sock = socket.create_connection(
                    ("127.0.0.1", server.port), timeout=1.0
                )
            except OSError as exc:
                last_error = exc
                time.sleep(0.01)
                continue
            sock.settimeout(3.0)
            client = _Client(sock)
            self._clients.append(client)
            return client
        raise AssertionError("нет соединения с сервером: %r" % (last_error,))

    def _collect(self, server, count, timeout=3.0):
        events = []
        deadline = time.monotonic() + timeout
        while len(events) < count and time.monotonic() < deadline:
            events.extend(server.poll(timeout=0.05))
        return events

    def _line(self, text="Hello", speaker="Bree", **extra):
        payload = {
            "v": 1,
            "token": TOKEN,
            "type": "line",
            "speaker": speaker,
            "text": text,
        }
        payload.update(extra)
        return payload

    # --- жизненный цикл/настройки -----------------------------------------

    def test_base_server_starts_on_loopback_and_stops(self):
        server = self._server()
        self.assertTrue(server.running)
        self.assertEqual(server.address, ("127.0.0.1", server.port))
        self.assertGreater(server.port, 0)
        server.stop()
        self.assertFalse(server.running)
        server.stop()  # идемпотентно

    def test_empty_token_refuses_start_and_is_logged(self):
        server = self._server(token="", start=False)
        self.assertFalse(server.start())
        self.assertFalse(server.running)
        self.assertTrue(any("токен" in text for text in self.log.messages("error")))

    def test_defaults_and_custom_name_source_engine(self):
        base = self._server()
        self.assertEqual(base.name, "Локальный JSON-хук")
        self.assertEqual(base.source, "local")
        custom = self._server(cls=_CustomServer)
        self.assertEqual(custom.name, "Тестовый движок")
        self.assertEqual(custom.source, "custom")
        self.assertEqual(custom.engine, "unity")

    def test_constructor_accepts_name_source_engine(self):
        server = self._server(
            name="Свой", source="mysource", engine="rpgmaker"
        )
        client = self._client(server)
        client.send(self._line("Hi"))
        self.assertEqual(client.ack(), {"ok": True})
        events = self._collect(server, 1)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].source, "mysource")
        self.assertEqual(events[0].engine, "rpgmaker")

    # --- kind/engine/meta --------------------------------------------------

    def test_default_kind_is_dialogue_and_engine_comes_from_server(self):
        server = self._server(cls=_CustomServer)
        client = self._client(server)
        client.send(self._line("Hi"))
        self.assertEqual(client.ack(), {"ok": True})
        events = self._collect(server, 1)
        self.assertEqual(len(events), 1)
        event = events[0]
        self.assertEqual(event.kind, KIND_DIALOGUE)
        self.assertEqual(event.engine, "unity")
        self.assertEqual(event.meta, {})
        self.assertEqual(event.source, "custom")

    def test_all_known_kinds_are_accepted(self):
        server = self._server(cls=_CustomServer)
        client = self._client(server)
        for kind, speaker in (
            (KIND_DIALOGUE, "Bree"),
            (KIND_NARRATION, ""),
            (KIND_CHOICE, ""),
        ):
            client.send(self._line("Text " + kind, speaker=speaker, kind=kind))
            self.assertEqual(client.ack(), {"ok": True})
        events = self._collect(server, 3)
        self.assertEqual(
            [event.kind for event in events],
            [KIND_DIALOGUE, KIND_NARRATION, KIND_CHOICE],
        )
        self.assertEqual(events[1].speaker, "")

    def test_unknown_kind_falls_back_to_dialogue(self):
        server = self._server()
        client = self._client(server)
        for bad in ("bogus", "CHOICE!", 123, [], ""):
            client.send(self._line("Bad kind", kind=bad))
            self.assertEqual(client.ack(), {"ok": True}, repr(bad))
        events = self._collect(server, 5)
        self.assertEqual(len(events), 5)
        self.assertEqual({event.kind for event in events}, {KIND_DIALOGUE})

    def test_explicit_engine_wins_and_is_normalized(self):
        server = self._server(cls=_CustomServer)
        client = self._client(server)
        client.send(self._line("One", engine="RenPy"))
        client.send(self._line("Two", engine="  rpgmaker  "))
        client.send(self._line("Three", engine=""))
        events = self._collect(server, 3)
        self.assertEqual(
            [event.engine for event in events], ["renpy", "rpgmaker", "unity"]
        )

    def test_kind_can_be_derived_from_transport_type(self):
        server = self._server()
        client = self._client(server)
        client.send({"v": 1, "token": TOKEN, "type": "choice", "text": "A\nB"})
        client.send({"v": 1, "token": TOKEN, "type": "narration", "text": "N"})
        events = self._collect(server, 2)
        self.assertEqual([event.kind for event in events], [KIND_CHOICE, KIND_NARRATION])

    def test_meta_is_passed_through(self):
        server = self._server()
        client = self._client(server)
        meta = {"mode": "nvl", "chapter": 3, "auto": True, "score": 1.5, "x": None}
        client.send(self._line("NVL line", kind="dialogue", meta=meta))
        events = self._collect(server, 1)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].meta, meta)
        self.assertEqual(events[0].engine, "")
        self.assertEqual(events[0].kind, "dialogue")

    def test_non_dict_meta_becomes_empty(self):
        server = self._server()
        client = self._client(server)
        for bad in ("mode=nvl", [1, 2], 42, None, True):
            client.send(self._line("Bad meta", meta=bad))
            self.assertEqual(client.ack(), {"ok": True})
        events = self._collect(server, 5)
        self.assertEqual(len(events), 5)
        self.assertEqual([event.meta for event in events], [{}] * 5)

    def test_meta_drops_nested_and_unsupported_values(self):
        server = self._server()
        client = self._client(server)
        meta = {
            "mode": "adv",
            "nested": {"a": 1},
            "items": [1, 2],
            "tuple": (1, 2),
            "bad_float": float("nan"),
            "bad_float2": float("inf"),
            "ok_int": 7,
            "ok_false": False,
        }
        client.send(self._line("Meta filter", meta=meta))
        events = self._collect(server, 1)
        self.assertEqual(len(events), 1)
        self.assertEqual(
            events[0].meta,
            {"mode": "adv", "ok_int": 7, "ok_false": False},
        )
        self.assertIs(events[0].meta["ok_false"], False)

    def test_meta_is_bounded_by_keys_value_lengths_and_json_size(self):
        server = self._server()
        client = self._client(server)
        big = {"k%03d" % index: "v" * 1000 for index in range(20)}
        big["mode"] = "nvl"
        client.send(self._line("Huge meta", meta=big))
        events = self._collect(server, 1)
        self.assertEqual(len(events), 1)
        meta = events[0].meta
        self.assertLessEqual(len(meta), 16)
        self.assertLessEqual(len(json.dumps(meta, ensure_ascii=True)), 4096)
        for value in meta.values():
            if isinstance(value, str):
                self.assertLessEqual(len(value), 256)
        # «mode» был последним ключом и мог не влезть — это допустимо;
        # главное, что словарь ограничен и событие принято.
        self.assertTrue(meta)
        self.assertEqual(events[0].text, "Huge meta")

    def test_meta_non_string_keys_are_dropped(self):
        server = self._server()
        client = self._client(server)
        # JSON-ключи всегда строки; напрямую проверяем sanitize_meta.
        meta = sanitize_meta({1: "one", "ok": "yes"})
        self.assertEqual(meta, {"ok": "yes"})
        client.send(self._line("Meta keys", meta={"k": "v"}))
        events = self._collect(server, 1)
        self.assertEqual(events[0].meta, {"k": "v"})

    def test_meta_long_key_is_truncated(self):
        meta = sanitize_meta({"k" * 500: "v"})
        self.assertEqual(len(meta), 1)
        key = next(iter(meta))
        self.assertEqual(len(key), 64)

    # --- протокол/совместимость -------------------------------------------

    def test_renpy_server_defaults_to_renpy_engine(self):
        server = self._server(cls=RenpyHookServer)
        self.assertEqual(server.name, "Ren'Py-хук")
        self.assertEqual(server.source, SOURCE_RENPY)
        client = self._client(server)
        client.send(self._line("Ren'Py line", kind="narration", speaker=""))
        events = self._collect(server, 1)
        self.assertEqual(len(events), 1)
        event = events[0]
        self.assertEqual(event.engine, "renpy")
        self.assertEqual(event.source, SOURCE_RENPY)
        self.assertEqual(event.kind, KIND_NARRATION)
        self.assertEqual(event.meta, {})

    def test_hello_is_counted_and_not_emitted(self):
        server = self._server()
        client = self._client(server)
        client.send({"v": 1, "token": TOKEN, "type": "hello"})
        self.assertEqual(client.ack(), {"ok": True})
        self.assertEqual(server.hellos, 1)
        self.assertEqual(server.poll(timeout=0.15), [])

    def test_bad_token_is_rejected(self):
        server = self._server()
        client = self._client(server)
        client.send(self._line("Nope", token="wrong"))
        self.assertEqual(client.ack(), {"ok": False})
        self.assertEqual(server.poll(timeout=0.15), [])
        self.assertTrue(any("токен" in text for text in self.log.messages("warning")))

    def test_absent_type_with_text_is_line(self):
        server = self._server()
        client = self._client(server)
        client.send({"v": 1, "token": TOKEN, "speaker": "Ann", "text": "No type"})
        self.assertEqual(client.ack(), {"ok": True})
        events = self._collect(server, 1)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].text, "No type")
        self.assertEqual(events[0].kind, KIND_DIALOGUE)

    def test_unknown_type_is_still_rejected(self):
        server = self._server()
        client = self._client(server)
        client.send(self._line("Bogus") | {"type": "bogus"})
        self.assertEqual(client.ack(), {"ok": False})
        self.assertEqual(server.poll(timeout=0.15), [])

    def test_empty_text_is_acked_not_emitted(self):
        server = self._server()
        client = self._client(server)
        client.send(self._line("   ", kind="choice"))
        self.assertEqual(client.ack(), {"ok": True})
        self.assertEqual(server.poll(timeout=0.15), [])

    def test_text_and_speaker_limits(self):
        server = self._server()
        client = self._client(server)
        client.send(self._line("t" * 20000, speaker="s" * 500))
        self.assertEqual(client.ack(), {"ok": True})
        events = self._collect(server, 1)
        self.assertEqual(len(events), 1)
        self.assertEqual(len(events[0].text), 16000)
        self.assertEqual(len(events[0].speaker), 200)

    def test_oversize_message_rejected_but_connection_survives(self):
        server = self._server(max_message_bytes=256)
        client = self._client(server)
        client.send(self._line("x" * 400))
        self.assertEqual(client.ack(), {"ok": False})
        self.assertEqual(server.poll(timeout=0.15), [])
        client.send(self._line("Small"))
        self.assertEqual(client.ack(), {"ok": True})
        events = self._collect(server, 1)
        self.assertEqual([event.text for event in events], ["Small"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
