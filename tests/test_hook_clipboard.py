# tests/test_hook_clipboard.py
"""Тесты ClipboardSource и Win32ClipboardReader (v1.7.0).

Никакого реального буфера обмена, GUI и сети: ридер подменяется фейком,
время — FakeClock, журнал — FakeLog. Реальный Win32-ридер проверяется только
безопасными read-only вызовами (номер последовательности и имена процессов)
и только на Windows.
"""

import ctypes
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from brain.hooks import clipboard as clipboard_module  # noqa: E402
from brain.hooks.base import SOURCE_CLIPBOARD, TextEvent, TextSource  # noqa: E402
from brain.hooks.clipboard import (  # noqa: E402
    CAPTURE_HELPER_PROCESSES,
    ClipboardReader,
    ClipboardSource,
    Win32ClipboardReader,
    clean_process_name,
    process_key,
)


# ============ тестовые двойники ============

class FakeClock:
    """Управляемое время: тесты сами двигают его вперёд."""

    def __init__(self, now=0.0):
        self.now = float(now)

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += float(seconds)
        return self.now


class FakeLog:
    """Копит сообщения журнала, чтобы проверять их в тестах."""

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

    def exception(self, message, *args):
        self._record("ERROR", message, *args)

    def messages(self, level=None):
        return [text for lvl, text in self.records if level is None or lvl == level]


class FakeReader(ClipboardReader):
    """Фейковый буфер: хранит номер последовательности, текст и процессы."""

    def __init__(self, sequence=1, text=None, owner="", foreground="", fail=()):
        self.sequence_value = sequence
        self.text = text
        self.owner = owner
        self.foreground = foreground
        self.fail = set(fail)
        self.calls = []

    def _call(self, name):
        self.calls.append(name)
        if name in self.fail:
            raise RuntimeError(f"{name} failed")

    def sequence(self):
        self._call("sequence")
        return self.sequence_value

    def read_text(self):
        self._call("read_text")
        return self.text

    def owner_process(self):
        self._call("owner_process")
        return self.owner

    def foreground_process(self):
        self._call("foreground_process")
        return self.foreground

    def copy(self, text, owner=None, foreground=None):
        """Имитирует новое копирование: номер последовательности растёт."""
        self.sequence_value += 1
        self.text = text
        if owner is not None:
            self.owner = owner
        if foreground is not None:
            self.foreground = foreground


class ClipboardTestCase(unittest.TestCase):
    """Общая обвязка: источник с фейковыми часами и журналом."""

    def make_source(self, reader=None, **kwargs):
        clock = kwargs.pop("clock", None)
        if clock is None:
            clock = FakeClock()
        logger = kwargs.pop("log", None)
        if logger is None:
            logger = FakeLog()
        if reader is None:
            reader = FakeReader()
        source = ClipboardSource(reader=reader, clock=clock, log=logger, **kwargs)
        return source, reader, clock, logger


# ============ имена процессов ============

class ProcessNameTests(unittest.TestCase):
    def test_exe_suffix_and_case_are_ignored(self):
        self.assertEqual(process_key("AQUA"), "aqua")
        self.assertEqual(process_key("AQUA.exe"), "aqua")
        self.assertEqual(process_key("aqua.EXE"), "aqua")
        self.assertEqual(process_key("AQUA"), process_key("aqua.exe"))

    def test_quotes_and_full_path_are_stripped(self):
        self.assertEqual(
            clean_process_name(' "C:\\Games\\AQUA\\aqua.exe" '), "aqua.exe"
        )
        self.assertEqual(process_key('"C:\\Games\\AQUA\\aqua.exe"'), "aqua")
        self.assertEqual(clean_process_name("  'aqua.exe'  "), "aqua.exe")
        self.assertEqual(process_key("C:/Games/AQUA/AQUA.exe"), "aqua")

    def test_empty_and_non_string_values(self):
        self.assertEqual(clean_process_name(None), "")
        self.assertEqual(clean_process_name(""), "")
        self.assertEqual(clean_process_name(123), "")
        self.assertEqual(clean_process_name('  ""  '), "")
        self.assertEqual(process_key(None), "")

    def test_other_extensions_are_kept(self):
        self.assertEqual(process_key("pythonw.exe"), "pythonw")
        self.assertEqual(process_key("python"), "python")
        self.assertNotEqual(process_key("python.exe"), process_key("pythonw.exe"))


# ============ базовое поведение источника ============

