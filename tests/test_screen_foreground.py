# tests/test_screen_foreground.py
"""Авто-OCR без известного exe: цель — активное окно-игра, не лаунчер/браузер."""

import os
import sys
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from brain.hooks import screen as screen_mod  # noqa: E402
from brain.hooks import region_select  # noqa: E402
from brain.hooks.base import SOURCE_SCREEN, TextEvent  # noqa: E402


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
        function = FakeFunction(lambda *args: 0)
        setattr(self, name, function)
        return function


def _libs(exe_path, title="STEINS;GATE", class_name="GameWindow",
          rect=(0, 0, 1920, 1080), hwnd=100, visible=1, iconic=0, pid=200):
    def get_text_length(_hwnd):
        return len(title)

    def get_text(_hwnd, buf, _size):
        buf.value = title
        return len(title)

    def get_class(_hwnd, buf, _size):
        buf.value = class_name
        return len(class_name)

    def get_pid(_hwnd, pid_ref):
        pid_ref._obj.value = pid
        return 1

    def get_rect(_hwnd, rect_ref):
        obj = rect_ref._obj
        obj.left, obj.top = rect[0], rect[1]
        obj.right, obj.bottom = rect[0] + rect[2], rect[1] + rect[3]
        return 1

    def query_name(_handle, _flags, buf, _size_ref):
        buf.value = exe_path
        return 1

    user32 = FakeLibrary({
        "GetForegroundWindow": lambda: hwnd,
        "IsWindowVisible": lambda _hwnd: visible,
        "IsIconic": lambda _hwnd: iconic,
        "GetWindowTextLengthW": get_text_length,
        "GetWindowTextW": get_text,
        "GetClassNameW": get_class,
        "GetWindowThreadProcessId": get_pid,
        "GetWindowRect": get_rect,
    })
    kernel32 = FakeLibrary({
        "OpenProcess": lambda _access, _inherit, _pid: 1 if hwnd else 0,
        "QueryFullProcessImageNameW": query_name,
        "CloseHandle": lambda _handle: 1,
    })
    return user32, kernel32


