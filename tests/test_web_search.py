# tests/test_web_search.py
"""Фильтр веб-поиска и бюджет веб-фазы (1.6.1).

DuckDuckGo должен получать только реальные имена/термины — не кнопки меню
(Upload, Continue, Welcome), не служебные начала фраз (The, Then, He) и не
подписи говорящего («Alice: ...»). На кадр — не больше двух кандидатов, а вся
веб-фаза ограничена WEB_BUDGET_SECONDS; кэш бюджет не тратит.
"""

import os
import shutil
import sys
import tempfile
import time
import unittest
from unittest import mock

import requests

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from brain import paths as paths_mod  # noqa: E402
from brain import web_search as ws  # noqa: E402


class TempDataDirCase(unittest.TestCase):
    """Изолированная папка data/ — чтобы не трогать кэш пользователя."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="gadget_web_")
        self._old_env = os.environ.get("GADGET_DATA_DIR")
        os.environ["GADGET_DATA_DIR"] = self.tmp
        paths_mod.resolve_data_dir(force=True)
        # «Оффлайн-пауза» — глобальная; тесты не должны влиять друг на друга.
        self._offline_until = ws._OFFLINE_UNTIL
        ws._OFFLINE_UNTIL = 0.0

    def tearDown(self):
        ws._OFFLINE_UNTIL = self._offline_until
        if self._old_env is None:
            os.environ.pop("GADGET_DATA_DIR", None)
        else:
            os.environ["GADGET_DATA_DIR"] = self._old_env
        paths_mod.resolve_data_dir(force=True)
        shutil.rmtree(self.tmp, ignore_errors=True)


class ValidTermTests(unittest.TestCase):
    def test_ui_terms_are_rejected(self):
        for term in ("Upload", "Continue", "Welcome", "Settings", "Options",
                     "Back", "Save", "Load", "Quit", "Pause", "Menu", "Start"):
            self.assertFalse(ws.is_valid_search_term(term), term)

    def test_real_names_are_accepted(self):
        for term in ("Vaelith", "Vaelith Dorn", "Jia Xichun", "N Corp", "NPCs"):
            self.assertTrue(ws.is_valid_search_term(term), term)

    def test_very_short_abbreviation_rejected(self):
        # Правило плана: слово короче 4 символов не ищем.
        self.assertFalse(ws.is_valid_search_term("NPC"))

    def test_short_words_rejected(self):
        self.assertFalse(ws.is_valid_search_term("Abc"))
        self.assertFalse(ws.is_valid_search_term("I"))

    def test_lowercase_single_word_rejected(self):
        self.assertFalse(ws.is_valid_search_term("vaelith"))

    def test_empty_rejected(self):
        self.assertFalse(ws.is_valid_search_term(""))
        self.assertFalse(ws.is_valid_search_term(None))


class CandidateExtractionTests(unittest.TestCase):
    def test_ui_word_alone_gives_nothing(self):
        # Ровно эти слова искались в логе 1.6.0.
        self.assertEqual(ws.extract_candidate_terms("Upload"), [])
        self.assertEqual(ws.extract_candidate_terms("Continue"), [])

    def test_sentence_starters_are_not_candidates(self):
        for text in ("The door opened", "Then he left", "And so it began",
                     "He waited", "She smiled"):
            self.assertEqual(ws.extract_candidate_terms(text), [], text)

    def test_name_at_line_start_is_a_candidate(self):
        self.assertEqual(ws.extract_candidate_terms("Vaelith nodded slowly"), ["Vaelith"])

    def test_speaker_label_is_skipped(self):
        self.assertEqual(ws.extract_candidate_terms("Vaelith: hello"), [])

    def test_name_after_speaker_label_is_found(self):
        self.assertEqual(
            ws.extract_candidate_terms("Alice: Vaelith, wait!"), ["Vaelith"]
        )

    def test_sentence_start_welcome_is_not_a_name(self):
        text = ("Welcome to Yandere Simulator! Yandere Simulator is the type of "
                "game that is periodically updated.")
        self.assertEqual(ws.extract_candidate_terms(text), ["Yandere Simulator"])

    def test_mid_sentence_name_is_found(self):
        self.assertEqual(
            ws.extract_candidate_terms("the Vaelith Dorn artifact"),
            ["Vaelith Dorn"],
        )

    def test_first_person_and_short_words_ignored(self):
        self.assertEqual(ws.extract_candidate_terms("I should go back"), [])
        self.assertEqual(ws.extract_candidate_terms("Me: hello"), [])

    def test_multi_word_name_kept(self):
        self.assertEqual(
            ws.extract_candidate_terms("She spoke to Jia Xichun yesterday."),
            ["Jia Xichun"],
        )

    def test_lowercase_jargon_not_taken_by_heuristic(self):
        self.assertEqual(ws.extract_candidate_terms("upload the file first"), [])

    def test_leading_stopword_is_stripped(self):
        # Служебное слово не должно склеиваться с именем в запрос.
        self.assertEqual(ws.extract_candidate_terms("Welcome, Alice!"), ["Alice"])
        self.assertEqual(ws.extract_candidate_terms("Hey, Vaelith."), ["Vaelith"])

    def test_new_york_is_a_term(self):
        self.assertEqual(
            ws.extract_candidate_terms("I left New York yesterday."), ["New York"]
        )

    def test_sentence_boundary_does_not_glue_names(self):
        self.assertEqual(
            ws.extract_candidate_terms("He saw Vaelith Dorn. Then Alice left."),
            ["Vaelith Dorn", "Alice"],
        )

    def test_at_most_two_candidates(self):
        text = "I saw Vaelith Dorn, then Jia Xichun, then Ryoshu Kurokawa."
        self.assertEqual(len(ws.extract_candidate_terms(text)), 2)

    def test_game_control_labels_are_not_candidates(self):
        # Из лога 1.6.1: в DuckDuckGo уходили Mash и CTRL.
        self.assertEqual(ws.extract_candidate_terms("Mash CTRL to skip"), [])
        self.assertEqual(ws.extract_candidate_terms("Press CTRL and hold SHIFT"), [])
        self.assertEqual(ws.extract_candidate_terms("Mouse aim shoot jump"), [])

    def test_empty_input(self):
        self.assertEqual(ws.extract_candidate_terms(""), [])
        self.assertEqual(ws.extract_candidate_terms(None), [])


class FrequentWordFilterTests(unittest.TestCase):
    """Словарь частых английских слов, формы глаголов и склейки OCR."""

    def test_common_words_rejected(self):
        for term in ("Approach", "Excellent", "Enter", "Hold"):
            self.assertFalse(ws.is_valid_search_term(term), term)

    def test_inflected_common_words_rejected(self):
        self.assertFalse(ws.is_valid_search_term("Causing"))
        self.assertFalse(ws.is_valid_search_term("Needed"))
        self.assertEqual(ws.extract_candidate_terms("Causing Distractions"), [])

    def test_ocr_glued_word_rejected_by_length(self):
        # «Killer needed» склеилось OCR в одно слово из 13 букв.
        self.assertGreater(len("Killerneeded"), ws._MAX_SINGLE_WORD_LEN)
        self.assertFalse(ws.is_valid_search_term("Killerneeded"))
        self.assertEqual(ws.extract_candidate_terms("Killerneeded"), [])

    def test_names_ending_like_inflections_survive(self):
        # Ahmed/Jared/Emily заканчиваются на -ed/-ly, но это имена, не формы.
        for name in ("Ahmed", "Jared", "Emily"):
            self.assertTrue(ws.is_valid_search_term(name), name)

    def test_common_english_names_are_filtered(self):
        # Побочный эффект словаря: частые английские имена тоже не ищутся.
        # Для реплик «Имя: ...» и многословных имён это неважно.
        self.assertFalse(ws.is_valid_search_term("John"))
        self.assertFalse(ws.is_valid_search_term("Michael"))

    def test_rare_names_still_candidates(self):
        self.assertEqual(ws.extract_candidate_terms("Vaelith nodded slowly"), ["Vaelith"])
        for text in ("Approach the counter", "Excellent work", "Causing Distractions"):
            self.assertEqual(ws.extract_candidate_terms(text), [], text)

    def test_ocr_garbage_like_witn_remains_a_candidate(self):
        # Честное ограничение: такое фильтр не лечит, ущерб ограничен
        # бюджетом веб-фазы (3 с на кадр).
        self.assertEqual(ws.extract_candidate_terms("Witn"), ["Witn"])

    def test_new_york_still_allowed(self):
        self.assertEqual(
            ws.extract_candidate_terms("I left New York yesterday."), ["New York"]
        )


class WebBudgetTests(TempDataDirCase):
    """Веб-фаза кадра ограничена по времени, кэш бюджет не тратит."""

    def test_slow_network_is_capped_by_budget(self):
        calls = []

        def slow(term, timeout=8, deadline=None):
            calls.append(timeout)
            time.sleep(timeout)
            return f"ctx:{term}"

        with mock.patch.object(ws, "search_duckduckgo", side_effect=slow):
            started = time.monotonic()
            result, newly, stats = ws.lookup_terms(
                ["Vaelith Dorn", "Jia Xichun"],
                budget_seconds=3,
                timeout=8,
                request_timeout_max=2,
                min_request_seconds=0.5,
            )
            elapsed = time.monotonic() - started

        self.assertLessEqual(elapsed, 3.5)
        self.assertLessEqual(stats["searched"], 2)
        self.assertTrue(calls)
        # Каждый запрос не дольше WEB_REQUEST_TIMEOUT_MAX (2 с).
        self.assertTrue(all(value <= 2.0 for value in calls), calls)
        self.assertIn("Vaelith Dorn", result)

    def test_budget_covers_both_http_steps(self):
        # Один поиск делает до двух HTTP-запросов; бюджет должен покрывать оба.
        def slow_instant(query, timeout=8):
            time.sleep(timeout)
            return ""

        def slow_html(query, timeout=8):
            time.sleep(timeout)
            return ""

        with mock.patch.object(ws, "_instant_answer", side_effect=slow_instant), \
                mock.patch.object(ws, "_html_search", side_effect=slow_html):
            started = time.perf_counter()
            result, newly, stats = ws.lookup_terms(
                ["Vaelith Dorn"], budget_seconds=1.0, timeout=8,
                request_timeout_max=2, min_request_seconds=0.2,
            )
            elapsed = time.perf_counter() - started

        self.assertLessEqual(elapsed, 1.4)
        self.assertEqual(stats["searched"], 1)

    def test_budget_skips_next_term_when_exhausted(self):
        calls = []

        def slow_instant(query, timeout=8):
            calls.append(query)
            time.sleep(timeout)
            return ""

        with mock.patch.object(ws, "_instant_answer", side_effect=slow_instant), \
                mock.patch.object(ws, "_html_search", return_value=""):
            started = time.perf_counter()
            result, newly, stats = ws.lookup_terms(
                ["Vaelith Dorn", "Jia Xichun"], budget_seconds=1.0, timeout=8,
                request_timeout_max=2, min_request_seconds=0.2,
            )
            elapsed = time.perf_counter() - started

        self.assertLessEqual(elapsed, 1.4)
        self.assertEqual(stats["searched"], 1)
        self.assertEqual(len(calls), 1)  # второй термин не стартовал

    def test_cache_hit_does_not_spend_budget(self):
        ws._save_cache({"vaelith dorn": "cached context"})
        with mock.patch.object(
            ws, "search_duckduckgo", side_effect=AssertionError("no network")
        ):
            result, newly, stats = ws.lookup_terms(
                ["Vaelith Dorn"], budget_seconds=3
            )
        self.assertEqual(stats["searched"], 0)
        self.assertEqual(newly, [])
        self.assertEqual(result["Vaelith Dorn"], "cached context")

    def test_tiny_budget_starts_no_request(self):
        with mock.patch.object(ws, "search_duckduckgo") as search:
            result, newly, stats = ws.lookup_terms(
                ["Vaelith Dorn"], budget_seconds=0.1, min_request_seconds=0.5
            )
        search.assert_not_called()
        self.assertEqual(stats["searched"], 0)
        self.assertEqual(result, {})


class OfflinePauseTests(TempDataDirCase):
    """Оффлайн-пауза — только при сетевой ошибке, а не при пустом ответе.

    Пустой ответ (0 результатов) — нормальный случай: fallback-запросы
    fetch_character_lore должны продолжаться. Пауза включается только тогда,
    когда _instant_answer/_html_search получили requests.RequestException.
    """

    def test_empty_result_does_not_set_offline_pause(self):
        with mock.patch.object(ws, "_instant_answer", return_value="") as instant, \
                mock.patch.object(ws, "_html_search", return_value="") as html:
            self.assertEqual(ws.search_duckduckgo("Vaelith Dorn"), "")

        instant.assert_called_once()
        html.assert_called_once()
        self.assertEqual(ws._OFFLINE_UNTIL, 0.0)

    def test_empty_result_keeps_fetch_character_lore_fallback_alive(self):
        snippet = '<a class="result__snippet">Vaelith is the keeper of the lighthouse.</a>'
        with mock.patch.object(ws, "_instant_answer", return_value="") as instant, \
                mock.patch.object(
                    ws, "_html_search", side_effect=["", snippet]
                ) as html:
            lore = ws.fetch_character_lore("Vaelith")

        self.assertEqual(lore, "Vaelith is the keeper of the lighthouse.")
        self.assertEqual(ws._OFFLINE_UNTIL, 0.0)
        # Первый запрос ничего не нашёл, но fallback-запрос всё равно ушёл в сеть.
        self.assertEqual(instant.call_count, 2)
        self.assertEqual(html.call_count, 2)

    def test_all_fallback_queries_are_tried_after_empty_results(self):
        with mock.patch.object(ws, "_instant_answer", return_value="") as instant, \
                mock.patch.object(ws, "_html_search", return_value="") as html:
            self.assertEqual(ws.fetch_character_lore("Vaelith"), "")

        self.assertEqual(instant.call_count, 3)
        self.assertEqual(html.call_count, 3)
        self.assertEqual(ws._OFFLINE_UNTIL, 0.0)

    def test_instant_answer_request_exception_sets_pause_and_stops_network(self):
        with mock.patch.object(
            ws.requests, "get", side_effect=requests.Timeout("timed out")
        ) as get:
            self.assertEqual(ws.search_duckduckgo("Vaelith Dorn"), "")
            self.assertGreater(ws._OFFLINE_UNTIL, time.time())
            # Пауза уже действует: следующий поиск в сеть не идёт.
            self.assertEqual(ws.search_duckduckgo("Jia Xichun"), "")

        self.assertEqual(get.call_count, 1)

    def test_html_search_request_exception_sets_pause(self):
        with mock.patch.object(ws, "_instant_answer", return_value=""), \
                mock.patch.object(
                    ws.requests, "get", side_effect=requests.ConnectionError("refused")
                ) as get:
            self.assertEqual(ws.search_duckduckgo("Vaelith Dorn"), "")
            self.assertGreater(ws._OFFLINE_UNTIL, time.time())

        self.assertEqual(get.call_count, 1)

    def test_network_error_from_fetch_character_lore_stops_next_queries(self):
        with mock.patch.object(
            ws.requests, "get", side_effect=requests.ConnectionError("offline")
        ) as get:
            self.assertEqual(ws.fetch_character_lore("Vaelith"), "")

        # Первый запрос упал по сети, пауза включилась — остальные не пошли.
        self.assertEqual(get.call_count, 1)
        self.assertGreater(ws._OFFLINE_UNTIL, time.time())

    def test_helpers_propagate_request_exceptions(self):
        with mock.patch.object(
            ws.requests, "get", side_effect=requests.Timeout("timed out")
        ):
            with self.assertRaises(requests.RequestException):
                ws._instant_answer("Vaelith")
            with self.assertRaises(requests.RequestException):
                ws._html_search("Vaelith")

    def test_json_decode_error_is_empty_without_pause(self):
        response = mock.Mock()
        response.json.side_effect = requests.exceptions.JSONDecodeError(
            "Expecting value", "", 0
        )
        response.text = "no snippets in this html"
        with mock.patch.object(ws.requests, "get", return_value=response):
            self.assertEqual(ws.search_duckduckgo("Vaelith Dorn"), "")
        self.assertEqual(ws._OFFLINE_UNTIL, 0.0)

    def test_parse_error_is_empty_without_pause(self):
        response = mock.Mock()
        response.json.side_effect = ValueError("Expecting value")
        response.text = "no snippets in this html"
        with mock.patch.object(ws.requests, "get", return_value=response):
            self.assertEqual(ws.search_duckduckgo("Vaelith Dorn"), "")
        self.assertEqual(ws._OFFLINE_UNTIL, 0.0)

    def test_read_error_while_parsing_json_still_sets_pause(self):
        # Сетевая ошибка при чтении тела ответа — не «битый JSON».
        response = mock.Mock()
        response.json.side_effect = requests.ConnectionError("connection lost")
        with mock.patch.object(ws.requests, "get", return_value=response):
            self.assertEqual(ws.search_duckduckgo("Vaelith Dorn"), "")
        self.assertGreater(ws._OFFLINE_UNTIL, time.time())

    def test_unexpected_error_is_empty_without_pause(self):
        with mock.patch.object(ws.requests, "get", side_effect=RuntimeError("boom")):
            self.assertEqual(ws.search_duckduckgo("Vaelith Dorn"), "")
        self.assertEqual(ws._OFFLINE_UNTIL, 0.0)


if __name__ == "__main__":
    unittest.main()
