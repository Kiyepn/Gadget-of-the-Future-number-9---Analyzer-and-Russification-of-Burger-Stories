# tests/test_logging.py
"""Изоляция журнала: тесты не должны писать в боевой data/gadget.log.

GUI-тест создаёт лаунчер, тот вызывает setup_logging(), и раньше весь прогон
тестов дописывался в журнал пользователя (13 КБ мусора). Теперь файловый
хендлер создаётся только вне тестового процесса.
"""

import logging
import logging.handlers
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from brain import logging_setup  # noqa: E402


class FileHandlerIsolationTests(unittest.TestCase):
    def setUp(self):
        self.root = logging.getLogger()
        self.before = list(self.root.handlers)
        self.addCleanup(self._restore)

    def _remove_added_handlers(self):
        """Закрывает хендлеры, добавленные тестом (иначе tmpdir не удалится)."""
        for handler in list(self.root.handlers):
            if handler not in self.before:
                self.root.removeHandler(handler)
                handler.close()
        logging_setup._configured = False

    def _restore(self):
        self._remove_added_handlers()

    def test_test_process_is_detected(self):
        self.assertTrue(logging_setup._running_under_tests())

    def test_no_file_handler_in_test_process(self):
        logging_setup._configured = False
        logging_setup.setup_logging(logging.INFO)

        file_handlers = [
            handler for handler in logging.getLogger().handlers
            if isinstance(handler, logging.handlers.RotatingFileHandler)
        ]
        self.assertEqual(file_handlers, [])

    def test_file_handler_created_outside_tests(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(
                logging_setup, "_running_under_tests", return_value=False
            ), mock.patch.object(logging_setup, "data_dir", return_value=tmp):
                logging_setup._configured = False
                path = logging_setup.setup_logging(logging.INFO)
                logging.getLogger("probe").info("hello")

                for handler in logging.getLogger().handlers:
                    handler.flush()

                self.assertTrue(os.path.exists(path))
                with open(path, encoding="utf-8") as stream:
                    self.assertIn("hello", stream.read())

                # Закрываем файл до выхода из TemporaryDirectory.
                self._remove_added_handlers()


if __name__ == "__main__":
    unittest.main()
