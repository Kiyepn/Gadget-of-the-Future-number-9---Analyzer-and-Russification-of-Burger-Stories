# tests/test_launcher.py
"""Тесты чистой логики лаунчера (v1.5.1).

Окно здесь не создаётся: проверяются только модульные хелперы, которые
используются в UI (темы, сравнение имён моделей Ollama, форматирование
объёма, путь к рабочему столу). Сам UI проверяется скриншотами вручную.
"""

import contextlib
import json
import os
import shutil
import sys
import tempfile
import types
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import gui_launcher as launcher  # noqa: E402


class ThemeTests(unittest.TestCase):
    def tearDown(self):
        launcher.apply_theme("violet")

    def test_unknown_theme_falls_back_to_violet(self):
        self.assertEqual(launcher.apply_theme("tesseract"), "violet")
        self.assertEqual(launcher.apply_theme(""), "violet")

    def test_theme_switches_accent_colors(self):
        launcher.apply_theme("blue")
        blue_accent = launcher.ACCENT
        launcher.apply_theme("green")
        self.assertNotEqual(blue_accent, launcher.ACCENT)
        self.assertEqual(launcher.ACCENT, launcher.THEMES["green"]["accent"])

    def test_all_declared_themes_exist(self):
        for name in launcher.THEME_LABELS.values():
            self.assertIn(name, launcher.THEMES)


class ModelNameTests(unittest.TestCase):
    def test_explicit_tag(self):
        self.assertEqual(launcher.normalize_model_name("translategemma:4b"), ("translategemma", "4b"))

    def test_implicit_latest(self):
        self.assertEqual(launcher.normalize_model_name("qwen2.5"), ("qwen2.5", "latest"))

    def test_matching_with_and_without_tag(self):
        self.assertTrue(launcher.model_names_match("qwen2.5", "qwen2.5:latest"))
        self.assertTrue(launcher.model_names_match("QWEN2.5:3B", "qwen2.5:3b"))
        self.assertFalse(launcher.model_names_match("qwen2.5:3b", "qwen2.5:7b"))
        self.assertFalse(launcher.model_names_match("", "qwen2.5:3b"))


class OllamaModelCatalogTests(unittest.TestCase):
    """Каталог моделей: четыре варианта, подписи, типы, значения по умолчанию."""

    EXPECTED = {
        "qwen2.5:3b": "qwen2.5:3b (Лёгкая / 4 ГБ)",
        "translategemma:4b": "translategemma:4b (Баланс / 6–8 ГБ)",
        "translategemma:12b": "translategemma:12b (Мощная / 12 ГБ)",
        "translategemma:12b-it-q8_0": "translategemma:12b-it-q8_0 (Максимум / 16 ГБ)",
    }

    def test_requested_variants_are_in_catalog(self):
        self.assertEqual(set(launcher.OLLAMA_MODELS), set(self.EXPECTED))
        self.assertEqual(launcher.OLLAMA_MODEL_LABELS, list(self.EXPECTED.values()))

    def test_labels_show_tier_and_size(self):
        for label in launcher.OLLAMA_MODEL_LABELS:
            self.assertIn("(", label)
            self.assertIn(" / ", label)

    def test_label_roundtrip(self):
        for model, label in self.EXPECTED.items():
            self.assertEqual(launcher.MODEL_BY_LABEL[label], model)

    def test_model_kinds(self):
        self.assertEqual(launcher.OLLAMA_MODEL_KINDS["qwen2.5:3b"], "универсальная")
        for model in (
            "translategemma:4b",
            "translategemma:12b",
            "translategemma:12b-it-q8_0",
        ):
            self.assertEqual(launcher.OLLAMA_MODEL_KINDS[model], "переводчик")

    def test_default_model_is_in_catalog(self):
        self.assertIn(launcher.DEFAULT_OLLAMA_MODEL, launcher.OLLAMA_MODELS)


class OllamaModelSelectionTests(unittest.TestCase):
    """Выбор модели: восстановление из настроек и реакция на смену пункта меню."""

    def _stub(self, model):
        stub = type("Stub", (), {})()
        stub.settings = {"ollama_model": model}
        stub.ollama_model_var = mock.Mock()
        stub.ollama_menu = mock.Mock()
        stub._schedule_persist = mock.Mock()
        stub._set_status = mock.Mock()
        stub._check_ollama_async = mock.Mock()
        return stub

    def test_saved_model_is_preserved(self):
        stub = self._stub("translategemma:12b")
        launcher.TranslatorLauncher._preselect_ollama_model(stub)
        stub.ollama_model_var.set.assert_called_once_with("translategemma:12b")
        stub.ollama_menu.set.assert_called_once_with(
            launcher.OLLAMA_MODELS["translategemma:12b"]
        )

    def test_legacy_model_falls_back_to_default(self):
        # gemma2:9b убран из списка — старые настройки не должны ломать лаунчер.
        stub = self._stub("gemma2:9b")
        launcher.TranslatorLauncher._preselect_ollama_model(stub)
        stub.ollama_model_var.set.assert_called_once_with(
            launcher.DEFAULT_OLLAMA_MODEL
        )
        stub.ollama_menu.set.assert_called_once_with(
            launcher.OLLAMA_MODELS[launcher.DEFAULT_OLLAMA_MODEL]
        )

    def test_menu_selection_maps_label_to_model(self):
        stub = self._stub("translategemma:4b")
        label = launcher.OLLAMA_MODELS["translategemma:12b-it-q8_0"]
        launcher.TranslatorLauncher._on_ollama_model_changed(stub, label)
        stub.ollama_model_var.set.assert_called_once_with(
            "translategemma:12b-it-q8_0"
        )
        stub._schedule_persist.assert_called_once()
        stub._check_ollama_async.assert_called_once()

    def test_unknown_label_is_ignored(self):
        stub = self._stub("translategemma:4b")
        launcher.TranslatorLauncher._on_ollama_model_changed(stub, "чушь")
        stub.ollama_model_var.set.assert_not_called()
        stub._check_ollama_async.assert_not_called()


class OllamaModelStatusTests(unittest.TestCase):
    """Статус после проверки модели: универсальную помечаем предупреждением."""

    def _stub(self):
        stub = type("Stub", (), {})()
        stub.status = None
        stub._set_status = lambda text, kind="info": setattr(stub, "status", text)
        stub._start_model_download = mock.Mock()
        return stub

    def test_universal_model_gets_note(self):
        stub = self._stub()
        launcher.TranslatorLauncher._on_model_checked(stub, "qwen2.5:3b", True)
        self.assertIn("qwen2.5:3b", stub.status)
        self.assertIn("универсальная", stub.status)
        stub._start_model_download.assert_not_called()

    def test_translator_model_has_no_note(self):
        stub = self._stub()
        launcher.TranslatorLauncher._on_model_checked(
            stub, "translategemma:12b", True
        )
        self.assertIn("готова", stub.status)
        self.assertNotIn("универсальная", stub.status)

    def test_missing_model_starts_download(self):
        stub = self._stub()
        launcher.TranslatorLauncher._on_model_checked(stub, "translategemma:12b", False)
        self.assertIn("начинаю загрузку", stub.status)
        stub._start_model_download.assert_called_once()


class FormatBytesTests(unittest.TestCase):
    def test_units(self):
        self.assertEqual(launcher.format_bytes(0), "0 Б")
        self.assertEqual(launcher.format_bytes(1536), "2 КБ")
        self.assertEqual(launcher.format_bytes(5 * 1024 ** 2), "5 МБ")
        self.assertEqual(launcher.format_bytes(3.3 * 1024 ** 3), "3.30 ГБ")

    def test_garbage_does_not_crash(self):
        self.assertEqual(launcher.format_bytes("abc"), "?")
        self.assertEqual(launcher.format_bytes(None), "?")

    def test_speed_units(self):
        self.assertEqual(launcher.format_speed(0), "0 КБ/с")
        self.assertEqual(launcher.format_speed(1024 ** 2 * 12.34), "12.3 МБ/с")
        self.assertEqual(launcher.format_speed(800 * 1024), "800 КБ/с")

    def test_duration_units(self):
        self.assertEqual(launcher.format_duration(0.3), "меньше секунды")
        self.assertEqual(launcher.format_duration(15), "~15 с")
        self.assertEqual(launcher.format_duration(125), "~2 мин 05 с")
        self.assertEqual(launcher.format_duration(3900), "~1 ч 05 мин")


class DownloadTrackerTests(unittest.TestCase):
    """Агрегация прогресса по слоям Ollama: процент, скорость, ETA."""

    def test_single_layer_progress(self):
        tracker = launcher.DownloadTracker()
        info = tracker.update(digest="a", completed=50, total=100, now=0.0)
        self.assertEqual(info["fraction"], 0.5)
        self.assertEqual(info["completed"], 50)
        self.assertEqual(info["total"], 100)
        self.assertIsNone(info["eta"])  # без истории скорость ещё неизвестна

    def test_multiple_layers_are_summed(self):
        tracker = launcher.DownloadTracker()
        tracker.update(digest="a", completed=100, total=100, now=0.0)
        info = tracker.update(digest="b", completed=0, total=300, now=1.0)
        self.assertEqual(info["total"], 400)
        self.assertEqual(info["completed"], 100)
        self.assertAlmostEqual(info["fraction"], 0.25)

    def test_speed_and_eta_after_steady_progress(self):
        tracker = launcher.DownloadTracker()
        # 10 МБ/с: за 5 секунд прошли 50 МБ из 100 МБ
        for second in range(6):
            info = tracker.update(
                digest="a", completed=second * 10 * 1024 ** 2,
                total=100 * 1024 ** 2, now=float(second),
            )
        self.assertAlmostEqual(info["fraction"], 0.5, places=3)
        self.assertAlmostEqual(info["speed"] / (1024 ** 2), 10.0, places=1)
        self.assertAlmostEqual(info["eta"], 5.0, places=1)

    def test_no_total_means_indeterminate(self):
        tracker = launcher.DownloadTracker()
        info = tracker.update(digest=None, completed=None, total=None, now=0.0)
        self.assertIsNone(info["fraction"])
        self.assertIsNone(info["eta"])

    def test_eta_absent_when_speed_zero(self):
        tracker = launcher.DownloadTracker()
        tracker.update(digest="a", completed=0, total=100, now=0.0)
        info = tracker.update(digest="a", completed=0, total=100, now=3.0)
        self.assertEqual(info["speed"], 0.0)
        self.assertIsNone(info["eta"])


