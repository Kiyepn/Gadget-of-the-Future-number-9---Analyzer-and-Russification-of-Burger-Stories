# tests/test_perf.py
"""Ускорение 1.6.1: приоритет перевода, таймауты по длине, метрики.

Главная проблема релиза 1.6.0: перед каждым переводом шёл синхронный запрос к
модели «какие слова непонятны» (до 30 с) и веб-поиск по кнопкам меню. Здесь
проверяем, что перевод делает ровно один запрос к модели, таймаут растёт с
длиной текста, а фоновый лор не стартует во время активного скриншотирования.
"""

import os
import sys
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import brain.llm_engine as llm  # noqa: E402


class TranslationTimeoutTests(unittest.TestCase):
    def test_short_text_gets_floor(self):
        # FLOOR=120 сохраняет прежний фактический бюджет (провайдер ждал 120 с)
        # и даёт запас на холодный запуск 12b/16b.
        self.assertEqual(llm.translation_timeout("short line"), 120)

    def test_2000_chars(self):
        self.assertEqual(llm.translation_timeout("x" * 2000), 120)

    def test_5000_chars(self):
        self.assertEqual(llm.translation_timeout("x" * 5000), 145)

    def test_9000_chars_is_capped(self):
        self.assertEqual(llm.translation_timeout("x" * 9000), 180)

    def test_config_values_are_used(self):
        with mock.patch.object(llm.config, "TRANSLATION_TIMEOUT_MAX", 100):
            self.assertEqual(llm.translation_timeout("x" * 9000), 100)


