# tests/test_hook_integration.py
"""Интеграция hook-режима с main.py, промптом перевода и лаунчером-API.

Проверяем без реальной сети/OCR/игры:
  * событие хука с говорящим попадает в translate(..., speaker=...) и оверлей;
  * hook-цикл забирает событие у менеджера и корректно завершается;
  * _run_translator выбирает hook- или screenshot-цикл по настройке;
  * _build_translation_prompt учитывает переданное имя говорящего.
"""

import argparse
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import main as main_module  # noqa: E402
from brain.hooks.base import SOURCE_RENPY, TextEvent  # noqa: E402


class FakeOverlay:
    def __init__(self):
        self.statuses = []
        self.translations = []

    def show_status(self, text, kind="info", duration=None):
        self.statuses.append((text, kind, duration))

    def show_translation(self, source, translation):
        self.translations.append((source, translation))

    def update_config(self, settings):
        pass

    def stop(self):
        pass


class FakeManager:
    def __init__(self, events=None):
        self.events = list(events or [])
        self.resets = 0
        self.stopped = 0

    def poll(self, timeout=0.0):
        if self.events:
            return self.events.pop(0)
        return None

    def reset(self):
        self.resets += 1

    def stop(self):
        self.stopped += 1


class FakeRuntime:
    def __init__(self, manager, labels=("Ren'Py-хук",), errors=()):
        self.manager = manager
        self.source_labels = list(labels)
        self.errors = list(errors)
        self.closed = False

    def close(self):
        self.closed = True


class HookEventProcessingTests(unittest.TestCase):
    def setUp(self):
        self._old_overlay = main_module._overlay
        self._old_last = main_module._LAST_TRANSLATION
        self.overlay = FakeOverlay()
        main_module._overlay = self.overlay

    def tearDown(self):
        main_module._overlay = self._old_overlay
        main_module._LAST_TRANSLATION = self._old_last

    def test_event_with_speaker_is_translated_with_speaker(self):
        calls = []

        def translate(text, speaker=None, prompt_mode=None):
            calls.append((text, speaker, prompt_mode))
            return "Привет"

        analyzed = []
        event = TextEvent(text="Hello there", speaker="Bree", source=SOURCE_RENPY)
        ok = main_module._process_hook_event(event, translate, analyzed.append)

        self.assertTrue(ok)
        self.assertEqual(
            calls, [("Bree: Hello there", "Bree", "exact")]
        )
        self.assertEqual(analyzed, ["Bree: Hello there"])
        self.assertEqual(self.overlay.translations, [("Bree: Hello there", "Привет")])
        self.assertEqual(
            main_module._LAST_TRANSLATION, ("Bree: Hello there", "Привет")
        )
        # Сначала «думает», затем карточка перевода.
        self.assertEqual(self.overlay.statuses[0][0], "Нейросеть думает...")

    def test_event_without_speaker_uses_plain_call(self):
        calls = []

        def translate(*args, **kwargs):
            calls.append((args, kwargs))
            return "Перевод"

        event = TextEvent(text="Hello", source=SOURCE_RENPY)
        self.assertTrue(main_module._process_hook_event(event, translate, lambda _t: None))
        self.assertEqual(calls, [(("Hello",), {"prompt_mode": "exact"})])

    def test_empty_event_is_ignored(self):
        translate = mock.Mock(return_value="x")
        self.assertFalse(
            main_module._process_hook_event(
                TextEvent(text="", speaker="", source=SOURCE_RENPY),
                translate,
                lambda _t: None,
            )
        )
        translate.assert_not_called()

    def test_image_capture_processes_ocr_text(self):
        calls = []

        class FakeOCR:
            def extract_text(self, image):
                return "OCR line"

        def translate(text, speaker=None):
            calls.append((text, speaker))
            return "Перевод"

        analyzed = []
        self.assertTrue(
            main_module._process_image_capture(
                object(), FakeOCR(), translate, analyzed.append
            )
        )
        self.assertEqual(calls, [("OCR line", None)])
        self.assertEqual(analyzed, ["OCR line"])
        self.assertEqual(self.overlay.translations, [("OCR line", "Перевод")])

    def test_image_capture_empty_ocr(self):
        class FakeOCR:
            def extract_text(self, image):
                return ""

        translate = mock.Mock(return_value="x")
        self.assertFalse(
            main_module._process_image_capture(
                object(), FakeOCR(), translate, lambda _t: None
            )
        )
        translate.assert_not_called()


