# tests/test_hook_textractor.py
"""Тесты TextractorSource и разбора вывода TextractorCLI (v1.7.0).

Живой TextractorCLI не нужен: процесс, pipes, stdout и поиск PID подменяются
фейками. Проверяется протокол (UTF-16-LE, ``attach -P<pid>``, ``detach``,
разбор ``[meta] text``), фильтры PID/хука, очередь, reset/stop и ошибки.
"""

import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from brain.hooks.base import (  # noqa: E402
    ENGINE_TEXTTRACTOR,
    SOURCE_TEXTTRACTOR,
    TextEvent,
    TextSource,
)
from brain.hooks.textractor import (  # noqa: E402
    DEFAULT_ENCODING,
    MAX_QUEUE_SIZE,
    TextractorSource,
    find_pid_by_exe,
    parse_tasklist_csv,
    parse_textractor_line,
)


# ============ тестовые двойники ============

class FakeLog:
    def __init__(self):
        self.records = []

    def _record(self, level, message, *args):
        text = message % args if args else str(message)
        self.records.append((level, text))

    def debug(self, message, *args):
        self._record("DEBUG", message, *args)

    def info(self, message, *args):
        self._record("INFO", message, *args)

    def warning(self, message, *args):
        self._record("WARNING", message, *args)

    def error(self, message, *args):
        self._record("ERROR", message, *args)

    def messages(self, level=None):
        return [text for lvl, text in self.records if level is None or lvl == level]


class FakeStdin:
    def __init__(self, fail=False):
        self.fail = fail
        self.chunks = []
        self.writes = []
        self.closed = False
        self.close_count = 0

    def write(self, data):
        if self.fail:
            raise OSError("stdin closed")
        self.chunks.append(data)
        if isinstance(data, (bytes, bytearray)):
            try:
                self.writes.append(bytes(data).decode("utf-16-le"))
            except Exception:
                self.writes.append("")
        else:
            self.writes.append(str(data))
        return len(data)

    def flush(self):
        pass

    def close(self):
        self.closed = True
        self.close_count += 1

    def commands(self):
        return "".join(self.writes)


class FakeStdout:
    """Фейковый stdout-итератор: отдаёт prepared строки и заканчивается (EOF)."""

    def __init__(self, lines=()):
        self.lines = list(lines)
        self.closed = False

    def __iter__(self):
        return iter(self.lines)

    def close(self):
        self.closed = True


class BlockingStdout:
    """Потоко-безопасный stdout: ``read()`` ждёт новые строки, пока не закроют."""

    def __init__(self, lines=()):
        self._cond = threading.Condition()
        self._buf = bytearray()
        self._closed = False
        for line in lines:
            self.push(line)

    def push(self, line, newline=True):
        data = line if isinstance(line, (bytes, bytearray)) else str(line).encode("utf-16-le")
        if newline:
            data = bytes(data) + "\n".encode("utf-16-le")
        with self._cond:
            self._buf += data
            self._cond.notify_all()

    def read(self, size=-1):
        with self._cond:
            while not self._buf and not self._closed:
                self._cond.wait(0.5)
            if not self._buf:
                return b""
            data = bytes(self._buf)
            self._buf.clear()
            return data

    def close(self):
        with self._cond:
            self._closed = True
            self._cond.notify_all()


class FakeProcess:
    def __init__(self, stdout=None, stdin=None, fail_attach=False):
        self.stdin = stdin if stdin is not None else FakeStdin(fail=fail_attach)
        self.stdout = stdout if stdout is not None else FakeStdout()
        self.terminated = 0
        self.killed = 0
        self.returncode = None

    def terminate(self):
        self.terminated += 1
        self.returncode = -15
        try:
            self.stdout.close()
        except Exception:
            pass

    def kill(self):
        self.killed += 1
        self.returncode = -9
        try:
            self.stdout.close()
        except Exception:
            pass


class FakePopen:
    def __init__(self, proc=None, error=None):
        self.proc = proc
        self.error = error
        self.calls = []

    def __call__(self, args, **kwargs):
        self.calls.append((args, kwargs))
        if self.error is not None:
            raise self.error
        return self.proc


def wait_until(predicate, timeout=2.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.005)
    return bool(predicate())


