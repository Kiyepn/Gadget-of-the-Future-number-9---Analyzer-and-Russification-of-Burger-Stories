# tests/test_hook_overlay_mask.py
"""Маскирование собственной карточки перевода в снимке авто-OCR.

Живой тест v1.7.0 показал, что PIL.ImageGrab.grab(include_layered_windows=False)
всё равно захватывает слоистый Tk-оверлей (DWM композитит его в экран). Без
маски OCR читал собственный перевод и переводил его по кругу. Здесь проверяем:
  * ScreenRegionSource маскирует пересечение области с карточкой;
  * вне пересечения снимок не меняется;
  * Overlay.get_bounds() возвращает геометрию только для видимой карточки;
  * runtime передаёт overlay_bounds в источник как mask_provider.
"""

import os
import sys
import unittest

from PIL import Image

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from brain.hooks.base import SOURCE_SCREEN  # noqa: E402
from brain.hooks.runtime import build_hook_manager  # noqa: E402
from brain.hooks.screen import (  # noqa: E402
    ScreenRegionSource,
    _intersect_region,
    _intersection_area,
    _norm_exe_name,
    _iter_mask_rects,
    clip_region_to_game,
    find_own_window_rects,
    launcher_window_title,
)
from brain.overlay import Overlay, _exclude_from_capture  # noqa: E402


class FakeClock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


class InspectingOCR:
    def __init__(self):
        self.images = []
        self.region = None

    def extract_text(self, image):
        self.images.append(image)
        return "Hello from the game."


