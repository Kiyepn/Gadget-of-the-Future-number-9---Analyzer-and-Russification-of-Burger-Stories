# tests/test_review_fixes_170.py
"""Исправления после код-ревью v1.7.0: PROVIDERS, inflight, build, кавычки,
ошибки перевода, merge настроек, web_cache, лор «Я», промпты hook/OCR."""

import json
import os
import re
import shutil
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from brain import llm_engine as llm  # noqa: E402
from brain import paths as paths_mod  # noqa: E402
from brain import settings as settings_mod  # noqa: E402
from brain import web_search as ws  # noqa: E402
from brain.hooks import cleaning  # noqa: E402
from brain.hooks.base import (  # noqa: E402
    KIND_CHOICE,
    SOURCE_CLIPBOARD,
    SOURCE_RENPY,
    SOURCE_SCREEN,
    SOURCE_TEXTTRACTOR,
    TextEvent,
)
from brain.memory_engine import format_characters_for_prompt  # noqa: E402
from brain.text_utils import strip_outer_quotes  # noqa: E402
from brain.translation_result import (  # noqa: E402
    TranslationError,
    is_translation_error,
)


class _TempDataCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="gadget_review_")
        self._old_env = os.environ.get("GADGET_DATA_DIR")
        os.environ["GADGET_DATA_DIR"] = self.tmp
        paths_mod.resolve_data_dir(force=True)

    def tearDown(self):
        if self._old_env is None:
            os.environ.pop("GADGET_DATA_DIR", None)
        else:
            os.environ["GADGET_DATA_DIR"] = self._old_env
        paths_mod.resolve_data_dir(force=True)
        shutil.rmtree(self.tmp, ignore_errors=True)


class OcrProviderCollisionTests(unittest.TestCase):
    """PROVIDERS OCR и PROVIDERS перевода — разные таблицы (реальный баг)."""

    def test_ocr_and_translation_provider_tables_are_separate(self):
        import main as main_module

        self.assertEqual(set(main_module.OCR_PROVIDERS), {"windows", "easyocr"})
        self.assertIn("ollama", main_module.PROVIDERS)
        self.assertIn("deepseek", main_module.PROVIDERS)
        self.assertNotIn("windows", main_module.PROVIDERS)
        self.assertNotIn("ollama", main_module.OCR_PROVIDERS)

    def test_easyocr_is_not_treated_as_unknown(self):
        import main as main_module

        sentinel = object()
        with mock.patch.object(
            main_module, "_finish_easyocr", return_value=sentinel
        ) as finish, mock.patch.object(main_module.log, "warning") as warn:
            result = main_module._create_ocr({"ocr_provider": "easyocr"})
        self.assertIs(result, sentinel)
        finish.assert_called_once()
        for call in warn.call_args_list:
            self.assertNotIn("Неизвестный провайдер OCR", str(call))

    def test_windows_is_not_treated_as_unknown(self):
        import main as main_module

        ocr = SimpleNamespace(language_tag="en-US", backend_name="winrt")
        with mock.patch.object(main_module, "_is_windows", return_value=True), \
                mock.patch.object(
                    main_module, "_create_windows_ocr", return_value=ocr
                ) as create, \
                mock.patch.object(main_module.log, "warning") as warn:
            self.assertIs(
                main_module._create_ocr({"ocr_provider": "windows"}), ocr
            )
        create.assert_called_once()
        warn.assert_not_called()

    def test_unknown_ocr_provider_still_warns_and_falls_back(self):
        import main as main_module

        ocr = SimpleNamespace(language_tag="en-US", backend_name="winrt")
        with mock.patch.object(main_module, "_is_windows", return_value=True), \
                mock.patch.object(
                    main_module, "_create_windows_ocr", return_value=ocr
                ), mock.patch.object(main_module.log, "warning") as warn:
            self.assertIs(
                main_module._create_ocr({"ocr_provider": "tesseract"}), ocr
            )
        self.assertTrue(
            any("Неизвестный провайдер OCR" in str(c) for c in warn.call_args_list)
        )