class ClipboardSourceBasicsTests(ClipboardTestCase):
    def test_poll_before_start_does_nothing(self):
        reader = FakeReader(
            sequence=1, text="Old line.", owner="AQUA.exe", foreground="AQUA.exe"
        )
        source, _, _, _ = self.make_source(reader, target_process="AQUA.exe")
        self.assertFalse(source.running)
        self.assertEqual(reader.calls, [])

        # Даже если буфер изменился, выключенный источник ничего не делает.
        reader.copy("New line.", owner="AQUA.exe", foreground="AQUA.exe")
        self.assertEqual(source.poll(), [])
        self.assertEqual(source.poll(0.5), [])
        self.assertFalse(source.running)
        self.assertEqual(reader.calls, [])

    def test_start_seeds_sequence_and_ignores_existing_text(self):
        reader = FakeReader(
            sequence=10, text="Old line.", owner="AQUA.exe", foreground="AQUA.exe"
        )
        source, _, _, _ = self.make_source(reader)
        self.assertTrue(source.start())
        self.assertTrue(source.running)

        # Содержимое, лежавшее в буфере до start(), не отдаём и не читаем.
        self.assertEqual(source.poll(), [])
        self.assertNotIn("read_text", reader.calls)

        reader.copy("New line.", owner="AQUA.exe", foreground="AQUA.exe")
        events = source.poll()
        self.assertEqual([event.text for event in events], ["New line."])

    def test_new_text_produces_event_fields_without_normalization(self):
        raw = "  Hello {w}there,{/w} friend!  "
        reader = FakeReader(sequence=1, text=None)
        source, _, _, _ = self.make_source(reader)
        source.start()
        reader.copy(raw, owner="AQUA.exe", foreground="AQUA.exe")

        events = source.poll()
        self.assertEqual(len(events), 1)
        event = events[0]
        self.assertIsInstance(event, TextEvent)
        self.assertEqual(event.text, raw)
        self.assertEqual(event.raw, raw)
        self.assertEqual(event.speaker, "")
        self.assertEqual(event.source, SOURCE_CLIPBOARD)
        self.assertIsInstance(event.received_at, float)

    def test_same_sequence_is_not_read_again(self):
        reader = FakeReader(sequence=1, text=None)
        source, _, _, _ = self.make_source(reader)
        source.start()

        reader.copy("Only once.", owner="AQUA.exe", foreground="AQUA.exe")
        self.assertEqual(len(source.poll()), 1)
        self.assertEqual(reader.calls.count("read_text"), 1)

        self.assertEqual(source.poll(), [])
        self.assertEqual(source.poll(), [])
        # Даже если текст поменялся без смены номера — не читаем повторно.
        reader.text = "Silent change."
        self.assertEqual(source.poll(), [])
        self.assertEqual(reader.calls.count("read_text"), 1)

    def test_same_text_on_new_sequence_is_emitted_again(self):
        reader = FakeReader(sequence=1, text=None)
        source, _, _, _ = self.make_source(reader)
        source.start()

        reader.copy("Hello there.", owner="AQUA.exe", foreground="AQUA.exe")
        first = source.poll()
        reader.copy("Hello there.", owner="AQUA.exe", foreground="AQUA.exe")
        second = source.poll()

        self.assertEqual([event.text for event in first], ["Hello there."])
        self.assertEqual([event.text for event in second], ["Hello there."])
        # Дедупликацию одинакового текста делает CleaningPipeline, не источник.
        self.assertEqual(reader.calls.count("read_text"), 2)

    def test_missing_text_or_image_is_ignored_once(self):
        reader = FakeReader(sequence=1, text=None)
        source, _, _, _ = self.make_source(reader)
        source.start()

        # Картинка/пустой буфер: read_text() вернул None, номер всё равно учтён.
        reader.copy(None)
        self.assertEqual(source.poll(), [])
        self.assertEqual(reader.calls.count("read_text"), 1)

        # Номер тот же — второй раз не читаем, даже если текст «появился».
        reader.text = "Popped up later."
        self.assertEqual(source.poll(), [])
        self.assertEqual(reader.calls.count("read_text"), 1)

        reader.copy("Real line.", owner="AQUA.exe", foreground="AQUA.exe")
        self.assertEqual([event.text for event in source.poll()], ["Real line."])

    def test_whitespace_only_text_is_ignored(self):
        reader = FakeReader(sequence=1, text=None)
        source, _, _, _ = self.make_source(reader)
        source.start()

        reader.copy("   \n\t  ")
        self.assertEqual(source.poll(), [])
        self.assertEqual(reader.calls.count("read_text"), 1)

        reader.copy("Real line.", owner="AQUA.exe", foreground="AQUA.exe")
        self.assertEqual([event.text for event in source.poll()], ["Real line."])

    def test_start_is_idempotent(self):
        reader = FakeReader(sequence=1, text=None)
        source, _, _, _ = self.make_source(reader)
        self.assertTrue(source.start())
        reader.copy("Copied between starts.", owner="AQUA.exe", foreground="AQUA.exe")
        # Повторный start() не должен заново «затравливать» последовательность
        # и терять уже скопированный текст.
        self.assertTrue(source.start())
        self.assertEqual(reader.calls.count("sequence"), 1)
        self.assertEqual(
            [event.text for event in source.poll()], ["Copied between starts."]
        )

    def test_stop_returns_empty_and_restart_reseeds(self):
        reader = FakeReader(sequence=1, text=None)
        source, _, _, _ = self.make_source(reader)
        source.start()

        reader.copy("First line.", owner="AQUA.exe", foreground="AQUA.exe")
        self.assertEqual(len(source.poll()), 1)

        source.stop()
        self.assertFalse(source.running)
        reader.copy("Copied while stopped.", owner="AQUA.exe", foreground="AQUA.exe")
        calls_before = len(reader.calls)
        self.assertEqual(source.poll(), [])
        self.assertEqual(len(reader.calls), calls_before)

        # После перезапуска старое содержимое (в т.ч. скопированное в остановке)
        # не отдаём: start() запоминает актуальный номер последовательности.
        reads_before_restart = reader.calls.count("read_text")
        self.assertTrue(source.start())
        self.assertEqual(source.poll(), [])
        self.assertEqual(reader.calls.count("read_text"), reads_before_restart)

        reader.copy("After restart.", owner="AQUA.exe", foreground="AQUA.exe")
        self.assertEqual([event.text for event in source.poll()], ["After restart."])

    def test_start_failure_when_sequence_raises(self):
        reader = FakeReader(sequence=1, fail={"sequence"})
        source, _, _, logger = self.make_source(reader)
        self.assertFalse(source.start())
        self.assertFalse(source.running)
        self.assertEqual(source.poll(), [])
        warnings = logger.messages("WARNING")
        self.assertTrue(any("не удалось запустить захват" in text for text in warnings))

        reader.fail.discard("sequence")
        self.assertTrue(source.start())
        reader.copy("After recovery.", owner="AQUA.exe", foreground="AQUA.exe")
        self.assertEqual([event.text for event in source.poll()], ["After recovery."])

    def test_target_process_property_is_readonly_and_normalized(self):
        source = ClipboardSource(
            reader=FakeReader(),
            target_process=' "C:\\Games\\AQUA\\AQUA.exe" ',
            log=FakeLog(),
        )
        self.assertEqual(source.target_process, "AQUA.exe")
        with self.assertRaises(AttributeError):
            source.target_process = "other.exe"
        self.assertEqual(source.target_process, "AQUA.exe")

        empty = ClipboardSource(
            reader=FakeReader(), target_process='  ""  ', log=FakeLog()
        )
        self.assertEqual(empty.target_process, "")

    def test_describe_and_metadata(self):
        target_source = ClipboardSource(
            reader=FakeReader(), target_process="AQUA.exe", log=FakeLog()
        )
        self.assertEqual(target_source.name, "Буфер обмена")
        self.assertEqual(target_source.source, SOURCE_CLIPBOARD)
        self.assertIsInstance(target_source, TextSource)
        description = target_source.describe()
        self.assertIn("Буфер обмена", description)
        self.assertIn("AQUA.exe", description)

        own_source = ClipboardSource(reader=FakeReader(), log=FakeLog())
        own_description = own_source.describe()
        self.assertIn("Буфер обмена", own_description)
        self.assertIn("GadgetOfTheFuture.exe", own_description)