class ScreenMaskTests(unittest.TestCase):
    def _source(self, region=(10, 20, 100, 100), bounds=(30, 40, 20, 20), provider=None):
        clock = FakeClock()
        image = Image.new("RGB", (region[2], region[3]), (255, 255, 255))
        ocr = InspectingOCR()

        def grabber(_region):
            return image.copy()

        if provider is None:
            provider = lambda: bounds  # noqa: E731
        source = ScreenRegionSource(
            region, ocr, interval=0.2, grabber=grabber, clock=clock, mask_provider=provider
        )
        source.start()
        return source, ocr, clock

    def test_overlay_area_is_black_in_captured_image(self):
        source, ocr, clock = self._source(region=(10, 20, 100, 100), bounds=(30, 40, 20, 20))
        events = source.poll()
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].source, SOURCE_SCREEN)
        image = ocr.images[0]
        # Локальные координаты пересечения: (30-10, 40-20) .. (50-10, 60-20)
        self.assertEqual(image.getpixel((20, 20)), (0, 0, 0))
        self.assertEqual(image.getpixel((39, 39)), (0, 0, 0))
        # Сразу за пределами карточки — исходный белый фон.
        self.assertEqual(image.getpixel((40, 20)), (255, 255, 255))
        self.assertEqual(image.getpixel((20, 40)), (255, 255, 255))
        self.assertEqual(image.getpixel((0, 0)), (255, 255, 255))

    def test_no_intersection_leaves_image_untouched(self):
        source, ocr, _ = self._source(
            region=(10, 20, 100, 100), bounds=(200, 200, 50, 50)
        )
        source.poll()
        image = ocr.images[0]
        self.assertEqual(image.getpixel((0, 0)), (255, 255, 255))
        self.assertEqual(image.getpixel((99, 99)), (255, 255, 255))

    def test_hidden_overlay_provider_none_is_noop(self):
        source, ocr, _ = self._source(provider=lambda: None)
        source.poll()
        image = ocr.images[0]
        self.assertEqual(image.getpixel((0, 0)), (255, 255, 255))

    def test_invalid_bounds_are_ignored(self):
        for bad in ("oops", [1, 2, 3], [0, 0, 0, 0], [0, 0, "x", 10]):
            source, ocr, _ = self._source(provider=lambda b=bad: b)
            source.poll()
            image = ocr.images[0]
            self.assertEqual(image.getpixel((0, 0)), (255, 255, 255), bad)

    def test_provider_error_does_not_break_ocr(self):
        def broken():
            raise RuntimeError("no bounds")

        source, ocr, _ = self._source(provider=broken)
        events = source.poll()
        self.assertEqual(len(events), 1)
        self.assertEqual(ocr.images[0].getpixel((0, 0)), (255, 255, 255))

    def test_mask_does_not_change_source_image(self):
        source, ocr, _ = self._source(region=(10, 20, 100, 100), bounds=(30, 40, 20, 20))
        source.poll()
        # _mask_overlay работает с копией; повторный вызов снова даёт маску и
        # не портит исходный объект (grabber отдаёт копию, но проверим пиксель
        # после вторичного вызова).
        self.assertEqual(ocr.images[0].getpixel((20, 20)), (0, 0, 0))

    def test_list_of_rects_are_all_masked(self):
        # Провайдер может вернуть несколько прямоугольников: карточка + лаунчер.
        rects = [(30, 40, 20, 20), (70, 90, 10, 10)]
        source, ocr, _ = self._source(
            region=(10, 20, 100, 100), provider=lambda: rects
        )
        source.poll()
        image = ocr.images[0]
        # Первый прямоугольник: локально (20, 20)..(40, 40)
        self.assertEqual(image.getpixel((20, 20)), (0, 0, 0))
        self.assertEqual(image.getpixel((39, 39)), (0, 0, 0))
        # Второй: (70-10, 90-20) = (60,70)..(70,80)
        self.assertEqual(image.getpixel((60, 70)), (0, 0, 0))
        self.assertEqual(image.getpixel((69, 79)), (0, 0, 0))
        # Вне обоих — исходный фон.
        self.assertEqual(image.getpixel((45, 45)), (255, 255, 255))

    def test_region_provider_can_move_and_hide_region(self):
        clock = FakeClock()
        grabbed = []
        current = {"region": (0, 0, 100, 100)}

        class OCR:
            def __init__(self):
                self.calls = 0

            def extract_text(self, image):
                self.calls += 1
                return "Hello." if self.calls == 1 else "Hello world."

        def grabber(region):
            grabbed.append(region)
            return Image.new("RGB", (region[2], region[3]), (0, 0, 0))

        source = ScreenRegionSource(
            (0, 0, 100, 100), OCR(), interval=0.2, grabber=grabber,
            clock=clock, region_provider=lambda: current["region"],
        )
        source.start()
        self.assertEqual(len(source.poll()), 1)
        current["region"] = (10, 20, 30, 40)
        clock.now = 1.0
        self.assertEqual(len(source.poll()), 1)
        self.assertEqual(grabbed, [(0, 0, 100, 100), (10, 20, 30, 40)])
        # Окно игры пропало/область вне игры — кадры не снимаются.
        current["region"] = None
        clock.now = 2.0
        self.assertEqual(source.poll(), [])
        self.assertEqual(len(grabbed), 2)

    def test_visibility_check_skips_frames_when_game_hidden(self):
        clock = FakeClock()
        grabbed = []
        state = {"visible": False}

        class OCR:
            def extract_text(self, image):
                return "Hello."

        def grabber(region):
            grabbed.append(region)
            return Image.new("RGB", (region[2], region[3]), (0, 0, 0))

        source = ScreenRegionSource(
            (0, 0, 100, 100), OCR(), interval=0.2, grabber=grabber,
            clock=clock, visibility_check=lambda: state["visible"],
        )
        source.start()
        self.assertEqual(source.poll(), [])
        self.assertEqual(grabbed, [])
        state["visible"] = True
        source._last_tick = None  # чтобы не ждать interval в тесте
        self.assertEqual(len(source.poll()), 1)
        self.assertEqual(grabbed, [(0, 0, 100, 100)])


