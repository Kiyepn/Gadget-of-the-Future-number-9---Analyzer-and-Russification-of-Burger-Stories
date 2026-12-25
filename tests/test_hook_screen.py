# tests/test_hook_screen.py
"""Тесты авто-OCR области экрана и выбора области (v1.7.0).

Никакого реального экрана, OCR и Tk здесь нет:
  * ScreenRegionSource получает фейковые grabber/clock/OCR/лог;
  * grab_region тестируется только с подменённым PIL.ImageGrab.grab;
  * region_select проверяется на чистых функциях, файлах результата и
    сценариях ошибок без создания окна (tkinter подменяется/блокируется).
"""

import io
import json
import os
import sys
import tempfile
import types
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from brain.hooks import region_select as rs  # noqa: E402
from brain.hooks import screen as screen_mod  # noqa: E402
from brain.hooks.base import SOURCE_SCREEN, TextEvent, TextSource  # noqa: E402
from brain.hooks.cleaning import CleaningConfig, CleaningPipeline  # noqa: E402
from brain.hooks.region_select import (  # noqa: E402
    parse_result,
    region_from_drag,
    virtual_screen_rect,
)
from brain.hooks.screen import (  # noqa: E402
    REGION_MIN_SIZE,
    ScreenRegionSource,
    grab_region,
    normalize_region,
    region_to_text,
)


# ============ фейковые зависимости ============


class FakeClock:
    """Управляемые часы: время двигаем только вручную."""

    def __init__(self, now=100.0):
        self.now = float(now)

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += float(seconds)


class FakeGrabber:
    """Фейковый снимок экрана: возвращает заданный объект или бросает ошибку."""

    def __init__(self, image="fake-image", error=None):
        self.image = image
        self.error = error
        self.calls = []

    def __call__(self, region):
        self.calls.append(region)
        if self.error is not None:
            raise self.error
        return self.image


class SequenceGrabber:
    """Последовательность снимков: элементы — объекты-кадры или исключения."""

    def __init__(self, outcomes=()):
        self.outcomes = list(outcomes)
        self.calls = []

    def __call__(self, region):
        self.calls.append(region)
        item = self.outcomes.pop(0) if self.outcomes else "fake-image"
        if isinstance(item, BaseException):
            raise item
        return item


class FakeOCR:
    """Фейковый OCR: по очереди отдаёт строки или бросает исключения."""

    def __init__(self, results=()):
        self.results = list(results)
        self.images = []

    def extract_text(self, image):
        self.images.append(image)
        if not self.results:
            return ""
        item = self.results.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item


class FakeLog:
    """Собирает записи журнала, чтобы проверять сообщения и их частоту."""

    def __init__(self):
        self.records = []

    def _add(self, level, message, *args):
        text = message % args if args else message
        self.records.append((level, text))

    def debug(self, message, *args):
        self._add("debug", message, *args)

    def info(self, message, *args):
        self._add("info", message, *args)

    def warning(self, message, *args):
        self._add("warning", message, *args)

    def error(self, message, *args):
        self._add("error", message, *args)

    def exception(self, message, *args):
        self._add("error", message, *args)

    def warnings(self):
        return [text for level, text in self.records if level == "warning"]


# ============ normalize_region / region_to_text ============


class NormalizeRegionTests(unittest.TestCase):
    def test_accepts_list_and_tuple(self):
        self.assertEqual(normalize_region([100, 700, 800, 240]), (100, 700, 800, 240))
        self.assertEqual(normalize_region((100, 700, 800, 240)), (100, 700, 800, 240))

    def test_negative_coordinates_allowed(self):
        # Монитор левее/выше основного: виртуальные координаты отрицательные.
        self.assertEqual(
            normalize_region([-1920, -200, 800, 240]), (-1920, -200, 800, 240)
        )

    def test_min_size_boundary(self):
        self.assertEqual(
            normalize_region([0, 0, REGION_MIN_SIZE, REGION_MIN_SIZE]),
            (0, 0, REGION_MIN_SIZE, REGION_MIN_SIZE),
        )
        self.assertIsNone(normalize_region([0, 0, REGION_MIN_SIZE - 1, 100]))
        self.assertIsNone(normalize_region([0, 0, 100, REGION_MIN_SIZE - 1]))
        self.assertIsNone(normalize_region([0, 0, 0, 0]))
        self.assertIsNone(normalize_region([0, 0, -100, 100]))

    def test_bad_shapes_and_types(self):
        for value in (None, "oops", "1234", 1234, {}, {0: 1, 1: 2, 2: 3, 3: 4}):
            self.assertIsNone(normalize_region(value), repr(value))
        for value in (
            [1, 2, 3],
            [1, 2, 3, 4, 5],
            [1, 2, 3, "x"],
            ["a", "b", "c", "d"],
            [True, 0, 100, 100],
            [0, 0, 100, "x"],
            [float("nan"), 0, 100, 100],
            [0, float("inf"), 100, 100],
        ):
            self.assertIsNone(normalize_region(value), repr(value))

    def test_out_of_bounds(self):
        self.assertIsNone(normalize_region([20001, 0, 100, 100]))
        self.assertIsNone(normalize_region([0, -20001, 100, 100]))
        self.assertIsNone(normalize_region([0, 0, 20001, 100]))
        self.assertIsNone(normalize_region([0, 0, 100, 20001]))
        # Ровно на границе — ещё допустимо (как в brain/settings.py).
        self.assertEqual(
            normalize_region([-20000, 20000, 20000, 20000]),
            (-20000, 20000, 20000, 20000),
        )

    def test_floats_and_numeric_strings(self):
        self.assertEqual(normalize_region([10.9, 20.1, 300.0, 120.5]), (10, 20, 300, 120))
        self.assertEqual(normalize_region(["10", " 20 ", "300", "120"]), (10, 20, 300, 120))


class RegionToTextTests(unittest.TestCase):
    def test_selected_region(self):
        self.assertEqual(region_to_text([100, 700, 800, 240]), "x=100, y=700, 800×240")
        self.assertEqual(region_to_text((-1920, 0, 800, 240)), "x=-1920, y=0, 800×240")

    def test_none_or_invalid(self):
        for value in (None, [], [1, 2, 3], [0, 0, 5, 5], "oops"):
            self.assertEqual(region_to_text(value), "не выбрана")


# ============ grab_region (только с подменённым PIL.ImageGrab) ============


