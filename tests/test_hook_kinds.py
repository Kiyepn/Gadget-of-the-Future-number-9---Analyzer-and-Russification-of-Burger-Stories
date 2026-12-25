# tests/test_hook_kinds.py
"""kind/engine/meta (v1.7.0): выборы, наррация и маршрутизация без лора/памяти."""

import os
import sys
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from brain.hooks import base  # noqa: E402
from brain.hooks.base import (  # noqa: E402
    ENGINE_RENPY,
    KIND_CHOICE,
    KIND_DIALOGUE,
    KIND_NARRATION,
    SOURCE_RENPY,
    TextEvent,
    normalize_kind,
)
from brain.hooks.cleaning import (  # noqa: E402
    REASON_RUSSIAN,
    REASON_UI,
    CleaningConfig,
    CleaningPipeline,
    clean_event,
)


class EventMetadataTests(unittest.TestCase):
    def test_defaults_are_backward_compatible(self):
        event = TextEvent(text="Hello")
        self.assertEqual(event.kind, KIND_DIALOGUE)
        self.assertEqual(event.engine, "")
        self.assertEqual(event.meta, {})
        self.assertFalse(event.is_choice)

    def test_with_text_preserves_kind_engine_meta(self):
        event = TextEvent(
            text="Yes\nNo", speaker="", source=SOURCE_RENPY,
            raw="Yes{nw}\nNo",
            kind=KIND_CHOICE, engine=ENGINE_RENPY, meta={"mode": "nvl"},
        )
        copy = event.with_text("Да\nНет", speaker="Bree")
        self.assertEqual(copy.kind, KIND_CHOICE)
        self.assertEqual(copy.engine, ENGINE_RENPY)
        self.assertEqual(copy.meta, {"mode": "nvl"})
        self.assertEqual(copy.raw, "Yes{nw}\nNo")
        self.assertEqual(copy.speaker, "Bree")
        # meta — копия, а не общий mutable-словарь.
        copy.meta["mode"] = "adv"
        self.assertEqual(event.meta["mode"], "nvl")

    def test_normalize_kind(self):
        self.assertEqual(normalize_kind("CHOICE"), KIND_CHOICE)
        self.assertEqual(normalize_kind("narration"), KIND_NARRATION)
        self.assertEqual(normalize_kind("unknown"), KIND_DIALOGUE)
        self.assertEqual(normalize_kind(None), KIND_DIALOGUE)
        self.assertEqual(
            normalize_kind("x", default=KIND_NARRATION), KIND_NARRATION
        )


class ChoiceCleaningTests(unittest.TestCase):
    def test_choice_bypasses_ui_and_min_chars_filters(self):
        config = CleaningConfig(min_chars=4, ui_filter=True)
        event = TextEvent(
            text="Back", source=SOURCE_RENPY, kind=KIND_CHOICE
        )
        cleaned, reason = clean_event(event, config)
        self.assertEqual(reason, "")
        self.assertIsNotNone(cleaned)
        self.assertEqual(cleaned.text, "Back")
        self.assertEqual(cleaned.kind, KIND_CHOICE)

        cleaned, reason = clean_event(
            TextEvent(text="No", source=SOURCE_RENPY, kind=KIND_CHOICE),
            config,
        )
        self.assertEqual(reason, "")
        self.assertEqual(cleaned.text, "No")

        # Та же подпись как обычная реплика по-прежнему отсеивается.
        _, reason = clean_event(
            TextEvent(text="Back", source=SOURCE_RENPY), config
        )
        self.assertEqual(reason, REASON_UI)

    def test_choice_preserves_lines_and_strips_renpy_tags(self):
        event = TextEvent(
            text="  Go {b}left{/b} {w}\n  Stay [right] ",
            source=SOURCE_RENPY, kind=KIND_CHOICE,
        )
        cleaned, reason = clean_event(event)
        self.assertEqual(reason, "")
        self.assertEqual(cleaned.text, "Go left\nStay [right]")
        self.assertEqual(cleaned.kind, KIND_CHOICE)

    def test_choice_still_rejects_russian(self):
        _, reason = clean_event(
            TextEvent(text="Да", source=SOURCE_RENPY, kind=KIND_CHOICE)
        )
        self.assertEqual(reason, REASON_RUSSIAN)