class TranslateSingleRequestTests(unittest.TestCase):
    """Перевод = ровно один запрос к модели, с таймаутом по длине."""

    def setUp(self):
        # Промпт собирается по-настоящему — иначе тест не увидит второй запрос.
        for target, value in (
            ("load_characters", {}),
            ("format_memory_for_prompt", "No previous context."),
            ("format_glossary_for_prompt", ""),
            ("save_memory", None),
        ):
            patcher = mock.patch.object(llm, target, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _provider(self):
        provider = mock.Mock()
        provider.label = "Ollama"
        provider.generate.return_value = "Ок"
        return provider

    def test_exactly_one_model_request(self):
        provider = self._provider()
        # Сборка промпта настоящая: если бы вернулся второй запрос «какие слова
        # непонятны», он бы прошёл через make_provider и был бы виден здесь.
        with mock.patch.object(llm.config, "ENABLE_WEB_SEARCH", False), \
                mock.patch.object(llm, "_unknown_terms_from_model") as unknown, \
                mock.patch.object(llm, "make_provider") as factory:
            llm.translate("x" * 2000, provider=provider)

        unknown.assert_not_called()
        factory.assert_not_called()
        self.assertEqual(provider.generate.call_count, 1)
        kwargs = provider.generate.call_args.kwargs
        self.assertEqual(kwargs["timeout"], 120)
        self.assertIsInstance(kwargs["enqueued_at"], float)

    def test_translate_marks_activity_at_end(self):
        provider = self._provider()
        provider.generate.side_effect = lambda *a, **k: (time.sleep(0.1), "Ок")[1]
        with mock.patch.object(llm.config, "ENABLE_WEB_SEARCH", False):
            llm.translate("x", provider=provider)
        # Активность должна отмечаться в конце, а не в начале кадра: иначе лор
        # после долгого перевода увидит «простой» и ударит в модель.
        self.assertLess(llm._seconds_since_activity(), 0.05)

    def test_unknown_check_is_disabled_by_default(self):
        self.assertFalse(llm.config.USE_MODEL_UNKNOWN_CHECK)


class WebContextGatingTests(unittest.TestCase):
    """Веб-поиск только для настоящих кандидатов; модель по умолчанию не зовём."""

    def setUp(self):
        patcher = mock.patch.object(llm.config, "ENABLE_WEB_SEARCH", True)
        patcher.start()
        self.addCleanup(patcher.stop)
        glossary = mock.patch.object(llm, "load_glossary", return_value={})
        glossary.start()
        self.addCleanup(glossary.stop)

    def test_ui_word_does_no_search_and_no_model_call(self):
        with mock.patch.object(llm, "_unknown_terms_from_model") as unknown, \
                mock.patch.object(llm.web_search, "lookup_terms") as lookup:
            self.assertEqual(llm._get_web_context("Upload"), "")
        unknown.assert_not_called()
        lookup.assert_not_called()

    def test_continue_does_no_search(self):
        with mock.patch.object(llm.web_search, "lookup_terms") as lookup:
            self.assertEqual(llm._get_web_context("Continue"), "")
        lookup.assert_not_called()

    def test_mid_sentence_name_triggers_web_search(self):
        with mock.patch.object(llm, "_unknown_terms_from_model") as unknown, \
                mock.patch.object(
                    llm.web_search, "lookup_terms",
                    return_value=({}, [], {"searched": 0, "candidates": 1,
                                           "new": 0, "elapsed": 0.0}),
                ) as lookup:
            llm._get_web_context("the Vaelith Dorn artifact")

        unknown.assert_not_called()
        lookup.assert_called_once()
        self.assertEqual(lookup.call_args.args[0], ["Vaelith Dorn"])
        self.assertEqual(
            lookup.call_args.kwargs["budget_seconds"], llm.config.WEB_BUDGET_SECONDS
        )

    def test_model_check_used_when_enabled(self):
        with mock.patch.object(llm.config, "USE_MODEL_UNKNOWN_CHECK", True), \
                mock.patch.object(
                    llm, "_unknown_terms_from_model", return_value=["jargon"]
                ) as unknown, \
                mock.patch.object(
                    llm.web_search, "lookup_terms",
                    return_value=({}, [], {"searched": 0, "candidates": 1,
                                           "new": 0, "elapsed": 0.0}),
                ) as lookup:
            llm._get_web_context("the Vaelith Dorn artifact")

        unknown.assert_called_once()
        # Модель вернула термин в нижнем регистре: в lookup он уйдёт, но там его
        # отбросит is_valid_search_term (жёсткий фильтр на входе поиска).
        self.assertEqual(lookup.call_args.args[0], ["Vaelith Dorn", "jargon"])

    def test_model_check_called_even_without_heuristic_candidates(self):
        # Флаг включают ради жаргона в нижнем регистре — эвристика его не видит.
        with mock.patch.object(llm.config, "USE_MODEL_UNKNOWN_CHECK", True), \
                mock.patch.object(
                    llm, "_unknown_terms_from_model", return_value=["jargon"]
                ) as unknown, \
                mock.patch.object(
                    llm.web_search, "lookup_terms",
                    return_value=({}, [], {"searched": 0, "candidates": 1,
                                           "new": 0, "elapsed": 0.0}),
                ) as lookup:
            llm._get_web_context("upload the jargon here")

        unknown.assert_called_once()
        lookup.assert_called_once()
        self.assertEqual(lookup.call_args.args[0], ["jargon"])

    def test_name_at_line_start_is_a_candidate(self):
        # Заглавная в начале строки — тоже имя (правило изменили после ревью).
        with mock.patch.object(
            llm.web_search, "lookup_terms",
            return_value=({}, [], {"searched": 0, "candidates": 1,
                                   "new": 0, "elapsed": 0.0}),
        ) as lookup:
            llm._get_web_context("Vaelith nodded slowly")
        lookup.assert_called_once()
        self.assertEqual(lookup.call_args.args[0], ["Vaelith"])

    def test_speaker_label_is_not_a_candidate(self):
        # «Vaelith: ...» — это подпись говорящего, её покрывают карточки.
        with mock.patch.object(llm.web_search, "lookup_terms") as lookup:
            self.assertEqual(llm._get_web_context("Vaelith: hello"), "")
        lookup.assert_not_called()

    def test_sentence_starter_is_not_a_candidate(self):
        with mock.patch.object(llm.web_search, "lookup_terms") as lookup:
            self.assertEqual(llm._get_web_context("The door opened"), "")
        lookup.assert_not_called()

    def test_web_search_disabled_returns_empty(self):
        with mock.patch.object(llm.config, "ENABLE_WEB_SEARCH", False):
            self.assertEqual(llm._get_web_context("the Vaelith Dorn artifact"), "")


class UnknownCheckTimeoutTests(unittest.TestCase):
    """Необязательная проверка модели ограничена по времени и только для Ollama."""

    def test_timeout_and_token_cap(self):
        provider = mock.MagicMock()
        provider.label = "Ollama"
        provider.generate.return_value = "[]"
        provider.__enter__.return_value = provider  # with ... as provider:
        with mock.patch.object(llm, "_selected_provider_name", return_value="ollama"), \
                mock.patch.object(llm.config, "UNKNOWN_CHECK_TIMEOUT", 7), \
                mock.patch.object(llm, "make_provider", return_value=provider) as factory:
            self.assertEqual(llm._unknown_terms_from_model("text"), [])
            # истории вызовов читаем внутри with: patch при выходе их сбрасывает
            factory_call = factory.call_args
            generate_call = provider.generate.call_args

        self.assertEqual(factory_call.kwargs["timeout"], 7)
        self.assertEqual(generate_call.kwargs["timeout"], 7)
        self.assertEqual(generate_call.kwargs["max_tokens"], 60)

    def test_skipped_for_deepseek(self):
        with mock.patch.object(llm, "_selected_provider_name", return_value="deepseek"), \
                mock.patch.object(llm, "make_provider") as factory:
            self.assertEqual(llm._unknown_terms_from_model("text"), [])
        factory.assert_not_called()


class LoreIdleGateTests(unittest.TestCase):
    """Фоновый лор стартует только после паузы в кадрах."""

    def test_waits_after_activity(self):
        with mock.patch.object(llm.config, "LORE_IDLE_SECONDS", 0.2), \
                mock.patch.object(llm, "_LAST_ACTIVITY", 0.0), \
                mock.patch.object(llm, "_INFLIGHT_TRANSLATIONS", 0):
            llm.note_activity()
            started = time.monotonic()
            llm._wait_for_idle()
            elapsed = time.monotonic() - started
        self.assertGreaterEqual(elapsed, 0.15)

    def test_no_wait_without_frames(self):
        with mock.patch.object(llm.config, "LORE_IDLE_SECONDS", 0.2), \
                mock.patch.object(llm, "_LAST_ACTIVITY", 0.0), \
                mock.patch.object(llm, "_INFLIGHT_TRANSLATIONS", 0):
            started = time.monotonic()
            llm._wait_for_idle()
            elapsed = time.monotonic() - started
        self.assertLess(elapsed, 0.1)

    def test_zero_idle_disables_gate(self):
        with mock.patch.object(llm.config, "LORE_IDLE_SECONDS", 0.0), \
                mock.patch.object(llm, "_LAST_ACTIVITY", 0.0), \
                mock.patch.object(llm, "_INFLIGHT_TRANSLATIONS", 0):
            llm.note_activity()
            started = time.monotonic()
            llm._wait_for_idle()
            self.assertLess(time.monotonic() - started, 0.1)

    def test_new_frame_restarts_wait(self):
        with mock.patch.object(llm.config, "LORE_IDLE_SECONDS", 0.2), \
                mock.patch.object(llm, "_LAST_ACTIVITY", 0.0), \
                mock.patch.object(llm, "_INFLIGHT_TRANSLATIONS", 0):
            llm.note_activity()
            started = time.monotonic()

            def frame():
                time.sleep(0.1)
                llm.note_activity()

            thread = threading.Thread(target=frame)
            thread.start()
            llm._wait_for_idle()
            thread.join()
            elapsed = time.monotonic() - started
        # Кадр на 0.1 с должен сбросить отсчёт: ждём 0.1 + 0.2, а не 0.2 всего.
        self.assertGreaterEqual(elapsed, 0.25)

    def test_inflight_translation_blocks_idle(self):
        with mock.patch.object(llm.config, "LORE_IDLE_SECONDS", 0.1), \
                mock.patch.object(llm, "_LAST_ACTIVITY", 0.0), \
                mock.patch.object(llm, "_INFLIGHT_TRANSLATIONS", 0):
            llm._begin_translation()
            threading.Timer(0.15, llm._end_translation).start()
            started = time.monotonic()
            llm._wait_for_idle()
            elapsed = time.monotonic() - started
        # Пока перевод в работе, простой не наступает.
        self.assertGreaterEqual(elapsed, 0.2)

    def test_cap_forces_lore_even_with_constant_frames(self):
        with mock.patch.object(llm.config, "LORE_IDLE_SECONDS", 0.1), \
                mock.patch.object(llm, "_LAST_ACTIVITY", 0.0), \
                mock.patch.object(llm, "_INFLIGHT_TRANSLATIONS", 0):
            stop = threading.Event()

            def frames():
                while not stop.is_set():
                    llm.note_activity()
                    time.sleep(0.02)

            thread = threading.Thread(target=frames)
            thread.start()
            try:
                started = time.monotonic()
                waited = llm._wait_for_idle(max_wait=0.25)
                elapsed = time.monotonic() - started
            finally:
                stop.set()
                thread.join()

        # Кадры идут непрерывно — ждём не вечно, а до капа.
        self.assertGreaterEqual(waited, 0.2)
        self.assertLess(elapsed, 1.0)

    def test_background_analyze_starts_after_cap_with_constant_frames(self):
        called = {}

        def fake_completion(prompt, model_config, enqueued_at=None):
            called["at"] = time.monotonic()
            return None

        with mock.patch.object(llm.config, "LORE_IDLE_SECONDS", 0.1), \
                mock.patch.object(llm.config, "LORE_IDLE_MAX_WAIT", 0.25), \
                mock.patch.object(llm, "_LAST_ACTIVITY", 0.0), \
                mock.patch.object(llm, "_INFLIGHT_TRANSLATIONS", 0), \
                mock.patch.object(llm.web_search, "fetch_character_lore", return_value=""), \
                mock.patch.object(llm, "_lore_completion", side_effect=fake_completion):
            stop = threading.Event()

            def frames():
                while not stop.is_set():
                    llm.note_activity()
                    time.sleep(0.02)

            thread = threading.Thread(target=frames)
            thread.start()
            started = time.monotonic()
            try:
                llm.background_analyze(
                    "Alice", "Alice: hi", {"provider": "ollama", "model": "x"}
                )
            finally:
                stop.set()
                thread.join()
            elapsed = time.monotonic() - started

        self.assertIn("at", called)
        self.assertGreaterEqual(elapsed, 0.2)
        self.assertLess(elapsed, 1.0)

    def test_background_analyze_waits_before_model(self):
        called = {}

        def fake_completion(prompt, model_config, enqueued_at=None):
            called["at"] = time.monotonic()
            return None

        with mock.patch.object(llm.config, "LORE_IDLE_SECONDS", 0.2), \
                mock.patch.object(llm, "_LAST_ACTIVITY", 0.0), \
                mock.patch.object(llm.web_search, "fetch_character_lore", return_value=""), \
                mock.patch.object(llm, "_lore_completion", side_effect=fake_completion):
            llm.note_activity()
            started = time.monotonic()
            llm.background_analyze(
                "Alice", "Alice: hi", {"provider": "ollama", "model": "x"}
            )

        self.assertIn("at", called)
        self.assertGreaterEqual(called["at"] - started, 0.15)


class LoreTruncatedRetryTests(unittest.TestCase):
    """Обрезанный по длине ответ лора не блокирует персонажа на 10 минут."""

    def setUp(self):
        with llm._LORE_LOCK:
            llm._LORE_INFLIGHT.clear()
            llm._LORE_LAST_ATTEMPT.clear()
            llm._LORE_RETRY_OVERRIDE.clear()
        idle = mock.patch.object(llm.config, "LORE_IDLE_SECONDS", 0.0)
        idle.start()
        self.addCleanup(idle.stop)
        web = mock.patch.object(llm.web_search, "fetch_character_lore", return_value="")
        web.start()
        self.addCleanup(web.stop)
        saver = mock.patch.object(llm, "save_character")
        self.addCleanup(saver.stop)
        saver.start()

    def _run(self, truncated, raw):
        def fake_completion(prompt, model_config, enqueued_at=None):
            llm._LORE_CALL_STATE.truncated = truncated
            return raw

        with mock.patch.object(llm, "_lore_completion", side_effect=fake_completion):
            llm.background_analyze(
                "Alice", "Alice: hi", {"provider": "ollama", "model": "x"}
            )

    def test_truncated_json_gets_short_cooldown(self):
        self._run(True, '{"Alice": {"description": "обрезано')
        with llm._LORE_LOCK:
            self.assertEqual(llm._LORE_RETRY_OVERRIDE.get("Alice"), 30.0)
        # Сразу после неудачи повтор не нужен, но через 30 с — уже можно.
        self.assertTrue(llm._lore_should_skip("Alice"))

    def test_unparsed_without_truncation_keeps_long_cooldown(self):
        self._run(False, "not json at all")
        with llm._LORE_LOCK:
            self.assertNotIn("Alice", llm._LORE_RETRY_OVERRIDE)
        self.assertTrue(llm._lore_should_skip("Alice"))


class LoreRequestShapeTests(unittest.TestCase):
    """Лор просит короткий ответ без manner — чтобы не занимать модель надолго."""

    def test_short_answer_and_enqueued_at(self):
        provider = mock.Mock()
        provider.label = "Ollama"
        provider.generate.return_value = (
            '{"Alice": {"description": "Хранительница маяка"}}'
        )
        with mock.patch.object(llm, "_ollama_model_ready", return_value=(True, "")), \
                mock.patch.object(llm, "make_provider", return_value=provider):
            llm._lore_completion(
                "prompt", {"provider": "ollama", "model": "x"},
                enqueued_at=time.perf_counter(),
            )

        kwargs = provider.generate.call_args.kwargs
        self.assertEqual(kwargs["max_tokens"], 80)
        self.assertIn("enqueued_at", kwargs)
        provider.close.assert_called_once()

    def test_lore_max_tokens_comes_from_config(self):
        provider = mock.Mock()
        provider.label = "Ollama"
        provider.generate.return_value = "{}"
        with mock.patch.object(llm.config, "LORE_MAX_TOKENS", 40), \
                mock.patch.object(llm, "_ollama_model_ready", return_value=(True, "")), \
                mock.patch.object(llm, "make_provider", return_value=provider):
            llm._lore_completion("prompt", {"provider": "ollama", "model": "x"})
        self.assertEqual(provider.generate.call_args.kwargs["max_tokens"], 40)


if __name__ == "__main__":
    unittest.main()