class GrabRegionTests(unittest.TestCase):
    def test_calls_imagegrab_with_expected_bbox(self):
        sentinel = object()
        with mock.patch("PIL.ImageGrab.grab", return_value=sentinel) as mocked:
            image = grab_region((10, 20, 300, 120))
        self.assertIs(image, sentinel)
        mocked.assert_called_once_with(
            bbox=(10, 20, 310, 140),
            include_layered_windows=False,
            all_screens=True,
        )

    def test_all_screens_false_forwarded(self):
        sentinel = object()
        with mock.patch("PIL.ImageGrab.grab", return_value=sentinel) as mocked:
            image = grab_region([10, 20, 300, 120], all_screens=False)
        self.assertIs(image, sentinel)
        self.assertIs(mocked.call_args.kwargs["all_screens"], False)
        self.assertIs(mocked.call_args.kwargs["include_layered_windows"], False)

    def test_negative_origin_bbox(self):
        sentinel = object()
        with mock.patch("PIL.ImageGrab.grab", return_value=sentinel) as mocked:
            image = grab_region([-1920, -100, 800, 240])
        self.assertIs(image, sentinel)
        self.assertEqual(mocked.call_args.kwargs["bbox"], (-1920, -100, -1120, 140))

    def test_fallback_without_include_layered_windows(self):
        """Старый Pillow: нет include_layered_windows, но есть all_screens."""
        sentinel = object()
        calls = []

        def fake_grab(**kwargs):
            calls.append(kwargs)
            if "include_layered_windows" in kwargs:
                raise TypeError("unexpected keyword argument 'include_layered_windows'")
            return sentinel

        with mock.patch("PIL.ImageGrab.grab", side_effect=fake_grab) as mocked:
            image = grab_region((0, 0, 100, 50))
        self.assertIs(image, sentinel)
        self.assertEqual(mocked.call_count, 2)
        self.assertEqual(
            calls[-1], {"bbox": (0, 0, 100, 50), "all_screens": True}
        )

    def test_fallback_without_extra_kwargs(self):
        """Совсем старый Pillow: grab принимает только bbox."""
        sentinel = object()
        calls = []

        def fake_grab(**kwargs):
            calls.append(kwargs)
            if set(kwargs) != {"bbox"}:
                raise TypeError("unexpected keyword argument")
            return sentinel

        with mock.patch("PIL.ImageGrab.grab", side_effect=fake_grab) as mocked:
            image = grab_region((5, 6, 100, 50))
        self.assertIs(image, sentinel)
        self.assertEqual(mocked.call_count, 3)
        self.assertEqual(calls[-1], {"bbox": (5, 6, 105, 56)})

    def test_invalid_region_raises_without_grab(self):
        with mock.patch("PIL.ImageGrab.grab") as mocked:
            with self.assertRaises(ValueError):
                grab_region([0, 0, 5, 5])
            with self.assertRaises(ValueError):
                grab_region(None)
        mocked.assert_not_called()

    def test_grab_error_propagates(self):
        with mock.patch("PIL.ImageGrab.grab", side_effect=OSError("нет доступа к экрану")):
            with self.assertRaises(OSError):
                grab_region((10, 20, 300, 120))


# ============ ScreenRegionSource ============