class InflightLeakTests(unittest.TestCase):
    """_INFLIGHT_TRANSLATIONS не должен зависать при ошибке make_provider."""

    def setUp(self):
        self._old_inflight = llm._INFLIGHT_TRANSLATIONS
        self._old_activity = llm._LAST_ACTIVITY
        llm._INFLIGHT_TRANSLATIONS = 0
        llm._LAST_ACTIVITY = time.monotonic() - 100.0

    def tearDown(self):
        llm._INFLIGHT_TRANSLATIONS = self._old_inflight
        llm._LAST_ACTIVITY = self._old_activity

    def test_permission_error_during_provider_creation_does_not_leak(self):
        with mock.patch.object(
            llm, "load_settings",
            return_value={
                "provider": "deepseek", "api_key": "",
                "deepseek_model": "deepseek-chat",
            },
        ), mock.patch.object(
            llm, "make_provider", side_effect=PermissionError("нет ключа")
        ):
            result = llm.translate("Hello")
        self.assertTrue(is_translation_error(result))
        self.assertIn("Ошибка", str(result))
        self.assertEqual(llm._INFLIGHT_TRANSLATIONS, 0)
        self.assertGreater(
            llm._seconds_since_activity(), 5.0,
            "счётчик перевода завис — лор ждал бы LORE_IDLE_MAX_WAIT",
        )

    def test_value_error_during_provider_creation_does_not_leak(self):
        with mock.patch.object(
            llm, "load_settings", return_value={"provider": "ollama"}
        ), mock.patch.object(
            llm, "make_provider", side_effect=ValueError("плохие настройки")
        ):
            result = llm.translate("Hello")
        self.assertTrue(is_translation_error(result))
        self.assertEqual(llm._INFLIGHT_TRANSLATIONS, 0)

    def test_exception_in_prompt_builder_releases_slot(self):
        provider = mock.Mock()
        provider.label = "Ollama"
        with mock.patch.object(
            llm, "_build_translation_prompt", side_effect=RuntimeError("boom")
        ):
            with self.assertRaises(RuntimeError):
                llm.translate("Hello", provider=provider)
        self.assertEqual(llm._INFLIGHT_TRANSLATIONS, 0)

    def test_success_releases_slot(self):
        provider = mock.Mock()
        provider.label = "Ollama"
        provider.generate.return_value = "Привет"
        with mock.patch.object(
            llm, "_build_translation_prompt", return_value=("s", "u")
        ), mock.patch.object(llm, "save_memory"):
            self.assertEqual(llm.translate("Hello", provider=provider), "Привет")
        self.assertEqual(llm._INFLIGHT_TRANSLATIONS, 0)


class TranslationErrorSeparationTests(unittest.TestCase):
    def setUp(self):
        import main as main_module

        self.main = main_module
        self._old_overlay = main_module._overlay
        self._old_last = main_module._LAST_TRANSLATION

        test = self

        class Overlay:
            def __init__(self):
                self.statuses = []
                self.translations = []

            def show_status(self, text, kind="info", duration=None):
                self.statuses.append((text, kind, duration))

            def show_translation(self, source, translation, **kwargs):
                test.assertNotEqual(
                    translation, "[Ошибка: нет ключа]", "ошибка не должна стать переводом"
                )
                self.translations.append((source, translation, kwargs))

        self.overlay = Overlay()
        main_module._overlay = self.overlay
        main_module._LAST_TRANSLATION = ("Old", "Старый перевод")

    def tearDown(self):
        self.main._overlay = self._old_overlay
        self.main._LAST_TRANSLATION = self._old_last

    def test_error_type_is_str_subclass_and_detected(self):
        err = TranslationError("[Ошибка: нет ключа]")
        self.assertIsInstance(err, str)
        self.assertEqual(err, "[Ошибка: нет ключа]")
        self.assertTrue(is_translation_error(err))
        self.assertTrue(is_translation_error("[Ошибка: нет ключа]"))
        self.assertTrue(is_translation_error("[Модель не смогла перевести]"))
        self.assertFalse(is_translation_error("Обычный перевод"))
        self.assertFalse(is_translation_error(None))

    def test_llm_translate_returns_translation_error_for_provider_failure(self):
        provider = mock.Mock()
        provider.label = "DeepSeek"
        provider.generate.side_effect = PermissionError("нет ключа")
        with mock.patch.object(llm, "save_memory") as memory:
            result = llm.translate("Hello", provider=provider)
        self.assertIsInstance(result, TranslationError)
        self.assertTrue(is_translation_error(result))
        memory.assert_not_called()

    def test_hook_error_is_status_not_translation_and_no_lore(self):
        def translate(*args, **kwargs):
            return "[Ошибка: нет ключа]"

        analyzed = []
        event = TextEvent(text="Hello", source=SOURCE_RENPY)
        with self.assertLogs("main", level="ERROR") as logs:
            ok = self.main._process_hook_event(
                event, translate, analyzed.append
            )
        self.assertTrue(ok)
        self.assertEqual(self.overlay.translations, [])
        self.assertTrue(
            any(kind == "error" for _, kind, _ in self.overlay.statuses),
            self.overlay.statuses,
        )
        self.assertEqual(
            self.main._LAST_TRANSLATION, ("Old", "Старый перевод")
        )
        self.assertEqual(analyzed, [], "при ошибке перевода лор не запускается")
        self.assertTrue(any("Ошибка перевода" in line for line in logs.output))

    def test_image_capture_error_does_not_run_lore(self):
        class FakeOCR:
            def extract_text(self, image):
                return "OCR text"

        def translate(*args, **kwargs):
            return TranslationError("[Ошибка: провайдер недоступен]")

        analyzed = []
        with self.assertLogs("main", level="ERROR"):
            ok = self.main._process_image_capture(
                object(), FakeOCR(), translate, analyzed.append
            )
        self.assertTrue(ok)
        self.assertEqual(analyzed, [])
        self.assertEqual(self.overlay.translations, [])
        self.assertEqual(self.main._LAST_TRANSLATION, ("Old", "Старый перевод"))