class ChoicePipelineTests(unittest.TestCase):
    def _pipe(self):
        return CleaningPipeline(CleaningConfig(merge_delay=0.15, dedupe_window=15.0))

    def test_choice_is_emitted_with_kind(self):
        pipe = self._pipe()
        self.assertEqual(
            pipe.ingest(
                TextEvent(text="Yes\nNo", source=SOURCE_RENPY, kind=KIND_CHOICE),
                now=0.0,
            ),
            "",
        )
        self.assertIsNone(pipe.poll(now=0.1))
        event = pipe.poll(now=0.2)
        self.assertIsNotNone(event)
        self.assertEqual(event.kind, KIND_CHOICE)
        self.assertEqual(event.text, "Yes\nNo")

    def test_same_text_choice_and_dialogue_are_not_duplicates(self):
        pipe = self._pipe()
        pipe.ingest(
            TextEvent(text="Proceed", source=SOURCE_RENPY, kind=KIND_CHOICE),
            now=0.0,
        )
        choice = pipe.poll(now=0.2)
        self.assertEqual(choice.kind, KIND_CHOICE)

        pipe.ingest(
            TextEvent(text="Proceed", source=SOURCE_RENPY), now=0.3
        )
        self.assertIsNone(pipe.poll(now=0.35))
        dialogue = pipe.poll(now=0.5)
        self.assertIsNotNone(dialogue, "реплика с тем же текстом — не дубль выбора")
        self.assertEqual(dialogue.kind, KIND_DIALOGUE)

    def test_narration_and_dialogue_with_same_text_are_distinct(self):
        pipe = self._pipe()
        pipe.ingest(
            TextEvent(text="Hello", source=SOURCE_RENPY, kind=KIND_NARRATION),
            now=0.0,
        )
        narration = pipe.poll(now=0.2)
        self.assertEqual(narration.kind, KIND_NARRATION)
        pipe.ingest(TextEvent(text="Hello", source=SOURCE_RENPY), now=0.3)
        self.assertIsNotNone(pipe.poll(now=0.5))

    def test_duplicate_choice_within_window_is_suppressed(self):
        pipe = self._pipe()
        event = TextEvent(text="Yes\nNo", source=SOURCE_RENPY, kind=KIND_CHOICE)
        pipe.ingest(event, now=0.0)
        self.assertIsNotNone(pipe.poll(now=0.2))
        self.assertEqual(pipe.ingest(event, now=0.3), "duplicate")


class MainRoutingTests(unittest.TestCase):
    def setUp(self):
        import main as main_module

        self.main = main_module
        self._old_overlay = main_module._overlay
        self._old_last = main_module._LAST_TRANSLATION

        test = self

        class Overlay:
            def __init__(self):
                self.translations = []

            def show_status(self, *args, **kwargs):
                pass

            def show_translation(self, source, translation, **kwargs):
                test.assertEqual(translation, "Перевод")
                self.translations.append((source, kwargs))

        self.overlay = Overlay()
        main_module._overlay = self.overlay
        main_module._LAST_TRANSLATION = None

    def tearDown(self):
        self.main._overlay = self._old_overlay
        self.main._LAST_TRANSLATION = self._old_last

    def test_choice_translated_with_kind_but_without_lore(self):
        calls = []

        def translate(*args, **kwargs):
            calls.append((args, kwargs))
            return "Перевод"

        analyzed = []
        event = TextEvent(
            text="Yes\nNo", source=SOURCE_RENPY, kind=KIND_CHOICE,
            engine=ENGINE_RENPY, meta={"mode": "nvl"},
        )
        ok = self.main._process_hook_event(event, translate, analyzed.append)
        self.assertTrue(ok)
        self.assertEqual(
            calls,
            [(("Yes\nNo",), {"kind": KIND_CHOICE, "prompt_mode": "exact"})],
        )
        self.assertEqual(analyzed, [], "по выбору лор не запускается")
        self.assertEqual(len(self.overlay.translations), 1)
        source, kwargs = self.overlay.translations[0]
        self.assertEqual(source, "Yes\nNo")
        self.assertEqual(kwargs.get("kind"), KIND_CHOICE)
        self.assertEqual(kwargs.get("engine"), ENGINE_RENPY)
        self.assertEqual(kwargs.get("meta"), {"mode": "nvl"})

    def test_narration_translated_with_kind_but_without_lore(self):
        calls = []

        def translate(text, **kwargs):
            calls.append((text, kwargs))
            return "Перевод"

        analyzed = []
        event = TextEvent(
            text="The rain stopped.", source=SOURCE_RENPY,
            kind=KIND_NARRATION, engine=ENGINE_RENPY,
        )
        self.assertTrue(
            self.main._process_hook_event(event, translate, analyzed.append)
        )
        self.assertEqual(
            calls,
            [(
                "The rain stopped.",
                {"kind": KIND_NARRATION, "prompt_mode": "exact"},
            )],
        )
        self.assertEqual(analyzed, [])
        self.assertEqual(
            self.overlay.translations[0][1].get("kind"), KIND_NARRATION
        )

    def test_dialogue_from_hook_uses_exact_prompt_and_runs_lore(self):
        calls = []

        def translate(*args, **kwargs):
            calls.append((args, kwargs))
            return "Перевод"

        analyzed = []
        event = TextEvent(text="Hello", source=SOURCE_RENPY)
        self.assertTrue(
            self.main._process_hook_event(event, translate, analyzed.append)
        )
        self.assertEqual(calls, [(("Hello",), {"prompt_mode": "exact"})])
        self.assertEqual(analyzed, ["Hello"])
        self.assertEqual(self.overlay.translations[0][1], {})

    def test_translator_wrapper_forwards_choice_kind(self):
        provider = mock.Mock()
        translate = mock.Mock(return_value="ok")
        settings = {
            "provider": "ollama", "ollama_model": "x",
            "deepseek_model": "deepseek-chat", "api_key": "",
        }
        with mock.patch.object(self.main, "make_provider", return_value=provider), \
                mock.patch.object(
                    self.main, "load_settings", return_value=dict(settings)
                ):
            wrapped = self.main._translator_with_provider(translate, settings)
            wrapped("Yes\nNo", kind=KIND_CHOICE)
        translate.assert_called_once_with(
            "Yes\nNo", provider=provider, kind=KIND_CHOICE
        )