# ============ защита: задан target_process ============

class TargetProcessGuardTests(ClipboardTestCase):
    def test_accepts_owner_match_even_if_foreground_changed(self):
        reader = FakeReader(
            sequence=1, text=None, owner="explorer.exe", foreground="explorer.exe"
        )
        source, _, clock, _ = self.make_source(reader, target_process="AQUA.exe")
        source.start()
        clock.advance(100.0)  # далеко за пределами окна доверия

        reader.copy("Line from owner.", owner="AQUA.exe", foreground="explorer.exe")
        self.assertEqual(
            [event.text for event in source.poll()], ["Line from owner."]
        )
        reader.copy("Owner only.", owner="AQUA.exe", foreground="")
        self.assertEqual([event.text for event in source.poll()], ["Owner only."])

    def test_accepts_foreground_match_when_owner_unknown(self):
        reader = FakeReader(sequence=1, text=None, owner="", foreground="")
        source, _, _, _ = self.make_source(reader, target_process="AQUA.exe")
        source.start()

        reader.copy("Line from foreground.", owner="", foreground="AQUA.exe")
        self.assertEqual(
            [event.text for event in source.poll()], ["Line from foreground."]
        )

    def test_accepts_owner_match_even_when_foreground_is_our_process(self):
        reader = FakeReader(
            sequence=1,
            text=None,
            owner="GadgetOfTheFuture.exe",
            foreground="GadgetOfTheFuture.exe",
        )
        source, _, _, _ = self.make_source(reader, target_process="AQUA.exe")
        source.start()

        reader.copy("Owner wins.", owner="AQUA.exe", foreground="GadgetOfTheFuture.exe")
        self.assertEqual([event.text for event in source.poll()], ["Owner wins."])

    def test_target_matching_normalizes_names(self):
        cases = [
            ("AQUA", "aqua.exe", "explorer.exe"),
            ("aqua.EXE", "AQUA", "explorer.exe"),
            ('"C:\\Games\\AQUA\\AQUA.exe"', "aqua.exe", "explorer.exe"),
            ("AQUA.exe", "", "Aqua.EXE"),
        ]
        for target, owner, foreground in cases:
            with self.subTest(target=target, owner=owner, foreground=foreground):
                reader = FakeReader(sequence=1, text=None)
                source, _, _, _ = self.make_source(reader, target_process=target)
                source.start()
                reader.copy("Line.", owner=owner, foreground=foreground)
                self.assertEqual([event.text for event in source.poll()], ["Line."])

    def test_grace_allows_recent_foreground_then_expires(self):
        reader = FakeReader(
            sequence=1, text=None, owner="explorer.exe", foreground="AQUA.exe"
        )
        source, _, clock, logger = self.make_source(
            reader, target_process="AQUA.exe", grace_seconds=2.0
        )
        source.start()

        # Номер не меняется, но игра активна — запоминаем этот момент (t=0).
        self.assertEqual(source.poll(), [])

        clock.advance(0.5)
        # Копирование уже после того, как игра потеряла фокус, владелец
        # неизвестен: выручает окно доверия (0.5 с < 2 с).
        reader.copy("Slow polled line.", owner="", foreground="explorer.exe")
        self.assertEqual(
            [event.text for event in source.poll()], ["Slow polled line."]
        )

        # Принятие по окну доверия не обновляет момент «игра была активна»:
        # к t=2.3 с последнего совпадения прошло 2.3 с > 2 с.
        clock.advance(1.8)
        reader.copy("Too late line.", owner="", foreground="explorer.exe")
        self.assertEqual(source.poll(), [])
        self.assertTrue(
            any("посторонний процесс" in text for text in logger.messages("INFO"))
        )

    def test_grace_boundary_is_inclusive(self):
        reader = FakeReader(
            sequence=1, text=None, owner="explorer.exe", foreground="AQUA.exe"
        )
        source, _, clock, _ = self.make_source(
            reader, target_process="AQUA.exe", grace_seconds=2.0
        )
        source.start()
        self.assertEqual(source.poll(), [])  # t=0: игра активна

        clock.advance(2.0)
        reader.copy("Exactly at boundary.", owner="", foreground="explorer.exe")
        self.assertEqual(
            [event.text for event in source.poll()], ["Exactly at boundary."]
        )

        clock.advance(0.01)
        reader.copy("Just past boundary.", owner="", foreground="explorer.exe")
        self.assertEqual(source.poll(), [])

    def test_grace_counts_foreground_observed_at_start(self):
        reader = FakeReader(
            sequence=1, text=None, owner="explorer.exe", foreground="AQUA.exe"
        )
        source, _, clock, _ = self.make_source(
            reader, target_process="AQUA.exe", grace_seconds=2.0
        )
        source.start()  # t=0: игра уже активна на момент включения захвата
        clock.advance(0.5)

        # Ни одного poll() с неизменным номером не было, но окно доверия
        # уже открыто: игру видели активной в момент start().
        reader.copy(
            "Copied right before focus changed.", owner="", foreground="explorer.exe"
        )
        self.assertEqual(
            [event.text for event in source.poll()],
            ["Copied right before focus changed."],
        )

    def test_grace_not_granted_without_recent_foreground(self):
        reader = FakeReader(
            sequence=1, text=None, owner="explorer.exe", foreground="explorer.exe"
        )
        source, _, clock, logger = self.make_source(
            reader, target_process="AQUA.exe", grace_seconds=2.0
        )
        source.start()
        self.assertEqual(source.poll(), [])  # игра не была активна
        clock.advance(0.5)

        reader.copy("Foreign line.", owner="", foreground="explorer.exe")
        self.assertEqual(source.poll(), [])
        self.assertTrue(
            any("посторонний процесс" in text for text in logger.messages("INFO"))
        )

    def test_foreign_process_is_rejected_and_log_is_rate_limited(self):
        reader = FakeReader(
            sequence=1, text=None, owner="notepad.exe", foreground="notepad.exe"
        )
        source, _, clock, logger = self.make_source(reader, target_process="AQUA.exe")
        source.start()

        reader.copy("Not a dialogue.", owner="notepad.exe", foreground="notepad.exe")
        self.assertEqual(source.poll(), [])
        rejects = [
            text for text in logger.messages("INFO") if "посторонний процесс" in text
        ]
        self.assertEqual(len(rejects), 1)
        self.assertIn("пропускаю", rejects[0])
        self.assertIn("AQUA.exe", rejects[0])

        # Повторное отклонение в пределах 5 секунд не спамит в журнал.
        reader.copy("Still not a dialogue.", owner="chrome.exe", foreground="chrome.exe")
        self.assertEqual(source.poll(), [])
        rejects = [
            text for text in logger.messages("INFO") if "посторонний процесс" in text
        ]
        self.assertEqual(len(rejects), 1)

        clock.advance(clipboard_module._REJECT_LOG_INTERVAL + 0.1)
        reader.copy("And again.", owner="chrome.exe", foreground="chrome.exe")
        self.assertEqual(source.poll(), [])
        rejects = [
            text for text in logger.messages("INFO") if "посторонний процесс" in text
        ]
        self.assertEqual(len(rejects), 2)
        # Каждое отклонение читалось ровно один раз.
        self.assertEqual(reader.calls.count("read_text"), 3)

    def test_our_process_is_rejected_even_within_grace(self):
        reader = FakeReader(
            sequence=1,
            text=None,
            owner="GadgetOfTheFuture.exe",
            foreground="AQUA.exe",
        )
        source, _, clock, logger = self.make_source(
            reader,
            target_process="AQUA.exe",
            own_processes=["python.exe", "GadgetOfTheFuture.exe"],
            grace_seconds=2.0,
        )
        source.start()
        self.assertEqual(source.poll(), [])  # t=0: игра активна

        # Ctrl+C в нашем лаунчере/переводчике сразу после игры — это не реплика,
        # даже если окно доверия ещё открыто.
        clock.advance(0.5)
        reader.copy(
            "Copied in launcher.",
            owner="GadgetOfTheFuture.exe",
            foreground="GadgetOfTheFuture.exe",
        )
        self.assertEqual(source.poll(), [])
        owns = [text for text in logger.messages("INFO") if "наш" in text]
        self.assertEqual(len(owns), 1)
        self.assertIn("GadgetOfTheFuture.exe", owns[0])
        self.assertIn("пропускаю", owns[0])