class ScreenSourceTestBase(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock(100.0)
        self.log = FakeLog()
        self.grabber = None
        self.ocr = None

    def make_source(self, results=(), region=(10, 20, 300, 120), interval=0.7,
                    grabber=None):
        self.grabber = grabber if grabber is not None else FakeGrabber()
        self.ocr = FakeOCR(results)
        self.source = ScreenRegionSource(
            region,
            self.ocr,
            interval=interval,
            grabber=self.grabber,
            clock=self.clock,
            log=self.log,
        )
        return self.source


class ScreenSourceTests(ScreenSourceTestBase):
    def test_class_identity(self):
        source = self.make_source()
        self.assertIsInstance(source, TextSource)
        self.assertEqual(source.name, "Авто-OCR области")
        self.assertEqual(source.source, SOURCE_SCREEN)
        self.assertEqual(source.target_process, "")
        self.assertFalse(source.running)

    def test_start_requires_valid_region(self):
        for region in (None, [], "oops", [0, 0, 5, 5], [1, 2, 3], [0, 0, 100, "x"]):
            source = self.make_source(region=region)
            self.assertFalse(source.start(), repr(region))
            self.assertFalse(source.running)
            self.assertEqual(source.poll(), [])
            self.assertEqual(self.grabber.calls, [])
        source = self.make_source(region=[0, 0, 5, 5])
        self.assertIsNone(source.region)
        self.assertTrue(any("область" in text for text in self.log.warnings()))

    def test_start_requires_ocr(self):
        grabber = FakeGrabber()
        source = ScreenRegionSource(
            (10, 20, 300, 120), None, grabber=grabber,
            clock=self.clock, log=self.log,
        )
        self.assertFalse(source.start())
        self.assertFalse(source.running)
        self.assertEqual(source.poll(), [])
        self.assertEqual(grabber.calls, [])
        self.assertTrue(any("OCR-движок" in text for text in self.log.warnings()))

    def test_start_true_and_first_tick_immediate(self):
        source = self.make_source(results=["Hello"])
        self.assertTrue(source.start())
        self.assertTrue(source.running)
        events = source.poll()
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].text, "Hello")
        self.assertEqual(len(self.grabber.calls), 1)
        self.assertEqual(len(self.ocr.images), 1)

    def test_poll_before_start_returns_empty(self):
        source = self.make_source(results=["Hello"])
        self.assertEqual(source.poll(), [])
        self.assertEqual(self.grabber.calls, [])
        self.assertEqual(self.ocr.images, [])

    def test_changed_text_emits_raw_event(self):
        raw = "  Hello\n  world  \n"
        source = self.make_source(results=[raw])
        source.start()
        events = source.poll()
        self.assertEqual(len(events), 1)
        event = events[0]
        self.assertIsInstance(event, TextEvent)
        self.assertEqual(event.text, raw, "источник не должен нормализовать текст")
        self.assertEqual(event.raw, raw)
        self.assertEqual(event.speaker, "")
        self.assertEqual(event.source, SOURCE_SCREEN)
        self.assertEqual(event.received_at, self.clock.now)
        self.assertEqual(event.display_text(), "Hello\n  world")

    def test_ocr_receives_grabbed_image(self):
        image = object()
        source = self.make_source(
            results=["Hello"], grabber=FakeGrabber(image=image)
        )
        source.start()
        source.poll()
        self.assertEqual(self.ocr.images, [image])
        self.assertEqual(self.grabber.calls, [(10, 20, 300, 120)])

    def test_grabber_receives_normalized_region(self):
        source = self.make_source(region=[-1920, -100, 800, 240], results=["Hello"])
        source.start()
        source.poll()
        self.assertEqual(self.grabber.calls, [(-1920, -100, 800, 240)])
        self.assertEqual(source.region, (-1920, -100, 800, 240))

    def test_unchanged_text_not_repeated(self):
        source = self.make_source(results=["Hello", "Hello"])
        source.start()
        self.assertEqual(len(source.poll()), 1)
        self.clock.advance(0.7)
        self.assertEqual(source.poll(), [])
        self.assertEqual(len(self.ocr.images), 2, "OCR должен был отработать второй кадр")

    def test_ocr_flicker_variants_are_not_emitted(self):
        full = 'Hey, Mayuri. Can I use these paper cups?"O'
        short = "Hey, Mayuri. Can I use these paper"
        upper = 'Hey, Mayuri. Can I use these paper CUPS?"O'
        new_line = "Sure, take as many as you want."
        source = self.make_source(results=[full, short, upper, new_line])
        source.start()
        self.assertEqual([event.text for event in source.poll()], [full])
        self.clock.advance(0.7)
        self.assertEqual(source.poll(), [], "обрезанный хвост — та же реплика")
        self.clock.advance(0.7)
        self.assertEqual(source.poll(), [], "другой регистр — та же реплика")
        self.clock.advance(0.7)
        self.assertEqual([event.text for event in source.poll()], [new_line])
        self.assertEqual(len(self.ocr.images), 4)

    def test_ocr_speaker_tail_noise_is_not_emitted(self):
        first = "\"But in this case, by 'unknown' ...\"O Rintaro"
        second = "\"But in this case, by 'unknown'...\"C Rintaro"
        third = "\"But in this case, by 'unknown' ...\"U Rintaro"
        new_line = "Hey, Mayuri. Can I use these paper cups?"
        source = self.make_source(results=[first, second, third, new_line])
        source.start()
        self.assertEqual([event.text for event in source.poll()], [first])
        self.clock.advance(0.7)
        self.assertEqual(source.poll(), [], "OCR поменял букву в хвосте имени")
        self.clock.advance(0.7)
        self.assertEqual(source.poll(), [], "OCR снова поменял хвост имени")
        self.clock.advance(0.7)
        self.assertEqual([event.text for event in source.poll()], [new_line])

    def test_ocr_short_line_tail_letter_is_not_emitted(self):
        """Журнал 19.12: "Um, sure. I guess so." O / C / O / C — одна реплика."""
        first = '"Um, sure. I guess so." O'
        variants = (
            '"Um, sure. I guess so."C',
            '"Um, sure. I guess so."O',
            '"Um, sure. I guess so." O',
        )
        new_line = "Sure, take as many as you want."
        source = self.make_source(results=[first, *variants, new_line])
        source.start()
        self.assertEqual([event.text for event in source.poll()], [first])
        for _ in variants:
            self.clock.advance(0.7)
            self.assertEqual(source.poll(), [], "одиночная буква после кавычки — шум OCR")
        self.clock.advance(0.7)
        self.assertEqual([event.text for event in source.poll()], [new_line])

    def test_interval_gating(self):
        source = self.make_source(results=["Hello", "Hello", "World"])
        source.start()
        self.assertEqual([event.text for event in source.poll()], ["Hello"])
        self.assertEqual(len(self.grabber.calls), 1)

        self.clock.advance(0.3)
        self.assertEqual(source.poll(), [])
        self.assertEqual(len(self.grabber.calls), 1, "до истечения interval снимков нет")
        self.assertEqual(len(self.ocr.images), 1)

        self.clock.advance(0.4)  # прошло 0.7 — тик разрешён, но текст тот же
        self.assertEqual(source.poll(), [])
        self.assertEqual(len(self.grabber.calls), 2)
        self.assertEqual(len(self.ocr.images), 2)

        self.clock.advance(0.7)
        self.assertEqual([event.text for event in source.poll()], ["World"])
        self.assertEqual(len(self.grabber.calls), 3)

    def test_empty_then_text_emits_again(self):
        source = self.make_source(results=["Hello", "   \n", "Hello"])
        source.start()
        self.assertEqual([event.text for event in source.poll()], ["Hello"])
        self.clock.advance(0.7)
        self.assertEqual(source.poll(), [], "пустой кадр не порождает событие")
        self.clock.advance(0.7)
        self.assertEqual(
            [event.text for event in source.poll()], ["Hello"],
            "после пустого кадра тот же текст снова считается изменением",
        )

    def test_empty_first_tick_then_text(self):
        source = self.make_source(results=["   ", "Hello"])
        source.start()
        self.assertEqual(source.poll(), [])
        self.clock.advance(0.7)
        self.assertEqual([event.text for event in source.poll()], ["Hello"])

    def test_ocr_exception_then_success(self):
        source = self.make_source(results=[RuntimeError("OCR упал"), "Hello"])
        source.start()
        self.assertEqual(source.poll(), [])
        self.assertEqual(len(self.grabber.calls), 1)
        self.assertEqual(len(self.ocr.images), 1)
        warnings = self.log.warnings()
        self.assertTrue(any("распознавание не удалось" in text for text in warnings), warnings)
        self.assertTrue(any("OCR упал" in text for text in warnings), warnings)

        self.clock.advance(0.7)
        self.assertEqual([event.text for event in source.poll()], ["Hello"])

    def test_ocr_errors_rate_limited(self):
        source = self.make_source(
            results=[
                RuntimeError("1"), RuntimeError("2"),
                RuntimeError("3"), RuntimeError("4"),
            ]
        )
        source.start()
        self.assertEqual(source.poll(), [])
        self.clock.advance(0.7)
        self.assertEqual(source.poll(), [])
        warnings = [text for text in self.log.warnings() if "распознавание" in text]
        self.assertEqual(len(warnings), 1, "две ошибки подряд — одно предупреждение")

        self.clock.advance(9.3)  # с первой ошибки прошло ровно 10 с
        self.assertEqual(source.poll(), [])
        warnings = [text for text in self.log.warnings() if "распознавание" in text]
        self.assertEqual(len(warnings), 2)

    def test_grab_exception_then_success(self):
        grabber = SequenceGrabber([RuntimeError("нет доступа к экрану"), "image"])
        source = self.make_source(results=["Hello"], grabber=grabber)
        source.start()
        self.assertEqual(source.poll(), [])
        self.assertEqual(self.ocr.images, [], "при сбое снимка OCR не вызывается")
        warnings = self.log.warnings()
        self.assertTrue(any("снимок не удался" in text for text in warnings), warnings)
        self.assertTrue(any("нет доступа к экрану" in text for text in warnings), warnings)

        self.clock.advance(0.7)
        self.assertEqual([event.text for event in source.poll()], ["Hello"])
        self.assertEqual(self.ocr.images, ["image"])

    def test_grab_errors_rate_limited(self):
        grabber = SequenceGrabber([
            RuntimeError("1"), RuntimeError("2"), RuntimeError("3"),
        ])
        source = self.make_source(results=["Hello"], grabber=grabber)
        source.start()
        self.assertEqual(source.poll(), [])
        self.clock.advance(0.7)
        self.assertEqual(source.poll(), [])
        warnings = [text for text in self.log.warnings() if "снимок" in text]
        self.assertEqual(len(warnings), 1)

        self.clock.advance(9.3)
        self.assertEqual(source.poll(), [])
        warnings = [text for text in self.log.warnings() if "снимок" in text]
        self.assertEqual(len(warnings), 2)

    def test_grab_failure_does_not_consume_ocr_result(self):
        grabber = SequenceGrabber([RuntimeError("сбой"), "image"])
        source = self.make_source(results=["Hello"], grabber=grabber)
        source.start()
        self.assertEqual(source.poll(), [])
        self.clock.advance(0.7)
        self.assertEqual([event.text for event in source.poll()], ["Hello"])
        self.assertEqual(len(self.ocr.images), 1)

    def test_reset_reemits_current_text(self):
        source = self.make_source(results=["Hello", "Hello", "Hello"])
        source.start()
        self.assertEqual([event.text for event in source.poll()], ["Hello"])
        self.clock.advance(0.7)
        self.assertEqual(source.poll(), [])

        source.reset()
        self.assertTrue(source.running)
        self.clock.advance(0.0)
        self.assertEqual(
            [event.text for event in source.poll()], ["Hello"],
            "reset должен заставить перечитать экран и отдать текст снова",
        )
        self.assertEqual(len(self.grabber.calls), 3)

    def test_stop_and_start(self):
        source = self.make_source(results=["Hello", "Hello"])
        source.start()
        self.assertEqual(len(source.poll()), 1)

        source.stop()
        self.assertFalse(source.running)
        self.assertEqual(source.poll(), [])
        self.assertEqual(len(self.grabber.calls), 1)

        self.assertTrue(source.start())
        self.assertTrue(source.running)
        self.assertEqual(
            [event.text for event in source.poll()], ["Hello"],
            "после повторного запуска первый тик снова сразу",
        )
        self.clock.advance(0.1)
        self.assertEqual(source.poll(), [], "после запуска работает обычный interval")

    def test_stop_logs_only_when_running(self):
        source = self.make_source()
        source.stop()
        self.assertFalse(any("остановлен" in text for _, text in self.log.records))
        source.start()
        source.stop()
        self.assertTrue(any("остановлен" in text for _, text in self.log.records))

    def test_start_while_running_restarts_state(self):
        source = self.make_source(results=["Hello", "Hello"])
        source.start()
        self.assertEqual(len(source.poll()), 1)
        self.assertTrue(source.start())
        self.assertEqual(
            [event.text for event in source.poll()], ["Hello"],
            "повторный start сбрасывает прошлый текст и тик",
        )

    def test_interval_clamped(self):
        cases = [
            (0.01, 0.2), (0.2, 0.2), (0.7, 0.7), (5.0, 5.0), (99, 5.0),
            (-3, 0.2), ("oops", 0.7), (None, 0.7),
            (float("nan"), 0.7), (float("inf"), 0.7),
        ]
        for value, expected in cases:
            source = ScreenRegionSource(
                (10, 20, 300, 120), FakeOCR(), interval=value,
                grabber=FakeGrabber(), clock=self.clock, log=self.log,
            )
            self.assertAlmostEqual(source.interval, expected, msg=repr(value))

    def test_clamped_interval_used_for_gating(self):
        source = self.make_source(results=["A", "B"], interval=0.01)
        source.start()
        self.assertEqual([event.text for event in source.poll()], ["A"])

        self.clock.advance(0.1)  # 0.1 < 0.2 — ещё рано
        self.assertEqual(source.poll(), [])
        self.assertEqual(len(self.grabber.calls), 1)

        self.clock.advance(0.15)  # 0.25 — тик разрешён (0.01 был бы уже 25 тиков)
        self.assertEqual([event.text for event in source.poll()], ["B"])

    def test_default_grabber_is_grab_region(self):
        source = ScreenRegionSource(
            (10, 20, 300, 120), FakeOCR(), clock=self.clock, log=self.log
        )
        self.assertIs(source._grabber, screen_mod.grab_region)
        self.assertTrue(source.start())
        source.stop()

    def test_no_heavy_imports_at_module_level(self):
        self.assertNotIn("ImageGrab", screen_mod.__dict__)
        self.assertNotIn("winrt", screen_mod.__dict__)
        self.assertNotIn("tkinter", screen_mod.__dict__)

    def test_spaces_in_raw_are_not_treated_as_change_when_equal(self):
        source = self.make_source(results=["Hello", "Hello", "Hello"])
        source.start()
        self.assertEqual(len(source.poll()), 1)
        self.clock.advance(0.7)
        self.assertEqual(source.poll(), [])
        self.clock.advance(0.7)
        self.assertEqual(source.poll(), [])