class DesktopTests(unittest.TestCase):
    def test_desktop_dir_exists(self):
        path = launcher.desktop_dir()
        self.assertTrue(os.path.isdir(path), path)

    def test_shortcut_path_is_lnk(self):
        app = type("Stub", (), {})()
        path = os.path.join(launcher.desktop_dir(), "Gadget Test Shortcut.lnk")
        self.assertTrue(path.endswith(".lnk"))


class ThemeUnificationTests(unittest.TestCase):
    """Тема лаунчера и цвет карточки перевода — одна настройка."""

    def test_theme_sets_overlay_accent(self):
        from brain.settings import _sanitize

        data = _sanitize({"launcher_theme": "mono", "overlay_accent": "violet"})
        self.assertEqual(data["launcher_theme"], "mono")
        self.assertEqual(data["overlay_accent"], "mono")

    def test_legacy_overlay_accent_becomes_theme(self):
        from brain.settings import _sanitize

        data = _sanitize({"launcher_theme": "", "overlay_accent": "orange"})
        self.assertEqual(data["launcher_theme"], "orange")
        self.assertEqual(data["overlay_accent"], "orange")

    def test_unknown_theme_falls_back_and_stays_in_sync(self):
        from brain.settings import _sanitize

        data = _sanitize({"launcher_theme": "tesseract"})
        self.assertEqual(data["launcher_theme"], "violet")
        self.assertEqual(data["overlay_accent"], "violet")

    def test_new_accents_exist_in_overlay_palette(self):
        from brain.overlay import ACCENTS

        for name in ("crimson", "mono"):
            self.assertIn(name, ACCENTS)


class FakeButton:
    def __init__(self):
        self.state = "normal"

    def configure(self, **kwargs):
        if "state" in kwargs:
            self.state = kwargs["state"]


class FakeProcess:
    def __init__(self, alive=True):
        self._alive = alive

    def poll(self):
        return None if self._alive else 0


class RunButtonsSyncTests(unittest.TestCase):
    """После смены темы кнопки должны отражать реально запущенный переводчик."""

    def _fake_launcher(self, running, testing=False, pending=False):
        stub = type("Stub", (), {})()
        stub.process = FakeProcess(alive=running) if running else None
        stub._test_process = FakeProcess(alive=True) if testing else None
        stub._launch_pending = pending
        stub.launch_btn = FakeButton()
        stub.stop_btn = FakeButton()
        stub.test_overlay_btn = FakeButton()
        stub.status_text = None
        stub._set_status = lambda text, kind="info": setattr(stub, "status_text", text)
        return stub

    def test_running_translator_enables_stop(self):
        stub = self._fake_launcher(running=True)
        launcher.TranslatorLauncher._sync_run_buttons(stub)
        self.assertEqual(stub.launch_btn.state, "disabled")
        self.assertEqual(stub.stop_btn.state, "normal")
        self.assertIn("уже запущен", stub.status_text)

    def test_stopped_translator_enables_launch(self):
        stub = self._fake_launcher(running=False)
        launcher.TranslatorLauncher._sync_run_buttons(stub)
        self.assertEqual(stub.launch_btn.state, "normal")
        self.assertEqual(stub.stop_btn.state, "disabled")
        self.assertIsNone(stub.status_text)

    def test_pending_launch_disables_start_and_allows_stop(self):
        # Гонка: тема сменилась, пока шла проверка модели — процесса ещё нет.
        stub = self._fake_launcher(running=False, pending=True)
        launcher.TranslatorLauncher._sync_run_buttons(stub)
        self.assertEqual(stub.launch_btn.state, "disabled")
        self.assertEqual(stub.stop_btn.state, "normal")
        self.assertIn("Запускаю", stub.status_text)

    def test_running_wins_over_pending(self):
        stub = self._fake_launcher(running=True, pending=True)
        launcher.TranslatorLauncher._sync_run_buttons(stub)
        self.assertEqual(stub.stop_btn.state, "normal")
        self.assertIn("уже запущен", stub.status_text)

    def test_running_overlay_test_disables_button(self):
        stub = self._fake_launcher(running=False, testing=True)
        launcher.TranslatorLauncher._sync_run_buttons(stub)
        self.assertEqual(stub.test_overlay_btn.state, "disabled")

    def test_finished_process_counts_as_stopped(self):
        stub = self._fake_launcher(running=True)
        stub.process = FakeProcess(alive=False)
        launcher.TranslatorLauncher._sync_run_buttons(stub)
        self.assertEqual(stub.launch_btn.state, "normal")
        self.assertEqual(stub.stop_btn.state, "disabled")


class LauncherGuiTests(unittest.TestCase):
    """Проверки на реальном окне: скролл и кнопки при смене темы."""

    def setUp(self):
        try:
            self.app = launcher.TranslatorLauncher()
        except Exception as exc:  # pragma: no cover - зависит от окружения
            self.skipTest(f"нет GUI: {exc}")
        self.app.update()

    def tearDown(self):
        try:
            self.app.destroy()
        except Exception:
            pass
        launcher.apply_theme("violet")

    def test_theme_change_keeps_scroll_position(self):
        canvas = self.app.body._parent_canvas
        canvas.yview_moveto(0.5)
        self.app.update()
        before = canvas.yview()[0]
        self.assertGreater(before, 0.2)  # прокрутка реально ушла вниз

        self.app.settings["launcher_theme"] = "blue"
        self.app._rebuild_ui()
        self.app.update()

        after = self.app.body._parent_canvas.yview()[0]
        self.assertAlmostEqual(before, after, delta=0.05)

    def test_theme_change_during_pending_launch_keeps_buttons_sane(self):
        # Имитируем «модель ещё проверяется»: процесса нет, запуск в процессе.
        self.app.process = None
        self.app._launch_pending = True
        self.app.settings["launcher_theme"] = "blue"
        self.app._rebuild_ui()
        self.app.update()

        self.assertEqual(self.app.launch_btn.cget("state"), "disabled")
        self.assertEqual(self.app.stop_btn.cget("state"), "normal")

        self.app.stop()
        self.assertFalse(self.app._launch_pending)
        self.assertEqual(self.app.launch_btn.cget("state"), "normal")
        self.assertEqual(self.app.stop_btn.cget("state"), "disabled")

    def test_capture_card_widgets_exist_and_match_settings(self):
        # v1.7.0: карточка «Захват текста» строится вместе с окном, а начальный
        # режим берётся из настроек (реальные настройки здесь не записываются).
        for name in (
            "_capture_card",
            "capture_mode_seg", "capture_hint",
            "hook_status_label", "hook_install_btn", "hook_uninstall_btn",
            "clipboard_hook_var", "clipboard_target_hint",
            "screen_hook_var", "screen_region_label",
            "select_region_btn", "clear_region_btn",
        ):
            self.assertTrue(hasattr(self.app, name), name)

        mode = self.app.settings.get("capture_mode", "hook")
        self.assertEqual(
            self.app.capture_mode_seg.get(),
            launcher.CAPTURE_MODE_KEYS.get(mode, "Хуки (рекомендовано)"),
        )
        self.assertEqual(
            self.app.screen_region_label.cget("text"),
            launcher.format_region(self.app.settings.get("hook_screen_region")),
        )


class OverlayAccentTests(unittest.TestCase):
    """Статусы оверлея красятся темой; красный остаётся только для ошибок."""

    def _overlay(self, mode="status", kind="ok", accent="orange"):
        from brain.overlay import Overlay

        overlay = object.__new__(Overlay)
        overlay._mode = mode
        overlay._status_kind = kind
        overlay._accent = accent
        return overlay

    def test_ok_status_uses_theme_accent(self):
        from brain.overlay import ACCENTS

        self.assertEqual(self._overlay(kind="ok", accent="orange")._accent_color(), ACCENTS["orange"])
        self.assertEqual(self._overlay(kind="ok", accent="mono")._accent_color(), ACCENTS["mono"])

    def test_error_status_stays_red(self):
        from brain.overlay import STATUS_ERROR

        self.assertEqual(self._overlay(kind="error")._accent_color(), STATUS_ERROR)

    def test_translation_uses_theme_accent(self):
        from brain.overlay import ACCENTS

        self.assertEqual(
            self._overlay(mode="translation", accent="green")._accent_color(),
            ACCENTS["green"],
        )


class OverlayTestUsesSettingsTests(unittest.TestCase):
    """Режим --overlay-test должен брать тему из настроек, а не violet."""

    def test_overlay_test_passes_settings(self):
        import main as main_module

        captured = {}

        class FakeOverlay:
            def __init__(self, settings=None):
                captured["settings"] = settings

            def start(self):
                return True

            def show_translation(self, *args, **kwargs):
                captured["shown"] = True

            def stop(self):
                captured["stopped"] = True

        settings = {"overlay_accent": "orange", "launcher_theme": "orange"}
        with mock.patch.object(main_module, "Overlay", FakeOverlay), \
                mock.patch.object(main_module, "load_settings", return_value=settings), \
                mock.patch.object(main_module, "_guard_std_streams"), \
                mock.patch.object(main_module, "_enable_dpi_awareness"), \
                mock.patch.object(main_module, "setup_logging"), \
                mock.patch.object(main_module.time, "sleep"):
            code = main_module._run_overlay_test(0.01)

        self.assertEqual(code, 0)
        self.assertEqual(captured["settings"], settings)
        self.assertTrue(captured.get("shown"))
        self.assertTrue(captured.get("stopped"))


# ============ v1.7.0: захват текста (hook-режим) ============