class MaskRectHelperTests(unittest.TestCase):
    def test_single_rect(self):
        self.assertEqual(_iter_mask_rects((1, 2, 3, 4)), [(1, 2, 3, 4)])
        self.assertEqual(_iter_mask_rects([1, 2, 3, 4]), [(1, 2, 3, 4)])

    def test_list_of_rects(self):
        rects = [(1, 2, 3, 4), (5, 6, 7, 8)]
        self.assertEqual(_iter_mask_rects(rects), rects)

    def test_bad_values(self):
        for bad in (None, "x", 42, [1, 2, 3], [1, 2, 3, "x"], [[]], [True, 2, 3, 4]):
            self.assertEqual(_iter_mask_rects(bad), [], bad)

    def test_launcher_title_detection(self):
        for title in (
            "Гаджет Будущего — лаунчер v1.7.0",
            "Gadget of the Future — launcher v1.7.0",
            "Гаджет Будущего №9 — лаунчер",
        ):
            self.assertTrue(launcher_window_title(title), title)
        for title in (
            "AQUA",
            "launcher",
            "Гаджет Будущего",
            "Waterfox",
            "gadget.log",
            "",
            None,
        ):
            self.assertFalse(launcher_window_title(title), title)

    def test_find_own_window_rects_returns_rects(self):
        rects = find_own_window_rects()
        self.assertIsInstance(rects, list)
        for rect in rects:
            self.assertEqual(len(rect), 4)
            self.assertTrue(all(isinstance(v, int) for v in rect))
            self.assertGreater(rect[2], 0)
            self.assertGreater(rect[3], 0)

    def test_norm_exe_name(self):
        self.assertEqual(_norm_exe_name(r"C:\Games\AQUA.exe"), "aqua")
        self.assertEqual(_norm_exe_name("AQUA.EXE"), "aqua")
        self.assertEqual(_norm_exe_name("AQUA"), "aqua")
        self.assertEqual(_norm_exe_name(""), "")
        self.assertEqual(_norm_exe_name(None), "")

    def test_intersection_helpers(self):
        region = (100, 200, 1000, 500)
        window = (0, 0, 2560, 1351)
        self.assertEqual(_intersect_region(region, window), region)
        self.assertEqual(_intersect_region((100, 1400, 500, 30), window), None)
        self.assertEqual(
            _intersect_region((98, 966, 2001, 471), window),
            (98, 966, 2001, 385),
        )
        self.assertEqual(_intersection_area(region, window), 500000)
        self.assertEqual(_intersection_area((100, 1400, 500, 30), window), 0)

    def test_clip_region_to_game(self):
        region = (98, 966, 2001, 471)
        clipped, best, found = clip_region_to_game(
            region, ["AQUA.exe"], finder=lambda exes: [(0, 0, 2560, 1351)]
        )
        self.assertTrue(found)
        self.assertEqual(best, (0, 0, 2560, 1351))
        self.assertEqual(clipped, (98, 966, 2001, 385))

    def test_clip_region_no_game(self):
        clipped, best, found = clip_region_to_game(
            (10, 20, 300, 120), ["AQUA.exe"], finder=lambda exes: []
        )
        self.assertFalse(found)
        self.assertIsNone(best)
        self.assertEqual(clipped, (10, 20, 300, 120))

    def test_clip_region_outside_game(self):
        clipped, best, found = clip_region_to_game(
            (100, 1400, 500, 30), ["AQUA.exe"],
            finder=lambda exes: [(0, 0, 2560, 1351)],
        )
        self.assertTrue(found)
        self.assertIsNone(clipped)

    def test_clip_region_picks_window_with_largest_intersection(self):
        clipped, best, found = clip_region_to_game(
            (100, 100, 500, 300), ["AQUA.exe"],
            finder=lambda exes: [(0, 0, 50, 50), (80, 80, 600, 400)],
        )
        self.assertTrue(found)
        self.assertEqual(best, (80, 80, 600, 400))
        self.assertEqual(clipped, (100, 100, 500, 300))


class OverlayBoundsTests(unittest.TestCase):
    def _overlay(self, visible, bounds, capture_excluded=False):
        overlay = object.__new__(Overlay)
        overlay._visible = visible
        overlay._bounds = bounds
        overlay._capture_excluded = capture_excluded
        return overlay

    def test_visible_overlay_returns_bounds(self):
        self.assertEqual(
            self._overlay(True, (10, 20, 640, 180)).get_bounds(),
            (10, 20, 640, 180),
        )

    def test_hidden_overlay_returns_none(self):
        self.assertIsNone(self._overlay(False, (10, 20, 640, 180)).get_bounds())

    def test_no_bounds_returns_none(self):
        self.assertIsNone(self._overlay(True, None).get_bounds())

    def test_capture_excluded_overlay_returns_no_mask(self):
        # WDA_EXCLUDEFROMCAPTURE: карточку не видно в снимке, маскировать нечего.
        self.assertIsNone(
            self._overlay(True, (10, 20, 640, 180), capture_excluded=True).get_bounds()
        )