class ScreenAndCleanerIntegrationTests(unittest.TestCase):
    """Источник только сообщает изменения; стабильность ждёт CleaningPipeline."""

    def test_pipeline_waits_for_stable_text(self):
        clock = FakeClock(0.0)
        source = ScreenRegionSource(
            (10, 20, 300, 120),
            FakeOCR(["Hel", "Hello", "Hello"]),
            interval=0.3,
            grabber=FakeGrabber(),
            clock=clock,
            log=FakeLog(),
        )
        pipeline = CleaningPipeline(
            CleaningConfig(screen_stable_seconds=0.7, merge_delay=0.1, dedupe_window=0.0),
            clock=clock,
        )
        source.start()

        def pump():
            for event in source.poll():
                pipeline.ingest(event)
            return pipeline.poll()

        self.assertIsNone(pump())  # t=0.0: «Hel» — кандидат, но ещё не устоялся
        clock.advance(0.3)  # t=0.3: текст изменился на «Hello» — таймер заново
        self.assertIsNone(pump())
        clock.advance(0.3)  # t=0.6: OCR вернул тот же «Hello» — события нет
        self.assertIsNone(pump(), "текст ещё не стабилен 0.7 с")
        clock.advance(0.4)  # t=1.0: с t=0.3 прошло 0.7 с
        event = pump()
        self.assertIsNotNone(event, "устоявшийся текст должен выйти из очистки")
        self.assertEqual(event.text, "Hello")
        self.assertEqual(event.source, SOURCE_SCREEN)
        self.assertEqual(event.raw, "Hello")


# ============ region_from_drag ============


class RegionFromDragTests(unittest.TestCase):
    def test_all_drag_directions(self):
        expected = (10, 20, 200, 120)
        self.assertEqual(region_from_drag(10, 20, 210, 140), expected)
        self.assertEqual(region_from_drag(210, 140, 10, 20), expected)
        self.assertEqual(region_from_drag(210, 20, 10, 140), expected)
        self.assertEqual(region_from_drag(10, 140, 210, 20), expected)

    def test_origin_offset_multi_monitor(self):
        # Монитор слева от основного: начало виртуального экрана x = -1920.
        self.assertEqual(
            region_from_drag(0, 0, 800, 240, origin=(-1920, 0)),
            (-1920, 0, 800, 240),
        )
        self.assertEqual(
            region_from_drag(0, 0, 800, 240, origin=(1920, -200)),
            (1920, -200, 800, 240),
        )
        # Протяжка внутри левого монитора: локальные координаты + отрицательный origin.
        self.assertEqual(
            region_from_drag(100, 50, 500, 300, origin=(-1920, 100)),
            (-1820, 150, 400, 250),
        )
        # origin можно передать списком.
        self.assertEqual(
            region_from_drag(0, 0, 800, 240, origin=[-1920, 0]),
            (-1920, 0, 800, 240),
        )

    def test_too_small_returns_zero(self):
        self.assertEqual(region_from_drag(0, 0, 15, 100), (0, 0, 0, 0))
        self.assertEqual(region_from_drag(0, 0, 100, 15), (0, 0, 0, 0))
        self.assertEqual(region_from_drag(50, 50, 50, 50), (0, 0, 0, 0))
        self.assertEqual(region_from_drag(10, 10, 25, 25), (0, 0, 0, 0))

    def test_exact_min_size_is_valid(self):
        self.assertEqual(
            region_from_drag(0, 0, REGION_MIN_SIZE, REGION_MIN_SIZE),
            (0, 0, REGION_MIN_SIZE, REGION_MIN_SIZE),
        )

    def test_out_of_bounds_returns_zero(self):
        # Слишком большая область/координаты — не пишем мусор.
        self.assertEqual(region_from_drag(0, 0, 25000, 100), (0, 0, 0, 0))
        self.assertEqual(
            region_from_drag(0, 0, 800, 240, origin=(-30000, 0)), (0, 0, 0, 0)
        )

    def test_garbage_returns_zero(self):
        self.assertEqual(region_from_drag("a", 0, 100, 100), (0, 0, 0, 0))
        self.assertEqual(region_from_drag(None, None, None, None), (0, 0, 0, 0))
        self.assertEqual(region_from_drag(0, 0, float("nan"), 100), (0, 0, 0, 0))
        # Кривой origin не должен ронять функцию — считаем его (0, 0).
        self.assertEqual(region_from_drag(0, 0, 800, 240, origin="oops"), (0, 0, 800, 240))

    def test_float_coordinates_are_rounded(self):
        self.assertEqual(region_from_drag(10.6, 20.2, 210.4, 140.8), (11, 20, 200, 121))