def line(pid_hex="4D2", hook="HSN-4@0x10", text="Hello", name="Game.exe",
         dll="game.dll", function="sub_1", handle="1A"):
    return f"[{handle}:{pid_hex}:7FFE1234:0:0:{name}:{hook}:{dll}:{function}] {text}"


def collect_events(source, expected, timeout=2.0):
    events = []
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        events.extend(source.poll(0.05))
        if len(events) >= expected:
            break
    return events


def drain_after_eof(source, timeout=2.0):
    wait_until(lambda: not source.running, timeout)
    return source.poll(0.0)


# ============ parse_textractor_line ============

class ParseTextractorLineTests(unittest.TestCase):
    def test_standard_meta_line(self):
        raw = line(pid_hex="2F", hook="HSN-4@0x1234", text="こんにちは、世界！")
        parsed = parse_textractor_line(raw)
        self.assertEqual(parsed["text"], "こんにちは、世界！")
        self.assertEqual(parsed["pid"], 0x2F)
        self.assertEqual(parsed["pid"], 47)
        self.assertEqual(parsed["hook"], "HSN-4@0x1234")
        self.assertEqual(parsed["name"], "Game.exe")
        self.assertEqual(parsed["dll"], "game.dll")
        self.assertEqual(parsed["function"], "sub_1")
        self.assertEqual(parsed["handle"], "1A")
        self.assertEqual(parsed["address"], "7FFE1234")
        self.assertEqual(parsed["raw"], raw)

    def test_hex_pid_is_not_decimal(self):
        parsed = parse_textractor_line(line(pid_hex="1A2B", text="x"))
        self.assertEqual(parsed["pid"], 0x1A2B)

    def test_plain_line_without_meta_is_kept(self):
        parsed = parse_textractor_line("Plugin loaded: textractor.dll")
        self.assertEqual(parsed["text"], "Plugin loaded: textractor.dll")
        self.assertEqual(parsed["pid"], 0)
        self.assertEqual(parsed["hook"], "")
        self.assertEqual(parsed["name"], "")
        self.assertEqual(parsed["raw"], "Plugin loaded: textractor.dll")

    def test_empty_and_blank_lines_return_none(self):
        for value in ("", "   ", "\r\n", "\x00\x00", "\ufeff", "\n\n", None):
            with self.subTest(value=value):
                self.assertIsNone(parse_textractor_line(value))

    def test_meta_with_empty_text_returns_none(self):
        self.assertIsNone(parse_textractor_line("[1A:2F:0:0:0:Game.exe:H:g.dll:f] "))
        self.assertIsNone(parse_textractor_line("[1A:2F:0:0:0:Game.exe:H:g.dll:f]"))

    def test_garbage_bracket_and_bad_pid_are_kept_as_text(self):
        self.assertEqual(
            parse_textractor_line("[broken] text")["text"], "[broken] text"
        )
        bad_pid = "[1A:ZZ:0:0:0:Game.exe:H:g.dll:f] text"
        parsed = parse_textractor_line(bad_pid)
        self.assertEqual(parsed["text"], bad_pid)
        self.assertEqual(parsed["pid"], 0)
        self.assertEqual(parse_textractor_line("[]")["text"], "[]")

    def test_unicode_and_japanese_from_bytes_utf16le(self):
        raw = line(text="「おはよう」— Привет, мир!")
        data = raw.encode("utf-16-le")
        parsed = parse_textractor_line(data)
        self.assertEqual(parsed["text"], "「おはよう」— Привет, мир!")
        self.assertEqual(parsed["pid"], 0x4D2)

    def test_bom_nul_and_crlf_are_stripped(self):
        raw = "\ufeff" + line(text="Привет") + "\r\n"
        parsed = parse_textractor_line(raw)
        self.assertEqual(parsed["text"], "Привет")
        self.assertNotIn("\ufeff", parsed["raw"])
        self.assertNotIn("\x00", parsed["raw"])

        # BOM + NUL внутри байтовой строки (как отдаёт Windows-пайп).
        data = b"\xff\xfe" + line(text="Hi").encode("utf-16-le") + b"\x00\x00"
        parsed = parse_textractor_line(data)
        self.assertEqual(parsed["text"], "Hi")

    def test_text_is_truncated_but_raw_is_full(self):
        long_text = "Ж" * 100
        raw = line(text=long_text)
        parsed = parse_textractor_line(raw, max_chars=10)
        self.assertEqual(parsed["text"], "Ж" * 10)
        self.assertEqual(parsed["raw"], raw)

    def test_meta_without_space_and_text_with_brackets(self):
        parsed = parse_textractor_line("[1A:2F:0:0:0:Game.exe:H:g.dll:f]Он: «Да]»")
        self.assertEqual(parsed["text"], "Он: «Да]»")
        self.assertEqual(parsed["hook"], "H")

    def test_short_meta_keeps_empty_dll_and_function(self):
        parsed = parse_textractor_line("[1A:2F:0:0:0:Game.exe:H] text")
        self.assertEqual(parsed["hook"], "H")
        self.assertEqual(parsed["dll"], "")
        self.assertEqual(parsed["function"], "")
        self.assertEqual(parsed["text"], "text")

    def test_default_encoding_constant(self):
        self.assertEqual(DEFAULT_ENCODING, "utf-16-le")