class HookLoopTests(unittest.TestCase):
    def setUp(self):
        self._old_overlay = main_module._overlay
        self._old_last = main_module._LAST_TRANSLATION
        self._old_stop = main_module._stop_event
        self._old_pause = main_module._pause_toggle
        self._old_clear = main_module._clear_request
        self.overlay = FakeOverlay()
        main_module._overlay = self.overlay
        main_module._stop_event = main_module.threading.Event()
        main_module._pause_toggle = main_module.threading.Event()
        main_module._clear_request = main_module.threading.Event()

    def tearDown(self):
        main_module._overlay = self._old_overlay
        main_module._LAST_TRANSLATION = self._old_last
        main_module._stop_event = self._old_stop
        main_module._pause_toggle = self._old_pause
        main_module._clear_request = self._old_clear

    def test_hook_loop_processes_event_and_closes_runtime(self):
        event = TextEvent(text="Hello", speaker="Bree", source=SOURCE_RENPY)
        manager = FakeManager(events=[event])
        runtime = FakeRuntime(manager)

        calls = []

        def translate(text, speaker=None, prompt_mode=None):
            calls.append((text, speaker, prompt_mode))
            # После первого перевода останавливаем цикл, чтобы не ждать вечно.
            main_module._stop_event.set()
            return "Привет"

        with mock.patch.object(
            main_module, "_run_hook_sources", return_value=runtime
        ), mock.patch.object(main_module, "_sync_overlay_settings"), \
                mock.patch.object(main_module, "_is_elevated", return_value=False), \
                mock.patch.object(main_module, "_is_windows", return_value=False):
            main_module._hook_capture_loop(
                object(), translate, lambda _t: None, lambda: None, {}
            )

        self.assertEqual(calls, [("Bree: Hello", "Bree", "exact")])
        self.assertTrue(runtime.closed)

    def test_hook_loop_without_sources_still_runs_fallback(self):
        manager = FakeManager()
        runtime = FakeRuntime(manager, labels=(), errors=())
        main_module._stop_event.set()  # сразу выходим после стартовой карточки
        with mock.patch.object(
            main_module, "_run_hook_sources", return_value=runtime
        ), mock.patch.object(main_module, "_sync_overlay_settings"), \
                mock.patch.object(main_module, "_is_elevated", return_value=False), \
                mock.patch.object(main_module, "_is_windows", return_value=False):
            main_module._hook_capture_loop(
                object(), lambda text, speaker=None: "x", lambda _t: None, lambda: None, {}
            )
        self.assertTrue(runtime.closed)
        self.assertTrue(
            any("источники не настроены" in text for text, _kind, _dur in self.overlay.statuses)
        )

    def test_run_hook_sources_returns_none_on_build_error(self):
        with mock.patch.object(
            main_module, "build_hook_manager", side_effect=RuntimeError("boom")
        ):
            self.assertIsNone(main_module._run_hook_sources({}, None))

    def _run_clipboard_image(self, sequences):
        """Один прогон hook-цикла с подменёнными часами/буфером."""
        from PIL import Image

        seen = {"grab": 0, "process": 0}
        image = Image.new("RGB", (2, 2), "white")

        class FakeUser32:
            def __init__(self):
                self.values = list(sequences)
                self.index = 0

            def GetClipboardSequenceNumber(self):
                value = self.values[min(self.index, len(self.values) - 1)]
                self.index += 1
                return value

        class StopManager(FakeManager):
            def __init__(self, stop_after):
                super().__init__()
                self.polls = 0
                self.stop_after = stop_after

            def poll(self, timeout=0.0):
                self.polls += 1
                if self.polls >= self.stop_after:
                    main_module._stop_event.set()
                return None

        def fake_grab():
            seen["grab"] += 1
            return image

        def fake_process(*args, **kwargs):
            seen["process"] += 1
            return True

        runtime = FakeRuntime(StopManager(3), labels=(), errors=())
        with mock.patch.object(
            main_module, "_run_hook_sources", return_value=runtime
        ), mock.patch.object(main_module, "_sync_overlay_settings"), \
                mock.patch.object(main_module, "_is_elevated", return_value=False), \
                mock.patch.object(main_module, "_is_windows", return_value=True), \
                mock.patch.object(
                    main_module.ctypes.windll, "user32", FakeUser32()
                ), \
                mock.patch.object(
                    main_module.ImageGrab, "grabclipboard", side_effect=fake_grab
                ), mock.patch.object(
                    main_module, "_process_image_capture",
                    side_effect=fake_process,
                ):
            main_module._hook_capture_loop(
                object(), lambda text, speaker=None: "x",
                lambda _t: None, lambda: None, {},
            )
        return seen

    def test_stale_clipboard_image_is_ignored_on_start(self):
        """Скриншот, лежавший в буфере до запуска, не переводится."""
        seen = self._run_clipboard_image([100, 100, 100, 100])
        self.assertEqual(seen["grab"], 0)
        self.assertEqual(seen["process"], 0)

    def test_new_clipboard_image_after_start_is_processed(self):
        """Новая картинка (Win+Shift+S/копия) после запуска — обрабатывается."""
        seen = self._run_clipboard_image([100, 100, 101, 101])
        self.assertEqual(seen["grab"], 1)
        self.assertEqual(seen["process"], 1)

    def test_capture_loop_ignores_stale_clipboard_image_on_start(self):
        class FakeUser32:
            def GetClipboardSequenceNumber(self):
                return 100

        with mock.patch.object(
            main_module, "_sync_overlay_settings"
        ), mock.patch.object(main_module, "_is_windows", return_value=True), \
                mock.patch.object(
                    main_module.ctypes.windll, "user32", FakeUser32()
                ), \
                mock.patch.object(
                    main_module.ImageGrab, "grabclipboard"
                ) as grab, \
                mock.patch.object(
                    main_module.time, "sleep",
                    side_effect=lambda _s: main_module._stop_event.set(),
                ):
            main_module._capture_loop(
                object(), lambda *a, **k: "x", lambda _t: None, lambda: None
            )
        grab.assert_not_called()