class StubVar:
    """Замена tkinter.Variable и CTkSegmentedButton для тестов без окна."""

    def __init__(self, value=None):
        self.value = value

    def get(self):
        return self.value

    def set(self, value):
        self.value = value


class StubLabel:
    def __init__(self, text=""):
        self.text = text
        self.text_color = None

    def configure(self, **kwargs):
        if "text" in kwargs:
            self.text = kwargs["text"]
        if "text_color" in kwargs:
            self.text_color = kwargs["text_color"]


class StubButton:
    def __init__(self, state="normal"):
        self.state = state

    def configure(self, **kwargs):
        if "state" in kwargs:
            self.state = kwargs["state"]


class CaptureStub(launcher.TranslatorLauncher):
    """Лаунчер без Tk: настоящие методы capture-логики + заглушки виджетов.

    Наследуемся от TranslatorLauncher, чтобы вызывать реальные _capture_settings,
    _refresh_hook_status, _install_renpy_hook и т.д.; Tk не создаётся, потому что
    __init__ родителя не вызывается.
    """

    def __init__(self, settings=None):
        base = {
            "capture_mode": "hook",
            "hook_renpy_enabled": True,
            "hook_clipboard_enabled": False,
            "hook_clipboard_process": "",
            "hook_screen_enabled": False,
            "hook_screen_region": None,
            "hook_screen_interval": 0.7,
            "hook_merge_delay": 0.15,
            "hook_screen_stable_seconds": 0.7,
            "hook_dedupe_window": 15.0,
            "hook_max_chars": 4000,
            "hook_min_chars": 2,
        }
        base.update(settings or {})
        self.settings = base
        self.log = mock.Mock()
        self.process = None
        self._persist_job = None
        self._region_selecting = False
        self._region_proc = None
        self._hook_installations = []

        self.capture_mode_seg = StubVar(
            launcher.CAPTURE_MODE_KEYS.get(
                base["capture_mode"], "Хуки (рекомендовано)"
            )
        )
        self.capture_hint = StubLabel()
        self.hook_status_label = StubLabel()
        self.hook_install_btn = StubButton()
        self.hook_uninstall_btn = StubButton("disabled")
        self.clipboard_hook_var = StubVar(bool(base["hook_clipboard_enabled"]))
        self.clipboard_target_hint = StubLabel()
        self.screen_hook_var = StubVar(bool(base["hook_screen_enabled"]))
        self.screen_region_label = StubLabel(
            launcher.format_region(base.get("hook_screen_region"))
        )
        self.select_region_btn = StubButton()
        self.clear_region_btn = StubButton(
            "normal"
            if launcher._region_values(base.get("hook_screen_region"))
            else "disabled"
        )
        # Побочные эффекты UI подменяем: тесты проверяют только оркестрацию.
        self._set_status = mock.Mock()
        self._schedule_persist = mock.Mock()
        self._persist_overlay = mock.Mock()


def status_of(stub):
    """(текст, kind) последнего вызова _set_status в заглушке."""
    if not stub._set_status.call_args_list:
        return None, None
    args, kwargs = stub._set_status.call_args
    text = args[0] if args else kwargs.get("text", "")
    kind = kwargs.get("kind", args[1] if len(args) > 1 else "info")
    return text, kind


class FakeSaver:
    """Подмена gui_launcher.save_settings: копит снимки и возвращает их обратно."""

    def __init__(self):
        self.saved = []

    def __call__(self, data):
        snapshot = dict(data)
        self.saved.append(snapshot)
        return dict(snapshot)


class FakeRenpyModule(types.ModuleType):
    """Фейковый brain/hooks/renpy_mod.py по контракту renpy-hook."""

    def __init__(self, installed=None):
        super().__init__("brain.hooks.renpy_mod")
        self.installed = [dict(item) for item in (installed or [])]
        self.install_error = None
        self.uninstall_error = None
        self.install_result = "auto"
        self.uninstall_result = None
        self.install_calls = []
        self.uninstall_calls = []
        self.installed_games_error = None

        class HookInstallError(Exception):
            def __init__(self, message, path=None):
                super().__init__(message)
                self.path = path

        self.HookInstallError = HookInstallError

    def installed_games(self):
        if self.installed_games_error is not None:
            raise self.installed_games_error
        return [dict(item) for item in self.installed]

    def load_state(self):
        if not self.installed:
            return None
        return {
            "version": 1,
            "token": "test-token",
            "port": 47823,
            "installations": [dict(item) for item in self.installed],
        }

    def install_hook(self, game_path):
        self.install_calls.append(game_path)
        if self.install_error is not None:
            raise self.install_error
        if self.install_result != "auto":
            return self.install_result
        record = {
            "game_dir": game_path,
            "game_subdir": os.path.join(game_path, "game"),
            "exe_name": os.path.basename(os.path.normpath(game_path)) + ".exe",
            "renpy_version": "8.5.2.26010301",
            "installed_at": "2026-12-14T00:00:00Z",
        }
        self.installed = [record]
        return {
            "version": 1,
            "token": "test-token",
            "port": 47823,
            "installations": [dict(record)],
        }

    def uninstall_hook(self, game_path=None):
        self.uninstall_calls.append(game_path)
        if self.uninstall_error is not None:
            raise self.uninstall_error
        if self.uninstall_result is not None:
            result = dict(self.uninstall_result)
            state = result.get("state")
            if isinstance(state, dict) and isinstance(
                state.get("installations"), list
            ):
                self.installed = [dict(item) for item in state["installations"]]
            else:
                self.installed = []
            return result
        self.installed = []
        return {
            "removed": ["zz_gadget_of_the_future_hook.rpy"],
            "restored": ["script.rpyc"],
            "errors": [],
            "state": None,
        }


@contextlib.contextmanager
def fake_renpy(module):
    """Подменяет brain.hooks.renpy_mod в sys.modules и на пакете brain.hooks.

    Нужно и то, и другое: ``from brain.hooks import renpy_mod`` сначала смотрит
    атрибут пакета, а прямой импорт — sys.modules. Работает и когда настоящего
    renpy_mod.py ещё нет на диске.
    """
    import brain.hooks as hooks_pkg

    had_attr = "renpy_mod" in hooks_pkg.__dict__
    old_attr = hooks_pkg.__dict__.get("renpy_mod")
    hooks_pkg.renpy_mod = module
    try:
        with mock.patch.dict(sys.modules, {"brain.hooks.renpy_mod": module}):
            yield module
    finally:
        if had_attr:
            hooks_pkg.renpy_mod = old_attr
        else:
            try:
                delattr(hooks_pkg, "renpy_mod")
            except AttributeError:
                pass


class CaptureModeTests(unittest.TestCase):
    """Подписи режимов, статус запуска, формат области и статус хука."""

    def test_label_key_roundtrip(self):
        self.assertEqual(
            launcher.CAPTURE_MODE_LABELS["Хуки (рекомендовано)"], "hook"
        )
        self.assertEqual(launcher.CAPTURE_MODE_LABELS["Win+Shift+S"], "screenshot")
        for label, mode in launcher.CAPTURE_MODE_LABELS.items():
            self.assertEqual(launcher.CAPTURE_MODE_KEYS[mode], label)
        self.assertEqual(
            set(launcher.CAPTURE_MODE_LABELS.values()), {"hook", "screenshot"}
        )

    def test_hook_scope_hint_explains_renpy_only_and_auto_ocr(self):
        for word in ("Ren'Py 7/8", "Steins;Gate", "MAGES.", "Unity", "авто-OCR"):
            self.assertIn(word, launcher.HOOK_SCOPE_HINT)
        self.assertIn("только для Ren'Py 7/8", launcher.CAPTURE_HINTS["hook"])
        self.assertIn("для любой игры", launcher.CAPTURE_HINTS["hook"])

    def test_hook_status_mentions_hooks_and_fallback(self):
        text = launcher.launch_status_text({"capture_mode": "hook"})
        self.assertIn("Хук-режим", text)
        self.assertIn("Win+Shift+S", text)
        self.assertIn("запасной вариант", text)
        self.assertIn("Ren'Py-хук", text)
        self.assertIn("буфер обмена", text)
        self.assertIn("F6", text)
        self.assertIn("F9", text)

    def test_hook_status_adds_shift_c_and_game_front_hints(self):
        text = launcher.launch_status_text({
            "capture_mode": "hook",
            "hook_clipboard_enabled": True,
            "hook_screen_enabled": True,
        })
        self.assertIn("Shift+C", text)
        self.assertIn("подними игру на передний план", text)
        text_off = launcher.launch_status_text({
            "capture_mode": "hook",
            "hook_clipboard_enabled": False,
            "hook_screen_enabled": False,
        })
        self.assertNotIn("Shift+C", text_off)
        self.assertNotIn("подними игру", text_off)

    def test_screenshot_status_is_classic(self):
        text = launcher.launch_status_text({"capture_mode": "screenshot"})
        self.assertIn("Win+Shift+S", text)
        self.assertIn("скриншот", text)
        self.assertIn("F6 — повторить перевод", text)
        self.assertIn("F7 — скрыть оверлей", text)
        self.assertNotIn("Хук-режим", text)

    def test_missing_or_unknown_mode_defaults_to_hook(self):
        self.assertIn("Хук-режим", launcher.launch_status_text({}))
        self.assertIn("Хук-режим", launcher.launch_status_text(None))
        self.assertIn(
            "Хук-режим", launcher.launch_status_text({"capture_mode": "что-то"})
        )

    def test_region_formatting(self):
        self.assertEqual(launcher.format_region(None), "не выбрана")
        self.assertEqual(launcher.format_region([]), "не выбрана")
        self.assertEqual(launcher.format_region([1, 2, 3]), "не выбрана")
        self.assertEqual(
            launcher.format_region("100,700,800,240"), "не выбрана"
        )
        self.assertEqual(launcher.format_region([0, 0, 5, 5]), "не выбрана")
        self.assertEqual(launcher.format_region([True, 0, 800, 240]), "не выбрана")
        self.assertEqual(
            launcher.format_region([100, 700, 800, 240]),
            "800×240 в (100, 700)",
        )
        self.assertEqual(
            launcher.format_region((-1920, 0, 640, 200)),
            "640×200 в (-1920, 0)",
        )

    def test_hook_status_text(self):
        self.assertEqual(
            launcher.hook_status_text([]), "Ren'Py-хук: не установлен"
        )
        one = launcher.hook_status_text([
            {"exe_name": "AQUA.exe", "renpy_version": "8.5.2.26010301"},
        ])
        self.assertEqual(
            one, "Ren'Py-хук: установлен — AQUA.exe (Ren'Py 8.5.2)"
        )
        two = launcher.hook_status_text([
            {"exe_name": "AQUA.exe", "renpy_version": "8.5.2"},
            {"exe_name": "PMKM2.exe", "renpy_version": "8.5.2"},
        ])
        self.assertEqual(
            two, "Ren'Py-хук: установлен — AQUA.exe, PMKM2.exe (2 игры)"
        )
        unknown = launcher.hook_status_text([
            {"exe_name": "AQUA.exe", "renpy_version": "неизвестно"},
        ])
        self.assertEqual(unknown, "Ren'Py-хук: установлен — AQUA.exe")
        self.assertEqual(
            launcher.hook_status_text([{"game_dir": r"C:\Games\AQUA"}]),
            "Ren'Py-хук: установлен — AQUA",
        )

    def test_select_region_flag_is_delegated(self):
        self.assertIn("--select-region", launcher._DELEGATED_FLAGS)

    def test_clipboard_hint_text(self):
        guarded = launcher.clipboard_target_hint_text("AQUA.exe")
        self.assertIn("Защита", guarded)
        self.assertIn("AQUA.exe", guarded)
        opened = launcher.clipboard_target_hint_text("")
        self.assertIn("Цель не задана", opened)