# ============ find_pid_by_exe ============

class FindPidTests(unittest.TestCase):
    def test_parses_csv_and_returns_first_pid(self):
        output = (
            '"Game.exe","4321","Console","1","120 000 КБ"\r\n'
            '"Game.exe","9999","Console","1","90 000 КБ"\r\n'
        )
        pid = find_pid_by_exe("Game.exe", runner=lambda args: output)
        self.assertEqual(pid, 4321)

    def test_russian_and_english_no_tasks_messages(self):
        ru = 'Информация: отсутствуют задачи, выполняемые с указанными критериями.\r\n'
        en = "INFO: No tasks are running which match the specified criteria.\r\n"
        for output in (ru, en, "", None):
            with self.subTest(output=output):
                self.assertEqual(
                    find_pid_by_exe("Game.exe", runner=lambda args, out=output: out), 0
                )

    def test_runner_receives_tasklist_arguments(self):
        seen = {}

        def runner(args):
            seen["args"] = list(args)
            return '"Game.exe","77","Console","1","10 K"\r\n'

        self.assertEqual(find_pid_by_exe("Game.exe", runner=runner), 77)
        args = seen["args"]
        self.assertEqual(args[0], "tasklist")
        self.assertIn("/FI", args)
        self.assertIn("IMAGENAME eq Game.exe", args)
        self.assertIn("/FO", args)
        self.assertIn("CSV", args)
        self.assertIn("/NH", args)
        self.assertNotIn("shell", " ".join(args).lower())

    def test_path_and_missing_exe_suffix_are_normalized(self):
        captured = []

        def runner(args):
            captured.append(args)
            return ""

        find_pid_by_exe(r"C:\Games\My Game\game", runner=runner)
        self.assertIn("IMAGENAME eq game.exe", captured[0])
        find_pid_by_exe(' "C:\\Games\\Game.EXE" ', runner=runner)
        self.assertIn("IMAGENAME eq Game.EXE", captured[1])

    def test_exe_match_is_case_insensitive_and_skips_other_images(self):
        output = (
            '"Other.exe","10","Console","1","1 K"\n'
            '"GAME.EXE","20","Console","1","1 K"\n'
        )
        self.assertEqual(find_pid_by_exe("Game.exe", runner=lambda a: output), 20)

    def test_quotes_are_escaped_in_filter(self):
        captured = []

        def runner(args):
            captured.append(args)
            return ""

        find_pid_by_exe('Ga"me.exe', runner=runner)
        filt = captured[0][captured[0].index("/FI") + 1]
        self.assertEqual(filt, 'IMAGENAME eq Ga\\"me.exe')

    def test_empty_exe_does_not_call_runner(self):
        called = []
        self.assertEqual(find_pid_by_exe("", runner=lambda a: called.append(a) or ""), 0)
        self.assertEqual(find_pid_by_exe("  ", runner=lambda a: called.append(a) or ""), 0)
        self.assertEqual(called, [])

    def test_runner_exception_returns_zero(self):
        log = FakeLog()

        def runner(args):
            raise OSError("tasklist not found")

        self.assertEqual(find_pid_by_exe("Game.exe", runner=runner, log=log), 0)
        self.assertTrue(any("tasklist" in text for text in log.messages("WARNING")))

    def test_runner_may_return_completed_process_like(self):
        result = SimpleNamespace(stdout=b'"Game.exe","55","Console","1","1 K"\r\n')
        self.assertEqual(find_pid_by_exe("Game.exe", runner=lambda a: result), 55)

    def test_bytes_output_in_local_encoding(self):
        output = (
            'Информация: отсутствуют задачи, выполняемые с указанными критериями.\r\n'
            '"Game.exe","88","Console","1","1 K"\r\n'
        )
        for encoding in ("utf-8", "cp866", "cp1251"):
            with self.subTest(encoding=encoding):
                try:
                    data = output.encode(encoding)
                except UnicodeEncodeError:
                    continue
                self.assertEqual(find_pid_by_exe("Game.exe", runner=lambda a, d=data: d), 88)

    def test_parse_tasklist_csv_directly(self):
        self.assertEqual(parse_tasklist_csv('"a.exe","12","x"', "a.exe"), 12)
        self.assertEqual(parse_tasklist_csv("INFO: No tasks are running", "a.exe"), 0)