class RunTranslatorDispatchTests(unittest.TestCase):
    """_run_translator должен выбирать hook-цикл или классический Win+Shift+S."""

    def _run(self, capture_mode):
        args = argparse.Namespace(no_overlay=True, seconds=4.0)
        settings = {
            "capture_mode": capture_mode,
            "log_level": "INFO",
            "overlay_enabled": False,
            "provider": "ollama",
        }
        fake_translate = mock.Mock(return_value="ok")
        fake_translate.close = mock.Mock()
        fake_hotkeys = mock.Mock()
        fake_hotkeys.start.return_value = "win32"
        with mock.patch.object(main_module, "load_settings", return_value=settings), \
                mock.patch.object(main_module, "ensure_data_dir"), \
                mock.patch.object(main_module, "data_location_hint", return_value="tmp"), \
                mock.patch.object(main_module, "_guard_std_streams"), \
                mock.patch.object(main_module, "_enable_dpi_awareness"), \
                mock.patch.object(main_module, "setup_logging"), \
                mock.patch.object(main_module, "_acquire_single_instance", return_value=True), \
                mock.patch.object(main_module, "_release_mutex"), \
                mock.patch.object(main_module, "_is_elevated", return_value=False), \
                mock.patch.object(main_module, "_migrate_character_cards"), \
                mock.patch.object(main_module, "_create_ocr", return_value=object()), \
                mock.patch.object(main_module, "HotkeyManager", return_value=fake_hotkeys), \
                mock.patch.object(
                    main_module, "_translator_with_provider", return_value=fake_translate
                ), \
                mock.patch.object(main_module, "_hook_capture_loop") as hook_loop, \
                mock.patch.object(main_module, "_capture_loop") as shot_loop, \
                mock.patch.object(main_module.threading, "Event", side_effect=lambda: mock.Mock()):
            code = main_module._run_translator(args)
        self.assertEqual(code, 0)
        return hook_loop, shot_loop

    def test_hook_mode_uses_hook_loop(self):
        hook_loop, shot_loop = self._run("hook")
        hook_loop.assert_called_once()
        shot_loop.assert_not_called()

    def test_screenshot_mode_uses_classic_loop(self):
        hook_loop, shot_loop = self._run("screenshot")
        shot_loop.assert_called_once()
        hook_loop.assert_not_called()