class CaptureSettingsMappingTests(unittest.TestCase):
    """Виджеты карточки захвата -> ключи settings и обратно."""

    def test_widgets_map_to_settings_keys(self):
        stub = CaptureStub({"capture_mode": "hook"})
        stub.capture_mode_seg = StubVar(launcher.CAPTURE_MODE_KEYS["screenshot"])
        stub.clipboard_hook_var = StubVar(True)
        stub.screen_hook_var = StubVar(True)
        self.assertEqual(
            stub._capture_settings(),
            {
                "capture_mode": "screenshot",
                "hook_clipboard_enabled": True,
                "hook_screen_enabled": True,
            },
        )

    def test_missing_widgets_fall_back_to_settings(self):
        stub = CaptureStub({
            "capture_mode": "screenshot",
            "hook_clipboard_enabled": True,
            "hook_screen_enabled": True,
        })
        del stub.clipboard_hook_var
        del stub.screen_hook_var
        self.assertEqual(
            stub._capture_settings(),
            {
                "capture_mode": "screenshot",
                "hook_clipboard_enabled": True,
                "hook_screen_enabled": True,
            },
        )

    def test_unknown_segment_label_falls_back_to_saved_mode(self):
        stub = CaptureStub({"capture_mode": "screenshot"})
        stub.capture_mode_seg = StubVar("чушь")
        self.assertEqual(stub._capture_settings()["capture_mode"], "screenshot")

    def test_apply_capture_settings_updates_widgets(self):
        stub = CaptureStub({
            "capture_mode": "screenshot",
            "hook_clipboard_enabled": True,
            "hook_screen_enabled": True,
            "hook_screen_region": [100, 700, 800, 240],
            "hook_clipboard_process": "AQUA.exe",
        })
        with fake_renpy(FakeRenpyModule()):
            stub._apply_capture_settings_to_ui()
        self.assertEqual(
            stub.capture_mode_seg.get(), launcher.CAPTURE_MODE_KEYS["screenshot"]
        )
        self.assertEqual(stub.capture_hint.text, launcher.CAPTURE_HINTS["screenshot"])
        self.assertTrue(stub.clipboard_hook_var.get())
        self.assertTrue(stub.screen_hook_var.get())
        self.assertEqual(stub.screen_region_label.text, "800×240 в (100, 700)")
        self.assertEqual(stub.clear_region_btn.state, "normal")
        self.assertEqual(stub.select_region_btn.state, "normal")
        self.assertEqual(stub.hook_status_label.text, "Ren'Py-хук: не установлен")
        self.assertEqual(stub.hook_uninstall_btn.state, "disabled")
        self.assertIn("AQUA.exe", stub.clipboard_target_hint.text)

    def test_apply_capture_settings_shows_installed_hook(self):
        stub = CaptureStub()
        module = FakeRenpyModule([
            {"exe_name": "AQUA.exe", "renpy_version": "8.5.2"},
        ])
        with fake_renpy(module):
            stub._apply_capture_settings_to_ui()
        self.assertEqual(
            stub.hook_status_label.text,
            "Ren'Py-хук: установлен — AQUA.exe (Ren'Py 8.5.2)",
        )
        self.assertEqual(stub.hook_uninstall_btn.state, "normal")
        self.assertIn("AQUA.exe", stub.clipboard_target_hint.text)


class CaptureModeChangeTests(unittest.TestCase):
    def test_switch_to_screenshot_updates_hint_and_persists(self):
        stub = CaptureStub()
        stub.capture_mode_seg.set(launcher.CAPTURE_MODE_KEYS["screenshot"])
        stub._on_capture_mode_changed(launcher.CAPTURE_MODE_KEYS["screenshot"])
        self.assertEqual(stub.settings["capture_mode"], "screenshot")
        self.assertEqual(stub.capture_hint.text, launcher.CAPTURE_HINTS["screenshot"])
        stub._schedule_persist.assert_called_once()
        text, kind = status_of(stub)
        self.assertIn("Win+Shift+S", text)
        self.assertIn("Хуки выключены", text)
        self.assertEqual(kind, "info")

    def test_switch_to_hook_updates_hint_and_persists(self):
        stub = CaptureStub({"capture_mode": "screenshot"})
        stub.capture_mode_seg.set(launcher.CAPTURE_MODE_KEYS["hook"])
        stub._on_capture_mode_changed(launcher.CAPTURE_MODE_KEYS["hook"])
        self.assertEqual(stub.settings["capture_mode"], "hook")
        self.assertEqual(stub.capture_hint.text, launcher.CAPTURE_HINTS["hook"])
        text, kind = status_of(stub)
        self.assertIn("хуки", text.lower())
        self.assertIn("запасной вариант", text)
        self.assertEqual(kind, "ok")
        stub._schedule_persist.assert_called_once()

    def test_unknown_label_is_ignored(self):
        stub = CaptureStub()
        stub._on_capture_mode_changed("чушь")
        self.assertEqual(stub.settings["capture_mode"], "hook")
        stub._schedule_persist.assert_not_called()
        stub._set_status.assert_not_called()

    def test_running_translator_gets_restart_hint(self):
        stub = CaptureStub()
        stub.process = FakeProcess(alive=True)
        stub.capture_mode_seg.set(launcher.CAPTURE_MODE_KEYS["screenshot"])
        stub._on_capture_mode_changed(launcher.CAPTURE_MODE_KEYS["screenshot"])
        self.assertIn("Перезапусти переводчик", status_of(stub)[0])


class HookStatusRefreshTests(unittest.TestCase):
    """_refresh_hook_status: подпись, кнопка удаления и цель защиты буфера."""

    def test_installed_game_shows_version(self):
        stub = CaptureStub()
        module = FakeRenpyModule([
            {"exe_name": "AQUA.exe", "renpy_version": "8.5.2.26010301"},
        ])
        with fake_renpy(module):
            stub._refresh_hook_status()
        self.assertEqual(
            stub.hook_status_label.text,
            "Ren'Py-хук: установлен — AQUA.exe (Ren'Py 8.5.2)",
        )
        self.assertEqual(stub.hook_status_label.text_color, launcher.SUCCESS)
        self.assertEqual(stub.hook_uninstall_btn.state, "normal")
        self.assertIn("AQUA.exe", stub.clipboard_target_hint.text)
        self.assertIn("Защита", stub.clipboard_target_hint.text)

    def test_multiple_games_are_listed(self):
        stub = CaptureStub()
        module = FakeRenpyModule([
            {"exe_name": "AQUA.exe", "renpy_version": "8.5.2"},
            {"exe_name": "PMKM2.exe", "renpy_version": "8.5.2"},
        ])
        with fake_renpy(module):
            stub._refresh_hook_status()
        self.assertIn("AQUA.exe, PMKM2.exe", stub.hook_status_label.text)
        self.assertIn("(2 игры)", stub.hook_status_label.text)
        self.assertEqual(stub.hook_uninstall_btn.state, "normal")

    def test_not_installed_disables_uninstall(self):
        stub = CaptureStub()
        with fake_renpy(FakeRenpyModule()):
            stub._refresh_hook_status()
        self.assertEqual(stub.hook_status_label.text, "Ren'Py-хук: не установлен")
        self.assertEqual(stub.hook_status_label.text_color, launcher.MUTED)
        self.assertEqual(stub.hook_uninstall_btn.state, "disabled")
        self.assertEqual(
            stub.clipboard_target_hint.text, launcher.CLIPBOARD_HINT_OPEN
        )

    def test_explicit_clipboard_target_wins_over_installed_exe(self):
        stub = CaptureStub({"hook_clipboard_process": "Custom.exe"})
        with fake_renpy(FakeRenpyModule([{"exe_name": "AQUA.exe"}])):
            stub._refresh_hook_status()
        self.assertIn("Custom.exe", stub.clipboard_target_hint.text)
        self.assertNotIn("AQUA.exe", stub.clipboard_target_hint.text)

    def test_broken_installed_games_is_treated_as_not_installed(self):
        stub = CaptureStub()
        module = FakeRenpyModule([{"exe_name": "AQUA.exe"}])
        module.installed_games_error = RuntimeError("битый renpy_hook.json")
        with fake_renpy(module):
            stub._refresh_hook_status()
        self.assertEqual(stub.hook_status_label.text, "Ren'Py-хук: не установлен")
        self.assertEqual(stub.hook_uninstall_btn.state, "disabled")

    def test_load_state_fallback_without_installed_games(self):
        stub = CaptureStub()
        module = FakeRenpyModule([
            {"exe_name": "AQUA.exe", "renpy_version": "8.5.2"},
        ])
        module.installed_games = None
        with fake_renpy(module):
            stub._refresh_hook_status()
        self.assertIn("AQUA.exe", stub.hook_status_label.text)
        self.assertEqual(stub.hook_uninstall_btn.state, "normal")

    def test_missing_module_does_not_crash(self):
        stub = CaptureStub()
        with fake_renpy(None):
            stub._refresh_hook_status()
        self.assertEqual(stub.hook_status_label.text, "Ren'Py-хук: не установлен")
        self.assertEqual(stub.hook_uninstall_btn.state, "disabled")
        self.assertEqual(
            stub.clipboard_target_hint.text, launcher.CLIPBOARD_HINT_OPEN
        )