# ============ TextractorSource ============

class SourceTestCase(unittest.TestCase):
    def make_source(self, proc=None, **kwargs):
        log = kwargs.pop("log", None) or FakeLog()
        popen = kwargs.pop("popen", None) or FakePopen(proc)
        exe = kwargs.pop("exe_path", sys.executable)
        pid = kwargs.pop("pid", 1234)
        source = TextractorSource(
            exe_path=exe,
            pid=pid,
            popen=popen,
            log=log,
            **kwargs,
        )
        return source, popen, log


class TextractorSourceBasicsTests(SourceTestCase):
    def test_start_attach_and_poll_event(self):
        raw = line(pid_hex="4D2", hook="HSN-4@0x10", text="Привет!")
        out = BlockingStdout([raw])
        proc = FakeProcess(out)
        source, popen, log = self.make_source(proc, pid=1234)

        self.assertFalse(source.running)
        self.assertEqual(source.poll(), [])
        self.assertTrue(source.start())
        self.assertTrue(source.running)

        # Popen получил exe и UTF-16-LE pipes.
        args, kwargs = popen.calls[0]
        self.assertEqual(args, [sys.executable])
        self.assertEqual(kwargs["stdin"], subprocess.PIPE)
        self.assertEqual(kwargs["stdout"], subprocess.PIPE)

        # attach -P<pid> ушёл в stdin ровно один раз в UTF-16-LE + \n.
        self.assertEqual(proc.stdin.commands(), "attach -P1234\n")
        self.assertEqual(
            proc.stdin.chunks, ["attach -P1234\n".encode("utf-16-le")]
        )

        events = collect_events(source, 1)
        self.assertEqual(len(events), 1)
        event = events[0]
        self.assertIsInstance(event, TextEvent)
        self.assertEqual(event.text, "Привет!")
        self.assertEqual(event.speaker, "")
        self.assertEqual(event.source, SOURCE_TEXTTRACTOR)
        self.assertEqual(event.engine, ENGINE_TEXTTRACTOR)
        self.assertEqual(event.kind, "dialogue")
        self.assertEqual(event.raw, raw)
        self.assertEqual(
            event.meta,
            {
                "hook": "HSN-4@0x10",
                "name": "Game.exe",
                "dll": "game.dll",
                "function": "sub_1",
                "pid": 0x4D2,
            },
        )
        # Повторный poll не дублирует уже отданное событие.
        self.assertEqual(source.poll(0.0), [])
        source.stop()
        self.assertFalse(source.running)
        self.assertTrue(proc.stdin.closed)
        self.assertIn("detach -P1234", proc.stdin.commands())
        self.assertEqual(proc.terminated, 1)

    def test_source_is_text_source_and_metadata(self):
        source = TextractorSource(
            exe_path=sys.executable,
            pid=0,
            process_name="C:\\Games\\Game.exe",
            hook="HSN-*",
        )
        self.assertIsInstance(source, TextSource)
        self.assertEqual(source.name, "Textractor")
        self.assertEqual(source.source, SOURCE_TEXTTRACTOR)
        self.assertEqual(source.engine, ENGINE_TEXTTRACTOR)
        self.assertEqual(source.target_process, "Game.exe")
        self.assertEqual(source.hook, "HSN-*")
        self.assertEqual(source.encoding, "utf-16-le")
        self.assertIn("Game.exe", source.describe())
        self.assertIn("HSN-*", source.describe())

    def test_finder_resolves_pid_when_pid_not_set(self):
        out = BlockingStdout([line(pid_hex="1A2B", text="From finder")])
        proc = FakeProcess(out)
        calls = []

        def finder(name):
            calls.append(name)
            return 0x1A2B

        source, popen, _ = self.make_source(
            proc, pid=0, process_name="C:\\Games\\Game.exe", finder=finder
        )
        self.assertTrue(source.start())
        self.assertEqual(calls, ["Game.exe"])
        self.assertEqual(source.pid, 0x1A2B)
        self.assertEqual(proc.stdin.commands(), "attach -P6699\n")
        self.assertEqual(
            [e.text for e in collect_events(source, 1)], ["From finder"]
        )
        source.stop()

    def test_explicit_pid_wins_over_finder(self):
        out = BlockingStdout()
        proc = FakeProcess(out)

        def finder(name):
            raise AssertionError("finder must not be called with explicit pid")

        source, _, _ = self.make_source(
            proc, pid=777, process_name="Game.exe", finder=finder
        )
        self.assertTrue(source.start())
        self.assertEqual(proc.stdin.commands(), "attach -P777\n")
        source.stop()

    def test_runner_used_when_no_finder(self):
        out = BlockingStdout()
        proc = FakeProcess(out)
        seen = []

        def runner(args):
            seen.append(args)
            return '"Game.exe","3210","Console","1","10 K"\r\n'

        source, _, _ = self.make_source(
            proc, pid=0, process_name="Game.exe", runner=runner
        )
        self.assertTrue(source.start())
        self.assertEqual(len(seen), 1)
        self.assertEqual(proc.stdin.commands(), "attach -P3210\n")
        source.stop()

    def test_start_fails_without_pid(self):
        out = BlockingStdout()
        proc = FakeProcess(out)
        source, popen, log = self.make_source(
            proc, pid=0, process_name="Game.exe", finder=lambda name: 0
        )
        self.assertFalse(source.start())
        self.assertFalse(source.running)
        self.assertEqual(popen.calls, [])
        self.assertTrue(any("PID" in text for text in log.messages("WARNING")))

    def test_start_fails_without_process_name_and_pid(self):
        source, popen, log = self.make_source(FakeProcess(), pid=0, process_name="")
        self.assertFalse(source.start())
        self.assertEqual(popen.calls, [])
        self.assertTrue(any("PID" in text for text in log.messages("WARNING")))

    def test_finder_exception_returns_false(self):
        def finder(name):
            raise RuntimeError("boom")

        source, popen, log = self.make_source(
            FakeProcess(), pid=0, process_name="Game.exe", finder=finder
        )
        self.assertFalse(source.start())
        self.assertFalse(source.running)
        self.assertEqual(popen.calls, [])
        self.assertTrue(any("PID" in text for text in log.messages("WARNING")))

    def test_start_fails_when_exe_missing(self):
        missing = os.path.join(
            tempfile.gettempdir(), "no_such_TextractorCLI_%d.exe" % os.getpid()
        )
        source, popen, log = self.make_source(FakeProcess(), exe_path=missing)
        self.assertFalse(source.start())
        self.assertFalse(source.running)
        self.assertEqual(popen.calls, [])
        warnings = log.messages("WARNING")
        self.assertTrue(any("TextractorCLI" in text for text in warnings))

    def test_start_fails_when_popen_raises(self):
        popen = FakePopen(error=OSError("cannot spawn"))
        source, _, log = self.make_source(popen=popen)
        self.assertFalse(source.start())
        self.assertFalse(source.running)
        self.assertTrue(any("запустить" in text for text in log.messages("WARNING")))

    def test_start_fails_when_process_has_no_pipes(self):
        proc = FakeProcess()
        proc.stdin = None
        source, _, log = self.make_source(proc)
        self.assertFalse(source.start())
        self.assertFalse(source.running)
        self.assertEqual(proc.terminated, 1)
        self.assertTrue(any("stdin" in text for text in log.messages("WARNING")))

    def test_start_fails_when_attach_write_fails(self):
        proc = FakeProcess(BlockingStdout(), stdin=FakeStdin(fail=True))
        source, _, log = self.make_source(proc)
        self.assertFalse(source.start())
        self.assertFalse(source.running)
        self.assertEqual(proc.terminated, 1)
        self.assertTrue(proc.stdin.closed)
        self.assertTrue(any("attach" in text for text in log.messages("WARNING")))
        # После неудачного старта stop() безопасен.
        source.stop()

    def test_start_is_idempotent(self):
        out = BlockingStdout()
        proc = FakeProcess(out)
        source, popen, _ = self.make_source(proc)
        self.assertTrue(source.start())
        self.assertTrue(source.start())
        self.assertEqual(len(popen.calls), 1)
        self.assertEqual(proc.stdin.commands(), "attach -P1234\n")
        source.stop()

    def test_poll_waits_for_new_event(self):
        out = BlockingStdout()
        proc = FakeProcess(out)
        source, _, _ = self.make_source(proc)
        self.assertTrue(source.start())
        timer = threading.Timer(0.05, lambda: out.push(line(text="Delayed")))
        timer.start()
        try:
            events = source.poll(1.0)
        finally:
            timer.cancel()
        self.assertEqual([event.text for event in events], ["Delayed"])
        source.stop()

    def test_poll_before_start_and_after_stop_is_empty(self):
        proc = FakeProcess(BlockingStdout([line(text="Queued")]))
        source, _, _ = self.make_source(proc)
        self.assertEqual(source.poll(0.01), [])
        source.stop()  # stop до start — без исключений
        source.reset()
        self.assertEqual(source.poll(0.01), [])