# ============ защита: target_process не задан ============

class OwnProcessGuardTests(ClipboardTestCase):
    def test_accepts_foreign_process_without_target(self):
        reader = FakeReader(
            sequence=1, text=None, owner="AQUA.exe", foreground="AQUA.exe"
        )
        source, _, _, _ = self.make_source(
            reader, own_processes=["python.exe", "GadgetOfTheFuture.exe"]
        )
        source.start()

        reader.copy("Foreign but allowed.", owner="AQUA.exe", foreground="AQUA.exe")
        self.assertEqual(
            [event.text for event in source.poll()], ["Foreign but allowed."]
        )

    def test_accepts_unknown_processes_without_target(self):
        reader = FakeReader(sequence=1, text=None, owner="", foreground="")
        source, _, _, _ = self.make_source(
            reader, own_processes=["python.exe", "GadgetOfTheFuture.exe"]
        )
        source.start()

        reader.copy("Unknown origin.", owner="", foreground="")
        self.assertEqual([event.text for event in source.poll()], ["Unknown origin."])

    def test_rejects_own_owner_process(self):
        reader = FakeReader(
            sequence=1,
            text=None,
            owner="GadgetOfTheFuture.exe",
            foreground="AQUA.exe",
        )
        source, _, _, logger = self.make_source(
            reader, own_processes=["python.exe", "GadgetOfTheFuture.exe"]
        )
        source.start()

        reader.copy("Own copy.", owner="GadgetOfTheFuture.exe", foreground="AQUA.exe")
        self.assertEqual(source.poll(), [])
        owns = [text for text in logger.messages("INFO") if "наш" in text]
        self.assertEqual(len(owns), 1)
        self.assertIn("GadgetOfTheFuture.exe", owns[0])
        self.assertIn("пропускаю", owns[0])
        self.assertEqual(reader.calls.count("read_text"), 1)

    def test_rejects_own_foreground_process(self):
        reader = FakeReader(
            sequence=1, text=None, owner="notepad.exe", foreground="python.exe"
        )
        source, _, _, logger = self.make_source(
            reader, own_processes=["python.exe", "GadgetOfTheFuture.exe"]
        )
        source.start()

        reader.copy("Own foreground.", owner="notepad.exe", foreground="python.exe")
        self.assertEqual(source.poll(), [])
        owns = [text for text in logger.messages("INFO") if "наш" in text]
        self.assertEqual(len(owns), 1)
        self.assertIn("python.exe", owns[0])

    def test_default_own_processes_include_gadget_and_python(self):
        reader = FakeReader(sequence=1, text=None)
        source, _, _, _ = self.make_source(reader)  # own_processes по умолчанию
        self.assertIn("GadgetOfTheFuture.exe", source.own_processes)
        exe = os.path.basename(sys.executable or "")
        if exe:
            self.assertIn(exe, source.own_processes)
        source.start()

        reader.copy("From Gadget.", owner="GadgetOfTheFuture.exe", foreground="notepad.exe")
        self.assertEqual(source.poll(), [])
        if exe:
            reader.copy("From python.", owner=exe, foreground="notepad.exe")
            self.assertEqual(source.poll(), [])

        reader.copy("From the game.", owner="AQUA.exe", foreground="AQUA.exe")
        self.assertEqual([event.text for event in source.poll()], ["From the game."])

    def test_own_process_matching_normalizes_names(self):
        reader = FakeReader(sequence=1, text=None)
        source, _, _, _ = self.make_source(reader, own_processes=["AQUA"])
        source.start()

        reader.copy("Own short name.", owner="aqua.exe", foreground="notepad.exe")
        self.assertEqual(source.poll(), [])
        reader.copy(
            "Own full path.",
            owner='"C:\\Games\\AQUA\\aqua.exe"',
            foreground="notepad.exe",
        )
        self.assertEqual(source.poll(), [])

    def test_own_processes_can_be_a_single_string(self):
        reader = FakeReader(sequence=1, text=None)
        source, _, _, _ = self.make_source(reader, own_processes="AQUA.exe")
        source.start()

        reader.copy("Own single name.", owner="aqua.exe", foreground="notepad.exe")
        self.assertEqual(source.poll(), [])