class RunHookSourcesTests(unittest.TestCase):
    """Авто-OCR должен получать способ узнать прямоугольник карточки перевода."""

    def test_overlay_get_bounds_is_forwarded(self):
        bounds = lambda: (10, 20, 300, 100)  # noqa: E731
        overlay = mock.Mock()
        overlay.get_bounds = bounds
        runtime = mock.Mock()
        runtime.start.return_value = []
        with mock.patch.object(main_module, "_overlay", overlay), \
                mock.patch.object(
                    main_module, "build_hook_manager", return_value=runtime
                ) as builder:
            self.assertIs(main_module._run_hook_sources({}, object()), runtime)
        self.assertIs(builder.call_args.kwargs["overlay_bounds"], bounds)
        runtime.start.assert_called_once()

    def test_no_overlay_passes_none(self):
        runtime = mock.Mock()
        runtime.start.return_value = []
        with mock.patch.object(main_module, "_overlay", None), \
                mock.patch.object(
                    main_module, "build_hook_manager", return_value=runtime
                ) as builder:
            main_module._run_hook_sources({}, object())
        self.assertIsNone(builder.call_args.kwargs["overlay_bounds"])


class TranslatorSpeakerPassthroughTests(unittest.TestCase):
    def setUp(self):
        self.settings = {
            "provider": "ollama",
            "ollama_model": "translategemma:4b",
            "deepseek_model": "deepseek-chat",
            "api_key": "",
        }

    def test_speaker_is_forwarded_with_provider(self):
        provider = mock.Mock()
        translate = mock.Mock(return_value="ok")
        with mock.patch.object(main_module, "make_provider", return_value=provider), \
                mock.patch.object(
                    main_module, "load_settings", return_value=dict(self.settings)
                ):
            wrapped = main_module._translator_with_provider(translate, self.settings)
            wrapped("Hello", speaker="Bree")
        translate.assert_called_once_with("Hello", provider=provider, speaker="Bree")

    def test_no_speaker_keeps_old_call_shape(self):
        provider = mock.Mock()
        translate = mock.Mock(return_value="ok")
        with mock.patch.object(main_module, "make_provider", return_value=provider), \
                mock.patch.object(
                    main_module, "load_settings", return_value=dict(self.settings)
                ):
            wrapped = main_module._translator_with_provider(translate, self.settings)
            wrapped("Hello")
        translate.assert_called_once_with("Hello", provider=provider)

    def test_speaker_without_provider_falls_back(self):
        translate = mock.Mock(return_value="[Ошибка: нет ключа]")
        with mock.patch.object(
            main_module, "make_provider", side_effect=PermissionError("нет ключа")
        ), mock.patch.object(
            main_module, "load_settings", return_value=dict(self.settings)
        ):
            wrapped = main_module._translator_with_provider(translate, self.settings)
            wrapped("Hello", speaker="Bree")
        translate.assert_called_once_with("Hello", speaker="Bree")