class RenpyHookInstallTests(unittest.TestCase):
    """_install_renpy_hook: диалог, мок install_hook, цель буфера и режим."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="gadget_install_test_")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.game_dir = os.path.join(self.tmp, "AQUA")
        os.makedirs(os.path.join(self.game_dir, "game"))
        self.module = FakeRenpyModule()
        self.saver = FakeSaver()
        patcher = mock.patch.object(launcher, "save_settings", new=self.saver)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _dialog(self, result):
        return mock.patch("tkinter.filedialog.askdirectory", return_value=result)

    def test_install_sets_target_and_switches_to_hook(self):
        stub = CaptureStub({"capture_mode": "screenshot"})
        stub.capture_mode_seg = StubVar(
            launcher.CAPTURE_MODE_KEYS["screenshot"]
        )
        with fake_renpy(self.module), self._dialog(self.game_dir):
            stub._install_renpy_hook()

        self.assertEqual(self.module.install_calls, [self.game_dir])
        self.assertEqual(stub.settings["hook_clipboard_process"], "AQUA.exe")
        self.assertEqual(stub.settings["capture_mode"], "hook")
        saved = self.saver.saved[-1]
        self.assertEqual(saved["hook_clipboard_process"], "AQUA.exe")
        self.assertEqual(saved["capture_mode"], "hook")
        self.assertEqual(
            stub.capture_mode_seg.get(), launcher.CAPTURE_MODE_KEYS["hook"]
        )
        self.assertEqual(stub.capture_hint.text, launcher.CAPTURE_HINTS["hook"])
        self.assertEqual(
            stub.hook_status_label.text,
            "Ren'Py-хук: установлен — AQUA.exe (Ren'Py 8.5.2)",
        )
        self.assertEqual(stub.hook_uninstall_btn.state, "normal")
        self.assertIn("AQUA.exe", stub.clipboard_target_hint.text)
        self.assertIn("Защита", stub.clipboard_target_hint.text)
        text, kind = status_of(stub)
        self.assertEqual(kind, "ok")
        self.assertIn("Ren'Py-хук установлен: AQUA.exe", text)
        self.assertIn("Запусти игру заново", text)
        self.assertIn("переключён на «Хуки»", text)
        stub._persist_overlay.assert_called_once()
        self.assertTrue(stub.log.info.called)

    def test_install_in_hook_mode_keeps_mode_and_overwrites_target(self):
        stub = CaptureStub({
            "capture_mode": "hook",
            "hook_clipboard_process": "OLD.exe",
        })
        with fake_renpy(self.module), self._dialog(self.game_dir):
            stub._install_renpy_hook()
        self.assertEqual(stub.settings["capture_mode"], "hook")
        self.assertEqual(stub.settings["hook_clipboard_process"], "AQUA.exe")
        self.assertEqual(
            stub.capture_mode_seg.get(), launcher.CAPTURE_MODE_KEYS["hook"]
        )
        text, kind = status_of(stub)
        self.assertEqual(kind, "ok")
        self.assertNotIn("переключён", text)
        self.assertIn("Ren'Py-хук установлен: AQUA.exe", text)

    def test_cancel_does_not_touch_settings(self):
        stub = CaptureStub({"capture_mode": "screenshot"})
        with fake_renpy(self.module), self._dialog(""):
            stub._install_renpy_hook()
        self.assertEqual(self.module.install_calls, [])
        self.assertEqual(self.saver.saved, [])
        self.assertEqual(stub.settings["capture_mode"], "screenshot")
        text, _kind = status_of(stub)
        self.assertIn("отменена", text)
        stub._persist_overlay.assert_not_called()

    def test_hook_install_error_is_reported(self):
        stub = CaptureStub({"capture_mode": "screenshot"})
        self.module.install_error = self.module.HookInstallError(
            "В папке нет game/", path=self.game_dir
        )
        with fake_renpy(self.module), self._dialog(self.game_dir):
            stub._install_renpy_hook()
        self.assertEqual(self.saver.saved, [])
        self.assertEqual(stub.settings["capture_mode"], "screenshot")
        self.assertEqual(stub.settings["hook_clipboard_process"], "")
        text, kind = status_of(stub)
        self.assertEqual(kind, "error")
        self.assertIn("В папке нет game/", text)
        self.assertIn("Не удалось установить Ren'Py-хук", text)

    def test_unexpected_install_error_is_reported(self):
        stub = CaptureStub()
        self.module.install_error = RuntimeError("диск переполнен")
        with fake_renpy(self.module), self._dialog(self.game_dir):
            stub._install_renpy_hook()
        text, kind = status_of(stub)
        self.assertEqual(kind, "error")
        self.assertIn("диск переполнен", text)
        self.assertEqual(self.saver.saved, [])

    def test_missing_module_is_reported(self):
        stub = CaptureStub()
        with fake_renpy(None), self._dialog(self.game_dir):
            stub._install_renpy_hook()
        text, kind = status_of(stub)
        self.assertEqual(kind, "error")
        self.assertIn("недоступен", text)
        self.assertEqual(self.saver.saved, [])

    def test_none_state_falls_back_to_installed_games(self):
        stub = CaptureStub()
        self.module.install_result = None
        self.module.installed = [{
            "game_dir": self.game_dir,
            "exe_name": "AQUA.exe",
            "renpy_version": "8.5.2",
        }]
        with fake_renpy(self.module), self._dialog(self.game_dir):
            stub._install_renpy_hook()
        self.assertEqual(stub.settings["hook_clipboard_process"], "AQUA.exe")
        self.assertIn("AQUA.exe", stub.hook_status_label.text)


class RenpyHookUninstallTests(unittest.TestCase):
    """_uninstall_renpy_hook: очистка цели буфера, ошибки, частичное удаление."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="gadget_uninstall_test_")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.game_dir = os.path.join(self.tmp, "AQUA")
        self.saver = FakeSaver()
        patcher = mock.patch.object(launcher, "save_settings", new=self.saver)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _stub(self, installed, **settings):
        return CaptureStub(settings), FakeRenpyModule(installed)

    def test_uninstall_clears_clipboard_target(self):
        stub, module = self._stub(
            [{"exe_name": "AQUA.exe", "game_dir": self.game_dir}],
            hook_clipboard_process="AQUA.exe",
        )
        with fake_renpy(module):
            stub._uninstall_renpy_hook()
        self.assertEqual(module.uninstall_calls, [None])
        self.assertEqual(module.installed, [])
        saved = self.saver.saved[-1]
        self.assertEqual(saved["hook_clipboard_process"], "")
        self.assertEqual(stub.settings["hook_clipboard_process"], "")
        self.assertEqual(stub.hook_status_label.text, "Ren'Py-хук: не установлен")
        self.assertEqual(stub.hook_uninstall_btn.state, "disabled")
        self.assertIn("Цель не задана", stub.clipboard_target_hint.text)
        text, kind = status_of(stub)
        self.assertEqual(kind, "ok")
        self.assertIn("Ren'Py-хук удалён", text)
        self.assertIn("восстановлены из резервной копии", text)
        stub._persist_overlay.assert_called_once()

    def test_partial_uninstall_keeps_target_of_remaining_game(self):
        stub, module = self._stub(
            [
                {"exe_name": "AQUA.exe", "game_dir": self.game_dir},
                {"exe_name": "PMKM2.exe", "game_dir": self.game_dir},
            ],
            hook_clipboard_process="PMKM2.exe",
        )
        module.uninstall_result = {
            "removed": ["zz_gadget_of_the_future_hook.rpy"],
            "restored": [],
            "errors": [],
            "state": {
                "version": 1,
                "token": "t",
                "port": 1,
                "installations": [
                    {"exe_name": "PMKM2.exe", "game_dir": self.game_dir},
                ],
            },
        }
        with fake_renpy(module):
            stub._uninstall_renpy_hook()
        self.assertEqual(stub.settings["hook_clipboard_process"], "PMKM2.exe")
        self.assertIn("PMKM2.exe", stub.hook_status_label.text)
        self.assertEqual(stub.hook_uninstall_btn.state, "normal")
        self.assertIn("PMKM2.exe", stub.clipboard_target_hint.text)
        self.assertEqual(status_of(stub)[1], "ok")

    def test_uninstall_errors_are_warned(self):
        stub, module = self._stub(
            [{"exe_name": "AQUA.exe", "game_dir": self.game_dir}],
            hook_clipboard_process="AQUA.exe",
        )
        module.uninstall_result = {
            "removed": ["zz_gadget_of_the_future_hook.rpy"],
            "restored": [],
            "errors": ["не удалось восстановить script.rpyc"],
            "state": None,
        }
        with fake_renpy(module):
            stub._uninstall_renpy_hook()
        text, kind = status_of(stub)
        self.assertEqual(kind, "warn")
        self.assertIn("не всё прошло гладко", text)
        self.assertIn("script.rpyc", text)
        self.assertEqual(stub.settings["hook_clipboard_process"], "")

    def test_errors_but_record_dropped_is_warn(self):
        # Папки игры уже нет: файлы не удалены, но запись снята из состояния.
        stub, module = self._stub(
            [{"exe_name": "AQUA.exe", "game_dir": self.game_dir}],
            hook_clipboard_process="AQUA.exe",
        )
        module.uninstall_result = {
            "removed": [],
            "restored": [],
            "errors": ["Папка game не найдена"],
            "state": None,
        }
        with fake_renpy(module):
            stub._uninstall_renpy_hook()
        text, kind = status_of(stub)
        self.assertEqual(kind, "warn")
        self.assertIn("не всё прошло гладко", text)
        self.assertIn("Папка game не найдена", text)
        self.assertEqual(stub.settings["hook_clipboard_process"], "")
        self.assertEqual(stub.hook_uninstall_btn.state, "disabled")

    def test_failed_uninstall_is_error(self):
        stub, module = self._stub(
            [{"exe_name": "AQUA.exe", "game_dir": self.game_dir}],
            hook_clipboard_process="AQUA.exe",
        )
        module.uninstall_result = {
            "removed": [],
            "restored": [],
            "errors": ["нет доступа к папке игры"],
            "state": {
                "version": 1,
                "token": "t",
                "port": 1,
                "installations": [
                    {"exe_name": "AQUA.exe", "game_dir": self.game_dir},
                ],
            },
        }
        with fake_renpy(module):
            stub._uninstall_renpy_hook()
        text, kind = status_of(stub)
        self.assertEqual(kind, "error")
        self.assertIn("Не удалось удалить Ren'Py-хук", text)
        self.assertIn("нет доступа", text)
        self.assertEqual(stub.settings["hook_clipboard_process"], "AQUA.exe")
        self.assertEqual(stub.hook_uninstall_btn.state, "normal")

    def test_uninstall_exception_is_reported(self):
        stub, module = self._stub(
            [{"exe_name": "AQUA.exe", "game_dir": self.game_dir}],
            hook_clipboard_process="AQUA.exe",
        )
        module.uninstall_error = RuntimeError("сбой удаления")
        with fake_renpy(module):
            stub._uninstall_renpy_hook()
        text, kind = status_of(stub)
        self.assertEqual(kind, "error")
        self.assertIn("сбой удаления", text)
        self.assertEqual(stub.settings["hook_clipboard_process"], "AQUA.exe")
        self.assertEqual(stub.hook_uninstall_btn.state, "normal")

    def test_nothing_installed(self):
        stub, module = self._stub([])
        module.uninstall_result = {
            "removed": [], "restored": [], "errors": [], "state": None,
        }
        with fake_renpy(module):
            stub._uninstall_renpy_hook()
        text, kind = status_of(stub)
        self.assertIn("не установлен", text)
        self.assertEqual(kind, "info")
        self.assertEqual(stub.hook_uninstall_btn.state, "disabled")

    def test_missing_module_is_reported(self):
        stub = CaptureStub()
        with fake_renpy(None):
            stub._uninstall_renpy_hook()
        text, kind = status_of(stub)
        self.assertEqual(kind, "error")
        self.assertIn("недоступен", text)