# ============ пауза/сброс ============

class ResetTests(ClipboardTestCase):
    def test_reset_skips_text_copied_while_paused(self):
        reader = FakeReader(sequence=1, text=None)
        source, _, _, _ = self.make_source(reader)
        source.start()

        reader.copy("Paused line.", owner="AQUA.exe", foreground="AQUA.exe")
        source.reset()  # текущая последовательность уже включает текст с паузы
        self.assertEqual(source.poll(), [])
        self.assertEqual(reader.calls.count("read_text"), 0)

        reader.copy("Fresh line.", owner="AQUA.exe", foreground="AQUA.exe")
        self.assertEqual([event.text for event in source.poll()], ["Fresh line."])

    def test_reset_on_pause_and_resume_skips_paused_text(self):
        reader = FakeReader(sequence=1, text=None)
        source, _, _, _ = self.make_source(reader)
        source.start()

        reader.copy("During pause.", owner="AQUA.exe", foreground="AQUA.exe")
        source.reset()  # пауза
        reader.copy("Still paused.", owner="AQUA.exe", foreground="AQUA.exe")
        source.reset()  # продолжение
        self.assertEqual(source.poll(), [])
        self.assertEqual(reader.calls.count("read_text"), 0)

        reader.copy("After resume.", owner="AQUA.exe", foreground="AQUA.exe")
        self.assertEqual([event.text for event in source.poll()], ["After resume."])

    def test_reset_with_unavailable_sequence_reseeds_safely(self):
        reader = FakeReader(sequence=1, text=None)
        source, _, _, logger = self.make_source(reader)
        source.start()

        reader.fail.add("sequence")
        source.reset()
        self.assertTrue(
            any(
                "не удалось получить номер последовательности" in text
                for text in logger.messages("WARNING")
            )
        )
        reader.fail.discard("sequence")

        # Следующий poll() только запоминает номер, текст с паузы не отдаётся.
        reader.copy("Copied during pause.", owner="AQUA.exe", foreground="AQUA.exe")
        self.assertEqual(source.poll(), [])
        self.assertEqual(reader.calls.count("read_text"), 0)

        reader.copy("After resume.", owner="AQUA.exe", foreground="AQUA.exe")
        self.assertEqual([event.text for event in source.poll()], ["After resume."])

    def test_reset_with_zero_sequence_reseeds_safely(self):
        reader = FakeReader(sequence=5, text=None)
        source, _, _, _ = self.make_source(reader)
        source.start()

        # Win32-ридер вернул 0 («номер недоступен») в момент reset().
        reader.sequence_value = 0
        reader.text = "Copied during pause."
        source.reset()
        reader.sequence_value = 6

        # Следующий poll() только запоминает номер, текст с паузы не отдаётся.
        self.assertEqual(source.poll(), [])
        self.assertEqual(reader.calls.count("read_text"), 0)

        reader.copy("After resume.", owner="AQUA.exe", foreground="AQUA.exe")
        self.assertEqual([event.text for event in source.poll()], ["After resume."])

    def test_reset_clears_grace_window(self):
        reader = FakeReader(
            sequence=1, text=None, owner="explorer.exe", foreground="AQUA.exe"
        )
        source, _, clock, logger = self.make_source(
            reader, target_process="AQUA.exe", grace_seconds=5.0
        )
        source.start()
        self.assertEqual(source.poll(), [])  # t=0: игра активна
        clock.advance(0.5)

        source.reset()  # пауза/продолжение забывает, что игра была активна
        reader.copy("Foreign after reset.", owner="", foreground="explorer.exe")
        self.assertEqual(source.poll(), [])
        self.assertTrue(
            any("посторонний процесс" in text for text in logger.messages("INFO"))
        )