class OuterQuotesTests(unittest.TestCase):
    def test_strip_outer_quotes_cases(self):
        cases = {
            '"Hello"': "Hello",
            "«Привет»": "Привет",
            "“Hi”": "Hi",
            "「こんにちは」": "こんにちは",
            '"Hello" and "Bye"': '"Hello" and "Bye"',
            '"unclosed': '"unclosed',
            'plain text': "plain text",
            '""': "",
            "''": "",
            '"Don\'t"': "Don't",
        }
        for value, expected in cases.items():
            self.assertEqual(strip_outer_quotes(value), expected, value)

    def test_cleaning_removes_outer_quotes(self):
        cleaned, reason = cleaning.clean_event(
            TextEvent(text='"Hello"', source=SOURCE_RENPY)
        )
        self.assertEqual(reason, "")
        self.assertEqual(cleaned.text, "Hello")

        cleaned, reason = cleaning.clean_event(
            TextEvent(text='"Hello" and "Bye"', source=SOURCE_RENPY)
        )
        self.assertEqual(cleaned.text, '"Hello" and "Bye"')

        cleaned, reason = cleaning.clean_event(
            TextEvent(text='«Привет»', source=SOURCE_RENPY)
        )
        self.assertEqual(reason, cleaning.REASON_RUSSIAN)

    def test_cleaning_removes_quotes_from_each_choice_line(self):
        cleaned, reason = cleaning.clean_event(
            TextEvent(
                text='"Yes"\n"No"', source=SOURCE_RENPY, kind=KIND_CHOICE
            )
        )
        self.assertEqual(reason, "")
        self.assertEqual(cleaned.text, "Yes\nNo")

    def test_cleaning_short_ocr_with_tail_and_quotes(self):
        cleaned, reason = cleaning.clean_event(
            TextEvent(
                text='"Um, sure. I guess so." O', source=SOURCE_SCREEN
            )
        )
        self.assertEqual(reason, "")
        self.assertEqual(cleaned.text, "Um, sure. I guess so.")

    def test_model_result_outer_quotes_are_removed(self):
        provider = mock.Mock()
        provider.label = "Ollama"
        provider.generate.return_value = '"Привет"'
        with mock.patch.object(
            llm, "_build_translation_prompt", return_value=("s", "u")
        ), mock.patch.object(llm, "save_memory") as memory:
            result = llm.translate("Hello", provider=provider)
        self.assertEqual(result, "Привет")
        memory.assert_called_once_with("Hello", "Привет")

    def test_model_result_only_quotes_becomes_error(self):
        provider = mock.Mock()
        provider.label = "Ollama"
        provider.generate.return_value = '""'
        with mock.patch.object(
            llm, "_build_translation_prompt", return_value=("s", "u")
        ), mock.patch.object(llm, "save_memory") as memory:
            result = llm.translate("Hello", provider=provider)
        self.assertTrue(is_translation_error(result))
        memory.assert_not_called()


