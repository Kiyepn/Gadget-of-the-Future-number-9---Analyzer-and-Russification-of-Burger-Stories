# tests/test_hook_cleaning.py
"""Тесты TextSource/TextEvent, слоя очистки и настроек hook-режима (v1.7.0).

Здесь нет ни GUI, ни сети, ни OCR: только чистая логика, которую используют
все источники текста.
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from brain.hooks import cleaning  # noqa: E402
from brain.hooks.base import (  # noqa: E402
    SOURCE_CLIPBOARD,
    SOURCE_RENPY,
    SOURCE_SCREEN,
    TextEvent,
    TextSource,
)
from brain.hooks.cleaning import (  # noqa: E402
    REASON_DUPLICATE,
    REASON_EMPTY,
    REASON_FOREIGN,
    REASON_NO_LETTERS,
    REASON_OWN_UI,
    REASON_RUSSIAN,
    REASON_SERVICE,
    REASON_TOO_LONG,
    REASON_TOO_SHORT,
    REASON_UI,
    CleaningConfig,
    CleaningPipeline,
    clean_event,
)


class TextEventTests(unittest.TestCase):
    def test_display_text_without_speaker(self):
        self.assertEqual(TextEvent(text=" Hello ").display_text(), "Hello")

    def test_display_text_adds_speaker(self):
        event = TextEvent(text="Hello", speaker="Bree")
        self.assertEqual(event.display_text(), "Bree: Hello")

    def test_display_text_does_not_duplicate_speaker(self):
        event = TextEvent(text="Bree: Hello", speaker="Bree")
        self.assertEqual(event.display_text(), "Bree: Hello")

    def test_display_text_speaker_only(self):
        self.assertEqual(TextEvent(text="", speaker="Bree").display_text(), "Bree")

    def test_with_text_keeps_metadata(self):
        original = TextEvent(text="raw", speaker="A", source="renpy", raw="raw")
        copy = original.with_text("clean", speaker="B")
        self.assertEqual(copy.text, "clean")
        self.assertEqual(copy.speaker, "B")
        self.assertEqual(copy.source, "renpy")
        self.assertEqual(copy.raw, "raw")

    def test_text_source_is_abstract(self):
        with self.assertRaises(TypeError):
            TextSource()


class NormalizationTests(unittest.TestCase):
    def test_strip_renpy_tags(self):
        self.assertEqual(
            cleaning.strip_renpy_markup("Hello {w}world{/w} {i}now{/i}"),
            "Hello world now",
        )
        self.assertEqual(
            cleaning.strip_renpy_markup("{color=#ff0000}Red{/color} text"),
            "Red text",
        )

    def test_strip_renpy_tags_keeps_escaped_braces(self):
        self.assertEqual(cleaning.strip_renpy_markup("{{literal}}"), "{literal}")

    def test_strip_renpy_tags_handles_none(self):
        self.assertEqual(cleaning.strip_renpy_markup(None), "")

    def test_normalize_whitespace(self):
        value = "  Hello   world \r\n\r\n  second\tline\u00a0here  "
        self.assertEqual(cleaning.normalize_text(value), "Hello world\nsecond line here")

    def test_normalize_drops_empty_lines(self):
        self.assertEqual(cleaning.normalize_text("a\n\n \n b \n"), "a\nb")

    def test_has_letters(self):
        self.assertTrue(cleaning.has_letters("Hello"))
        self.assertTrue(cleaning.has_letters("Привет"))
        self.assertFalse(cleaning.has_letters("... 123 !!!"))

    def test_mostly_cyrillic(self):
        self.assertTrue(cleaning.is_mostly_cyrillic("Привет, как дела?"))
        self.assertFalse(cleaning.is_mostly_cyrillic("Hello, world"))
        self.assertFalse(cleaning.is_mostly_cyrillic("Привет, world"))
        self.assertFalse(cleaning.is_mostly_cyrillic("OK"))
        self.assertTrue(cleaning.is_mostly_cyrillic("Да"))
        self.assertFalse(cleaning.is_mostly_cyrillic("..."))

    def test_system_notices(self):
        for phrase in (
            "Clipboard voicing enabled. Press 'shift+C' to disable.",
            "Clipboard voicing disabled.",
            "Self-voicing enabled. Press 'v' to disable.",
            "Self-voicing disabled.",
            "Screen reader voicing enabled.",
            "Self-voicing would say \"Hello\".",
            "Self-voicing settings reset.",
        ):
            self.assertTrue(cleaning.is_system_notice(phrase), phrase)
        self.assertFalse(cleaning.is_system_notice("The voice on the radio said hello."))

    def test_ui_labels(self):
        for phrase in (
            "Back", "HISTORY", "Skip", "Q.Save", "Prefs", "Main Menu",
            "Back History Skip Auto Save Q.Save Q.Load Prefs",
        ):
            self.assertTrue(cleaning.is_ui_label(phrase), phrase)
        for phrase in (
            "Back off!", "Save me, please.", "History of the town.",
            "Continue.", "No.", "Yes.",
        ):
            self.assertFalse(cleaning.is_ui_label(phrase), phrase)

    def test_foreign_data(self):
        for phrase in (
            "https://example.com/page",
            "mail me at user@example.com",
            "C:\\Users\\me\\file.txt",
            "Traceback (most recent call last):",
            "def calculate(value):",
            "<div class='x'>hello</div>",
        ):
            self.assertTrue(cleaning.looks_like_foreign_data(phrase), phrase)
        for phrase in (
            "Hello, world!",
            "She said: call me at 5 PM.",
            "I love you.",
            "Choose: Yes or No.",
        ):
            self.assertFalse(cleaning.looks_like_foreign_data(phrase), phrase)


class CleanEventTests(unittest.TestCase):
    def test_renpy_markup_and_speaker(self):
        event = TextEvent(
            text="Hello {w}there,{/w} friend!", speaker="Bree:", source=SOURCE_RENPY
        )
        cleaned, reason = clean_event(event)
        self.assertEqual(reason, "")
        self.assertEqual(cleaned.text, "Hello there, friend!")
        self.assertEqual(cleaned.speaker, "Bree")
        self.assertEqual(cleaned.display_text(), "Bree: Hello there, friend!")

    def test_ocr_multiline_kept(self):
        event = TextEvent(text="Line one\n\n  Line two ", source=SOURCE_SCREEN)
        cleaned, reason = clean_event(event)
        self.assertEqual(reason, "")
        self.assertEqual(cleaned.text, "Line one\nLine two")

    def test_own_ui_lines_are_removed_from_ocr(self):
        event = TextEvent(
            text=(
                "gadget.log — журнал перевода\n"
                "Запустить переводчик\n"
                "The lighthouse keeper waits for the storm.\n"
                "F6 — повторить, F8 — пауза"
            ),
            source=SOURCE_SCREEN,
        )
        cleaned, reason = clean_event(event)
        self.assertEqual(reason, "")
        self.assertEqual(cleaned.text, "The lighthouse keeper waits for the storm.")

    def test_pure_own_ui_is_rejected(self):
        for own in (
            "Gadget.log перевода",
            "Запустить переводчик",
            "Хук-режим: Ren'Py-хук / буфер обмена",
            "ГАДЖЕТ БУДУЩЕГО · v1.7.0",
            "F9 — очистить память",
            "Нейросеть думает...",
        ):
            cleaned, reason = clean_event(TextEvent(text=own, source=SOURCE_SCREEN))
            self.assertIsNone(cleaned, own)
            self.assertEqual(reason, REASON_OWN_UI, own)

    def test_own_ui_filter_not_applied_to_renpy_dialogue(self):
        event = TextEvent(text="Gadget.log is the name of the file.", source=SOURCE_RENPY)
        cleaned, reason = clean_event(event)
        self.assertEqual(reason, "")
        self.assertEqual(cleaned.text, "Gadget.log is the name of the file.")

    def test_rejections(self):
        cases = [
            (TextEvent(text="   "), REASON_EMPTY),
            (TextEvent(text="A"), REASON_TOO_SHORT),
            (TextEvent(text="..."), REASON_NO_LETTERS),
            (TextEvent(text="Привет, как дела?"), REASON_RUSSIAN),
            (TextEvent(text="Clipboard voicing enabled."), REASON_SERVICE),
            (TextEvent(text="Back"), REASON_UI),
            (TextEvent(text="https://example.com"), REASON_FOREIGN),
        ]
        for event, expected in cases:
            cleaned, reason = clean_event(event)
            self.assertIsNone(cleaned, event)
            self.assertEqual(reason, expected, event)

    def test_long_text_rejected(self):
        config = CleaningConfig(max_chars=100)
        cleaned, reason = clean_event(TextEvent(text="word " * 50), config)
        self.assertIsNone(cleaned)
        self.assertEqual(reason, REASON_TOO_LONG)

    def test_short_text_uses_min_chars(self):
        cleaned, reason = clean_event(TextEvent(text="Hi"), CleaningConfig(min_chars=3))
        self.assertIsNone(cleaned)
        self.assertEqual(reason, REASON_TOO_SHORT)

    def test_cyrillic_filter_can_be_disabled(self):
        config = CleaningConfig(language_filter=False)
        cleaned, reason = clean_event(TextEvent(text="Привет, мир"), config)
        self.assertEqual(reason, "")
        self.assertEqual(cleaned.text, "Привет, мир")

    def test_speaker_service_notice_is_rejected(self):
        event = TextEvent(text="Hello", speaker="Clipboard voicing", source=SOURCE_RENPY)
        cleaned, reason = clean_event(event)
        self.assertIsNone(cleaned)
        self.assertEqual(reason, REASON_SERVICE)

    def test_config_from_settings(self):
        config = CleaningConfig.from_settings({
            "hook_min_chars": 1,
            "hook_max_chars": 99999,
            "hook_merge_delay": 0.3,
            "hook_screen_stable_seconds": 1.2,
            "hook_dedupe_window": 5,
        })
        self.assertEqual(config.min_chars, 1)
        self.assertEqual(config.max_chars, 20000)
        self.assertAlmostEqual(config.merge_delay, 0.3)
        self.assertAlmostEqual(config.screen_stable_seconds, 1.2)
        self.assertAlmostEqual(config.dedupe_window, 5.0)
        self.assertEqual(config.delay_for(SOURCE_SCREEN), 1.2)
        self.assertEqual(config.delay_for(SOURCE_CLIPBOARD), 0.3)

    def test_config_from_garbage_settings(self):
        config = CleaningConfig.from_settings({
            "hook_merge_delay": "oops",
            "hook_screen_stable_seconds": None,
            "hook_dedupe_window": -100,
        })
        self.assertGreaterEqual(config.merge_delay, 0.0)
        self.assertGreaterEqual(config.screen_stable_seconds, 0.1)
        self.assertGreaterEqual(config.dedupe_window, 0.0)


class PipelineTests(unittest.TestCase):
    def _pipeline(self, **kwargs):
        defaults = dict(merge_delay=0.2, screen_stable_seconds=0.7, dedupe_window=10.0)
        defaults.update(kwargs)
        return CleaningPipeline(CleaningConfig(**defaults))

    def test_emits_after_merge_delay(self):
        pipe = self._pipeline()
        self.assertEqual(pipe.ingest(TextEvent(text="Hello there", source=SOURCE_RENPY), now=0.0), "")
        self.assertIsNone(pipe.poll(now=0.19))
        event = pipe.poll(now=0.2)
        self.assertIsNotNone(event)
        self.assertEqual(event.text, "Hello there")
        self.assertIsNone(pipe.poll(now=1.0))

    def test_rapid_updates_collapse_to_latest(self):
        pipe = self._pipeline(merge_delay=0.5, screen_stable_seconds=0.5)
        pipe.ingest(TextEvent(text="Hel", source=SOURCE_SCREEN), now=0.0)
        pipe.ingest(TextEvent(text="Hello", source=SOURCE_SCREEN), now=0.1)
        pipe.ingest(TextEvent(text="Hello world", source=SOURCE_SCREEN), now=0.2)
        self.assertIsNone(pipe.poll(now=0.69))
        event = pipe.poll(now=0.9)
        self.assertEqual(event.text, "Hello world")
        self.assertEqual(pipe.pending_text, "")

    def test_repeated_same_text_does_not_reset_timer(self):
        pipe = self._pipeline(merge_delay=0.5, screen_stable_seconds=0.5)
        pipe.ingest(TextEvent(text="Hello", source=SOURCE_SCREEN), now=0.0)
        pipe.ingest(TextEvent(text="Hello", source=SOURCE_SCREEN), now=0.3)
        event = pipe.poll(now=0.6)
        self.assertIsNotNone(event, "повтор того же текста не должен откладывать перевод")
        self.assertEqual(event.text, "Hello")

    def test_duplicate_after_emit_is_suppressed(self):
        pipe = self._pipeline(merge_delay=0.1, dedupe_window=10.0)
        pipe.ingest(TextEvent(text="Hello", source=SOURCE_RENPY), now=0.0)
        self.assertIsNotNone(pipe.poll(now=0.1))
        reason = pipe.ingest(TextEvent(text="Hello", source=SOURCE_RENPY), now=2.0)
        self.assertEqual(reason, REASON_DUPLICATE)
        self.assertIsNone(pipe.poll(now=3.0))

    def test_duplicate_allowed_after_window(self):
        pipe = self._pipeline(merge_delay=0.1, dedupe_window=5.0)
        pipe.ingest(TextEvent(text="Hello", source=SOURCE_RENPY), now=0.0)
        pipe.poll(now=0.1)
        self.assertEqual(pipe.ingest(TextEvent(text="Hello", source=SOURCE_RENPY), now=5.2), "")
        self.assertIsNotNone(pipe.poll(now=5.4))

    def test_same_text_different_speaker_is_not_duplicate(self):
        pipe = self._pipeline(merge_delay=0.1)
        pipe.ingest(TextEvent(text="Hello", speaker="A", source=SOURCE_RENPY), now=0.0)
        self.assertIsNotNone(pipe.poll(now=0.1))
        self.assertEqual(
            pipe.ingest(TextEvent(text="Hello", speaker="B", source=SOURCE_RENPY), now=0.2),
            "",
        )
        self.assertIsNotNone(pipe.poll(now=0.4))

    def test_identical_text_after_other_line_is_emitted(self):
        pipe = self._pipeline(merge_delay=0.1)
        pipe.ingest(TextEvent(text="Yes.", source=SOURCE_RENPY), now=0.0)
        pipe.poll(now=0.1)
        pipe.ingest(TextEvent(text="No.", source=SOURCE_RENPY), now=0.2)
        pipe.poll(now=0.31)
        self.assertEqual(pipe.ingest(TextEvent(text="Yes.", source=SOURCE_RENPY), now=0.4), "")
        self.assertIsNotNone(pipe.poll(now=0.51))

    def test_screen_uses_longer_stability_delay(self):
        pipe = self._pipeline(merge_delay=0.1, screen_stable_seconds=0.7)
        pipe.ingest(TextEvent(text="Hello", source=SOURCE_SCREEN), now=0.0)
        self.assertIsNone(pipe.poll(now=0.5))
        self.assertIsNotNone(pipe.poll(now=0.7))

    def test_noise_does_not_replace_pending(self):
        pipe = self._pipeline(merge_delay=0.5, screen_stable_seconds=0.5)
        pipe.ingest(TextEvent(text="Real dialogue", source=SOURCE_SCREEN), now=0.0)
        self.assertEqual(pipe.ingest(TextEvent(text="Back", source=SOURCE_SCREEN), now=0.1), REASON_UI)
        event = pipe.poll(now=0.5)
        self.assertEqual(event.text, "Real dialogue")

    def test_continuation_restarts_delay(self):
        pipe = self._pipeline(merge_delay=0.5, screen_stable_seconds=0.5)
        pipe.ingest(TextEvent(text="Hello", source=SOURCE_SCREEN), now=0.0)
        pipe.ingest(TextEvent(text="Hello world", source=SOURCE_SCREEN), now=0.4)
        self.assertIsNone(pipe.poll(now=0.7))
        event = pipe.poll(now=0.9)
        self.assertEqual(event.text, "Hello world")

    def test_reset_clears_pending_but_keeps_dedupe(self):
        pipe = self._pipeline(merge_delay=0.1)
        pipe.ingest(TextEvent(text="Hello", source=SOURCE_RENPY), now=0.0)
        pipe.poll(now=0.1)
        pipe.ingest(TextEvent(text="Second", source=SOURCE_RENPY), now=0.2)
        pipe.reset()
        self.assertIsNone(pipe.poll(now=2.0))
        self.assertEqual(pipe.ingest(TextEvent(text="Hello", source=SOURCE_RENPY), now=2.1), REASON_DUPLICATE)

    def test_reset_with_clear_dedupe_allows_repeat(self):
        pipe = self._pipeline(merge_delay=0.1)
        pipe.ingest(TextEvent(text="Hello", source=SOURCE_RENPY), now=0.0)
        pipe.poll(now=0.1)
        pipe.reset(clear_dedupe=True)
        self.assertEqual(pipe.ingest(TextEvent(text="Hello", source=SOURCE_RENPY), now=0.2), "")
        self.assertIsNotNone(pipe.poll(now=0.4))

    def test_flush_emits_immediately(self):
        pipe = self._pipeline(merge_delay=5.0)
        pipe.ingest(TextEvent(text="Waiting", source=SOURCE_RENPY), now=0.0)
        self.assertIsNone(pipe.poll(now=1.0))
        event = pipe.flush(now=1.0)
        self.assertIsNotNone(event)
        self.assertEqual(event.text, "Waiting")

    def test_last_reason_is_recorded(self):
        pipe = self._pipeline()
        self.assertEqual(pipe.ingest(TextEvent(text="Back"), now=0.0), REASON_UI)
        self.assertEqual(pipe.last_reason, REASON_UI)
        self.assertEqual(pipe.last_emitted_text, "")

    def test_speaker_is_preserved_in_pipeline(self):
        pipe = self._pipeline(merge_delay=0.1)
        pipe.ingest(
            TextEvent(text="Hello {w}there", speaker="Bree", source=SOURCE_RENPY), now=0.0
        )
        event = pipe.poll(now=0.1)
        self.assertEqual(event.text, "Hello there")
        self.assertEqual(event.speaker, "Bree")
        self.assertEqual(pipe.last_emitted_text, "Bree: Hello there")

    # ---- OCR-дрожание: одна и та же реплика не должна переводиться заново ----
    def test_ocr_similar_variants_after_emit_are_duplicates(self):
        pipe = self._pipeline(screen_stable_seconds=0.1, dedupe_window=5.0)
        first = "\"But in this case, by 'unknown' ...\"O Rintaro"
        second = "\"But in this case, by 'unknown'...\"C Rintaro"
        third = "\"But in this case, by 'unknown' ...\"U Rintaro"
        self.assertEqual(
            pipe.ingest(TextEvent(text=first, source=SOURCE_SCREEN), now=0.0), ""
        )
        self.assertIsNotNone(pipe.poll(now=0.1))
        for index, variant in enumerate((second, first, third), start=1):
            reason = pipe.ingest(
                TextEvent(text=variant, source=SOURCE_SCREEN), now=1.0 + index
            )
            self.assertEqual(reason, REASON_DUPLICATE, variant)
            self.assertIsNone(pipe.poll(now=2.0 + index), variant)
        # Даже спустя окно дедупликации та же строка на экране не переводится.
        self.assertEqual(
            pipe.ingest(TextEvent(text=second, source=SOURCE_SCREEN), now=100.0),
            REASON_DUPLICATE,
        )

    def test_long_truncated_ocr_variant_is_duplicate(self):
        pipe = self._pipeline(screen_stable_seconds=0.1, dedupe_window=5.0)
        full = 'Hey, Mayuri. Can I use these paper cups?"O'
        short = "Hey, Mayuri. Can I use these paper"
        upper = 'Hey, Mayuri. Can I use these paper CUPS?"O'
        pipe.ingest(TextEvent(text=full, source=SOURCE_SCREEN), now=0.0)
        self.assertIsNotNone(pipe.poll(now=0.1))
        for index, variant in enumerate((short, upper, full), start=1):
            self.assertEqual(
                pipe.ingest(
                    TextEvent(text=variant, source=SOURCE_SCREEN), now=2.0 + index
                ),
                REASON_DUPLICATE,
                variant,
            )
            self.assertIsNone(pipe.poll(now=3.0 + index))

    def test_short_ocr_tail_noise_is_one_line(self):
        """Случай из журнала: "Um, sure. I guess so." O / C / U — одна реплика."""
        pipe = self._pipeline(screen_stable_seconds=0.1, dedupe_window=5.0)
        first = '"Um, sure. I guess so." O'
        variants = (
            '"Um, sure. I guess so."C',
            '"Um, sure. I guess so."O',
            '"Um, sure. I guess so." O',
        )
        pipe.ingest(TextEvent(text=first, source=SOURCE_SCREEN), now=0.0)
        event = pipe.poll(now=0.1)
        self.assertIsNotNone(event)
        # v1.7.0: внешние кавычки снимаются, чтобы модель не переводила их
        # как часть реплики (см. brain.text_utils.strip_outer_quotes).
        self.assertEqual(event.text, "Um, sure. I guess so.")
        for index, variant in enumerate(variants, start=1):
            self.assertEqual(
                pipe.ingest(
                    TextEvent(text=variant, source=SOURCE_SCREEN), now=1.0 + index
                ),
                REASON_DUPLICATE,
                variant,
            )
            self.assertIsNone(pipe.poll(now=2.0 + index), variant)
        # Строка висит на экране дольше окна — всё равно дубль.
        self.assertEqual(
            pipe.ingest(TextEvent(text=variants[0], source=SOURCE_SCREEN), now=100.0),
            REASON_DUPLICATE,
        )

    def test_same_short_line_after_other_line_is_allowed_on_screen(self):
        pipe = self._pipeline(screen_stable_seconds=0.1, dedupe_window=10.0)
        pipe.ingest(TextEvent(text="Yes.", source=SOURCE_SCREEN), now=0.0)
        self.assertIsNotNone(pipe.poll(now=0.1))
        pipe.ingest(TextEvent(text="No.", source=SOURCE_SCREEN), now=0.2)
        self.assertIsNotNone(pipe.poll(now=0.31))
        self.assertEqual(
            pipe.ingest(TextEvent(text="Yes.", source=SOURCE_SCREEN), now=0.4), ""
        )
        self.assertIsNotNone(pipe.poll(now=0.51))

    def test_pending_ocr_variant_keeps_longest_and_timer(self):
        pipe = self._pipeline(screen_stable_seconds=0.7, dedupe_window=10.0)
        short = "Hey, Mayuri. Can I use these paper"
        full = "Hey, Mayuri. Can I use these paper cups?"
        pipe.ingest(TextEvent(text=short, source=SOURCE_SCREEN), now=0.0)
        # Вариант длиннее на несколько символов — это восстановленный хвост,
        # а не набор: таймер стабильности не сбрасываем.
        pipe.ingest(TextEvent(text=full, source=SOURCE_SCREEN), now=0.3)
        self.assertIsNone(pipe.poll(now=0.69))
        event = pipe.poll(now=0.7)
        self.assertIsNotNone(event)
        self.assertEqual(event.text, full)

    def test_significant_extension_restarts_delay(self):
        pipe = self._pipeline(screen_stable_seconds=0.7, dedupe_window=10.0)
        old = "The quick brown fox jumps over the lazy dog"
        extended = old + " and runs away into the forest"
        pipe.ingest(TextEvent(text=old, source=SOURCE_SCREEN), now=0.0)
        pipe.ingest(TextEvent(text=extended, source=SOURCE_SCREEN), now=0.5)
        self.assertIsNone(pipe.poll(now=0.8), "существенное удлинение — ещё набор")
        event = pipe.poll(now=1.2)
        self.assertIsNotNone(event)
        self.assertEqual(event.text, extended)


class SameUtteranceKeyTests(unittest.TestCase):
    def test_trailing_ocr_letter_is_stripped_before_key(self):
        first = cleaning.text_key(
            "", cleaning.strip_ocr_tail_noise('"Um, sure. I guess so." O')
        )
        second = cleaning.text_key(
            "", cleaning.strip_ocr_tail_noise('"Um, sure. I guess so."C')
        )
        self.assertEqual(first, second)
        self.assertEqual(first, "um sure i guess so")

    def test_tail_noise_cleanup_does_not_touch_normal_text(self):
        self.assertEqual(
            cleaning.strip_ocr_tail_noise('"Um, sure. I guess so."'),
            '"Um, sure. I guess so."',
        )
        self.assertEqual(
            cleaning.strip_ocr_tail_noise("Yes. O"), "Yes."
        )
        self.assertEqual(
            cleaning.strip_ocr_tail_noise('"But in this case..."O Rintaro'),
            '"But in this case..."O Rintaro',
        )

    def test_ocr_tail_noise_is_same(self):
        first = cleaning.text_key("", "\"But in this case, by 'unknown' ...\"O Rintaro")
        second = cleaning.text_key("", "\"But in this case, by 'unknown'...\"C Rintaro")
        third = cleaning.text_key("", "\"But in this case, by 'unknown' ...\"U Rintaro")
        self.assertTrue(cleaning.same_utterance_key(first, second))
        self.assertTrue(cleaning.same_utterance_key(first, third))

    def test_truncated_tail_is_same(self):
        full = cleaning.text_key("", 'Hey, Mayuri. Can I use these paper cups?"O')
        short = cleaning.text_key("", "Hey, Mayuri. Can I use these paper")
        self.assertTrue(cleaning.same_utterance_key(full, short))

    def test_different_lines_are_not_same(self):
        first = cleaning.text_key("", "Hey, Mayuri. Can I use these paper cups?")
        second = cleaning.text_key("", "Sure, take as many as you want.")
        self.assertFalse(cleaning.same_utterance_key(first, second))

    def test_short_lines_require_exact_match(self):
        self.assertTrue(cleaning.same_utterance_key("yes", "yes"))
        self.assertFalse(cleaning.same_utterance_key("yes", "no"))
        self.assertFalse(cleaning.same_utterance_key("no", "now"))


class HookSettingsTests(unittest.TestCase):
    def test_defaults(self):
        from brain.settings import _sanitize

        data = _sanitize({})
        self.assertEqual(data["capture_mode"], "hook")
        self.assertTrue(data["hook_renpy_enabled"])
        self.assertFalse(data["hook_clipboard_enabled"])
        self.assertFalse(data["hook_screen_enabled"])
        self.assertIsNone(data["hook_screen_region"])
        self.assertEqual(data["hook_screen_interval"], 0.7)
        self.assertEqual(data["hook_merge_delay"], 0.15)
        self.assertEqual(data["hook_screen_stable_seconds"], 0.7)
        self.assertEqual(data["hook_dedupe_window"], 15.0)

    def test_invalid_capture_mode_falls_back(self):
        from brain.settings import _sanitize

        self.assertEqual(_sanitize({"capture_mode": "magic"})["capture_mode"], "hook")
        self.assertEqual(_sanitize({"capture_mode": "SCREENSHOT"})["capture_mode"], "screenshot")

    def test_region_validation(self):
        from brain.settings import _sanitize

        self.assertEqual(
            _sanitize({"hook_screen_region": [10, 20, 300, 120]})["hook_screen_region"],
            [10, 20, 300, 120],
        )
        self.assertIsNone(_sanitize({"hook_screen_region": [1, 2, 3]})["hook_screen_region"])
        self.assertIsNone(_sanitize({"hook_screen_region": [1, 2, 0, 100]})["hook_screen_region"])
        self.assertIsNone(_sanitize({"hook_screen_region": "oops"})["hook_screen_region"])
        self.assertIsNone(_sanitize({"hook_screen_region": [1, 2, 5, 5]})["hook_screen_region"])

    def test_clamps(self):
        from brain.settings import _sanitize

        data = _sanitize({
            "hook_screen_interval": 99,
            "hook_merge_delay": -1,
            "hook_screen_stable_seconds": 99,
            "hook_dedupe_window": -5,
            "hook_min_chars": 0,
            "hook_max_chars": 10**9,
        })
        self.assertEqual(data["hook_screen_interval"], 5.0)
        self.assertEqual(data["hook_merge_delay"], 0.0)
        self.assertEqual(data["hook_screen_stable_seconds"], 5.0)
        self.assertEqual(data["hook_dedupe_window"], 0.0)
        self.assertEqual(data["hook_min_chars"], 1)
        self.assertEqual(data["hook_max_chars"], 20000)

    def test_clipboard_process_is_cleaned(self):
        from brain.settings import _sanitize

        data = _sanitize({"hook_clipboard_process": ' "AQUA.exe" '})
        self.assertEqual(data["hook_clipboard_process"], "AQUA.exe")
        self.assertEqual(_sanitize({"hook_clipboard_process": 123})["hook_clipboard_process"], "")


if __name__ == "__main__":
    unittest.main()