# ============ устойчивость к сбоям ридера ============

class ResilienceTests(ClipboardTestCase):
    def test_sequence_failure_is_logged_rate_limited_and_recovers(self):
        reader = FakeReader(sequence=1, text=None)
        source, _, clock, logger = self.make_source(reader)
        source.start()  # t=0

        reader.fail.add("sequence")
        self.assertEqual(source.poll(), [])
        self.assertEqual(source.poll(), [])
        warnings = [
            text
            for text in logger.messages("WARNING")
            if "номер последовательности" in text
        ]
        self.assertEqual(len(warnings), 1)

        clock.advance(clipboard_module._ERROR_LOG_INTERVAL + 0.1)
        self.assertEqual(source.poll(), [])
        warnings = [
            text
            for text in logger.messages("WARNING")
            if "номер последовательности" in text
        ]
        self.assertEqual(len(warnings), 2)

        reader.fail.discard("sequence")
        reader.copy("Recovered line.", owner="AQUA.exe", foreground="AQUA.exe")
        self.assertEqual([event.text for event in source.poll()], ["Recovered line."])

    def test_read_failure_consumes_sequence_and_recovers(self):
        reader = FakeReader(sequence=1, text=None)
        source, _, _, logger = self.make_source(reader)
        source.start()

        reader.fail.add("read_text")
        reader.copy("Lost line.", owner="AQUA.exe", foreground="AQUA.exe")
        self.assertEqual(source.poll(), [])
        warnings = [
            text
            for text in logger.messages("WARNING")
            if "не удалось прочитать текст" in text
        ]
        self.assertEqual(len(warnings), 1)

        reader.fail.discard("read_text")
        # Номер уже учтён: тот же текст второй раз не читаем и не переводим.
        self.assertEqual(source.poll(), [])
        self.assertEqual(reader.calls.count("read_text"), 1)

        reader.copy("Next line.", owner="AQUA.exe", foreground="AQUA.exe")
        self.assertEqual([event.text for event in source.poll()], ["Next line."])

    def test_owner_lookup_failure_does_not_block_acceptance(self):
        reader = FakeReader(
            sequence=1, text=None, owner="", foreground="AQUA.exe", fail={"owner_process"}
        )
        source, _, _, logger = self.make_source(
            reader, own_processes=["python.exe", "GadgetOfTheFuture.exe"]
        )
        source.start()

        reader.copy("Line from the game.", owner="AQUA.exe", foreground="AQUA.exe")
        self.assertEqual(
            [event.text for event in source.poll()], ["Line from the game."]
        )
        warnings = [
            text for text in logger.messages("WARNING") if "владелец буфера" in text
        ]
        self.assertEqual(len(warnings), 1)

    def test_foreground_lookup_failure_still_accepts_owner_match(self):
        reader = FakeReader(
            sequence=1,
            text=None,
            owner="AQUA.exe",
            foreground="",
            fail={"foreground_process"},
        )
        source, _, clock, logger = self.make_source(reader, target_process="AQUA.exe")
        source.start()

        # Активное окно не определяется, но владелец буфера совпал с целью.
        self.assertEqual(source.poll(), [])  # t=0: первая ошибка активного окна
        reader.copy("Owner known.", owner="AQUA.exe")
        self.assertEqual([event.text for event in source.poll()], ["Owner known."])
        reader.copy("Second owner known.", owner="AQUA.exe")
        self.assertEqual(
            [event.text for event in source.poll()], ["Second owner known."]
        )

        warnings = [
            text for text in logger.messages("WARNING") if "активное окно" in text
        ]
        self.assertEqual(len(warnings), 1)  # повторы в пределах 10 с подавлены

        clock.advance(clipboard_module._ERROR_LOG_INTERVAL + 0.1)
        self.assertEqual(source.poll(), [])
        warnings = [
            text for text in logger.messages("WARNING") if "активное окно" in text
        ]
        self.assertEqual(len(warnings), 2)

    def test_sequence_zero_during_run_is_treated_as_unavailable(self):
        reader = FakeReader(sequence=5, text=None, owner="AQUA.exe", foreground="AQUA.exe")
        source, _, _, logger = self.make_source(reader)
        source.start()

        # Win32-ридер вернул 0 (номер недоступен): это не новое состояние буфера.
        reader.sequence_value = 0
        reader.text = "Should not be read."
        self.assertEqual(source.poll(), [])
        self.assertEqual(reader.calls.count("read_text"), 0)
        warnings = [
            text
            for text in logger.messages("WARNING")
            if "последовательности" in text and "0" in text
        ]
        self.assertEqual(len(warnings), 1)

        reader.sequence_value = 6
        reader.text = "After glitch."
        self.assertEqual([event.text for event in source.poll()], ["After glitch."])


# ============ Win32-ридер ============

class _FakeClipboardApi:
    """Минимальные user32/kernel32 для проверки read_text без реального буфера."""

    def __init__(self, open_results, text=None, fail_data=False):
        self.open_results = list(open_results)
        self.fail_data = fail_data
        self.text = text or ""
        self.buffer = ctypes.create_unicode_buffer(self.text)
        self.opens = 0
        self.closes = 0
        self.opened = False
        self.requested = []
        self.locked = []
        self.unlocked = []

    # --- user32 ---

    def OpenClipboard(self, hwnd):
        self.opens += 1
        ok = self.open_results.pop(0) if self.open_results else False
        self.opened = bool(ok)
        return ok

    def CloseClipboard(self):
        self.closes += 1
        self.opened = False
        return 1

    def GetClipboardData(self, fmt):
        self.requested.append(fmt)
        if not self.opened:
            raise RuntimeError("буфер не открыт")
        if self.fail_data:
            raise RuntimeError("GetClipboardData failed")
        if fmt in (clipboard_module.CF_UNICODETEXT, clipboard_module.CF_TEXT) and self.text:
            return 1
        return None

    # --- kernel32 ---

    def GlobalLock(self, handle):
        self.locked.append(handle)
        if handle != 1 or not self.text:
            return 0
        return ctypes.addressof(self.buffer)

    def GlobalUnlock(self, handle):
        self.unlocked.append(handle)
        return 1

    def reader(self):
        reader = Win32ClipboardReader()
        reader._user32 = self
        reader._kernel32 = self
        return reader


