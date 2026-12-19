# tests/test_overlay.py
"""Тесты оверлея: реальное окно Tk, Win32-стили и режим --overlay-test.

Тесты требуют графическую сессию Windows, поэтому на других ОС они
пропускаются: в CI без дисплея Tk не поднимется.
"""
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from brain import paths as paths_mod  # noqa: E402

WINDOWS = sys.platform == "win32"


def _have_tk():
    try:
        import tkinter

        root = tkinter.Tk()
        root.destroy()
        return True
    except Exception:
        return False


@unittest.skipUnless(WINDOWS, "оверлей использует Win32 API")
@unittest.skipUnless(_have_tk(), "нет графической сессии для tkinter")
class OverlayTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from brain.overlay import Overlay

        cls.Overlay = Overlay

    def setUp(self):
        self.overlay = None
        self.tmp = tempfile.mkdtemp(prefix="gadget_overlay_")
        self._old_env = os.environ.get("GADGET_DATA_DIR")
        os.environ["GADGET_DATA_DIR"] = self.tmp
        paths_mod.resolve_data_dir(force=True)

    def tearDown(self):
        if self.overlay is not None:
            self.overlay.stop()
        if self._old_env is None:
            os.environ.pop("GADGET_DATA_DIR", None)
        else:
            os.environ["GADGET_DATA_DIR"] = self._old_env
        paths_mod.resolve_data_dir(force=True)

    def _start(self, **settings):
        overlay = self.Overlay(settings)
        self.assertTrue(overlay.start(timeout=10.0), "оверлей не стартовал")
        self.overlay = overlay
        return overlay

    def test_window_has_required_styles(self):
        overlay = self._start(overlay_duration=30)
        overlay.show_translation("Hello world", "Привет, мир")
        info = overlay.debug_hwnd_info()
        self.assertTrue(info["running"])
        self.assertTrue(info["visible"], "окно должно быть показано")
        self.assertTrue(info["layered"], "нет WS_EX_LAYERED")
        self.assertTrue(info["click_through"], "нет WS_EX_TRANSPARENT")
        self.assertTrue(info["toolwindow"], "нет WS_EX_TOOLWINDOW")
        self.assertTrue(info["noactivate"], "нет WS_EX_NOACTIVATE")
        self.assertTrue(info["topmost"], "окно не topmost")
        self.assertIn("x", info["geometry"])
        # Регрессия: WS_EX_LAYERED на дочернем окне Tk делал карточку чёрной.
        self.assertFalse(
            info["ex_style"] & 0x00080000,
            "WS_EX_LAYERED не должен стоять на дочернем окне Tk (DWM рисует его чёрным)",
        )

    def test_overlay_card_is_actually_visible_on_screen(self):
        """Проверка экрана: карточка реально видна, а не чёрный прямоугольник.

        Именно этот тест поймал бы баг v1.4.2: стили стояли правильно,
        PrintWindow отдавал корректную картинку, а DWM показывал чёрный квадрат.
        """
        try:
            from PIL import ImageGrab
        except Exception:  # pragma: no cover
            self.skipTest("Pillow недоступен")

        import ctypes
        import ctypes.wintypes as wt

        user32 = ctypes.windll.user32

        overlay = self._start(
            overlay_position="center", overlay_duration=30,
            overlay_width=520, overlay_font_size=20,
        )
        overlay.show_translation(
            "Ryoshu: The payment is complete... we can proceed to the ninth district.",
            "Рёсю: Оплата завершена... теперь мы можем пройти в девятый район города.",
        )
        time.sleep(1.0)
        info = overlay.debug_hwnd_info()

        rect = wt.RECT()
        user32.GetWindowRect(wt.HWND(info["parent"]), ctypes.byref(rect))
        # WDA_EXCLUDEFROMCAPTURE (v1.7.0) намеренно скрывает карточку от
        # ImageGrab/BitBlt — в том числе от этого же процесса. Чтобы проверить
        # реальную отрисовку на экране, временно снимаем исключение и сразу
        # возвращаем его обратно. Само исключение проверяется отдельно в
        # test_hook_overlay_mask.py.
        wda_off = False
        try:
            wda_off = bool(
                user32.SetWindowDisplayAffinity(wt.HWND(info["parent"]), 0)
            )
        except Exception:
            wda_off = False
        time.sleep(0.4)
        try:
            screen = ImageGrab.grab()
        except Exception as exc:  # pragma: no cover
            self.skipTest(f"нет доступа к экрану: {exc}")
        finally:
            if wda_off:
                try:
                    user32.SetWindowDisplayAffinity(
                        wt.HWND(info["parent"]), 0x00000011
                    )
                except Exception:
                    pass

        # ImageGrab отдаёт физические пиксели, GetWindowRect — логические
        # (процесс без DPI awareness), поэтому пересчитываем масштаб.
        scale_x = screen.width / max(1, user32.GetSystemMetrics(0))
        scale_y = screen.height / max(1, user32.GetSystemMetrics(1))
        inset = 8 * scale_x
        box = (
            int(rect.left * scale_x + inset),
            int(rect.top * scale_y + inset),
            int(rect.right * scale_x - inset),
            int(rect.bottom * scale_y - inset),
        )
        crop = screen.crop(box).convert("RGB")
        pixels = list(crop.getdata())
        total = max(1, len(pixels))
        nonblack = sum(1 for r, g, b in pixels if r + g + b > 40)
        bright = sum(1 for r, g, b in pixels if r > 150 and g > 150)

        self.assertGreater(
            nonblack / total, 0.5,
            "область оверлея почти вся чёрная — карточка не отрисована на экране",
        )
        self.assertGreater(
            bright / total, 0.002,
            "в области оверлея не видно светлого текста — оверлей чёрный",
        )

    def test_overlay_is_above_active_window_and_click_through(self):
        import ctypes
        import ctypes.wintypes as wt

        user32 = ctypes.windll.user32
        user32.GetWindow.restype = wt.HWND
        user32.GetTopWindow.restype = wt.HWND
        user32.WindowFromPoint.restype = wt.HWND

        overlay = self._start(overlay_position="center", overlay_duration=30)
        overlay.show_translation("Line", "Строка")
        info = overlay.debug_hwnd_info()

        def z_order():
            result = []
            hwnd = user32.GetTopWindow(None)
            while hwnd:
                if user32.IsWindowVisible(hwnd):
                    result.append(hwnd)
                hwnd = user32.GetWindow(hwnd, 2)  # GW_HWNDNEXT
            return result

        order = z_order()
        self.assertIn(info["parent"], order, "окно оверлея не в z-порядке")
        z_index = order.index(info["parent"])
        self.assertLess(z_index, 8, "оверлей должен быть в верхней части z-порядка")

        rect = wt.RECT()
        user32.GetWindowRect(wt.HWND(info["parent"]), ctypes.byref(rect))
        center = wt.POINT((rect.left + rect.right) // 2, (rect.top + rect.bottom) // 2)
        hit = user32.WindowFromPoint(center)
        # Клики должны проходить сквозь оверлей к окну под ним.
        self.assertNotEqual(hit, info["parent"], "клик перехватывается оверлеем")
        self.assertNotEqual(hit, info["hwnd"], "клик перехватывается оверлеем")

    def test_status_card_and_toggle(self):
        overlay = self._start(overlay_duration=30)
        overlay.show_status("Пауза", "info", duration=0)
        info = overlay.debug_hwnd_info()
        self.assertTrue(info["visible"])
        self.assertIn("Пауза", info["last_text"])
        overlay.toggle_visible()
        self.assertFalse(overlay.debug_hwnd_info()["visible"])
        overlay.toggle_visible()
        self.assertTrue(overlay.debug_hwnd_info()["visible"])

    def test_invalid_settings_fall_back_to_defaults(self):
        overlay = self._start(
            overlay_position="на луне",
            overlay_accent="радуга",
            overlay_opacity=42,
            overlay_font_size=-5,
            overlay_duration=0,
        )
        info = overlay.debug_hwnd_info()
        self.assertEqual(info["position"], "bottom-center")
        self.assertLessEqual(info["opacity"], 1.0)
        self.assertGreaterEqual(info["opacity"], 0.3)

    def test_stop_is_idempotent(self):
        overlay = self._start()
        overlay.show_translation("a", "б")
        overlay.stop()
        self.assertFalse(overlay.is_running)
        overlay.stop()  # повторная остановка не должна падать
        self.assertFalse(overlay.is_running)

    def test_region_position_matches_selected_area_and_persists(self):
        """«Поверх текста игры»: окно = выбранной области, перевод не гаснет."""
        import ctypes
        import ctypes.wintypes as wt

        user32 = ctypes.windll.user32
        region = [100, 200, 800, 300]
        overlay = self._start(
            overlay_position="region", hook_screen_region=region,
            overlay_duration=2.0, overlay_font_size=14,
            overlay_show_source=True,
        )
        overlay.show_translation(
            "Ryoshu: The payment is complete... we can proceed to the ninth district.",
            "Рёсю: Оплата завершена... теперь мы можем пройти в девятый район города.",
        )
        time.sleep(0.5)
        info = overlay.debug_hwnd_info()
        self.assertTrue(info["region_mode"], "режим поверх текста не включился")
        self.assertEqual(info["auto_hide_ms"], 0, "перевод поверх текста не должен гаснуть")
        self.assertEqual(
            info["font_size"], 14,
            "размер текста должен браться из настройки, а не из авторазмера",
        )
        self.assertIsNotNone(info["tk_screen"])
        self.assertIsNotNone(info["physical_screen"])
        fx = info["tk_screen"][0] / info["physical_screen"][0]
        fy = info["tk_screen"][1] / info["physical_screen"][1]
        expected = (
            round(region[0] * fx), round(region[1] * fy),
            round(region[2] * fx), round(region[3] * fy),
        )
        self.assertEqual(info["region_tk"], expected)

        rect = wt.RECT()
        user32.GetWindowRect(wt.HWND(info["parent"]), ctypes.byref(rect))
        self.assertAlmostEqual(rect.left, expected[0], delta=2)
        self.assertAlmostEqual(rect.top, expected[1], delta=2)
        self.assertAlmostEqual(rect.right - rect.left, expected[2], delta=2)
        self.assertAlmostEqual(rect.bottom - rect.top, expected[3], delta=2)
        # Окно действительно накрывает выбранную область в физических пикселях.
        self.assertAlmostEqual(rect.left / fx, region[0], delta=3)
        self.assertAlmostEqual(rect.top / fy, region[1], delta=3)
        self.assertAlmostEqual((rect.right - rect.left) / fx, region[2], delta=3)
        self.assertAlmostEqual((rect.bottom - rect.top) / fy, region[3], delta=3)

        time.sleep(2.2)
        self.assertTrue(
            overlay.debug_hwnd_info()["visible"],
            "перевод поверх текста скрылся по таймеру",
        )

    def test_region_position_without_region_falls_back_to_card(self):
        overlay = self._start(
            overlay_position="region", overlay_duration=30, overlay_font_size=18,
        )
        overlay.show_translation("Hello", "Привет")
        time.sleep(0.4)
        info = overlay.debug_hwnd_info()
        self.assertFalse(info["region_mode"])
        self.assertIsNone(info["region_tk"])
        self.assertGreater(info["card_height"], 0)

    def test_region_font_size_follows_user_setting_live(self):
        """Ползунок «Размер текста» должен менять перевод в режиме поверх текста."""
        overlay = self._start(
            overlay_position="region", hook_screen_region=[100, 100, 1200, 500],
            overlay_duration=30, overlay_font_size=14,
        )
        overlay.show_translation("Hello.", "Привет.")
        time.sleep(0.4)
        info = overlay.debug_hwnd_info()
        self.assertTrue(info["region_mode"])
        self.assertEqual(info["font_size"], 14)
        for size in (30, 40, 18):
            overlay.update_config({"overlay_font_size": size})
            time.sleep(0.4)
            info = overlay.debug_hwnd_info()
            self.assertEqual(
                info["font_size"], size,
                f"размер перевода не изменился на {size}px",
            )

    def test_update_config_switches_to_region_live(self):
        overlay = self._start(
            overlay_position="bottom-center", overlay_duration=30,
            hook_screen_region=[100, 200, 800, 300],
        )
        overlay.show_translation("Hello", "Привет")
        overlay.update_config({"overlay_position": "region"})
        time.sleep(0.5)
        info = overlay.debug_hwnd_info()
        self.assertTrue(info["region_mode"])
        self.assertEqual(info["auto_hide_ms"], 0)
        self.assertIsNotNone(info["region_tk"])


class RegionGeometryHelperTests(unittest.TestCase):
    """Чистые функции геометрии режима «поверх текста»."""

    def test_physical_region_to_tk(self):
        from brain.overlay import _physical_region_to_tk

        self.assertEqual(
            _physical_region_to_tk((100, 200, 800, 300), (0.8, 0.8)),
            (80, 160, 640, 240),
        )
        self.assertEqual(
            _physical_region_to_tk((98, 966, 2001, 471), (1.0, 1.0)),
            (98, 966, 2001, 471),
        )
        self.assertEqual(
            _physical_region_to_tk((-100, 50, 400, 200), (0.8, 0.8)),
            (-80, 40, 320, 160),
        )

    def test_normalize_region(self):
        from brain.overlay import _normalize_region

        self.assertEqual(_normalize_region([1, 2, 300, 100]), (1, 2, 300, 100))
        for bad in (
            None, "x", [1, 2, 3], [1, 2, 10, 40], [1, 2, 300, 0],
            [True, 2, 300, 100], [1, 2, "x", 100], [1, 2, 99999, 100],
        ):
            self.assertIsNone(_normalize_region(bad), bad)


@unittest.skipUnless(WINDOWS, "оверлей использует Win32 API")
@unittest.skipUnless(_have_tk(), "нет графической сессии для tkinter")
class OverlayTestModeTests(unittest.TestCase):
    def test_overlay_test_cli_exits_zero(self):
        tmp = tempfile.mkdtemp(prefix="gadget_cli_")
        env = dict(os.environ)
        env["GADGET_DATA_DIR"] = tmp
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "main.py"),
             "--overlay-test", "--seconds", "1"],
            cwd=ROOT, env=env, capture_output=True, text=True, timeout=120,
        )
        self.assertEqual(result.returncode, 0, result.stderr[-2000:])
        self.assertTrue(
            os.path.exists(os.path.join(tmp, "gadget.log")),
            "журнал должен создаваться в папке данных",
        )
        with open(os.path.join(tmp, "gadget.log"), "r", encoding="utf-8") as f:
            log_text = f.read()
        from brain.version import __version__

        self.assertIn(__version__, log_text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