class ScreenToggleTests(unittest.TestCase):
    """Чекбокс авто-OCR: подсказки и отложенное сохранение."""

    def test_enable_without_region_warns_and_persists(self):
        stub = CaptureStub({"hook_screen_enabled": False})
        stub.screen_hook_var.set(True)
        stub._on_screen_toggle()
        text, kind = status_of(stub)
        self.assertEqual(kind, "warn")
        self.assertIn("Сначала выбери область экрана", text)
        stub._schedule_persist.assert_called_once()

    def test_enable_with_region_succeeds(self):
        stub = CaptureStub({"hook_screen_region": [100, 700, 800, 240]})
        stub.screen_hook_var.set(True)
        stub._on_screen_toggle()
        text, kind = status_of(stub)
        self.assertEqual(kind, "ok")
        self.assertIn("включён", text)
        stub._schedule_persist.assert_called_once()

    def test_enable_in_screenshot_mode_warns(self):
        stub = CaptureStub({
            "capture_mode": "screenshot",
            "hook_screen_region": [100, 700, 800, 240],
        })
        stub.screen_hook_var.set(True)
        stub._on_screen_toggle()
        text, kind = status_of(stub)
        self.assertEqual(kind, "warn")
        self.assertIn("Хуки", text)
        stub._schedule_persist.assert_called_once()

    def test_disable_reports_and_persists(self):
        stub = CaptureStub({
            "hook_screen_enabled": True,
            "hook_screen_region": [100, 700, 800, 240],
        })
        stub.screen_hook_var.set(False)
        stub._on_screen_toggle()
        text, _kind = status_of(stub)
        self.assertIn("выключен", text)
        stub._schedule_persist.assert_called_once()