class TextractorFilterTests(SourceTestCase):
    def test_hook_filter_star(self):
        out = FakeStdout(
            [
                line(hook="HSN-4@0x10", text="A"),
                line(hook="HSN-5@0x20", text="B"),
                line(hook="OTHER", text="C"),
                "Plain line",
            ]
        )
        source, _, _ = self.make_source(FakeProcess(out), hook="HSN-*")
        self.assertTrue(source.start())
        events = drain_after_eof(source)
        self.assertEqual([e.text for e in events], ["A", "B"])
        source.stop()

    def test_hook_filter_question_mark(self):
        out = FakeStdout(
            [
                line(hook="HSN-4@0x10", text="A"),
                line(hook="HSN-5@0x20", text="B"),
            ]
        )
        source, _, _ = self.make_source(FakeProcess(out), hook="HSN-?@0x10")
        self.assertTrue(source.start())
        events = drain_after_eof(source)
        self.assertEqual([e.text for e in events], ["A"])
        source.stop()

    def test_empty_hook_accepts_all_including_plain_lines(self):
        out = FakeStdout(
            [
                line(hook="HSN-4@0x10", text="A"),
                line(hook="OTHER", text="C"),
                "Plain line",
            ]
        )
        source, _, _ = self.make_source(FakeProcess(out), hook="")
        self.assertTrue(source.start())
        events = drain_after_eof(source)
        self.assertEqual([e.text for e in events], ["A", "C", "Plain line"])
        source.stop()

    def test_hook_filter_is_case_sensitive_fnmatchcase(self):
        out = FakeStdout([line(hook="HSN-4", text="A")])
        source, _, _ = self.make_source(FakeProcess(out), hook="hsn-*")
        self.assertTrue(source.start())
        self.assertEqual(drain_after_eof(source), [])
        source.stop()

    def test_pid_filter_skips_foreign_pid_but_keeps_plain(self):
        out = FakeStdout(
            [
                line(pid_hex="2F", text="Own pid"),
                line(pid_hex="30", text="Other pid"),
                "Plain notice",
            ]
        )
        source, _, _ = self.make_source(FakeProcess(out), pid=0x2F)
        self.assertTrue(source.start())
        events = drain_after_eof(source)
        self.assertEqual([e.text for e in events], ["Own pid", "Plain notice"])
        source.stop()

    def test_queue_limit_drops_oldest(self):
        out = FakeStdout([line(text=f"Line {i}") for i in range(5)])
        source, _, _ = self.make_source(FakeProcess(out), queue_size=2)
        self.assertTrue(source.start())
        events = drain_after_eof(source)
        self.assertEqual([e.text for e in events], ["Line 3", "Line 4"])
        source.stop()

    def test_default_queue_size_constant(self):
        self.assertGreaterEqual(MAX_QUEUE_SIZE, 32)