class TranslationPromptSpeakerTests(unittest.TestCase):
    """Промпт использует имя говорящего из хука, даже если в тексте его нет."""

    def setUp(self):
        import tempfile
        import shutil
        from brain import paths as paths_mod
        from brain import settings as settings_mod

        self.tmp = tempfile.mkdtemp(prefix="gadget_hook_test_")
        self._old_env = os.environ.get("GADGET_DATA_DIR")
        os.environ["GADGET_DATA_DIR"] = self.tmp
        paths_mod.resolve_data_dir(force=True)
        settings_mod.load_settings()  # создаёт data/ при необходимости
        self.addCleanup(self._cleanup, paths_mod, settings_mod)

    def _cleanup(self, paths_mod, settings_mod):
        import shutil

        if self._old_env is None:
            os.environ.pop("GADGET_DATA_DIR", None)
        else:
            os.environ["GADGET_DATA_DIR"] = self._old_env
        paths_mod.resolve_data_dir(force=True)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_explicit_speaker_adds_speaker_card(self):
        from brain import llm_engine as llm
        from brain.memory_engine import save_character

        save_character(
            "Bree",
            card={
                "gender": "female", "pronouns": "she/her", "address": "ty",
                "manner": "весёлая", "description": "Соседка по квартире.",
            },
        )
        with mock.patch.object(llm, "_get_web_context", return_value=""):
            _, user = llm._build_translation_prompt("Hello there", speaker="Bree")
        self.assertIn("Говорящий: Bree", user)
        self.assertIn("Пол: female", user)
        self.assertIn("весёлая", user)

    def test_explicit_speaker_overrides_prefix_detection(self):
        from brain import llm_engine as llm

        with mock.patch.object(llm, "_get_web_context", return_value=""):
            _, user = llm._build_translation_prompt("Me: Hello", speaker="Bree")
        self.assertIn("Говорящий: Bree", user)

    def test_fallback_to_prefix_without_speaker(self):
        from brain import llm_engine as llm
        from brain.memory_engine import save_character

        save_character(
            "Alice",
            card={
                "gender": "female", "pronouns": "she/her", "address": "ty",
                "manner": "", "description": "Хранительница маяка.",
            },
        )
        with mock.patch.object(llm, "_get_web_context", return_value=""):
            _, user = llm._build_translation_prompt("Alice: Hello")
        self.assertIn("Говорящий: Alice", user)


class SelectRegionCliTests(unittest.TestCase):
    def test_select_region_flag_is_parsed(self):
        args = main_module._build_arg_parser().parse_args(
            ["--select-region", "C:\\tmp\\out.json"]
        )
        self.assertEqual(args.select_region, "C:\\tmp\\out.json")

    def test_main_dispatches_select_region(self):
        with mock.patch.object(
            main_module, "_run_select_region", return_value=0
        ) as runner:
            self.assertEqual(main_module.main(["--select-region", "out.json"]), 0)
        runner.assert_called_once_with("out.json")

    def test_run_select_region_uses_module(self):
        fake_module = mock.Mock()
        fake_module.select_region = mock.Mock(return_value=0)
        with mock.patch.dict(sys.modules, {"brain.hooks.region_select": fake_module}), \
                mock.patch.object(main_module, "_guard_std_streams"), \
                mock.patch.object(main_module, "_enable_dpi_awareness"):
            code = main_module._run_select_region("out.json")
        self.assertEqual(code, 0)
        fake_module.select_region.assert_called_once_with("out.json")


if __name__ == "__main__":
    unittest.main()