class RegionSelectionTests(unittest.TestCase):
    """_on_region_selected и _clear_screen_region без реального окна выбора."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="gadget_region_test_")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.result_path = os.path.join(self.tmp, "region_select.json")
        self.saver = FakeSaver()
        patcher = mock.patch.object(launcher, "save_settings", new=self.saver)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _write(self, payload):
        with open(self.result_path, "w", encoding="utf-8") as handle:
            json.dump(payload, handle)

    def test_valid_region_is_saved_and_enables_ocr(self):
        self._write({"region": [100, 700, 800, 240]})
        stub = CaptureStub({"capture_mode": "hook"})
        stub._on_region_selected(self.result_path, 0)

        self.assertEqual(
            stub.settings["hook_screen_region"], [100, 700, 800, 240]
        )
        self.assertTrue(stub.settings["hook_screen_enabled"])
        saved = self.saver.saved[-1]
        self.assertEqual(saved["hook_screen_region"], [100, 700, 800, 240])
        self.assertTrue(saved["hook_screen_enabled"])
        self.assertTrue(stub.screen_hook_var.get())
        self.assertEqual(stub.screen_region_label.text, "800×240 в (100, 700)")
        self.assertEqual(stub.clear_region_btn.state, "normal")

    def test_region_selection_saves_game_target_exe(self):
        """Окно игры, над которым выбирали область, становится целью OCR."""
        self._write({
            "region": [100, 700, 800, 240],
            "target_exe": "Game.exe",
            "target_title": "STEINS;GATE",
        })
        stub = CaptureStub({"capture_mode": "hook"})
        stub._on_region_selected(self.result_path, 0)

        self.assertEqual(stub.settings["hook_screen_process"], "Game.exe")
        self.assertEqual(
            self.saver.saved[-1]["hook_screen_process"], "Game.exe"
        )
        self.assertTrue(stub.settings["hook_screen_enabled"])
        self.assertIn("Game.exe", status_of(stub)[0])
        self.assertEqual(stub.select_region_btn.state, "normal")
        self.assertFalse(stub._region_selecting)
        text, kind = status_of(stub)
        self.assertEqual(kind, "ok")
        self.assertIn("Область сохранена: 800×240 в (100, 700)", text)
        self.assertIn("Авто-OCR области включён", text)
        self.assertIn("Поверх текста игры", text)
        stub._persist_overlay.assert_called_once()

    def test_region_in_screenshot_mode_warns_about_mode(self):
        self._write({"region": [100, 700, 800, 240]})
        stub = CaptureStub({"capture_mode": "screenshot"})
        stub._on_region_selected(self.result_path, 0)
        self.assertEqual(stub.settings["capture_mode"], "screenshot")
        self.assertTrue(stub.settings["hook_screen_enabled"])
        text, kind = status_of(stub)
        self.assertEqual(kind, "warn")
        self.assertIn("Область сохранена", text)
        self.assertIn("Хуки", text)

    def test_cancel_leaves_settings_untouched(self):
        self._write({"cancelled": True})
        stub = CaptureStub()
        stub._region_selecting = True
        stub._on_region_selected(self.result_path, 1)
        self.assertEqual(self.saver.saved, [])
        self.assertIsNone(stub.settings["hook_screen_region"])
        self.assertFalse(stub._region_selecting)
        self.assertEqual(stub.select_region_btn.state, "normal")
        text, _kind = status_of(stub)
        self.assertIn("отменён", text)

    def test_error_payload_is_reported(self):
        self._write({"error": "tkinter недоступен"})
        stub = CaptureStub()
        stub._on_region_selected(self.result_path, 1)
        text, kind = status_of(stub)
        self.assertEqual(kind, "error")
        self.assertIn("tkinter недоступен", text)
        self.assertEqual(self.saver.saved, [])
        self.assertEqual(stub.select_region_btn.state, "normal")

    def test_missing_result_file_is_cancel(self):
        stub = CaptureStub()
        stub._on_region_selected(self.result_path, 1)
        text, _kind = status_of(stub)
        self.assertIn("отменён", text)
        self.assertEqual(stub.select_region_btn.state, "normal")

    def test_timeout_launch_failure_and_bad_result_codes(self):
        stub = CaptureStub()
        stub._on_region_selected(self.result_path, -1)
        self.assertIn("2 минуты", status_of(stub)[0])
        self.assertEqual(status_of(stub)[1], "warn")
        stub._on_region_selected(self.result_path, -2)
        self.assertEqual(status_of(stub)[1], "error")
        self.assertIn("запустить", status_of(stub)[0])
        stub._on_region_selected(self.result_path, 0)
        self.assertEqual(status_of(stub)[1], "error")
        self.assertIn("прочитать результат", status_of(stub)[0])

    def test_invalid_region_payload_is_error(self):
        self._write({"region": [1, 2, 3]})
        stub = CaptureStub()
        stub._on_region_selected(self.result_path, 0)
        self.assertEqual(status_of(stub)[1], "error")
        self.assertEqual(self.saver.saved, [])

    def test_clear_resets_region_and_disables_ocr(self):
        stub = CaptureStub({
            "hook_screen_enabled": True,
            "hook_screen_region": [100, 700, 800, 240],
        })
        stub.screen_hook_var.set(True)
        stub._clear_screen_region()
        self.assertIsNone(stub.settings["hook_screen_region"])
        self.assertFalse(stub.settings["hook_screen_enabled"])
        saved = self.saver.saved[-1]
        self.assertIsNone(saved["hook_screen_region"])
        self.assertFalse(saved["hook_screen_enabled"])
        self.assertFalse(stub.screen_hook_var.get())
        self.assertEqual(stub.screen_region_label.text, "не выбрана")
        self.assertEqual(stub.clear_region_btn.state, "disabled")
        text, kind = status_of(stub)
        self.assertEqual(kind, "ok")
        self.assertIn("сброшена", text)
        stub._persist_overlay.assert_called_once()


class ImmediateThread:
    """Синхронная замена threading.Thread: worker выполняется сразу в start()."""

    def __init__(self, target=None, daemon=None, **kwargs):
        self._target = target

    def start(self):
        self._target()


class RecordingPopen:
    """Подмена subprocess.Popen для выбора области: пишет JSON и отдаёт код."""

    payload = None
    returncode = 0
    wait_error = None
    launch_error = None
    calls = []
    path_removed_before_start = None

    def __init__(self, cmd, cwd=None, creationflags=0, **kwargs):
        if type(self).launch_error is not None:
            raise type(self).launch_error
        self.cmd = list(cmd)
        self.cwd = cwd
        self.creationflags = creationflags
        self.terminated = False
        self.killed = False
        type(self).calls.append(self)
        out = cmd[-1]
        type(self).path_removed_before_start = not os.path.exists(out)
        payload = type(self).payload
        if payload is not None:
            with open(out, "w", encoding="utf-8") as handle:
                json.dump(payload, handle)

    def wait(self, timeout=None):
        error = type(self).wait_error
        if error is not None:
            raise error
        return type(self).returncode

    def poll(self):
        if type(self).wait_error is not None:
            return None
        return type(self).returncode

    def terminate(self):
        self.terminated = True

    def kill(self):
        self.killed = True


class RegionSelectLaunchTests(unittest.TestCase):
    """_select_screen_region: команда main.py --select-region и обработка кодов."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="gadget_select_test_")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.result_path = os.path.join(self.tmp, "region_select.json")
        self.saver = FakeSaver()
        patcher = mock.patch.object(launcher, "save_settings", new=self.saver)
        patcher.start()
        self.addCleanup(patcher.stop)
        RecordingPopen.payload = {"region": [100, 700, 800, 240]}
        RecordingPopen.returncode = 0
        RecordingPopen.wait_error = None
        RecordingPopen.launch_error = None
        RecordingPopen.calls = []
        RecordingPopen.path_removed_before_start = None

    def _run(self, stub, frozen=False):
        patches = [
            mock.patch.object(
                launcher, "data_file", return_value=self.result_path
            ),
            mock.patch.object(launcher.threading, "Thread", ImmediateThread),
            mock.patch.object(launcher.subprocess, "Popen", RecordingPopen),
        ]
        if frozen:
            patches.append(
                mock.patch.object(launcher.sys, "frozen", True, create=True)
            )
        for patcher in patches:
            patcher.start()
        try:
            stub._select_screen_region()
        finally:
            for patcher in reversed(patches):
                patcher.stop()

    def _stub(self):
        stub = CaptureStub({"capture_mode": "hook"})
        stub._ui_call = lambda fn, *args: fn(*args)
        return stub

    def test_select_region_runs_main_and_saves_result(self):
        stub = self._stub()
        # Старый файл результата не должен быть принят за новый выбор.
        with open(self.result_path, "w", encoding="utf-8") as handle:
            handle.write('{"region": [1, 2, 3, 4]}')
        self._run(stub)

        self.assertEqual(len(RecordingPopen.calls), 1)
        proc = RecordingPopen.calls[0]
        self.assertEqual(
            proc.cmd,
            [
                sys.executable,
                os.path.join(launcher.app_root(), "main.py"),
                "--select-region",
                self.result_path,
            ],
        )
        self.assertEqual(proc.cwd, launcher.app_root())
        self.assertTrue(RecordingPopen.path_removed_before_start)
        self.assertEqual(
            stub.settings["hook_screen_region"], [100, 700, 800, 240]
        )
        self.assertTrue(stub.settings["hook_screen_enabled"])
        self.assertEqual(stub.screen_region_label.text, "800×240 в (100, 700)")
        self.assertEqual(stub.clear_region_btn.state, "normal")
        self.assertEqual(stub.select_region_btn.state, "normal")
        self.assertFalse(stub._region_selecting)
        status, kind = status_of(stub)
        self.assertEqual(kind, "ok")
        self.assertIn("Область сохранена", status)

    def test_launcher_hidden_during_selection_and_restored(self):
        stub = self._stub()
        stub.withdraw = mock.Mock()
        stub.deiconify = mock.Mock()
        stub.lift = mock.Mock()
        self._run(stub)
        stub.withdraw.assert_called_once()
        stub.deiconify.assert_called_once()
        stub.lift.assert_called_once()
        status, kind = status_of(stub)
        self.assertEqual(kind, "ok")
        self.assertIn("Область сохранена", status)

    def test_timeout_is_reported_and_button_restored(self):
        RecordingPopen.payload = None
        RecordingPopen.wait_error = launcher.subprocess.TimeoutExpired(
            ["main.py"], 120
        )
        stub = self._stub()
        self._run(stub)
        proc = RecordingPopen.calls[0]
        self.assertTrue(proc.terminated)
        self.assertTrue(proc.killed)
        self.assertEqual(stub.select_region_btn.state, "normal")
        self.assertFalse(stub._region_selecting)
        status, kind = status_of(stub)
        self.assertEqual(kind, "warn")
        self.assertIn("2 минуты", status)
        self.assertEqual(self.saver.saved, [])

    def test_launch_failure_is_reported(self):
        RecordingPopen.launch_error = OSError("не найден main.py")
        stub = self._stub()
        self._run(stub)
        self.assertEqual(stub.select_region_btn.state, "normal")
        self.assertFalse(stub._region_selecting)
        status, kind = status_of(stub)
        self.assertEqual(kind, "error")
        self.assertIn("Не удалось запустить", status)
        self.assertEqual(self.saver.saved, [])

    def test_cancelled_selection_does_not_save(self):
        RecordingPopen.payload = {"cancelled": True}
        RecordingPopen.returncode = 1
        stub = self._stub()
        self._run(stub)
        self.assertEqual(self.saver.saved, [])
        self.assertIsNone(stub.settings["hook_screen_region"])
        self.assertEqual(stub.select_region_btn.state, "normal")
        self.assertIn("отменён", status_of(stub)[0])

    def test_frozen_launcher_delegates_to_itself(self):
        stub = self._stub()
        self._run(stub, frozen=True)
        proc = RecordingPopen.calls[0]
        self.assertEqual(
            proc.cmd,
            [sys.executable, "--select-region", self.result_path],
        )
        self.assertEqual(
            stub.settings["hook_screen_region"], [100, 700, 800, 240]
        )

    def test_already_selecting_is_ignored(self):
        stub = self._stub()
        stub._region_selecting = True
        self._run(stub)
        self.assertEqual(RecordingPopen.calls, [])
        status, kind = status_of(stub)
        self.assertEqual(kind, "warn")
        self.assertIn("уже открыто", status)