class SettingsMergeTests(_TempDataCase):
    def _raw(self):
        with open(settings_mod.settings_path(), "r", encoding="utf-8") as f:
            return json.load(f)

    def _write_raw(self, data):
        with open(settings_mod.settings_path(), "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)

    def test_partial_save_keeps_manual_hook_textractor_keys(self):
        settings_mod.save_settings({"overlay_position": "bottom-center"})
        raw = self._raw()
        raw.update({
            "hook_textractor_enabled": True,
            "hook_textractor_process": "Game.exe",
            "hook_textractor_path": "C:\\Tools\\TextractorCLI.exe",
            "hook_textractor_hook": "HSN-*",
            "custom_unknown_key": "keep-me",
        })
        self._write_raw(raw)

        saved = settings_mod.save_settings({"overlay_position": "region"})
        self.assertEqual(saved["overlay_position"], "region")
        self.assertTrue(saved["hook_textractor_enabled"])
        self.assertEqual(saved["hook_textractor_process"], "Game.exe")
        self.assertEqual(saved["hook_textractor_path"], "C:\\Tools\\TextractorCLI.exe")
        self.assertEqual(saved["hook_textractor_hook"], "HSN-*")
        self.assertEqual(saved["custom_unknown_key"], "keep-me")

    def test_three_way_merge_preserves_external_edit_but_keeps_caller_changes(self):
        baseline = settings_mod.save_settings({
            "overlay_position": "bottom-center",
            "overlay_font_size": 25,
            "hook_textractor_enabled": False,
            "hook_textractor_process": "Old.exe",
        })
        raw = self._raw()
        raw.update({
            "hook_textractor_enabled": True,
            "hook_textractor_process": "Game.exe",
            "hook_textractor_hook": "HSN-*",
        })
        self._write_raw(raw)

        incoming = dict(baseline)
        incoming["overlay_font_size"] = 30  # пользователь изменил в лаунчере
        saved = settings_mod.save_settings(incoming, base=baseline)

        self.assertEqual(saved["overlay_font_size"], 30)
        self.assertTrue(saved["hook_textractor_enabled"], "ручная правка затёрта")
        self.assertEqual(saved["hook_textractor_process"], "Game.exe")
        self.assertEqual(saved["hook_textractor_hook"], "HSN-*")

    def test_explicit_change_after_external_edit_wins(self):
        baseline = settings_mod.save_settings({
            "overlay_position": "bottom-center",
            "hook_textractor_process": "Old.exe",
        })
        raw = self._raw()
        raw["hook_textractor_process"] = "Game.exe"
        raw["overlay_position"] = "top-left"
        self._write_raw(raw)

        incoming = dict(baseline)
        incoming["hook_textractor_process"] = "OtherGame.exe"
        saved = settings_mod.save_settings(incoming, base=baseline)
        self.assertEqual(saved["hook_textractor_process"], "OtherGame.exe")

    def test_api_key_is_kept_when_other_key_saved(self):
        settings_mod.save_settings({
            "api_key": "sk-secret-merge",
            "overlay_position": "bottom-center",
        })
        settings_mod.save_settings({"overlay_font_size": 20})
        loaded = settings_mod.load_settings()
        self.assertEqual(loaded["api_key"], "sk-secret-merge")
        self.assertEqual(loaded["overlay_position"], "bottom-center")
        self.assertEqual(loaded["overlay_font_size"], 20)

    def test_broken_disk_json_does_not_break_save(self):
        with open(settings_mod.settings_path(), "w", encoding="utf-8") as f:
            f.write("{broken")
        saved = settings_mod.save_settings({"overlay_position": "region"})
        self.assertEqual(saved["overlay_position"], "region")

    def test_launcher_save_helper_passes_baseline(self):
        import gui_launcher

        stub = SimpleNamespace(_settings_baseline={"overlay_font_size": 25})
        with mock.patch.object(
            gui_launcher, "save_settings", return_value={"overlay_font_size": 30}
        ) as save:
            saved = gui_launcher.TranslatorLauncher._save_settings(
                stub, {"overlay_font_size": 30}
            )
        save.assert_called_once_with(
            {"overlay_font_size": 30}, base={"overlay_font_size": 25}
        )
        self.assertEqual(saved, {"overlay_font_size": 30})
        self.assertEqual(stub._settings_baseline, {"overlay_font_size": 30})

    def test_launcher_save_helper_without_baseline_uses_old_call(self):
        import gui_launcher

        stub = type("Stub", (), {})()
        with mock.patch.object(
            gui_launcher, "save_settings", return_value={"a": 1}
        ) as save:
            gui_launcher.TranslatorLauncher._save_settings(stub, {"a": 1})
        save.assert_called_once_with({"a": 1})


class WebCacheConcurrencyTests(_TempDataCase):
    def test_save_merges_with_disk(self):
        ws._save_cache({"alpha": "one"})
        ws._save_cache({"beta": "two"})
        cache = ws._load_cache()
        self.assertEqual(cache["alpha"], "one")
        self.assertEqual(cache["beta"], "two")

    def test_parallel_saves_do_not_lose_entries_or_leave_tmp(self):
        def worker(index):
            for step in range(10):
                ws._save_cache({f"term{index}_{step}": f"ctx {index} {step}"})

        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(worker, range(8)))

        cache = ws._load_cache()
        for index in range(8):
            for step in range(10):
                self.assertEqual(
                    cache.get(f"term{index}_{step}"), f"ctx {index} {step}"
                )
        leftovers = [
            name for name in os.listdir(self.tmp)
            if name.startswith(".web_cache-") or name.endswith(".tmp")
        ]
        self.assertEqual(leftovers, [])
        with open(ws.cache_path(), "r", encoding="utf-8") as f:
            self.assertIsInstance(json.load(f), dict)


