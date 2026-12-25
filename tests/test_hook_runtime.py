# tests/test_hook_runtime.py
"""Тесты сборки hook-источников по настройкам (brain/hooks/runtime.py)."""

import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from brain.hooks import runtime as runtime_mod  # noqa: E402
from brain.hooks import screen as screen_mod  # noqa: E402
from brain.hooks.base import SOURCE_CLIPBOARD, SOURCE_RENPY, SOURCE_SCREEN  # noqa: E402


class FakeClipboard:
    source = SOURCE_CLIPBOARD

    def __init__(self, target_process=""):
        self.target_process = target_process
        self.started = False
        self.stopped = False

    def start(self):
        self.started = True
        return True

    def stop(self):
        self.stopped = True

    def poll(self, timeout=0.0):
        return []

    def reset(self):
        pass


class FakeScreen:
    source = SOURCE_SCREEN

    def __init__(
        self, region, ocr, interval=0.7, mask_provider=None,
        region_provider=None, visibility_check=None,
    ):
        self.region = region
        self.ocr = ocr
        self.interval = interval
        self.mask_provider = mask_provider
        self.region_provider = region_provider
        self.visibility_check = visibility_check

    def start(self):
        return True

    def stop(self):
        pass

    def poll(self, timeout=0.0):
        return []

    def reset(self):
        pass


class FakeServer:
    source = SOURCE_RENPY

    def __init__(self, token, port):
        self.token = token
        self.port = port

    def start(self):
        return True

    def stop(self):
        pass

    def poll(self, timeout=0.0):
        return []

    def reset(self):
        pass


class FailingSource(FakeClipboard):
    def start(self):
        return False


def _normalizer(region):
    if isinstance(region, (list, tuple)) and len(region) == 4:
        return tuple(region)
    return None