class Win32TextReadingTests(unittest.TestCase):
    """CF_UNICODETEXT/CF_TEXT через фейковые API: формат и разблокировка."""

    def test_unicode_text_is_read_and_unlocked(self):
        api = _FakeClipboardApi([1], text="Привет, мир!")
        api.opened = True
        result = Win32ClipboardReader._read_unicode_text(api, api)
        self.assertEqual(result, "Привет, мир!")
        self.assertEqual(api.requested, [clipboard_module.CF_UNICODETEXT])
        self.assertEqual(api.locked, [1])
        self.assertEqual(api.unlocked, [1])

    @unittest.skipUnless(os.name == "nt", "mbcs доступен только на Windows")
    def test_ansi_text_fallback_uses_mbcs(self):
        api = _FakeClipboardApi([1])
        api.text = "Привет"
        api.buffer = ctypes.create_string_buffer("Привет".encode("mbcs"))
        api.opened = True
        result = Win32ClipboardReader._read_ansi_text(api, api)
        self.assertEqual(result, "Привет")
        self.assertEqual(api.requested, [clipboard_module.CF_TEXT])
        self.assertEqual(api.locked, [1])
        self.assertEqual(api.unlocked, [1])

    def test_missing_format_returns_none(self):
        api = _FakeClipboardApi([1])
        api.opened = True
        self.assertIsNone(Win32ClipboardReader._read_unicode_text(api, api))
        self.assertIsNone(Win32ClipboardReader._read_ansi_text(api, api))
        self.assertEqual(api.locked, [])

    def test_read_text_retries_open_and_closes_clipboard(self):
        api = _FakeClipboardApi([0, 0, 1], text="Hello")
        with mock.patch.object(clipboard_module, "_OPEN_CLIPBOARD_RETRY_DELAY", 0.0):
            result = api.reader().read_text()
        self.assertEqual(result, "Hello")
        self.assertEqual(api.opens, 3)
        self.assertEqual(api.closes, 1)
        self.assertEqual(api.requested, [clipboard_module.CF_UNICODETEXT])
        self.assertEqual(api.locked, [1])
        self.assertEqual(api.unlocked, [1])

    def test_locked_clipboard_returns_none_without_closing(self):
        api = _FakeClipboardApi([0] * clipboard_module._OPEN_CLIPBOARD_RETRIES)
        with mock.patch.object(clipboard_module, "_OPEN_CLIPBOARD_RETRY_DELAY", 0.0):
            result = api.reader().read_text()
        self.assertIsNone(result)
        self.assertEqual(api.opens, clipboard_module._OPEN_CLIPBOARD_RETRIES)
        self.assertEqual(api.closes, 0)
        self.assertEqual(api.requested, [])

    def test_error_while_reading_still_closes_clipboard(self):
        api = _FakeClipboardApi([1], text="Hello", fail_data=True)
        with mock.patch.object(clipboard_module, "_OPEN_CLIPBOARD_RETRY_DELAY", 0.0):
            result = api.reader().read_text()
        self.assertIsNone(result)
        self.assertEqual(api.closes, 1)


class Win32ReaderFallbackTests(unittest.TestCase):
    def test_unavailable_backend_returns_defaults(self):
        reader = Win32ClipboardReader()
        # Имитируем недоступность Win32 (как на не-Windows или при сбое загрузки).
        reader._user32 = None
        reader._kernel32 = None
        self.assertEqual(reader.sequence(), 0)
        self.assertIsNone(reader.read_text())
        self.assertEqual(reader.owner_process(), "")
        self.assertEqual(reader.foreground_process(), "")


@unittest.skipUnless(os.name == "nt", "Win32 API доступен только на Windows")
class Win32ClipboardReaderTests(unittest.TestCase):
    """Только безопасные read-only вызовы: буфер не изменяется и не читается."""

    def test_sequence_is_int(self):
        reader = Win32ClipboardReader()
        value = reader.sequence()
        self.assertIsInstance(value, int)
        self.assertGreaterEqual(value, 0)

    def test_process_lookups_return_strings(self):
        reader = Win32ClipboardReader()
        self.assertIsInstance(reader.owner_process(), str)
        self.assertIsInstance(reader.foreground_process(), str)


# ============ доверие к процессам-хукерам (Textractor/LunaTranslator) ============

