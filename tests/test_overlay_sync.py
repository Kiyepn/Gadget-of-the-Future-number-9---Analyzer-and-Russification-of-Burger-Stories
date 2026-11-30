# tests/test_overlay_sync.py
"""Живое применение темы/настроек оверлея без перезапуска переводчика.

Лаунчер сохраняет settings.json при смене темы; цикл захвата должен заметить
изменение mtime и отдать свежие настройки в Overlay.update_config().
"""

import os
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import main as main_module  # noqa: E402


class OverlaySettingsSyncTests(unittest.TestCase):
    def setUp(self):
        self._old_overlay = main_module._overlay
        self._old_mtime = main_module._SETTINGS_MTIME
        main_module._SETTINGS_MTIME = None
        self.addCleanup(self._restore)

    def _restore(self):
        main_module._overlay = self._old_overlay
        main_module._SETTINGS_MTIME = self._old_mtime

    def test_new_theme_pushed_once_per_file_change(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "settings.json")
            with open(path, "w", encoding="utf-8") as stream:
                stream.write("{}")

            overlay = mock.Mock()
            fresh = {"overlay_accent": "blue", "launcher_theme": "blue"}
            with mock.patch.object(main_module, "_overlay", overlay), \
                    mock.patch.object(
                        main_module, "settings_path", return_value=path
                    ), mock.patch.object(
                        main_module, "load_settings", return_value=fresh
                    ):
                main_module._sync_overlay_settings()
                overlay.update_config.assert_called_once_with(fresh)

                # mtime не менялся — повторно не дёргаем оверлей.
                main_module._sync_overlay_settings()
                self.assertEqual(overlay.update_config.call_count, 1)

                # Лаунчер переписал settings.json — применяем снова.
                time.sleep(0.02)
                with open(path, "w", encoding="utf-8") as stream:
                    stream.write('{"launcher_theme": "green"}')
                os.utime(path, None)
                main_module._sync_overlay_settings()
                self.assertEqual(overlay.update_config.call_count, 2)

    def test_no_overlay_is_safe(self):
        with mock.patch.object(main_module, "_overlay", None):
            main_module._sync_overlay_settings()  # не должно быть исключения

    def test_unreadable_settings_do_not_crash(self):
        overlay = mock.Mock()
        with mock.patch.object(main_module, "_overlay", overlay), \
                mock.patch.object(
                    main_module, "settings_path", side_effect=OSError("no file")
                ):
            main_module._sync_overlay_settings()
        overlay.update_config.assert_not_called()


if __name__ == "__main__":
    unittest.main()