class RuntimeBuildTests(unittest.TestCase):
    def _build(self, settings, state=None, ocr=object(), **kwargs):
        return runtime_mod.build_hook_manager(
            settings,
            ocr=ocr,
            load_state=kwargs.pop("load_state", lambda: state),
            server_cls=kwargs.pop("server_cls", FakeServer),
            clipboard_cls=kwargs.pop("clipboard_cls", FakeClipboard),
            screen_cls=kwargs.pop("screen_cls", FakeScreen),
            region_normalizer=kwargs.pop("region_normalizer", _normalizer),
            window_rects_finder=kwargs.pop("window_rects_finder", lambda exes: []),
            textractor_cls=kwargs.pop("textractor_cls", None),
        )

    def test_is_hook_mode(self):
        self.assertTrue(runtime_mod.is_hook_mode({}))
        self.assertTrue(runtime_mod.is_hook_mode({"capture_mode": "hook"}))
        self.assertFalse(runtime_mod.is_hook_mode({"capture_mode": "screenshot"}))
        self.assertTrue(runtime_mod.is_hook_mode({"capture_mode": "unknown"}))

    def test_describe_sources(self):
        self.assertEqual(runtime_mod.describe_sources([]), "нет")
        self.assertEqual(runtime_mod.describe_sources(["a", "", None, "b"]), "a, b")

    def test_no_settings_means_no_sources(self):
        runtime = self._build({})
        self.assertEqual(runtime.manager.sources, [])
        self.assertEqual(runtime.source_labels, [])
        self.assertEqual(runtime.errors, [])

    def test_state_without_hook_enabled_ignores_renpy(self):
        state = {
            "token": "secret",
            "port": 5000,
            "installations": [{"exe_name": "AQUA.exe"}],
        }
        runtime = self._build({"hook_renpy_enabled": False}, state=state)
        self.assertEqual(runtime.manager.sources, [])
        self.assertEqual(runtime.source_labels, [])

    def test_all_sources_are_built_in_priority_order(self):
        state = {
            "token": "secret",
            "port": 5000,
            "installations": [{"exe_name": "AQUA.exe"}],
        }
        settings = {
            "hook_clipboard_enabled": True,
            "hook_screen_enabled": True,
            "hook_screen_region": [10, 20, 300, 120],
            "hook_renpy_enabled": True,
        }
        runtime = self._build(settings, state=state)
        sources = runtime.manager.sources
        self.assertEqual(len(sources), 3)
        self.assertIsInstance(sources[0], FakeClipboard)
        self.assertIsInstance(sources[1], FakeScreen)
        self.assertIsInstance(sources[2], FakeServer)
        self.assertEqual(
            [source.source for source in sources],
            [SOURCE_CLIPBOARD, SOURCE_SCREEN, SOURCE_RENPY],
        )
        self.assertEqual(
            runtime.source_labels, ["буфер обмена", "авто-OCR области", "Ren'Py-хук"]
        )
        # Цель буфера берётся из установленной игры, если не задана в настройках.
        self.assertEqual(sources[0].target_process, "AQUA.exe")
        self.assertEqual(sources[1].region, (10, 20, 300, 120))
        self.assertEqual(sources[2].token, "secret")
        self.assertEqual(sources[2].port, 5000)

    def test_explicit_clipboard_target_wins(self):
        state = {
            "token": "secret",
            "port": 5000,
            "installations": [{"exe_name": "AQUA.exe"}],
        }
        settings = {
            "hook_clipboard_enabled": True,
            "hook_clipboard_process": "MyGame.exe",
            "hook_renpy_enabled": False,
        }
        runtime = self._build(settings, state=state)
        self.assertEqual(runtime.manager.sources[0].target_process, "MyGame.exe")

    def test_screen_without_region_reports_error(self):
        settings = {"hook_screen_enabled": True, "hook_screen_region": None}
        runtime = self._build(settings)
        self.assertEqual(runtime.manager.sources, [])
        self.assertTrue(any("область" in err for err in runtime.errors))

    def test_screen_region_is_clipped_to_game_window(self):
        state = {
            "token": "secret",
            "port": 5000,
            "installations": [{"exe_name": "AQUA.exe"}],
        }
        settings = {
            "hook_screen_enabled": True,
            "hook_screen_region": [98, 966, 2001, 471],
            "hook_renpy_enabled": False,
        }
        runtime = self._build(
            settings, state=state,
            window_rects_finder=lambda exes: [(0, 0, 2560, 1351)],
        )
        self.assertEqual(len(runtime.manager.sources), 1)
        self.assertEqual(
            runtime.manager.sources[0].region, (98, 966, 2001, 385)
        )

    def test_screen_region_outside_game_window_stays_enabled(self):
        state = {
            "token": "secret",
            "port": 5000,
            "installations": [{"exe_name": "AQUA.exe"}],
        }
        settings = {
            "hook_screen_enabled": True,
            "hook_screen_region": [100, 1400, 500, 30],
            "hook_renpy_enabled": False,
        }
        windows = {"rect": (0, 0, 2560, 1351)}
        runtime = self._build(
            settings, state=state,
            window_rects_finder=lambda exes: [windows["rect"]],
        )
        # Окно игры найдено, но область вне него: источник не выключается и не
        # попадает в ошибки — OCR сам подхватит окно, когда оно переедет.
        self.assertEqual(len(runtime.manager.sources), 1)
        self.assertEqual(runtime.errors, [])
        screen = runtime.manager.sources[0]
        self.assertEqual(screen.region, (100, 1400, 500, 30))
        provider = screen.region_provider
        self.assertIsNotNone(provider)
        self.assertIsNotNone(screen.visibility_check)
        # Пока окно вне области — provider возвращает None: кадры пропускаются.
        self.assertIsNone(provider())
        # Окно переехало/растянулось на область — provider отдаёт пересечение.
        windows["rect"] = (0, 0, 2560, 1420)
        self.assertEqual(provider(), (100, 1400, 500, 20))

    def test_screen_region_not_clipped_when_game_not_found(self):
        state = {
            "token": "secret",
            "port": 5000,
            "installations": [{"exe_name": "AQUA.exe"}],
        }
        settings = {
            "hook_screen_enabled": True,
            "hook_screen_region": [100, 100, 800, 300],
            "hook_renpy_enabled": False,
        }
        runtime = self._build(
            settings, state=state, window_rects_finder=lambda exes: []
        )
        self.assertEqual(runtime.manager.sources[0].region, (100, 100, 800, 300))

    def test_region_provider_follows_game_window_after_launch(self):
        state = {
            "token": "secret",
            "port": 5000,
            "installations": [{"exe_name": "AQUA.exe"}],
        }
        settings = {
            "hook_screen_enabled": True,
            "hook_screen_region": [900, 600, 800, 300],
            "hook_renpy_enabled": False,
        }
        calls = {"n": 0}

        def finder(exes):
            # На старте переводчика игра ещё не запущена; потом окно появилось.
            return [] if calls["n"] == 0 else [(0, 0, 1000, 700)]

        runtime = self._build(
            settings, state=state, window_rects_finder=finder,
        )
        screen = runtime.manager.sources[0]
        provider = screen.region_provider
        self.assertIsNotNone(provider)
        self.assertIsNotNone(screen.visibility_check)
        self.assertEqual(provider(), (900, 600, 800, 300))
        calls["n"] = 1
        self.assertEqual(provider(), (900, 600, 100, 100))

    def test_screen_without_ocr_reports_error(self):
        settings = {"hook_screen_enabled": True, "hook_screen_region": [1, 2, 300, 100]}
        runtime = self._build(settings, ocr=None)
        self.assertEqual(runtime.manager.sources, [])
        self.assertTrue(any("OCR" in err for err in runtime.errors))

    def test_screen_without_known_game_reports_error(self):
        """Без Ren'Py-хука/настройки exe авто-OCR не читает чужие окна."""
        settings = {
            "hook_screen_enabled": True,
            "hook_screen_region": [100, 800, 1000, 300],
        }
        runtime = self._build(settings, state=None)
        self.assertEqual(runtime.manager.sources, [])
        self.assertTrue(
            any(
                "не задана игра" in err and "hook_screen_process" in err
                for err in runtime.errors
            ),
            runtime.errors,
        )
        self.assertEqual(runtime.screen_targets, [])

    def test_configured_screen_process_clips_without_renpy(self):
        """hook_screen_process задаёт игру, даже если Ren'Py-хук не установлен."""
        settings = {
            "hook_screen_enabled": True,
            "hook_screen_region": [100, 800, 1000, 300],
            "hook_screen_process": "Game.exe",
        }
        finder_calls = []

        def finder(exes):
            finder_calls.append(list(exes))
            return [(0, 0, 1920, 1000)]

        with mock.patch.object(screen_mod, "game_window_visible", return_value=True):
            runtime = self._build(
                settings, state=None, window_rects_finder=finder,
            )
        screen = runtime.manager.sources[0]
        self.assertEqual(runtime.screen_targets, ["Game.exe"])
        self.assertEqual(screen.region_provider(), (100, 800, 1000, 200))
        self.assertTrue(screen.visibility_check())
        self.assertTrue(finder_calls)
        self.assertTrue(all(call == ["Game.exe"] for call in finder_calls))

    def test_textractor_process_is_used_as_screen_target(self):
        settings = {
            "hook_screen_enabled": True,
            "hook_screen_region": [100, 800, 1000, 300],
            "hook_textractor_process": "Game.exe",
        }
        runtime = self._build(
            settings, state=None,
            window_rects_finder=lambda exes: [(0, 0, 1920, 1000)],
        )
        screen = runtime.manager.sources[0]
        self.assertEqual(screen.region_provider(), (100, 800, 1000, 200))

    def test_clipboard_helper_target_is_not_a_game_exe(self):
        """LunaTranslator.exe в clipboard-target — не игра и не цель OCR."""
        settings = {
            "hook_screen_enabled": True,
            "hook_screen_region": [100, 800, 1000, 300],
            "hook_clipboard_process": "LunaTranslator.exe",
        }
        runtime = self._build(settings, state=None)
        self.assertEqual(runtime.manager.sources, [])
        self.assertTrue(
            any("не задана игра" in err for err in runtime.errors)
        )

    def test_known_game_without_window_skips_ocr(self):
        """Ren'Py-хук установлен, но игра не запущена: не читаем рабочий стол."""
        state = {
            "token": "secret",
            "port": 5000,
            "installations": [{"exe_name": "AQUA.exe"}],
        }
        settings = {
            "hook_screen_enabled": True,
            "hook_screen_region": [100, 800, 1000, 300],
            "hook_renpy_enabled": False,
        }
        runtime = self._build(
            settings, state=state, window_rects_finder=lambda exes: []
        )
        screen = runtime.manager.sources[0]
        self.assertEqual(screen.region_provider(), (100, 800, 1000, 300))
        self.assertFalse(
            screen.visibility_check(),
            "без окна игры visibility_check обязан вернуть False",
        )

    def test_renpy_state_without_installations_is_silently_skipped(self):
        runtime = self._build(
            {"hook_renpy_enabled": True}, state={"token": "x", "port": 1, "installations": []}
        )
        self.assertEqual(runtime.manager.sources, [])
        self.assertEqual(runtime.errors, [])

    def test_broken_state_loader_does_not_crash(self):
        def broken():
            raise RuntimeError("bad json")

        runtime = self._build({"hook_clipboard_enabled": True}, load_state=broken)
        self.assertEqual(len(runtime.manager.sources), 1)

    def test_start_failure_is_added_to_errors(self):
        runtime = self._build(
            {"hook_clipboard_enabled": True},
            clipboard_cls=FailingSource,
        )
        errors = runtime.start()
        self.assertTrue(any("не запустился" in err for err in errors))
        runtime.close()

    def test_start_success_and_close(self):
        runtime = self._build({"hook_clipboard_enabled": True})
        source = runtime.manager.sources[0]
        self.assertEqual(runtime.start(), [])
        self.assertTrue(source.started)
        runtime.close()
        self.assertTrue(source.stopped)
        self.assertFalse(runtime.manager.running)