class TranslateMemoryTests(unittest.TestCase):
    def setUp(self):
        from brain import llm_engine as llm

        self.llm = llm
        self.provider = mock.Mock()
        self.provider.label = "Ollama"
        self.provider.generate.return_value = "Да\nНет"

    def test_choice_translation_is_not_saved_to_memory(self):
        with mock.patch.object(
            self.llm, "_build_translation_prompt", return_value=("s", "u")
        ), mock.patch.object(self.llm, "save_memory") as memory:
            result = self.llm.translate(
                "Yes\nNo", provider=self.provider, kind=KIND_CHOICE
            )
        self.assertEqual(result, "Да\nНет")
        memory.assert_not_called()

    def test_dialogue_is_saved_to_memory_as_before(self):
        with mock.patch.object(
            self.llm, "_build_translation_prompt", return_value=("s", "u")
        ), mock.patch.object(self.llm, "save_memory") as memory:
            self.llm.translate("Hello", provider=self.provider)
        memory.assert_called_once_with("Hello", "Да\nНет")

    def test_choice_prompt_contains_menu_instruction(self):
        with mock.patch.object(self.llm, "_get_web_context", return_value=""), \
                mock.patch.object(self.llm, "load_characters", return_value={}), \
                mock.patch.object(
                    self.llm, "format_memory_for_prompt", return_value=""
                ), \
                mock.patch.object(
                    self.llm, "format_characters_for_prompt", return_value=""
                ), \
                mock.patch.object(
                    self.llm, "format_glossary_for_prompt", return_value=""
                ):
            system, user = self.llm._build_translation_prompt(
                "Yes\nNo", kind=KIND_CHOICE
            )
        self.assertIn("CHOICE MENU", user)
        self.assertIn("keep the same line breaks", user)
        self.assertIn("Yes\nNo", user)

    def test_dialogue_prompt_has_no_choice_instruction(self):
        with mock.patch.object(self.llm, "_get_web_context", return_value=""), \
                mock.patch.object(self.llm, "load_characters", return_value={}), \
                mock.patch.object(
                    self.llm, "format_memory_for_prompt", return_value=""
                ), \
                mock.patch.object(
                    self.llm, "format_characters_for_prompt", return_value=""
                ), \
                mock.patch.object(
                    self.llm, "format_glossary_for_prompt", return_value=""
                ):
            _, user = self.llm._build_translation_prompt("Hello")
        self.assertNotIn("CHOICE MENU", user)


class TextractorSettingsTests(unittest.TestCase):
    def test_settings_defaults_and_sanitize(self):
        from brain.settings import DEFAULT_SETTINGS, _sanitize

        self.assertFalse(DEFAULT_SETTINGS["hook_textractor_enabled"])
        self.assertEqual(DEFAULT_SETTINGS["hook_textractor_pid"], 0)
        data = _sanitize({
            "hook_textractor_enabled": 1,
            "hook_textractor_path": ' "C:\\Tools\\TextractorCLI.exe" ',
            "hook_textractor_process": " Game.exe ",
            "hook_textractor_pid": "4321",
            "hook_textractor_hook": " HSN-* ",
        })
        self.assertTrue(data["hook_textractor_enabled"])
        self.assertEqual(
            data["hook_textractor_path"], "C:\\Tools\\TextractorCLI.exe"
        )
        self.assertEqual(data["hook_textractor_process"], "Game.exe")
        self.assertEqual(data["hook_textractor_pid"], 4321)
        self.assertEqual(data["hook_textractor_hook"], "HSN-*")
        bad = _sanitize({
            "hook_textractor_pid": "not-a-pid",
            "hook_textractor_path": 123,
            "hook_textractor_hook": None,
        })
        self.assertEqual(bad["hook_textractor_pid"], 0)
        self.assertEqual(bad["hook_textractor_path"], "")
        self.assertEqual(bad["hook_textractor_hook"], "")
        self.assertEqual(_sanitize({"hook_textractor_pid": -5})["hook_textractor_pid"], 0)

    def test_screen_process_setting_is_sanitized(self):
        from brain.settings import DEFAULT_SETTINGS, _sanitize

        self.assertEqual(DEFAULT_SETTINGS["hook_screen_process"], "")
        self.assertEqual(
            _sanitize({"hook_screen_process": ' "Game.exe" '})[
                "hook_screen_process"
            ],
            "Game.exe",
        )
        self.assertEqual(
            _sanitize({"hook_screen_process": 123})["hook_screen_process"], ""
        )
        self.assertEqual(
            _sanitize({"hook_screen_process": None})["hook_screen_process"], ""
        )
        self.assertEqual(
            len(_sanitize({"hook_screen_process": "x" * 300})["hook_screen_process"]),
            120,
        )


if __name__ == "__main__":
    unittest.main()