# ============ parse_result / запись результата ============


class ResultFileTestBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="gadget_region_")
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)

    def write_raw(self, text, name="result.json", encoding="utf-8"):
        path = self.tmp / name
        path.write_text(text, encoding=encoding)
        return path


class ParseResultTests(ResultFileTestBase):
    def test_valid_region(self):
        path = self.write_raw(json.dumps({"region": [10, 20, 300, 120]}))
        self.assertEqual(parse_result(path), {"region": [10, 20, 300, 120]})
        self.assertEqual(parse_result(str(path)), {"region": [10, 20, 300, 120]})

    def test_negative_region(self):
        path = self.write_raw(json.dumps({"region": [-1920, 0, 800, 240]}))
        self.assertEqual(parse_result(path), {"region": [-1920, 0, 800, 240]})

    def test_numeric_strings_in_region_are_normalized(self):
        path = self.write_raw(json.dumps({"region": ["10", "20", "300", "120"]}))
        self.assertEqual(parse_result(path), {"region": [10, 20, 300, 120]})

    def test_cancelled(self):
        path = self.write_raw(json.dumps({"cancelled": True}))
        self.assertEqual(parse_result(path), {"cancelled": True})
        path.write_text(json.dumps({"cancelled": False}), encoding="utf-8")
        self.assertIsNone(parse_result(path))

    def test_region_wins_over_cancelled(self):
        path = self.write_raw(json.dumps({"region": [10, 20, 300, 120], "cancelled": True}))
        self.assertEqual(parse_result(path), {"region": [10, 20, 300, 120]})

    def test_invalid_region_returns_none(self):
        for payload in (
            {"region": [10, 20, 5, 5]},
            {"region": [1, 2, 3]},
            {"region": "oops"},
            {"region": None},
        ):
            path = self.write_raw(json.dumps(payload))
            self.assertIsNone(parse_result(path), payload)

    def test_error_payload_returns_none(self):
        path = self.write_raw(json.dumps({"error": "tkinter недоступен"}))
        self.assertIsNone(parse_result(path))

    def test_missing_file_returns_none(self):
        self.assertIsNone(parse_result(self.tmp / "nope.json"))
        self.assertIsNone(parse_result(None))
        self.assertIsNone(parse_result(""))

    def test_corrupt_and_non_dict_json(self):
        for text in ("{not json", "", "[]", "123", "null", '"str"'):
            path = self.write_raw(text, name="bad.json")
            self.assertIsNone(parse_result(path), repr(text))

    def test_utf8_bom(self):
        path = self.write_raw(
            json.dumps({"region": [10, 20, 300, 120]}), encoding="utf-8-sig"
        )
        self.assertEqual(parse_result(path), {"region": [10, 20, 300, 120]})


class WriteResultTests(ResultFileTestBase):
    def test_region_roundtrip(self):
        path = self.tmp / "result.json"
        self.assertTrue(rs._write_result(path, {"region": [10, 20, 300, 120]}))
        self.assertEqual(parse_result(path), {"region": [10, 20, 300, 120]})
        self.assertFalse((self.tmp / "result.json.tmp").exists(), "временный файл должен исчезнуть")

    def test_cancelled_roundtrip(self):
        path = self.tmp / "result.json"
        self.assertTrue(rs._write_result(path, {"cancelled": True}))
        self.assertEqual(parse_result(path), {"cancelled": True})

    def test_error_roundtrip_is_not_region(self):
        path = self.tmp / "result.json"
        self.assertTrue(rs._write_result(path, {"error": "нет окна"}))
        self.assertIsNone(parse_result(path))

    def test_creates_parent_directories(self):
        path = self.tmp / "nested" / "dir" / "result.json"
        self.assertTrue(rs._write_result(path, {"region": [10, 20, 300, 120]}))
        self.assertEqual(parse_result(path), {"region": [10, 20, 300, 120]})

    def test_failure_returns_false_and_cleans_tmp(self):
        # Цель — существующий каталог: os.replace не сможет заменить его файлом.
        directory = self.tmp / "dir"
        directory.mkdir()
        self.assertFalse(rs._write_result(directory, {"region": [10, 20, 300, 120]}))
        self.assertFalse((self.tmp / "dir.tmp").exists(), "временный файл должен быть убран")
        self.assertTrue(directory.is_dir())

    def test_remove_stale_result(self):
        path = self.tmp / "result.json"
        path.write_text("{}", encoding="utf-8")
        rs._remove_stale_result(path)
        self.assertFalse(path.exists())
        # Повторное удаление и None не должны падать.
        rs._remove_stale_result(path)
        rs._remove_stale_result(None)


# ============ virtual_screen_rect ============


class VirtualScreenRectTests(unittest.TestCase):
    @unittest.skipUnless(sys.platform == "win32", "Win32 GetSystemMetrics доступен только на Windows")
    def test_returns_positive_virtual_screen(self):
        rect = virtual_screen_rect()
        self.assertIsInstance(rect, tuple)
        self.assertEqual(len(rect), 4)
        for value in rect:
            self.assertIsInstance(value, int)
        x, y, width, height = rect
        self.assertGreater(width, 0)
        self.assertGreater(height, 0)
        # Основной монитор имеет координаты (0, 0), остальные могут быть левее/выше.
        self.assertLessEqual(x, 0)
        self.assertLessEqual(y, 0)


# ============ Win32-прототипы ============