class FakeTextractor:
    source = "textractor"

    def __init__(self, exe_path, pid=0, process_name="", hook=""):
        self.exe_path = exe_path
        self.pid = pid
        self.process_name = process_name
        self.hook = hook

    def start(self):
        return True

    def stop(self):
        pass

    def poll(self, timeout=0.0):
        return []

    def reset(self):
        pass


class TextractorRuntimeTests(unittest.TestCase):
    """Сборка источника TextractorCLI (v1.7.0)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="gadget_textractor_")
        self.exe = os.path.join(self.tmp.name, "TextractorCLI.exe")
        with open(self.exe, "wb") as handle:
            handle.write(b"MZ")

    def tearDown(self):
        self.tmp.cleanup()

    def _build(self, settings, **kwargs):
        return runtime_mod.build_hook_manager(
            settings,
            ocr=object(),
            load_state=lambda: None,
            server_cls=FakeServer,
            clipboard_cls=FakeClipboard,
            screen_cls=FakeScreen,
            region_normalizer=_normalizer,
            window_rects_finder=lambda exes: [],
            textractor_cls=kwargs.pop("textractor_cls", FakeTextractor),
        )

    def test_source_built_with_exe_process_and_hook(self):
        runtime = self._build({
            "hook_textractor_enabled": True,
            "hook_textractor_path": self.exe,
            "hook_textractor_process": "Game.exe",
            "hook_textractor_hook": "HSN-*",
        })
        self.assertEqual(runtime.errors, [])
        self.assertEqual(len(runtime.manager.sources), 1)
        source = runtime.manager.sources[0]
        self.assertIsInstance(source, FakeTextractor)
        self.assertEqual(source.exe_path, self.exe)
        self.assertEqual(source.pid, 0)
        self.assertEqual(source.process_name, "Game.exe")
        self.assertEqual(source.hook, "HSN-*")
        self.assertEqual(runtime.source_labels, ["Textractor"])
        runtime.close()

    def test_explicit_pid_is_passed(self):
        runtime = self._build({
            "hook_textractor_enabled": True,
            "hook_textractor_path": self.exe,
            "hook_textractor_pid": 4321,
            "hook_textractor_process": "Game.exe",
        })
        self.assertEqual(runtime.manager.sources[0].pid, 4321)
        self.assertEqual(runtime.manager.sources[0].process_name, "Game.exe")

    def test_directory_path_is_resolved_to_cli(self):
        runtime = self._build({
            "hook_textractor_enabled": True,
            "hook_textractor_path": self.tmp.name,
            "hook_textractor_process": "Game.exe",
        })
        self.assertEqual(runtime.manager.sources[0].exe_path, self.exe)

    def test_missing_cli_reported_and_no_source(self):
        runtime = self._build({
            "hook_textractor_enabled": True,
            "hook_textractor_path": os.path.join(self.tmp.name, "nope.exe"),
            "hook_textractor_process": "Game.exe",
        })
        self.assertEqual(runtime.manager.sources, [])
        self.assertTrue(any("TextractorCLI.exe не найден" in e for e in runtime.errors))

    def test_missing_process_reported_and_no_source(self):
        runtime = self._build({
            "hook_textractor_enabled": True,
            "hook_textractor_path": self.exe,
        })
        self.assertEqual(runtime.manager.sources, [])
        self.assertTrue(any("не задан процесс" in e for e in runtime.errors))

    def test_library_order_places_textractor_before_renpy(self):
        self.assertLess(
            runtime_mod.DEFAULT_HOOK_SOURCES_ORDER.index("textractor"),
            runtime_mod.DEFAULT_HOOK_SOURCES_ORDER.index("renpy"),
        )

    def test_resolve_textractor_exe_rejects_missing(self):
        missing = os.path.join(self.tmp.name, "missing.exe")
        self.assertEqual(runtime_mod.resolve_textractor_exe(missing), "")


if __name__ == "__main__":
    unittest.main()