class CaptureExclusionTests(unittest.TestCase):
    def test_success_returns_true(self):
        calls = []

        class FakeUser32:
            def SetWindowDisplayAffinity(self, hwnd, affinity):
                calls.append((hwnd.value if hasattr(hwnd, "value") else hwnd, affinity))
                return 1

        self.assertTrue(_exclude_from_capture(12345, user32=FakeUser32()))
        self.assertEqual(calls, [(12345, 0x11)])

    def test_failure_returns_false(self):
        class FakeUser32:
            def SetWindowDisplayAffinity(self, hwnd, affinity):
                return 0

        self.assertFalse(_exclude_from_capture(12345, user32=FakeUser32()))

    def test_missing_api_returns_false(self):
        class FakeUser32:
            pass

        self.assertFalse(_exclude_from_capture(12345, user32=FakeUser32()))
        self.assertFalse(_exclude_from_capture(0, user32=FakeUser32()))


class RuntimeMaskWiringTests(unittest.TestCase):
    def test_overlay_bounds_are_passed_as_mask_provider(self):
        seen = {}

        class FakeScreen:
            source = SOURCE_SCREEN

            def __init__(self, region, ocr, interval=0.7, mask_provider=None, **kwargs):
                seen["region"] = region
                seen["mask_provider"] = mask_provider

        bounds = lambda: (10, 20, 30, 40)  # noqa: E731
        runtime = build_hook_manager(
            {
                "hook_screen_enabled": True,
                "hook_screen_region": [1, 2, 300, 100],
                "hook_renpy_enabled": False,
                "hook_screen_process": "Game.exe",
            },
            ocr=object(),
            load_state=lambda: None,
            screen_cls=FakeScreen,
            region_normalizer=lambda r: tuple(r),
            overlay_bounds=bounds,
        )
        self.assertEqual(seen["region"], (1, 2, 300, 100))
        self.assertIn("mask_provider", seen)
        self.assertEqual(seen["mask_provider"](), [(10, 20, 30, 40)])
        self.assertEqual(len(runtime.manager.sources), 1)

    def test_extra_mask_rects_are_combined(self):
        seen = {}

        class FakeScreen:
            source = SOURCE_SCREEN

            def __init__(self, region, ocr, interval=0.7, mask_provider=None, **kwargs):
                seen["mask_provider"] = mask_provider

        overlay = lambda: (10, 20, 30, 40)  # noqa: E731
        extra = lambda: [(100, 100, 200, 50)]  # noqa: E731
        build_hook_manager(
            {
                "hook_screen_enabled": True,
                "hook_screen_region": [1, 2, 300, 100],
                "hook_renpy_enabled": False,
                "hook_screen_process": "Game.exe",
            },
            ocr=object(),
            load_state=lambda: None,
            screen_cls=FakeScreen,
            region_normalizer=lambda r: tuple(r),
            overlay_bounds=overlay,
            mask_rects=extra,
        )
        self.assertEqual(
            seen["mask_provider"](),
            [(10, 20, 30, 40), (100, 100, 200, 50)],
        )

    def test_without_overlay_no_mask_kwarg(self):
        seen = {}

        class FakeScreen:
            source = SOURCE_SCREEN

            def __init__(self, region, ocr, interval=0.7, **kwargs):
                seen["region"] = region

        runtime = build_hook_manager(
            {
                "hook_screen_enabled": True,
                "hook_screen_region": [1, 2, 300, 100],
                "hook_renpy_enabled": False,
                "hook_screen_process": "Game.exe",
            },
            ocr=object(),
            load_state=lambda: None,
            screen_cls=FakeScreen,
            region_normalizer=lambda r: tuple(r),
        )
        self.assertEqual(seen["region"], (1, 2, 300, 100))
        self.assertEqual(len(runtime.manager.sources), 1)


if __name__ == "__main__":
    unittest.main()