class Win32PrototypeTests(unittest.TestCase):
    """Явные прототипы user32: без них ctypes на 64-битной Windows режет HWND."""

    @staticmethod
    def _expected():
        import ctypes
        import ctypes.wintypes as wt

        return {
            "WindowFromPoint": ([wt.POINT], wt.HWND),
            "GetWindowThreadProcessId": (
                [wt.HWND, ctypes.POINTER(wt.DWORD)], wt.DWORD,
            ),
            "IsWindowVisible": ([wt.HWND], wt.BOOL),
            "GetWindowRect": ([wt.HWND, ctypes.POINTER(wt.RECT)], wt.BOOL),
            "IsIconic": ([wt.HWND], wt.BOOL),
            "GetAncestor": ([wt.HWND, wt.UINT], wt.HWND),
            "GetWindow": ([wt.HWND, wt.UINT], wt.HWND),
            "GetWindowTextLengthW": ([wt.HWND], ctypes.c_int),
            "GetWindowTextW": (
                [wt.HWND, wt.LPWSTR, ctypes.c_int], ctypes.c_int,
            ),
            "GetClassNameW": (
                [wt.HWND, wt.LPWSTR, ctypes.c_int], ctypes.c_int,
            ),
            "GetForegroundWindow": ([], wt.HWND),
        }

    @unittest.skipUnless(
        sys.platform == "win32", "Win32 user32 доступен только на Windows"
    )
    def test_configure_user32_sets_explicit_prototypes(self):
        import ctypes
        import ctypes.wintypes as wt

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        screen_mod._configure_user32(user32)
        for name, (argtypes, restype) in self._expected().items():
            function = getattr(user32, name)
            self.assertEqual(function.argtypes, argtypes, name)
            self.assertIs(function.restype, restype, name)
        # EnumWindows получает callback — его прототип тоже должен быть задан.
        self.assertIsNotNone(user32.EnumWindows.argtypes)
        self.assertIs(user32.EnumWindows.restype, wt.BOOL)

    @unittest.skipUnless(
        sys.platform == "win32", "Win32 user32 доступен только на Windows"
    )
    def test_window_helpers_apply_user32_prototypes(self):
        import ctypes

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        for name in self._expected():
            function = getattr(user32, name)
            function.argtypes = None
            function.restype = None

        calls = []
        original = screen_mod._configure_user32

        def spy(target):
            calls.append(target)
            return original(target)

        # Создаём чистые прототипы на отдельном экземпляре WinDLL, чтобы
        # проверить именно вызов helper'а каждой из трёх функций.
        with mock.patch.object(ctypes.windll, "user32", user32):
            with mock.patch.object(
                screen_mod, "_configure_user32", side_effect=spy
            ):
                screen_mod.find_own_window_rects()
                screen_mod.find_game_window_rects(["__no_such_game__.exe"])
                screen_mod.game_window_visible(
                    (0, 0, 100, 100),
                    ["__no_such_game__.exe"],
                    finder=lambda exes: [(0, 0, 100, 100)],
                )

        self.assertEqual(len(calls), 3)
        self.assertTrue(all(target is user32 for target in calls))
        for name, (argtypes, restype) in self._expected().items():
            function = getattr(user32, name)
            self.assertEqual(function.argtypes, argtypes, name)
            self.assertIs(function.restype, restype, name)


class GameWindowVisibilityTests(unittest.TestCase):
    """game_window_visible пропускает свои окна и видит игру под оверлеем."""

    @unittest.skipUnless(
        sys.platform == "win32", "Win32 user32 доступен только на Windows"
    )
    def test_own_overlay_does_not_hide_game(self):
        import ctypes

        own_pid = os.getpid()
        game_pid = own_pid + 1
        owners = {100: own_pid, 200: game_pid, 300: own_pid + 2}
        next_windows = {100: 200, 200: 300, 300: 0}

        class FakeFunction:
            def __init__(self, implementation):
                self.implementation = implementation
                self.argtypes = None
                self.restype = None

            def __call__(self, *args):
                return self.implementation(*args)

        class FakeLibrary:
            def __init__(self, functions):
                for name, implementation in functions.items():
                    setattr(self, name, FakeFunction(implementation))

            def __getattr__(self, name):
                # Прототипы задаются helper'ом и для неиспользуемых здесь
                # функций; им достаточно быть простыми заглушками.
                function = FakeFunction(lambda *args: 0)
                setattr(self, name, function)
                return function

        def get_window_thread_process_id(hwnd, pid_ref):
            pid_ref._obj.value = owners[int(hwnd)]
            return 1

        def query_full_process_image_name(handle, flags, buf, size_ref):
            buf.value = r"C:\Games\AQUA.exe"
            return 1

        fake_user32 = FakeLibrary({
            "WindowFromPoint": lambda point: 100,
            "GetAncestor": lambda hwnd, flags: int(hwnd),
            "GetWindowThreadProcessId": get_window_thread_process_id,
            "GetWindow": lambda hwnd, cmd: next_windows[int(hwnd)],
        })
        fake_kernel32 = FakeLibrary({
            "OpenProcess": lambda access, inherit, pid: (
                1 if int(pid) == game_pid else 0
            ),
            "QueryFullProcessImageNameW": query_full_process_image_name,
            "CloseHandle": lambda handle: 1,
        })

        with mock.patch.object(ctypes.windll, "user32", fake_user32):
            with mock.patch.object(ctypes.windll, "kernel32", fake_kernel32):
                visible = screen_mod.game_window_visible(
                    (0, 0, 200, 200),
                    ["AQUA.exe"],
                    finder=lambda exes: [(0, 0, 200, 200)],
                )
        self.assertTrue(
            visible,
            "оверлей своего процесса не должен считаться перекрывающим игру",
        )


# ============ CLI и сценарии ошибок без GUI ============


class FakeEvent:
    """Событие Tk: только координаты относительно окна."""

    def __init__(self, x, y):
        self.x = x
        self.y = y


class FakeCanvas:
    """Мини-canvas: запоминает созданные элементы и подсказки."""

    def __init__(self, parent, **kwargs):
        self.parent = parent
        self.options = dict(kwargs)
        self.items = {}
        self.next_id = 1
        self.hint_texts = []
        self.packed = False

    def pack(self, **kwargs):
        self.packed = True

    def _create(self, kind, args, kwargs):
        item = self.next_id
        self.next_id += 1
        self.items[item] = {"kind": kind, "coords": list(args), "options": dict(kwargs)}
        return item

    def create_rectangle(self, *args, **kwargs):
        return self._create("rectangle", args, kwargs)

    def create_text(self, *args, **kwargs):
        return self._create("text", args, kwargs)

    def itemconfigure(self, item, **kwargs):
        if item in self.items:
            self.items[item]["options"].update(kwargs)
            if self.items[item]["kind"] == "text" and "text" in kwargs:
                self.hint_texts.append(kwargs["text"])

    def bbox(self, item):
        return (10, 10, 240, 46)

    def coords(self, item, *args):
        if item in self.items:
            self.items[item]["coords"] = list(args)

    def tag_lower(self, item, below=None):
        pass

    def delete(self, item):
        self.items.pop(item, None)