class LauncherCaptureGuiTests(unittest.TestCase):
    """Реальное окно с временной папкой данных: карточка «Захват текста»."""

    def setUp(self):
        from brain import paths as paths_mod

        self.paths_mod = paths_mod
        self.tmp = tempfile.mkdtemp(prefix="gadget_launcher_gui_")
        self._old_env = os.environ.get("GADGET_DATA_DIR")
        os.environ["GADGET_DATA_DIR"] = self.tmp
        paths_mod.resolve_data_dir(force=True)
        self.app = None

    def tearDown(self):
        self._cleanup()

    def _cleanup(self):
        if getattr(self, "app", None) is not None:
            try:
                self.app.destroy()
            except Exception:
                pass
            self.app = None
        if getattr(self, "_old_env", None) is None:
            os.environ.pop("GADGET_DATA_DIR", None)
        else:
            os.environ["GADGET_DATA_DIR"] = self._old_env
        try:
            self.paths_mod.resolve_data_dir(force=True)
        except Exception:
            pass
        shutil.rmtree(getattr(self, "tmp", ""), ignore_errors=True)
        launcher.apply_theme("violet")

    def _write_settings(self, **updates):
        from brain.settings import DEFAULT_SETTINGS, save_settings

        data = dict(DEFAULT_SETTINGS)
        data.update(updates)
        save_settings(data)

    def _read_settings(self):
        path = os.path.join(self.tmp, "settings.json")
        with open(path, "r", encoding="utf-8") as handle:
            return json.load(handle)

    def _start_app(self, **settings):
        if settings:
            self._write_settings(**settings)
        try:
            self.app = launcher.TranslatorLauncher()
        except Exception as exc:  # pragma: no cover - зависит от окружения
            self._cleanup()
            self.skipTest(f"нет GUI: {exc}")
        self.app.update()
        return self.app

    def test_widgets_exist_and_reflect_saved_settings(self):
        app = self._start_app(
            capture_mode="screenshot",
            hook_clipboard_enabled=True,
            hook_clipboard_process="AQUA.exe",
            hook_screen_enabled=True,
            hook_screen_region=[100, 700, 800, 240],
        )
        self.assertEqual(
            app.capture_mode_seg.get(), launcher.CAPTURE_MODE_KEYS["screenshot"]
        )
        self.assertEqual(
            app.capture_hint.cget("text"), launcher.CAPTURE_HINTS["screenshot"]
        )
        self.assertTrue(app.clipboard_hook_var.get())
        self.assertTrue(app.screen_hook_var.get())
        self.assertEqual(
            app.screen_region_label.cget("text"), "800×240 в (100, 700)"
        )
        self.assertEqual(app.clear_region_btn.cget("state"), "normal")
        self.assertIn("AQUA.exe", app.clipboard_target_hint.cget("text"))
        self.assertEqual(
            app.hook_status_label.cget("text"), "Ren'Py-хук: не установлен"
        )
        self.assertEqual(app.hook_uninstall_btn.cget("state"), "disabled")
        self.assertIsNotNone(app._capture_card)

    def test_mode_switch_persists_to_temp_settings(self):
        app = self._start_app()
        self.assertEqual(
            app.capture_mode_seg.get(), launcher.CAPTURE_MODE_KEYS["hook"]
        )
        label = launcher.CAPTURE_MODE_KEYS["screenshot"]
        app.capture_mode_seg.set(label)
        app._on_capture_mode_changed(label)
        app._persist_now()
        data = self._read_settings()
        self.assertEqual(data["capture_mode"], "screenshot")
        self.assertEqual(
            app.capture_hint.cget("text"), launcher.CAPTURE_HINTS["screenshot"]
        )
        self.assertIn("Win+Shift+S", app.status.cget("text"))

        label = launcher.CAPTURE_MODE_KEYS["hook"]
        app.capture_mode_seg.set(label)
        app._on_capture_mode_changed(label)
        app._persist_now()
        self.assertEqual(self._read_settings()["capture_mode"], "hook")
        self.assertEqual(
            app.capture_hint.cget("text"), launcher.CAPTURE_HINTS["hook"]
        )

    def test_persist_keeps_hook_settings(self):
        app = self._start_app(
            capture_mode="screenshot",
            hook_clipboard_process="AQUA.exe",
            hook_screen_enabled=True,
            hook_screen_region=[100, 700, 800, 240],
            hook_renpy_enabled=True,
            hook_screen_interval=1.2,
            hook_dedupe_window=20.0,
        )
        app.clipboard_hook_var.set(True)  # как после клика по чекбоксу
        app._persist_now()
        data = self._read_settings()
        self.assertTrue(data["hook_clipboard_enabled"])
        self.assertEqual(data["hook_clipboard_process"], "AQUA.exe")
        self.assertEqual(data["hook_screen_region"], [100, 700, 800, 240])
        self.assertTrue(data["hook_renpy_enabled"])
        self.assertEqual(data["hook_screen_interval"], 1.2)
        self.assertEqual(data["hook_dedupe_window"], 20.0)
        self.assertEqual(data["capture_mode"], "screenshot")

    def test_theme_rebuild_keeps_capture_mode_and_hook_settings(self):
        app = self._start_app(
            capture_mode="screenshot",
            hook_clipboard_process="AQUA.exe",
            hook_screen_enabled=True,
            hook_screen_region=[100, 700, 800, 240],
        )
        app._on_theme_changed("Синяя")
        app.update()
        self.assertEqual(app.settings["launcher_theme"], "blue")
        self.assertEqual(
            app.capture_mode_seg.get(), launcher.CAPTURE_MODE_KEYS["screenshot"]
        )
        self.assertEqual(
            app.capture_hint.cget("text"), launcher.CAPTURE_HINTS["screenshot"]
        )
        self.assertEqual(
            app.screen_region_label.cget("text"), "800×240 в (100, 700)"
        )
        self.assertTrue(app.screen_hook_var.get())
        data = self._read_settings()
        self.assertEqual(data["launcher_theme"], "blue")
        self.assertEqual(data["capture_mode"], "screenshot")
        self.assertEqual(data["hook_screen_region"], [100, 700, 800, 240])
        self.assertEqual(data["hook_clipboard_process"], "AQUA.exe")
        self.assertTrue(data["hook_screen_enabled"])

    def test_region_selection_saved_and_cleared_in_temp_settings(self):
        app = self._start_app()
        result_path = os.path.join(self.tmp, "region_result.json")
        with open(result_path, "w", encoding="utf-8") as handle:
            json.dump({"region": [100, 700, 800, 240]}, handle)
        app._on_region_selected(result_path, 0)
        app.update()
        data = self._read_settings()
        self.assertEqual(data["hook_screen_region"], [100, 700, 800, 240])
        self.assertTrue(data["hook_screen_enabled"])
        self.assertTrue(app.screen_hook_var.get())
        self.assertEqual(
            app.screen_region_label.cget("text"), "800×240 в (100, 700)"
        )
        self.assertEqual(app.clear_region_btn.cget("state"), "normal")
        self.assertIn("Область сохранена", app.status.cget("text"))

        app._clear_screen_region()
        app.update()
        data = self._read_settings()
        self.assertIsNone(data["hook_screen_region"])
        self.assertFalse(data["hook_screen_enabled"])
        self.assertFalse(app.screen_hook_var.get())
        self.assertEqual(app.screen_region_label.cget("text"), "не выбрана")
        self.assertEqual(app.clear_region_btn.cget("state"), "disabled")
        self.assertIn("сброшена", app.status.cget("text"))

    def test_install_hook_via_ui_updates_temp_settings(self):
        app = self._start_app(capture_mode="screenshot")
        game_dir = os.path.join(self.tmp, "AQUA")
        os.makedirs(os.path.join(game_dir, "game"))
        module = FakeRenpyModule()
        with fake_renpy(module), mock.patch(
            "tkinter.filedialog.askdirectory", return_value=game_dir
        ):
            app._install_renpy_hook()
        app.update()
        data = self._read_settings()
        self.assertEqual(data["capture_mode"], "hook")
        self.assertEqual(data["hook_clipboard_process"], "AQUA.exe")
        self.assertEqual(
            app.capture_mode_seg.get(), launcher.CAPTURE_MODE_KEYS["hook"]
        )
        self.assertEqual(
            app.hook_status_label.cget("text"),
            "Ren'Py-хук: установлен — AQUA.exe (Ren'Py 8.5.2)",
        )
        self.assertEqual(app.hook_uninstall_btn.cget("state"), "normal")
        self.assertIn("AQUA.exe", app.clipboard_target_hint.cget("text"))
        self.assertIn("установлен: AQUA.exe", app.status.cget("text"))
        self.assertIn("переключён на «Хуки»", app.status.cget("text"))

    def test_uninstall_hook_via_ui_clears_clipboard_target(self):
        app = self._start_app(hook_clipboard_process="AQUA.exe")
        module = FakeRenpyModule([
            {
                "game_dir": os.path.join(self.tmp, "AQUA"),
                "exe_name": "AQUA.exe",
                "renpy_version": "8.5.2",
            },
        ])
        with fake_renpy(module):
            app._uninstall_renpy_hook()
        app.update()
        data = self._read_settings()
        self.assertEqual(data["hook_clipboard_process"], "")
        self.assertEqual(data["capture_mode"], "hook")
        self.assertEqual(
            app.hook_status_label.cget("text"), "Ren'Py-хук: не установлен"
        )
        self.assertEqual(app.hook_uninstall_btn.cget("state"), "disabled")
        self.assertIn("Цель не задана", app.clipboard_target_hint.cget("text"))
        self.assertIn("Ren'Py-хук удалён", app.status.cget("text"))


class ClipboardToggleHintTests(unittest.TestCase):
    """Чекбокс буфера должен явно напоминать про Shift+C в Ren'Py-игре."""

    def test_enable_with_target_mentions_shift_c(self):
        stub = CaptureStub({"hook_clipboard_process": "AQUA.exe"})
        stub._installed_games = lambda: []
        stub.clipboard_hook_var = StubVar(True)
        stub._on_clipboard_toggle()
        text, kind = status_of(stub)
        self.assertIn("Shift+C", text)
        self.assertIn("AQUA.exe", text)
        self.assertEqual(kind, "info")
        stub._schedule_persist.assert_called_once()

    def test_enable_with_installed_hook_mentions_hook(self):
        stub = CaptureStub({"hook_clipboard_process": "AQUA.exe"})
        stub._installed_games = lambda: [{"exe_name": "AQUA.exe"}]
        stub.clipboard_hook_var = StubVar(True)
        stub._on_clipboard_toggle()
        text, _kind = status_of(stub)
        self.assertIn("Shift+C", text)
        self.assertIn("хук уже присылает", text)

    def test_disable_reports_off(self):
        stub = CaptureStub({"hook_clipboard_process": "AQUA.exe"})
        stub._installed_games = lambda: []
        stub.clipboard_hook_var = StubVar(False)
        stub._on_clipboard_toggle()
        text, _kind = status_of(stub)
        self.assertIn("выключен", text)


class OverlayRegionUITests(unittest.TestCase):
    """Позиция «Поверх текста игры»: подсказки и связь с выбранной областью."""

    LABEL = "Поверх текста игры (по области)"

    def _stub(self, region=None):
        stub = CaptureStub({"hook_screen_region": region})
        stub.position_menu = mock.Mock()
        stub.position_menu.get.return_value = self.LABEL
        stub.position_hint = StubLabel()
        return stub

    def test_position_label_maps_to_region(self):
        self.assertEqual(launcher.POSITION_LABELS[self.LABEL], "region")
        self.assertEqual(launcher.POSITION_KEYS["region"], self.LABEL)

    def test_hint_and_status_with_region(self):
        stub = self._stub([100, 700, 800, 240])
        stub._update_position_hint()
        self.assertIn("800×240", stub.position_hint.text)
        self.assertIn("поверх", stub.position_hint.text.lower())
        stub._on_overlay_position_changed(self.LABEL)
        text, kind = status_of(stub)
        self.assertEqual(kind, "info")
        self.assertIn("800×240", text)
        self.assertIn("поверх текста", text)
        stub._schedule_persist.assert_called_once()

    def test_without_region_warns_and_hint_explains(self):
        stub = self._stub(None)
        stub._update_position_hint()
        self.assertIn("Сначала выбери область", stub.position_hint.text)
        stub._on_overlay_position_changed(self.LABEL)
        text, kind = status_of(stub)
        self.assertEqual(kind, "warn")
        self.assertIn("сначала выбери область", text)

    def test_non_region_position_clears_hint(self):
        stub = self._stub([100, 700, 800, 240])
        stub.position_menu.get.return_value = "Снизу по центру"
        stub._update_position_hint()
        self.assertEqual(stub.position_hint.text, "")


if __name__ == "__main__":
    unittest.main()