class LoreNarratorFilterTests(unittest.TestCase):
    def test_narrator_ya_is_not_in_character_lore(self):
        cards = {
            "Alice": {"description": "Хранительница маяка", "gender": "female"},
            "Я": {"description": "Рассказчик", "gender": "male", "address": "ty"},
            "Bob": {"description": "Смотритель"},
        }
        prompt = format_characters_for_prompt(cards)
        self.assertIn("Alice", prompt)
        self.assertIn("Bob", prompt)
        self.assertNotIn("Рассказчик", prompt)
        self.assertNotIn("- Я:", prompt)

    def test_only_narrator_gives_empty_lore(self):
        self.assertEqual(
            format_characters_for_prompt({"Я": {"description": "Рассказчик"}}),
            "",
        )
        self.assertEqual(format_characters_for_prompt({"я": {"description": "x"}}), "")


class PromptModeTests(unittest.TestCase):
    def test_exact_system_prompt_removes_ocr_instruction(self):
        ocr_system = llm._system_prompt_for_mode("ocr")
        exact_system = llm._system_prompt_for_mode("exact")
        self.assertIn("OCR scanner", ocr_system)
        self.assertNotIn("OCR scanner", exact_system)
        self.assertNotIn("INPUT ANALYSIS", exact_system)
        self.assertIn("EXACT INPUT", exact_system)
        self.assertIn("NO INVENTED NAMES", exact_system + "\n" + llm.ANTI_HALLUCINATION_RULES)
        self.assertIn("localization engine", exact_system)

    def test_exact_prompt_build_keeps_choice_note(self):
        with mock.patch.object(llm, "_get_web_context", return_value=""), \
                mock.patch.object(llm, "load_characters", return_value={}), \
                mock.patch.object(llm, "format_memory_for_prompt", return_value=""), \
                mock.patch.object(llm, "format_characters_for_prompt", return_value=""), \
                mock.patch.object(llm, "format_glossary_for_prompt", return_value=""):
            system_exact, user_exact = llm._build_translation_prompt(
                "Yes\nNo", kind="choice", prompt_mode="exact"
            )
            system_ocr, _ = llm._build_translation_prompt(
                "Hello", prompt_mode="ocr"
            )
        self.assertIn("EXACT INPUT", system_exact)
        self.assertNotIn("OCR scanner", system_exact)
        self.assertIn("CHOICE MENU", user_exact)
        self.assertIn("OCR scanner", system_ocr)

    def test_translate_passes_exact_prompt_to_provider(self):
        provider = mock.Mock()
        provider.label = "Ollama"
        provider.generate.return_value = "Привет"
        with mock.patch.object(llm, "_get_web_context", return_value=""), \
                mock.patch.object(llm, "load_characters", return_value={}), \
                mock.patch.object(llm, "format_memory_for_prompt", return_value=""), \
                mock.patch.object(llm, "format_characters_for_prompt", return_value=""), \
                mock.patch.object(llm, "format_glossary_for_prompt", return_value=""), \
                mock.patch.object(llm, "save_memory"):
            llm.translate("Hello", provider=provider, prompt_mode="exact")
        system = provider.generate.call_args.kwargs["system_prompt"]
        self.assertIn("EXACT INPUT", system)
        self.assertNotIn("OCR scanner", system)

    def test_translator_wrapper_forwards_prompt_mode(self):
        import main as main_module

        provider = mock.Mock()
        translate = mock.Mock(return_value="ok")
        settings = {
            "provider": "ollama", "ollama_model": "x",
            "deepseek_model": "deepseek-chat", "api_key": "",
        }
        with mock.patch.object(main_module, "make_provider", return_value=provider), \
                mock.patch.object(
                    main_module, "load_settings", return_value=dict(settings)
                ):
            wrapped = main_module._translator_with_provider(translate, settings)
            wrapped("Hello", prompt_mode="exact")
        translate.assert_called_once_with(
            "Hello", provider=provider, prompt_mode="exact"
        )