class FakeTkRoot:
    """Корень Tk, который «проигрывает» заранее заданный сценарий событий.

    Так проверяется логика select_region (координаты, запись результата,
    отмена, слишком маленькая область) без реального окна.
    """

    def __init__(self, script=()):
        self.script = list(script)
        self.handlers = {}
        self.after_callbacks = []
        self.canvas = None
        self.geometry_value = None
        self.attributes_set = {}
        self.overrideredirect_value = None
        self.destroyed = False
        self.quit_called = False
        self.mainloop_called = False
        self.focus_forced = False
        self.grabbed = False
        self.protocol_handler = None

    def title(self, value):
        self.title_value = value

    def overrideredirect(self, value):
        self.overrideredirect_value = value

    def configure(self, **kwargs):
        self.configure_kwargs = kwargs

    def attributes(self, *args):
        if len(args) == 2:
            self.attributes_set[args[0]] = args[1]
        return self.attributes_set.get(args[0]) if args else None

    def geometry(self, value):
        self.geometry_value = value

    def bind(self, sequence, callback):
        self.handlers[sequence] = callback

    def protocol(self, name, callback):
        self.protocol_handler = callback

    def update_idletasks(self):
        pass

    def lift(self):
        pass

    def focus_force(self):
        self.focus_forced = True

    def grab_set(self):
        self.grabbed = True

    def after(self, delay, callback):
        self.after_callbacks.append(callback)

    def quit(self):
        self.quit_called = True

    def destroy(self):
        self.destroyed = True

    def mainloop(self):
        self.mainloop_called = True
        for callback in self.after_callbacks:
            callback()
        for sequence, x, y in self.script:
            if self.destroyed:
                break
            handler = self.handlers.get(sequence)
            if handler is not None:
                handler(FakeEvent(x, y))


class SelectRegionFakeTkTests(ResultFileTestBase):
    def _run(self, script, virtual=(-1920, 0, 3840, 1080), target=None):
        root = FakeTkRoot(script)
        fake_tk = types.ModuleType("tkinter")
        fake_tk.Tk = lambda *args, **kwargs: root

        def make_canvas(parent, **kwargs):
            root.canvas = FakeCanvas(parent, **kwargs)
            return root.canvas

        fake_tk.Canvas = make_canvas
        path = self.tmp / "result.json"
        with mock.patch.object(rs, "_enable_dpi_awareness"), \
                mock.patch.object(rs, "virtual_screen_rect", return_value=virtual), \
                mock.patch.object(rs, "detect_game_target", return_value=target), \
                mock.patch.object(rs, "_stderr"), \
                mock.patch.object(rs, "_stdout"), \
                mock.patch.dict(sys.modules, {"tkinter": fake_tk}):
            code = rs.select_region(path)
        return code, root, path

    def test_successful_selection_writes_physical_region(self):
        script = [
            ("<ButtonPress-1>", 100, 50),
            ("<B1-Motion>", 500, 200),
            ("<ButtonRelease-1>", 900, 290),
        ]
        code, root, path = self._run(script)
        self.assertEqual(code, 0)
        # origin = (-1920, 0): локальные (100, 50)..(900, 290) -> физические.
        self.assertEqual(parse_result(path), {"region": [-1820, 50, 800, 240]})

        self.assertTrue(root.mainloop_called)
        self.assertTrue(root.destroyed)
        self.assertTrue(root.quit_called)
        self.assertTrue(root.focus_forced, "окно должно забрать фокус")
        self.assertTrue(root.grabbed, "нужен grab_set для клавиш/мыши")
        self.assertIs(root.overrideredirect_value, True)
        self.assertIs(root.attributes_set.get("-topmost"), True)
        self.assertAlmostEqual(root.attributes_set.get("-alpha"), 0.35)
        # Отрицательный origin передаётся Tk как «+-1920+0».
        self.assertEqual(root.geometry_value, "3840x1080+-1920+0")
        self.assertIsNotNone(root.canvas)
        self.assertTrue(root.canvas.packed)
        for sequence in (
            "<Escape>", "<ButtonPress-1>", "<B1-Motion>", "<ButtonRelease-1>",
        ):
            self.assertIn(sequence, root.handlers)
        self.assertIn(rs.HINT_TEXT, root.canvas.hint_texts)

    def test_selection_writes_target_exe_and_title(self):
        script = [
            ("<ButtonPress-1>", 100, 50),
            ("<B1-Motion>", 500, 200),
            ("<ButtonRelease-1>", 900, 290),
        ]
        target = {"exe": "Game.exe", "title": "STEINS;GATE"}
        code, root, path = self._run(script, target=target)
        self.assertEqual(code, 0)
        payload = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(payload["target_exe"], "Game.exe")
        self.assertEqual(payload["target_title"], "STEINS;GATE")
        # parse_result по-прежнему отдаёт только регион (совместимость).
        self.assertEqual(parse_result(path), {"region": [-1820, 50, 800, 240]})

    def test_escape_cancels_and_writes_cancelled(self):
        code, root, path = self._run([("<Escape>", 0, 0)])
        self.assertEqual(code, 1)
        self.assertEqual(parse_result(path), {"cancelled": True})
        self.assertTrue(root.destroyed)

    def test_too_small_keeps_waiting_then_accepts_next_drag(self):
        script = [
            ("<ButtonPress-1>", 10, 10),
            ("<B1-Motion>", 20, 20),
            ("<ButtonRelease-1>", 20, 20),  # 10x10 — слишком мало
            ("<ButtonPress-1>", 0, 0),
            ("<B1-Motion>", 400, 120),
            ("<ButtonRelease-1>", 800, 240),
        ]
        code, root, path = self._run(script, virtual=(0, 0, 1920, 1080))
        self.assertEqual(code, 0)
        self.assertEqual(parse_result(path), {"region": [0, 0, 800, 240]})
        self.assertIn(rs.SMALL_HINT_TEXT, root.canvas.hint_texts)
        self.assertEqual(root.geometry_value, "1920x1080+0+0")

    def test_backward_drag_is_normalized(self):
        script = [
            ("<ButtonPress-1>", 900, 290),
            ("<B1-Motion>", 500, 200),
            ("<ButtonRelease-1>", 100, 50),
        ]
        code, root, path = self._run(script)
        self.assertEqual(code, 0)
        self.assertEqual(parse_result(path), {"region": [-1820, 50, 800, 240]})

    def test_small_region_never_writes_invalid_json(self):
        script = [
            ("<ButtonPress-1>", 10, 10),
            ("<ButtonRelease-1>", 20, 20),
        ]
        # Окно осталось открытым (сценарий закончился) — имитируем внешнее закрытие:
        # mainloop вернулся без finish, должен появиться error, а не мусорный регион.
        code, root, path = self._run(script, virtual=(0, 0, 1920, 1080))
        self.assertEqual(code, 1)
        self.assertIsNone(parse_result(path))
        payload = json.loads(path.read_text(encoding="utf-8"))
        self.assertIn("error", payload)