class ForegroundGameRectTests(unittest.TestCase):
    def _rect(self, exe_path, **kwargs):
        user32, kernel32 = _libs(exe_path, **kwargs)
        return screen_mod.foreground_game_rect(
            user32=user32, kernel32=kernel32
        )

    def test_active_game_window_is_selected(self):
        self.assertEqual(
            self._rect(r"C:\Games\STEINS;GATE\Game.exe"),
            (0, 0, 1920, 1080),
        )

    def test_info_contains_exe_title_and_rect(self):
        user32, kernel32 = _libs(
            r"C:\Games\STEINS;GATE\Game.exe", title="STEINS;GATE"
        )
        info = screen_mod.foreground_game_info(
            user32=user32, kernel32=kernel32
        )
        self.assertEqual(info["exe"], "Game.exe")
        self.assertEqual(info["exe_key"], "game")
        self.assertEqual(info["title"], "STEINS;GATE")
        self.assertEqual(info["rect"], (0, 0, 1920, 1080))

    def test_unknown_novel_exe_is_selected(self):
        self.assertEqual(
            self._rect(r"C:\Games\MyNovel\MyNovel.exe", title="My Novel"),
            (0, 0, 1920, 1080),
        )

    def test_launcher_title_is_never_a_game(self):
        self.assertIsNone(
            self._rect(
                r"C:\Games\GadgetOfTheFuture.exe",
                title="Гаджет Будущего — лаунчер v1.7.0",
            )
        )
        # Даже если exe не наш, заголовок лаунчера/оверлея исключает окно.
        self.assertIsNone(
            self._rect(
                r"C:\Games\Game.exe", title="Гаджет Будущего №9 — оверлей"
            )
        )

    def test_non_game_exes_are_rejected(self):
        for exe in (
            r"C:\Apps\DeepSeek Harness.exe",
            r"C:\Program Files\Waterfox\waterfox.exe",
            r"C:\Windows\explorer.exe",
            r"C:\Program Files\LunaTranslator\LunaTranslator.exe",
            r"C:\Tools\Textractor.exe",
            r"C:\Tools\TextractorCLI.exe",
            r"C:\Windows\System32\ApplicationFrameHost.exe",
        ):
            self.assertIsNone(self._rect(exe), exe)

    def test_own_executable_is_rejected(self):
        self.assertIsNone(self._rect(sys.executable))

    def test_system_window_classes_are_rejected(self):
        for cls in ("Progman", "WorkerW", "Shell_TrayWnd"):
            self.assertIsNone(
                self._rect(r"C:\Games\Game.exe", class_name=cls), cls
            )

    def test_invisible_or_minimized_window_is_rejected(self):
        self.assertIsNone(self._rect(r"C:\Games\Game.exe", visible=0))
        self.assertIsNone(self._rect(r"C:\Games\Game.exe", iconic=1))

    def test_zero_foreground_or_empty_exe_is_rejected(self):
        self.assertIsNone(self._rect(r"C:\Games\Game.exe", hwnd=0))
        self.assertIsNone(self._rect(""))

    def test_exclude_exes_argument(self):
        user32, kernel32 = _libs(r"C:\Games\Game.exe")
        self.assertIsNone(
            screen_mod.foreground_game_rect(
                exclude_exes=["Game.exe"], user32=user32, kernel32=kernel32
            )
        )

    def test_clip_region_to_rect(self):
        self.assertEqual(
            screen_mod.clip_region_to_rect([100, 800, 1000, 300], (0, 0, 1920, 1080)),
            (100, 800, 1000, 280),
        )
        self.assertIsNone(
            screen_mod.clip_region_to_rect([100, 800, 1000, 300], (0, 0, 1920, 700))
        )
        self.assertIsNone(screen_mod.clip_region_to_rect([1, 2, 3], (0, 0, 100, 100)))
        self.assertIsNone(screen_mod.clip_region_to_rect([0, 0, 100, 100], None))


class ForegroundSkipIntegrationTests(unittest.TestCase):
    """ScreenRegionSource: provider/visibility пропускают кадры вне игры."""

    def test_provider_none_skips_without_grab_or_ocr(self):
        class Clock:
            now = 100.0

            def __call__(self):
                return self.now

        class Grabber:
            calls = 0

            def __call__(self, region):
                Grabber.calls += 1
                return "image"

        class OCR:
            calls = 0

            def extract_text(self, image):
                OCR.calls += 1
                return "should not happen"

        class Log:
            def debug(self, *a, **k):
                pass

            def info(self, *a, **k):
                pass

            def warning(self, *a, **k):
                pass

            def error(self, *a, **k):
                pass

        source = screen_mod.ScreenRegionSource(
            (100, 800, 1000, 300), OCR(), interval=0.7, grabber=Grabber(),
            clock=Clock(), log=Log(),
            region_provider=lambda: None,
            visibility_check=lambda: False,
        )
        source.start()
        self.assertEqual(source.poll(), [])
        self.assertEqual(Grabber.calls, 0, "OCR-снимок не должен делаться вне игры")
        self.assertEqual(OCR.calls, 0)


class RegionTargetDetectionTests(unittest.TestCase):
    def test_detect_game_target_returns_info(self):
        info = {"exe": "Game.exe", "title": "STEINS;GATE"}
        with mock.patch.object(
            screen_mod, "foreground_game_info", return_value=info
        ):
            self.assertEqual(
                region_select.detect_game_target(attempts=2, delay=0), info
            )

    def test_detect_game_target_returns_none_for_launcher_or_desktop(self):
        with mock.patch.object(
            screen_mod, "foreground_game_info", return_value=None
        ):
            self.assertIsNone(
                region_select.detect_game_target(attempts=2, delay=0)
            )


if __name__ == "__main__":
    unittest.main()