class BuildAndVersionTests(unittest.TestCase):
    def _read(self, name, encoding="utf-8"):
        with open(os.path.join(ROOT, name), "r", encoding=encoding) as f:
            return f.read()

    def test_version_stays_170(self):
        import brain.version as version

        self.assertEqual(version.__version__, "1.7.0")
        self.assertTrue(
            self._read("docs/release-notes-1.7.0.md").startswith("# v1.7.0")
        )

    def test_build_takes_version_from_brain_version(self):
        script = self._read("build.ps1", "utf-8-sig")
        self.assertNotRegex(script, r'(?m)^\s*\$Version\s*=\s*["\']v?\d')
        self.assertIn("brain\\version.py", script)
        self.assertIn("__version__", script)
        self.assertIn('$Version = "v" + $Matches[1].Trim()', script)
        version_text = self._read("brain/version.py")
        match = re.search(
            r'__version__\s*=\s*["\']([^"\']+)["\']', version_text
        )
        self.assertIsNotNone(match)
        self.assertEqual("v" + match.group(1).strip(), "v1.7.0")

    def test_build_remove_item_uses_pipeline_not_scriptblock(self):
        script = self._read("build.ps1", "utf-8-sig")
        self.assertNotIn("Remove-Item -LiteralPath {", script)
        self.assertRegex(
            script,
            r"Get-ChildItem -LiteralPath \$dataDir -Filter \$pattern -File "
            r"-ErrorAction SilentlyContinue \|\s*\n\s*Remove-Item -Force",
        )

    def test_build_keeps_utf8_bom(self):
        with open(os.path.join(ROOT, "build.ps1"), "rb") as f:
            self.assertEqual(f.read(3), b"\xef\xbb\xbf")

    def test_docs_have_no_v180_leftovers(self):
        for name in (
            "README.md", "CHANGELOG.md", "packaging/README-USER.txt",
            "docs/release-notes-1.7.0.md", "docs/testing-v1.7.0.md",
        ):
            text = self._read(name)
            # Упоминание будущего переноса «в 1.8.0» допустимо, но активной
            # версии/документации/архива v1.8.0 в 1.7.0 быть не должно.
            self.assertNotIn("v1.8.0", text, name)
            self.assertNotIn("release-notes-1.8.0", text, name)
            self.assertNotIn("testing-1.8.0", text, name)
            self.assertNotIn("GadgetOfTheFuture-v1.8.0", text, name)
            # Интеграция с внешним хук-переводчиком вынесена из 1.7.0.
            forbidden = "lu" + "na"
            self.assertNotIn(forbidden, text.lower(), name)
        self.assertIn(
            "GadgetOfTheFuture-v1.7.0.zip",
            self._read("README.md"),
        )
        self.assertIn(
            "TextractorCLI", self._read("docs/release-notes-1.7.0.md")
        )
        self.assertIn(
            "TextractorCLI", self._read("packaging/README-USER.txt")
        )


if __name__ == "__main__":
    unittest.main()