class RegionSelectNoGuiTests(ResultFileTestBase):
    def test_region_select_module_has_no_tkinter_global(self):
        self.assertNotIn("tkinter", rs.__dict__)
        self.assertNotIn("tk", rs.__dict__)
        # На верхнем уровне не должно быть и тяжёлых зависимостей.
        self.assertNotIn("ImageGrab", rs.__dict__)

    def test_main_dispatches_out_argument(self):
        with mock.patch.object(rs, "select_region", return_value=0) as mocked:
            self.assertEqual(rs.main(["--out", "C:/tmp/region.json"]), 0)
            mocked.assert_called_once_with("C:/tmp/region.json")

    def test_main_without_out(self):
        with mock.patch.object(rs, "select_region", return_value=1) as mocked:
            self.assertEqual(rs.main([]), 1)
            mocked.assert_called_once_with(None)

    def test_main_rejects_unknown_argument(self):
        with mock.patch.object(rs, "select_region", return_value=0) as mocked:
            with redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as ctx:
                    rs.main(["--nope"])
        self.assertEqual(ctx.exception.code, 2)
        mocked.assert_not_called()

    def test_select_region_without_tkinter_writes_error(self):
        path = self.tmp / "result.json"
        with mock.patch.object(rs, "_enable_dpi_awareness"), \
                mock.patch.object(rs, "virtual_screen_rect", return_value=(0, 0, 1920, 1080)), \
                mock.patch.object(rs, "_stderr"), \
                mock.patch.dict(sys.modules, {"tkinter": None}):
            code = rs.select_region(path)
        self.assertEqual(code, 1)
        payload = json.loads(path.read_text(encoding="utf-8"))
        self.assertIn("error", payload)
        self.assertIn("tkinter", payload["error"])
        self.assertIsNone(parse_result(path))

    def test_select_region_tk_failure_writes_error_and_returns(self):
        path = self.tmp / "result.json"
        fake_tk = types.ModuleType("tkinter")

        def fail_tk(*args, **kwargs):
            raise RuntimeError("нет дисплея")

        fake_tk.Tk = fail_tk
        with mock.patch.object(rs, "_enable_dpi_awareness"), \
                mock.patch.object(rs, "virtual_screen_rect", return_value=(0, 0, 1920, 1080)), \
                mock.patch.object(rs, "_stderr"), \
                mock.patch.dict(sys.modules, {"tkinter": fake_tk}):
            code = rs.select_region(path)
        self.assertEqual(code, 1)
        payload = json.loads(path.read_text(encoding="utf-8"))
        self.assertIn("error", payload)
        self.assertIn("нет дисплея", payload["error"])
        self.assertIsNone(parse_result(path))

    def test_select_region_removes_stale_result_before_start(self):
        path = self.tmp / "result.json"
        path.write_text(json.dumps({"region": [1, 2, 300, 300]}), encoding="utf-8")
        fake_tk = types.ModuleType("tkinter")
        fake_tk.Tk = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("нет дисплея"))
        with mock.patch.object(rs, "_enable_dpi_awareness"), \
                mock.patch.object(rs, "virtual_screen_rect", return_value=(0, 0, 1920, 1080)), \
                mock.patch.object(rs, "_stderr"), \
                mock.patch.dict(sys.modules, {"tkinter": fake_tk}):
            code = rs.select_region(path)
        self.assertEqual(code, 1)
        # Старый регион не должен «утечь»: файл перезаписан ошибкой.
        self.assertIsNone(parse_result(path))
        self.assertIn("error", json.loads(path.read_text(encoding="utf-8")))

    def test_select_region_without_out_writes_error_to_stderr(self):
        err = io.StringIO()
        with mock.patch.object(rs, "_enable_dpi_awareness"), \
                mock.patch.object(rs, "virtual_screen_rect", return_value=(0, 0, 1920, 1080)), \
                mock.patch.dict(sys.modules, {"tkinter": None}):
            with redirect_stderr(err):
                code = rs.select_region(None)
        self.assertEqual(code, 1)
        self.assertIn("tkinter", err.getvalue())


class FrameChangeSkipTests(unittest.TestCase):
    """Дешёвая проверка кадра до WinOCR (v1.7.0)."""

    def setUp(self):
        from PIL import Image

        self.Image = Image
        self.clock = FakeClock(100.0)
        self.log = FakeLog()
        self.grabber = None
        self.ocr = None

    def _image(self, color="black", dot=None):
        image = self.Image.new("RGB", (120, 48), color)
        if dot is not None:
            image.putpixel(dot, (255, 255, 255))
        return image

    def _source(self, outcomes, results):
        self.grabber = SequenceGrabber(outcomes)
        self.ocr = FakeOCR(results)
        self.source = ScreenRegionSource(
            (10, 20, 300, 120), self.ocr, interval=0.7,
            grabber=self.grabber, clock=self.clock, log=self.log,
        )
        self.source.start()
        return self.source

    def test_same_frame_skips_second_ocr(self):
        image = self._image("black")
        source = self._source([image, image, image], ["Hello", "Changed"])
        self.assertEqual(len(source.poll()), 1)
        self.assertEqual(len(self.ocr.images), 1)
        self.clock.advance(0.8)
        self.assertEqual(source.poll(), [])
        self.assertEqual(len(self.ocr.images), 1, "WinOCR не должен вызываться повторно")
        self.clock.advance(0.8)
        self.assertEqual(source.poll(), [])
        self.assertEqual(len(self.ocr.images), 1)

    def test_changed_frame_runs_ocr(self):
        first = self._image("black")
        second = self._image("white")
        source = self._source([first, first, second], ["Hello", "Changed"])
        self.assertEqual([e.text for e in source.poll()], ["Hello"])
        self.clock.advance(0.8)
        source.poll()
        self.assertEqual(len(self.ocr.images), 1)
        self.clock.advance(0.8)
        events = source.poll()
        self.assertEqual([e.text for e in events], ["Changed"])
        self.assertEqual(len(self.ocr.images), 2)

    def test_tiny_noise_does_not_rerun_ocr(self):
        first = self._image("black")
        noisy = self._image("black", dot=(60, 20))
        source = self._source([first, noisy, noisy], ["Hello", "Changed"])
        self.assertEqual(len(source.poll()), 1)
        self.clock.advance(0.8)
        self.assertEqual(source.poll(), [])
        self.assertEqual(len(self.ocr.images), 1, "одиночный шумный пиксель — не смена кадра")

    def test_reset_forces_ocr_on_same_frame(self):
        image = self._image("black")
        source = self._source([image, image, image], ["Hello", "Hello"])
        self.assertEqual(len(source.poll()), 1)
        self.clock.advance(0.8)
        source.poll()
        self.assertEqual(len(self.ocr.images), 1)
        source.reset()
        self.clock.advance(0.8)
        events = source.poll()
        self.assertEqual([e.text for e in events], ["Hello"])
        self.assertEqual(len(self.ocr.images), 2)

    def test_ocr_error_does_not_cache_frame(self):
        image = self._image("black")
        source = self._source(
            [image, image, image], [RuntimeError("ocr down"), "Hello"]
        )
        self.assertEqual(source.poll(), [])
        self.assertEqual(len(self.ocr.images), 1)
        self.clock.advance(0.8)
        events = source.poll()
        self.assertEqual([e.text for e in events], ["Hello"])
        self.assertEqual(len(self.ocr.images), 2)

    def test_signature_helpers(self):
        first = screen_mod.frame_signature(self._image("black"))
        same = screen_mod.frame_signature(self._image("black"))
        other = screen_mod.frame_signature(self._image("white"))
        self.assertIsNotNone(first)
        self.assertEqual(len(first), 32 * 32)
        self.assertFalse(screen_mod.frame_changed(first, same))
        self.assertTrue(screen_mod.frame_changed(first, other))
        self.assertIsNone(screen_mod.frame_signature("fake-image"))
        self.assertTrue(screen_mod.frame_changed(None, first))
        self.assertTrue(screen_mod.frame_changed(first, None))
        self.assertTrue(screen_mod.frame_changed(b"abc", b"ab"))


if __name__ == "__main__":
    unittest.main()