class CaptureHelperTrustTests(ClipboardTestCase):
    """Textractor/LunaTranslator кладут в буфер текст игры — им доверяем."""

    def test_helper_processes_constant(self):
        for name in (
            "Textractor.exe",
            "TextractorCLI.exe",
            "LunaTranslator.exe",
            "LunaTranslator_admin.exe",
            "LunaTranslator_debug.exe",
        ):
            self.assertIn(name, CAPTURE_HELPER_PROCESSES)
        self.assertEqual(
            {process_key(name) for name in CAPTURE_HELPER_PROCESSES},
            {
                "textractor",
                "textractorcli",
                "lunatranslator",
                "lunatranslator_admin",
                "lunatranslator_debug",
            },
        )

    def test_target_game_accepts_helper_owner(self):
        reader = FakeReader(
            sequence=1, text=None, owner="LunaTranslator.exe", foreground="chrome.exe"
        )
        source, _, clock, _ = self.make_source(reader, target_process="Game.exe")
        source.start()
        clock.advance(100.0)  # вне окна доверия

        reader.copy(
            "Реплика из игры.", owner="LunaTranslator.exe", foreground="chrome.exe"
        )
        self.assertEqual(
            [event.text for event in source.poll()], ["Реплика из игры."]
        )

    def test_target_game_accepts_helper_foreground(self):
        reader = FakeReader(
            sequence=1, text=None, owner="explorer.exe", foreground="explorer.exe"
        )
        source, _, clock, _ = self.make_source(reader, target_process="Game.exe")
        source.start()
        clock.advance(100.0)

        reader.copy(
            "Foreground helper.", owner="explorer.exe", foreground="LunaTranslator.exe"
        )
        self.assertEqual(
            [event.text for event in source.poll()], ["Foreground helper."]
        )

    def test_target_game_accepts_textractor_variants(self):
        for helper in (
            "Textractor.exe",
            "TextractorCLI.exe",
            "LunaTranslator_admin.exe",
            "LunaTranslator_debug.exe",
        ):
            with self.subTest(helper=helper):
                reader = FakeReader(sequence=1, text=None)
                source, _, clock, _ = self.make_source(
                    reader, target_process="Game.exe"
                )
                source.start()
                clock.advance(100.0)
                reader.copy(
                    "Helper line.", owner=helper, foreground="notepad.exe"
                )
                self.assertEqual(
                    [event.text for event in source.poll()], ["Helper line."]
                )

    def test_target_game_still_rejects_foreign_processes(self):
        reader = FakeReader(
            sequence=1, text=None, owner="chrome.exe", foreground="chrome.exe"
        )
        source, _, clock, logger = self.make_source(reader, target_process="Game.exe")
        source.start()
        clock.advance(100.0)

        reader.copy("Not a game line.", owner="chrome.exe", foreground="chrome.exe")
        self.assertEqual(source.poll(), [])
        rejects = [
            text for text in logger.messages("INFO") if "посторонний процесс" in text
        ]
        self.assertEqual(len(rejects), 1)

    def test_target_game_own_process_still_rejected(self):
        reader = FakeReader(sequence=1, text=None)
        source, _, clock, logger = self.make_source(
            reader,
            target_process="Game.exe",
            own_processes=["GadgetOfTheFuture.exe"],
        )
        source.start()
        clock.advance(100.0)

        # Свой процесс не принимается, даже если рядом helper.
        reader.copy(
            "Own line.", owner="GadgetOfTheFuture.exe", foreground="LunaTranslator.exe"
        )
        self.assertEqual(source.poll(), [])
        reader.copy(
            "Own line 2.", owner="LunaTranslator.exe", foreground="GadgetOfTheFuture.exe"
        )
        self.assertEqual(source.poll(), [])
        owns = [text for text in logger.messages("INFO") if "наш" in text]
        self.assertEqual(len(owns), 1)  # rate-limit журнала

    def test_target_helper_accepts_unknown_owner_even_with_game_foreground(self):
        reader = FakeReader(
            sequence=1, text=None, owner="", foreground="Game.exe"
        )
        source, _, clock, _ = self.make_source(
            reader, target_process="LunaTranslator.exe"
        )
        source.start()
        clock.advance(100.0)

        reader.copy("Luna clipboard line.", owner="", foreground="Game.exe")
        self.assertEqual(
            [event.text for event in source.poll()], ["Luna clipboard line."]
        )

    def test_target_helper_accepts_helper_owner(self):
        reader = FakeReader(sequence=1, text=None)
        source, _, clock, _ = self.make_source(
            reader, target_process="LunaTranslator.exe"
        )
        source.start()
        clock.advance(100.0)

        reader.copy(
            "Luna line.", owner="lunatranslator.exe", foreground="Game.exe"
        )
        self.assertEqual([event.text for event in source.poll()], ["Luna line."])
        reader.copy(
            "Textractor line.", owner="Textractor.exe", foreground="Game.exe"
        )
        self.assertEqual(
            [event.text for event in source.poll()], ["Textractor line."]
        )

    def test_target_helper_rejects_foreign_owner(self):
        reader = FakeReader(
            sequence=1, text=None, owner="Chrome.exe", foreground="Game.exe"
        )
        source, _, clock, logger = self.make_source(
            reader, target_process="LunaTranslator.exe"
        )
        source.start()
        clock.advance(100.0)

        reader.copy("Copied in Chrome.", owner="Chrome.exe", foreground="Game.exe")
        self.assertEqual(source.poll(), [])
        self.assertTrue(
            any("посторонний процесс" in text for text in logger.messages("INFO"))
        )

    def test_target_helper_rejects_own_process(self):
        reader = FakeReader(
            sequence=1,
            text=None,
            owner="GadgetOfTheFuture.exe",
            foreground="Game.exe",
        )
        source, _, clock, logger = self.make_source(
            reader,
            target_process="LunaTranslator.exe",
            own_processes=["GadgetOfTheFuture.exe"],
        )
        source.start()
        clock.advance(100.0)

        reader.copy("Own line.", owner="GadgetOfTheFuture.exe", foreground="Game.exe")
        self.assertEqual(source.poll(), [])
        self.assertTrue(any("наш" in text for text in logger.messages("INFO")))

    def test_without_target_helpers_do_not_change_own_guard(self):
        reader = FakeReader(sequence=1, text=None)
        source, _, _, _ = self.make_source(
            reader, own_processes=["GadgetOfTheFuture.exe"]
        )
        source.start()

        reader.copy("Helper copy.", owner="LunaTranslator.exe", foreground="notepad.exe")
        self.assertEqual([event.text for event in source.poll()], ["Helper copy."])
        reader.copy(
            "Own copy.", owner="GadgetOfTheFuture.exe", foreground="LunaTranslator.exe"
        )
        self.assertEqual(source.poll(), [])


if __name__ == "__main__":
    unittest.main()