class TextractorLifecycleTests(SourceTestCase):
    def test_reset_clears_pending_queue(self):
        out = BlockingStdout([line(text="First")])
        proc = FakeProcess(out)
        source, _, _ = self.make_source(proc)
        self.assertTrue(source.start())
        self.assertEqual([e.text for e in collect_events(source, 1)], ["First"])

        out.push(line(text="Second"))
        self.assertTrue(wait_until(lambda: len(source._queue) >= 1))
        source.reset()
        self.assertEqual(source.poll(0.0), [])

        out.push(line(text="Third"))
        self.assertEqual([e.text for e in collect_events(source, 1)], ["Third"])
        source.stop()

    def test_stop_sends_detach_once_and_is_idempotent(self):
        out = BlockingStdout()
        proc = FakeProcess(out)
        source, _, _ = self.make_source(proc)
        self.assertTrue(source.start())
        out.push(line(text="Pending"))
        self.assertTrue(wait_until(lambda: len(source._queue) >= 1))
        thread = source._thread

        source.stop()
        self.assertFalse(source.running)
        self.assertEqual(source.poll(0.0), [])
        self.assertEqual(proc.stdin.commands().count("detach -P1234"), 1)
        self.assertTrue(proc.stdin.closed)
        self.assertEqual(proc.terminated, 1)
        self.assertIsNotNone(thread)
        self.assertFalse(thread.is_alive())

        # Повторный stop не пишет второй detach/не завершает процесс снова.
        source.stop()
        source.stop()
        self.assertEqual(proc.stdin.commands().count("detach -P1234"), 1)
        self.assertEqual(proc.terminated, 1)
        self.assertEqual(proc.stdin.close_count, 1)

    def test_eof_does_not_crash_and_queued_events_survive(self):
        out = FakeStdout([line(text="One"), line(text="Two")])
        proc = FakeProcess(out)
        source, _, log = self.make_source(proc)
        self.assertTrue(source.start())
        self.assertTrue(wait_until(lambda: not source.running))
        self.assertTrue(source.eof)
        events = source.poll(0.0)
        self.assertEqual([e.text for e in events], ["One", "Two"])
        self.assertTrue(any("EOF" in text for text in log.messages("INFO")))
        source.stop()
        self.assertFalse(source.running)

    def test_restart_after_stop_uses_fresh_process(self):
        procs = []
        calls = []

        def popen(args, **kwargs):
            calls.append(args)
            out = BlockingStdout()
            proc = FakeProcess(out)
            procs.append((proc, out))
            return proc

        log = FakeLog()
        source = TextractorSource(
            exe_path=sys.executable, pid=0x4D2, popen=popen, log=log
        )
        self.assertTrue(source.start())
        self.assertEqual(procs[0][0].stdin.commands(), "attach -P1234\n")
        procs[0][1].push(line(text="First run"))
        self.assertEqual(
            [e.text for e in collect_events(source, 1)], ["First run"]
        )
        source.stop()

        self.assertTrue(source.start())
        self.assertEqual(len(calls), 2)
        self.assertEqual(procs[1][0].stdin.commands(), "attach -P1234\n")
        procs[1][1].push(line(text="Second run"))
        self.assertEqual(
            [e.text for e in collect_events(source, 1)], ["Second run"]
        )
        source.stop()

    def test_stop_does_not_lose_events_from_other_lines_or_duplicate(self):
        out = BlockingStdout([line(text="Only once")])
        proc = FakeProcess(out)
        source, _, _ = self.make_source(proc)
        self.assertTrue(source.start())
        first = collect_events(source, 1)
        source.stop()
        source.stop()
        self.assertEqual([e.text for e in first], ["Only once"])
        self.assertEqual(source.poll(0.05), [])


if __name__ == "__main__":
    unittest.main()
