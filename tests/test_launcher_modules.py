# tests/test_launcher_modules.py
"""Тесты модулей, вынесенных из gui_launcher.py.

Проверяются brain/launcher_theme.py, brain/launcher_shortcuts.py,
brain/launcher_ollama.py и brain/launcher_hooks.py без Tk-окна, а также
реэкспорт имён и тонкие обёртки gui_launcher.
"""

import contextlib
import json
import os
import subprocess
import sys
import threading
import types
import unittest
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import gui_launcher as launcher  # noqa: E402
from brain import launcher_hooks, launcher_ollama, launcher_shortcuts, launcher_theme  # noqa: E402


class _LauncherStub(launcher.TranslatorLauncher):
    """Лаунчер без Tk: только __dict__ с нужными атрибутами (как CaptureStub)."""

    def __init__(self, **attrs):
        self.__dict__.update(attrs)


class ThemeModuleTests(unittest.TestCase):
    def tearDown(self):
        launcher.apply_theme("violet")

    def test_launcher_reexports_data_from_module(self):
        self.assertIs(launcher.THEMES, launcher_theme.THEMES)
        self.assertIs(launcher.THEME_LABELS, launcher_theme.THEME_LABELS)
        self.assertIs(launcher.THEME_KEYS, launcher_theme.THEME_KEYS)

    def test_normalize_theme_name(self):
        self.assertEqual(launcher_theme.normalize_theme_name("blue"), "blue")
        self.assertEqual(launcher_theme.normalize_theme_name(" BLUE "), "blue")
        self.assertEqual(launcher_theme.normalize_theme_name("tesseract"), "violet")
        self.assertEqual(launcher_theme.normalize_theme_name(""), "violet")
        self.assertEqual(launcher_theme.normalize_theme_name(None), "violet")

    def test_theme_palette_is_a_copy(self):
        palette = launcher_theme.theme_palette("green")
        palette["bg"] = "#000000"
        self.assertEqual(launcher_theme.THEMES["green"]["bg"], "#0f1714")

    def test_theme_globals_maps_all_launcher_colors(self):
        values = launcher_theme.theme_globals("crimson")
        self.assertEqual(
            set(values),
            {"BG", "CARD", "CARD_BORDER", "TEXT", "MUTED", "ACCENT", "ACCENT_HOVER"},
        )
        self.assertEqual(values["BG"], launcher_theme.THEMES["crimson"]["bg"])
        self.assertEqual(values["ACCENT_HOVER"], "#ef4444")

    def test_apply_theme_updates_all_module_globals(self):
        name = launcher.apply_theme("orange")
        self.assertEqual(name, "orange")
        palette = launcher_theme.THEMES["orange"]
        self.assertEqual(launcher.BG, palette["bg"])
        self.assertEqual(launcher.CARD, palette["card"])
        self.assertEqual(launcher.CARD_BORDER, palette["border"])
        self.assertEqual(launcher.TEXT, palette["text"])
        self.assertEqual(launcher.MUTED, palette["muted"])
        self.assertEqual(launcher.ACCENT, palette["accent"])
        self.assertEqual(launcher.ACCENT_HOVER, palette["accent_hover"])

    def test_apply_theme_unknown_falls_back_to_violet_palette(self):
        self.assertEqual(launcher.apply_theme("tesseract"), "violet")
        self.assertEqual(launcher.ACCENT, launcher_theme.THEMES["violet"]["accent"])


class ShortcutModuleTests(unittest.TestCase):
    def test_ps_quote_doubles_single_quotes(self):
        self.assertEqual(launcher_shortcuts._ps_quote("O'Brien"), "O''Brien")
        self.assertEqual(launcher_shortcuts._ps_quote(42), "42")

    def test_shortcut_path_uses_desktop_and_lnk_name(self):
        path = launcher_shortcuts.shortcut_path()
        self.assertEqual(os.path.dirname(path), launcher_shortcuts.desktop_dir())
        self.assertEqual(os.path.basename(path), "Гаджет Будущего.lnk")

    def test_shortcut_path_accepts_string_and_callable(self):
        self.assertEqual(
            launcher_shortcuts.shortcut_path(r"C:\Desk"),
            os.path.join(r"C:\Desk", "Гаджет Будущего.lnk"),
        )
        self.assertEqual(
            launcher_shortcuts.shortcut_path(lambda: r"C:\Other"),
            os.path.join(r"C:\Other", "Гаджет Будущего.lnk"),
        )

    def test_launcher_reexports_shortcut_helpers(self):
        self.assertIs(launcher.desktop_dir, launcher_shortcuts.desktop_dir)
        self.assertIs(launcher.create_shortcut, launcher_shortcuts.create_shortcut)
        self.assertIs(launcher.shortcut_path, launcher_shortcuts.shortcut_path)
        self.assertIs(launcher._ps_quote, launcher_shortcuts._ps_quote)

    def test_class_shortcut_path_uses_desktop_dir(self):
        screen = SimpleNamespace(desktop_dir=lambda: r"C:\FakeDesktop")
        with mock.patch.object(launcher, "desktop_dir", screen.desktop_dir):
            path = launcher.TranslatorLauncher._shortcut_path(object())
        self.assertEqual(path, os.path.join(r"C:\FakeDesktop", "Гаджет Будущего.lnk"))

    def test_create_shortcut_non_windows_returns_none(self):
        with mock.patch.object(launcher_shortcuts.os, "name", "posix"):
            self.assertIsNone(launcher_shortcuts.create_shortcut("x.lnk"))

    def test_create_shortcut_runs_powershell_and_checks_result(self):
        lnk = os.path.join(r"C:\Desk", "Гаджет Будущего.lnk")
        captured = {}
        result = SimpleNamespace(returncode=0)

        def fake_run(args, **kwargs):
            script_path = args[args.index("-File") + 1]
            with open(script_path, encoding="utf-8-sig") as stream:
                captured["script"] = stream.read()
            captured["args"] = args
            return result

        def fake_exists(path):
            return path == lnk

        with mock.patch.object(
            launcher_shortcuts.subprocess, "run", side_effect=fake_run
        ) as run, mock.patch.object(
            launcher_shortcuts.os.path, "exists", side_effect=fake_exists
        ):
            path = launcher_shortcuts.create_shortcut(lnk)

        self.assertEqual(path, lnk)
        run.assert_called_once()
        self.assertIn("WScript.Shell", captured["script"])
        self.assertIn("Гаджет Будущего.lnk", captured["script"])
        self.assertIn("gui_launcher.py", captured["script"])

    def test_create_shortcut_failure_returns_none(self):
        result = SimpleNamespace(returncode=1)
        with mock.patch.object(
            launcher_shortcuts.subprocess, "run", return_value=result
        ), mock.patch.object(launcher_shortcuts.os.path, "exists", return_value=False):
            self.assertIsNone(launcher_shortcuts.create_shortcut("x.lnk"))


class FakeHTTPResponse:
    def __init__(self, status_code=200, payload=None, text="", lines=()):
        self.status_code = status_code
        self._payload = payload
        self.text = text
        self._lines = list(lines)

    def json(self):
        return self._payload

    def iter_lines(self):
        return iter(self._lines)

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False


def _ndjson(*events):
    return [json.dumps(event).encode("utf-8") for event in events]


class OllamaModuleTests(unittest.TestCase):
    def test_launcher_reexports_ollama_names(self):
        self.assertIs(launcher.DownloadTracker, launcher_ollama.DownloadTracker)
        self.assertIs(launcher.OLLAMA_MODELS, launcher_ollama.OLLAMA_MODELS)
        self.assertIs(launcher.OLLAMA_MODEL_CATALOG, launcher_ollama.OLLAMA_MODEL_CATALOG)
        self.assertIs(launcher.normalize_model_name, launcher_ollama.normalize_model_name)
        self.assertIs(launcher.model_names_match, launcher_ollama.model_names_match)
        self.assertIs(launcher.format_bytes, launcher_ollama.format_bytes)
        self.assertIs(launcher.format_speed, launcher_ollama.format_speed)
        self.assertIs(launcher.format_duration, launcher_ollama.format_duration)
        self.assertEqual(launcher.OLLAMA_HOST, launcher_ollama.OLLAMA_HOST)
        self.assertEqual(launcher.DEFAULT_OLLAMA_MODEL, launcher_ollama.DEFAULT_OLLAMA_MODEL)

    def test_check_status_api_and_cli(self):
        response = FakeHTTPResponse(payload={"version": "0.5.7"})
        with mock.patch.object(
            launcher_ollama.shutil, "which", return_value=r"C:\Ollama\ollama.exe"
        ) as which, mock.patch.object(
            launcher_ollama.requests, "get", return_value=response
        ) as get:
            state = launcher_ollama.check_status()
        self.assertEqual(
            state, {"cli": r"C:\Ollama\ollama.exe", "api": True, "version": "0.5.7"}
        )
        which.assert_called_once_with("ollama")
        get.assert_called_once_with(
            f"{launcher_ollama.OLLAMA_HOST}/api/version",
            timeout=launcher_ollama.OLLAMA_PING_TIMEOUT,
        )

    def test_check_status_api_failure(self):
        with mock.patch.object(launcher_ollama.shutil, "which", return_value=None), \
                mock.patch.object(
                    launcher_ollama.requests, "get", side_effect=OSError("нет связи")
                ):
            state = launcher_ollama.check_status()
        self.assertEqual(state, {"cli": None, "api": False, "version": ""})

    def test_check_status_non_200_is_not_api(self):
        with mock.patch.object(launcher_ollama.shutil, "which", return_value=None), \
                mock.patch.object(
                    launcher_ollama.requests, "get",
                    return_value=FakeHTTPResponse(status_code=503),
                ):
            self.assertFalse(launcher_ollama.check_status()["api"])

    def test_list_models(self):
        response = FakeHTTPResponse(payload={"models": [
            {"name": "qwen2.5:3b"},
            {"model": "translategemma:4b"},
            {"name": ""},
        ]})
        with mock.patch.object(
            launcher_ollama.requests, "get", return_value=response
        ) as get:
            names = launcher_ollama.list_models()
        self.assertEqual(names, ["qwen2.5:3b", "translategemma:4b", ""])
        get.assert_called_once_with(
            f"{launcher_ollama.OLLAMA_HOST}/api/tags",
            timeout=launcher_ollama.OLLAMA_MODEL_TIMEOUT,
        )

    def test_list_models_errors_return_empty_list(self):
        with mock.patch.object(
            launcher_ollama.requests, "get",
            return_value=FakeHTTPResponse(status_code=500),
        ):
            self.assertEqual(launcher_ollama.list_models(), [])
        with mock.patch.object(
            launcher_ollama.requests, "get", side_effect=OSError("нет Ollama")
        ):
            self.assertEqual(launcher_ollama.list_models(), [])

    def test_is_model_installed_matches_implicit_latest(self):
        with mock.patch.object(launcher_ollama.subprocess, "run") as run:
            installed = launcher_ollama.is_model_installed(
                "qwen2.5", state={"api": True}, models=["qwen2.5:latest"]
            )
        self.assertTrue(installed)
        run.assert_not_called()

    def test_is_model_installed_api_alive_skips_cli(self):
        with mock.patch.object(launcher_ollama.subprocess, "run") as run:
            installed = launcher_ollama.is_model_installed(
                "qwen2.5:3b", state={"api": True}, models=[]
            )
        self.assertFalse(installed)
        run.assert_not_called()

    def test_is_model_installed_cli_fallback(self):
        result = SimpleNamespace(stdout="NAME ID SIZE\nqwen2.5:3b abc 4 GB\n")
        with mock.patch.object(
            launcher_ollama.subprocess, "run", return_value=result
        ) as run:
            installed = launcher_ollama.is_model_installed(
                "qwen2.5:3b", state=None, models=[]
            )
        self.assertTrue(installed)
        run.assert_called_once_with(
            ["ollama", "list"], capture_output=True, text=True, timeout=20
        )

    def test_is_model_installed_cli_failure_is_false(self):
        with mock.patch.object(
            launcher_ollama.subprocess, "run", side_effect=OSError("нет CLI")
        ):
            self.assertFalse(
                launcher_ollama.is_model_installed("qwen2.5:3b", models=[])
            )

    def test_is_model_installed_uses_list_models_when_models_omitted(self):
        with mock.patch.object(
            launcher_ollama, "list_models", return_value=["translategemma:4b"]
        ) as list_models:
            self.assertTrue(
                launcher_ollama.is_model_installed(
                    "translategemma:4b", state={"api": True}
                )
            )
        list_models.assert_called_once_with()

    def test_download_via_api_streams_events_and_finishes(self):
        response = FakeHTTPResponse(lines=_ndjson(
            {"status": "pulling manifest"},
            {"status": "pulling 111", "digest": "sha256:aaa", "completed": 50, "total": 100},
            {"status": "pulling 111", "digest": "sha256:aaa", "completed": 100, "total": 100},
            {"status": "success"},
        ))
        logs, progress, finish = [], [], []
        with mock.patch.object(
            launcher_ollama.requests, "post", return_value=response
        ) as post:
            ok = launcher_ollama.download_via_api(
                "qwen2.5:3b",
                cancel=threading.Event(),
                on_log=logs.append,
                on_progress=progress.append,
                on_finish=lambda *args: finish.append(args),
                emit_interval=0,
            )
        self.assertTrue(ok)
        post.assert_called_once_with(
            f"{launcher_ollama.OLLAMA_HOST}/api/pull",
            json={"model": "qwen2.5:3b", "name": "qwen2.5:3b", "stream": True},
            stream=True,
            timeout=(5, 60),
        )
        self.assertEqual(logs, ["pulling manifest", "pulling 111", "success", "Загрузка завершена."])
        self.assertEqual(finish, [(True, "")])
        self.assertEqual(progress[0]["fraction"], None)
        self.assertAlmostEqual(progress[1]["fraction"], 0.5)
        self.assertAlmostEqual(progress[2]["fraction"], 1.0)

    def test_download_via_api_throttles_progress(self):
        response = FakeHTTPResponse(lines=_ndjson(
            {"digest": "sha256:aaa", "completed": 25, "total": 100},
            {"digest": "sha256:aaa", "completed": 50, "total": 100},
            {"digest": "sha256:aaa", "completed": 100, "total": 100},
        ))
        times = iter([0.0, 0.1, 0.5])
        progress = []
        with mock.patch.object(launcher_ollama.requests, "post", return_value=response):
            launcher_ollama.download_via_api(
                "qwen2.5:3b",
                cancel=threading.Event(),
                on_progress=progress.append,
                clock=lambda: next(times),
            )
        self.assertEqual([round(item["fraction"], 2) for item in progress], [0.25, 1.0])

    def test_download_via_api_cancel(self):
        cancel = threading.Event()
        cancel.set()
        response = FakeHTTPResponse(lines=_ndjson({"status": "pulling manifest"}))
        logs, progress, finish = [], [], []
        with mock.patch.object(launcher_ollama.requests, "post", return_value=response):
            ok = launcher_ollama.download_via_api(
                "qwen2.5:3b",
                cancel=cancel,
                on_log=logs.append,
                on_progress=progress.append,
                on_finish=lambda *args: finish.append(args),
            )
        self.assertFalse(ok)
        self.assertEqual(logs, ["Отменено пользователем."])
        self.assertEqual(progress, [])
        self.assertEqual(finish, [(False, "Загрузка отменена.")])

    def test_download_via_api_http_error_is_raised(self):
        response = FakeHTTPResponse(status_code=500, text="x" * 300)
        finish = []
        with mock.patch.object(launcher_ollama.requests, "post", return_value=response):
            with self.assertRaisesRegex(RuntimeError, r"^HTTP 500: xxx"):
                launcher_ollama.download_via_api(
                    "qwen2.5:3b", cancel=threading.Event(),
                    on_finish=lambda *args: finish.append(args),
                )
        self.assertEqual(finish, [])

    def test_download_via_api_event_error_is_raised(self):
        response = FakeHTTPResponse(lines=_ndjson({"error": "disk full"}))
        finish = []
        with mock.patch.object(launcher_ollama.requests, "post", return_value=response):
            with self.assertRaisesRegex(RuntimeError, "disk full"):
                launcher_ollama.download_via_api(
                    "qwen2.5:3b", cancel=threading.Event(),
                    on_finish=lambda *args: finish.append(args),
                )
        self.assertEqual(finish, [])

    def test_download_via_api_skips_invalid_json(self):
        response = FakeHTTPResponse(lines=[b"not-json"] + _ndjson({"status": "success"}))
        logs, finish = [], []
        with mock.patch.object(launcher_ollama.requests, "post", return_value=response):
            ok = launcher_ollama.download_via_api(
                "qwen2.5:3b", cancel=threading.Event(),
                on_log=logs.append, on_finish=lambda *args: finish.append(args),
            )
        self.assertTrue(ok)
        self.assertEqual(logs, ["success", "Загрузка завершена."])
        self.assertEqual(finish, [(True, "")])


class FakeProc:
    def __init__(self, polls=None):
        self._polls = list(polls if polls is not None else [0])
        self._last = self._polls[0] if self._polls else 0
        self.terminated = 0
        self.killed = 0
        self.wait_calls = []

    def poll(self):
        if self._polls:
            self._last = self._polls.pop(0)
        return self._last

    def terminate(self):
        self.terminated += 1

    def wait(self, timeout=None):
        self.wait_calls.append(timeout)
        return 0

    def kill(self):
        self.killed += 1


class DownloadViaCliTests(unittest.TestCase):
    def _run(self, proc, **kwargs):
        logs, progress, finish, processes = [], [], [], []
        which = kwargs.pop("which", lambda name: r"C:\Ollama\ollama.exe")
        popen = kwargs.pop("popen", mock.Mock(return_value=proc))
        result = launcher_ollama.download_via_cli(
            "qwen2.5:3b",
            cancel=kwargs.pop("cancel", threading.Event()),
            installed=kwargs.pop("installed", lambda model: True),
            on_log=logs.append,
            on_progress=lambda *args: progress.append(args),
            on_finish=lambda *args: finish.append(args),
            on_process=processes.append,
            which=which,
            popen=popen,
            sleep=kwargs.pop("sleep", mock.Mock()),
            **kwargs,
        )
        return result, logs, progress, finish, processes, popen

    def test_missing_binary(self):
        result, logs, progress, finish, processes, popen = self._run(
            FakeProc(), which=lambda name: None
        )
        self.assertFalse(result)
        self.assertEqual(finish, [(False, "Ollama не найдена — установите её.")])
        self.assertEqual(logs, [])
        self.assertEqual(processes, [])
        popen.assert_not_called()

    def test_success_terminates_process_when_model_appears(self):
        proc = FakeProc([None, None, 0])
        result, logs, progress, finish, processes, popen = self._run(proc)
        self.assertTrue(result)
        popen.assert_called_once()
        args, kwargs = popen.call_args
        self.assertEqual(args[0], [r"C:\Ollama\ollama.exe", "pull", "qwen2.5:3b"])
        self.assertEqual(kwargs["stdout"], subprocess.DEVNULL)
        self.assertEqual(kwargs["stderr"], subprocess.DEVNULL)
        self.assertEqual(
            kwargs["creationflags"], getattr(subprocess, "CREATE_NO_WINDOW", 0)
        )
        self.assertEqual(proc.terminated, 1)
        self.assertEqual(proc.wait_calls, [5.0])
        self.assertEqual(processes, [proc, None])
        self.assertEqual(
            logs,
            [
                "Пробую запасной путь: ollama pull (CLI)...",
                "Модель появилась в списке Ollama.",
            ],
        )
        self.assertEqual(progress, [("Загрузка через CLI...", None, None)])
        self.assertEqual(finish, [(True, "")])

    def test_cancel_terminates_and_reports_cancel(self):
        cancel = threading.Event()
        proc = FakeProc([None])

        def sleep(_seconds):
            cancel.set()

        result, logs, progress, finish, processes, popen = self._run(
            proc, cancel=cancel, installed=lambda model: False, sleep=sleep
        )
        self.assertFalse(result)
        self.assertGreaterEqual(proc.terminated, 1)
        self.assertEqual(finish, [(False, "Загрузка отменена.")])
        self.assertEqual(processes, [proc, None])

    def test_process_exit_without_model_is_failure(self):
        proc = FakeProc([0])
        result, logs, progress, finish, processes, popen = self._run(
            proc, installed=lambda model: False
        )
        self.assertFalse(result)
        self.assertEqual(
            finish, [(False, "Не удалось скачать модель через CLI — проверь журнал.")]
        )
        self.assertEqual(processes, [proc, None])

    def test_popen_error_is_reported(self):
        popen = mock.Mock(side_effect=OSError("нет доступа"))
        result, logs, progress, finish, processes, popen = self._run(
            FakeProc(), popen=popen
        )
        self.assertFalse(result)
        self.assertEqual(finish, [(False, "Ошибка CLI-загрузки: нет доступа")])
        self.assertEqual(processes, [None])


class OllamaWrapperTests(unittest.TestCase):
    def test_status_wrapper_delegates(self):
        stub = _LauncherStub()
        with mock.patch.object(
            launcher, "check_status", return_value={"cli": None, "api": True, "version": "1"}
        ) as check:
            self.assertEqual(stub._ollama_status()["version"], "1")
        check.assert_called_once_with(
            host=launcher.OLLAMA_HOST, ping_timeout=launcher.OLLAMA_PING_TIMEOUT
        )

    def test_models_wrapper_delegates(self):
        stub = _LauncherStub()
        with mock.patch.object(launcher, "list_models", return_value=["qwen2.5:3b"]) as fn:
            self.assertEqual(stub._ollama_models(), ["qwen2.5:3b"])
        fn.assert_called_once_with(
            host=launcher.OLLAMA_HOST, timeout=launcher.OLLAMA_MODEL_TIMEOUT
        )

    def test_installed_wrapper_passes_state_and_models(self):
        stub = _LauncherStub(
            _ollama_state={"api": True},
            _ollama_models=mock.Mock(return_value=["qwen2.5:3b"]),
        )
        with mock.patch.object(
            launcher, "is_model_installed", return_value=True
        ) as fn:
            self.assertTrue(stub._ollama_installed("qwen2.5:3b"))
        fn.assert_called_once_with(
            "qwen2.5:3b", state={"api": True}, models=["qwen2.5:3b"]
        )

    def test_download_api_wrapper_routes_callbacks_through_ui_call(self):
        calls = []
        stub = _LauncherStub(
            _download_cancel=threading.Event(),
            _ui_call=lambda fn, *args: calls.append((fn, args)),
            _dl_log="LOG",
            _dl_tracker_update="PROGRESS",
            _finish_download="FINISH",
        )

        def fake_download(model, **kwargs):
            self.assertEqual(model, "m")
            self.assertIs(kwargs["cancel"], stub._download_cancel)
            self.assertEqual(kwargs["host"], launcher.OLLAMA_HOST)
            self.assertEqual(kwargs["timeout"], launcher.OLLAMA_PULL_TIMEOUT)
            kwargs["on_log"]("line")
            kwargs["on_progress"]({"fraction": 0.5})
            kwargs["on_finish"](True, "")
            return True

        with mock.patch.object(
            launcher, "download_via_api", side_effect=fake_download
        ) as download:
            self.assertTrue(stub._download_via_api("m"))
        download.assert_called_once()
        self.assertEqual(
            calls,
            [
                ("LOG", ("line",)),
                ("PROGRESS", ({"fraction": 0.5},)),
                ("FINISH", (True, "")),
            ],
        )

    def test_download_cli_wrapper_routes_callbacks_and_process(self):
        calls = []
        proc = SimpleNamespace(name="pull-process")
        installed = lambda model: True
        stub = _LauncherStub(
            _download_cancel=threading.Event(),
            _ui_call=lambda fn, *args: calls.append((fn, args)),
            _dl_log="LOG",
            _dl_progress_update="PROGRESS",
            _finish_download="FINISH",
            ollama_pull_proc=None,
        )
        stub._ollama_installed = installed

        def fake_cli(model, **kwargs):
            self.assertEqual(model, "m")
            self.assertIs(kwargs["cancel"], stub._download_cancel)
            self.assertIs(kwargs["installed"], installed)
            kwargs["on_log"]("line")
            kwargs["on_progress"]("status", 1, 2)
            kwargs["on_process"](proc)
            kwargs["on_finish"](True, "")
            return True

        with mock.patch.object(
            launcher, "download_via_cli", side_effect=fake_cli
        ) as cli:
            self.assertTrue(stub._download_via_cli("m"))
        cli.assert_called_once()
        self.assertIs(stub.ollama_pull_proc, proc)
        self.assertEqual(
            calls,
            [
                ("LOG", ("line",)),
                ("PROGRESS", ("status", 1, 2)),
                ("FINISH", (True, "")),
            ],
        )

    def test_download_api_wrapper_end_to_end(self):
        response = FakeHTTPResponse(lines=_ndjson(
            {"status": "success", "digest": "d", "completed": 10, "total": 10}
        ))
        stub = _LauncherStub(
            _download_cancel=threading.Event(),
            _ui_call=lambda fn, *args: fn(*args),
            _dl_log=mock.Mock(),
            _dl_tracker_update=mock.Mock(),
            _finish_download=mock.Mock(),
        )
        with mock.patch.object(launcher_ollama.requests, "post", return_value=response):
            self.assertTrue(stub._download_via_api("qwen2.5:3b"))
        stub._dl_tracker_update.assert_called()
        stub._finish_download.assert_called_once_with(True, "")

    def test_installed_wrapper_end_to_end_uses_api_list(self):
        stub = _LauncherStub(
            _ollama_state={"api": True, "cli": None, "version": ""},
        )
        with mock.patch.object(launcher, "list_models", return_value=["qwen2.5:3b"]):
            self.assertTrue(stub._ollama_installed("qwen2.5:3b"))
            self.assertFalse(stub._ollama_installed("translategemma:12b"))


class FakeRenpyModule(types.ModuleType):
    """Минимальный brain.hooks.renpy_mod по контракту renpy-hook."""

    def __init__(self, installed=None):
        super().__init__("brain.hooks.renpy_mod")
        self.installed = [dict(item) for item in (installed or [])]
        self.install_calls = []
        self.uninstall_calls = []

        class HookInstallError(Exception):
            def __init__(self, message, path=None):
                super().__init__(message)
                self.path = path

        self.HookInstallError = HookInstallError

    def installed_games(self):
        return [dict(item) for item in self.installed]

    def load_state(self):
        if not self.installed:
            return None
        return {"version": 1, "installations": [dict(item) for item in self.installed]}

    def install_hook(self, game_path):
        self.install_calls.append(game_path)
        record = {
            "game_dir": game_path,
            "exe_name": os.path.basename(os.path.normpath(game_path)) + ".exe",
            "renpy_version": "8.5.2",
        }
        self.installed = [record]
        return {"installations": [dict(record)]}

    def uninstall_hook(self):
        self.uninstall_calls.append(None)
        self.installed = []
        return {
            "removed": ["zz_gadget_hook.rpy"],
            "restored": ["script.rpyc"],
            "errors": [],
            "state": None,
        }


@contextlib.contextmanager
def fake_renpy(module):
    """Подменяет brain.hooks.renpy_mod в sys.modules и на пакете brain.hooks."""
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


class HooksModuleTests(unittest.TestCase):
    def test_launcher_reexports_hook_helpers(self):
        self.assertIs(launcher.hook_status_text, launcher_hooks.hook_status_text)
        self.assertIs(
            launcher.clipboard_target_hint_text,
            launcher_hooks.clipboard_target_hint_text,
        )
        self.assertIs(launcher.installed_games, launcher_hooks.installed_games)
        self.assertIs(launcher.install_hook, launcher_hooks.install_hook)
        self.assertIs(launcher.uninstall_hook, launcher_hooks.uninstall_hook)
        self.assertIs(launcher.CLIPBOARD_HINT_OPEN, launcher_hooks.CLIPBOARD_HINT_OPEN)

    def test_installed_games_reads_module(self):
        module = FakeRenpyModule([{"exe_name": "AQUA.exe"}])
        module.installed_games = lambda: [{"exe_name": "AQUA.exe"}, "not-a-dict"]
        with fake_renpy(module):
            games = launcher_hooks.installed_games()
        self.assertEqual(games, [{"exe_name": "AQUA.exe"}])

    def test_installed_games_falls_back_to_load_state(self):
        module = FakeRenpyModule([{"exe_name": "AQUA.exe"}])
        module.installed_games = None
        with fake_renpy(module):
            games = launcher_hooks.installed_games()
        self.assertEqual(games, [{"exe_name": "AQUA.exe"}])

    def test_installed_games_survives_broken_module(self):
        module = FakeRenpyModule([{"exe_name": "AQUA.exe"}])
        module.installed_games = mock.Mock(side_effect=RuntimeError("битый state"))
        logger = mock.Mock()
        with fake_renpy(module):
            games = launcher_hooks.installed_games(logger=logger)
        self.assertEqual(games, [])
        self.assertTrue(logger.exception.called)

    def test_installed_games_survives_missing_module(self):
        with fake_renpy(None):
            self.assertEqual(launcher_hooks.installed_games(), [])

    def test_installed_games_ignores_non_list_result(self):
        module = FakeRenpyModule()
        module.installed_games = lambda: "чушь"
        with fake_renpy(module):
            self.assertEqual(launcher_hooks.installed_games(), [])

    def test_installations_from_state(self):
        item = {"exe_name": "AQUA.exe"}
        self.assertEqual(
            launcher_hooks.installations_from_state([item, "x", 2]), [item]
        )
        self.assertEqual(
            launcher_hooks.installations_from_state({"installations": [item, None]}),
            [item],
        )
        self.assertIsNone(launcher_hooks.installations_from_state(None))
        self.assertIsNone(launcher_hooks.installations_from_state({"installations": "x"}))
        self.assertIsNone(launcher_hooks.installations_from_state("x"))

    def test_installation_exe(self):
        self.assertEqual(
            launcher_hooks.installation_exe({"exe_name": " AQUA.exe "}), "AQUA.exe"
        )
        self.assertEqual(launcher_hooks.installation_exe({"exe_name": None}), "")
        self.assertEqual(launcher_hooks.installation_exe("AQUA.exe"), "")

    def test_exe_for_game_by_path(self):
        games = [
            {"exe_name": "AQUA.exe", "game_dir": r"C:\Games\AQUA", "installed_at": "2026-01-01"},
            {"exe_name": "PMKM2.exe", "game_dir": r"C:\Games\PMKM2", "installed_at": "2026-02-01"},
        ]
        self.assertEqual(
            launcher_hooks.exe_for_game(games, r"C:\Games\AQUA\game"), "AQUA.exe"
        )
        self.assertEqual(launcher_hooks.exe_for_game(games, r"C:\Games"), "AQUA.exe")
        self.assertEqual(
            launcher_hooks.exe_for_game(games, r"C:\Games\AQUA\game\sub"), "AQUA.exe"
        )

    def test_exe_for_game_fallbacks(self):
        self.assertEqual(launcher_hooks.exe_for_game([], r"C:\x"), "")
        single = [{"exe_name": "ONLY.exe", "game_dir": r"C:\Games\ONLY"}]
        self.assertEqual(launcher_hooks.exe_for_game(single), "ONLY.exe")
        two = [
            {"exe_name": "OLD.exe", "installed_at": "2025-01-01"},
            {"exe_name": "NEW.exe", "installed_at": "2026-01-01"},
            {"exe_name": "NODATE.exe"},
        ]
        self.assertEqual(launcher_hooks.exe_for_game(two, r"C:\Other"), "NEW.exe")
        upper = lambda item: str(item.get("exe_name") or "").upper()
        self.assertEqual(
            launcher_hooks.exe_for_game(two, r"C:\Other", exe_getter=upper),
            "NEW.EXE",
        )

    def test_hook_status_text(self):
        self.assertEqual(
            launcher_hooks.hook_status_text([]), "Ren'Py-хук: не установлен"
        )
        self.assertEqual(
            launcher_hooks.hook_status_text([
                {"exe_name": "AQUA.exe", "renpy_version": "8.5.2.26010301"},
            ]),
            "Ren'Py-хук: установлен — AQUA.exe (Ren'Py 8.5.2)",
        )
        self.assertEqual(
            launcher_hooks.hook_status_text([
                {"exe_name": "AQUA.exe", "renpy_version": "8.5.2"},
                {"exe_name": "PMKM2.exe", "renpy_version": "8.5.2"},
            ]),
            "Ren'Py-хук: установлен — AQUA.exe, PMKM2.exe (2 игры)",
        )
        self.assertEqual(
            launcher_hooks.hook_status_text([{"game_dir": r"C:\Games\AQUA"}]),
            "Ren'Py-хук: установлен — AQUA",
        )
        self.assertEqual(
            launcher_hooks.hook_status_text([{"exe_name": "A.exe", "renpy_version": "неизвестно"}]),
            "Ren'Py-хук: установлен — A.exe",
        )

    def test_clipboard_target(self):
        self.assertEqual(
            launcher_hooks.clipboard_target({"hook_clipboard_process": " Custom.exe "}),
            "Custom.exe",
        )
        getter = mock.Mock(return_value=[{"exe_name": "AQUA.exe"}])
        self.assertEqual(launcher_hooks.clipboard_target({}, get_installations=getter), "AQUA.exe")
        getter.assert_called_once_with()
        self.assertEqual(
            launcher_hooks.clipboard_target(
                {"hook_clipboard_process": "Custom.exe"}, get_installations=getter
            ),
            "Custom.exe",
        )
        self.assertEqual(getter.call_count, 1)  # явная цель не читает установки
        self.assertEqual(launcher_hooks.clipboard_target({}, installations=[]), "")

    def test_clipboard_hint(self):
        self.assertIn("AQUA.exe", launcher_hooks.clipboard_target_hint_text("AQUA.exe"))
        self.assertEqual(
            launcher_hooks.clipboard_target_hint_text(""),
            launcher_hooks.CLIPBOARD_HINT_OPEN,
        )

    def test_install_and_uninstall_wrappers(self):
        module = FakeRenpyModule()
        with fake_renpy(module):
            state = launcher_hooks.install_hook(r"C:\Games\AQUA")
            self.assertEqual(module.install_calls, [r"C:\Games\AQUA"])
            self.assertEqual(state["installations"][0]["exe_name"], "AQUA.exe")
            summary = launcher_hooks.uninstall_hook()
            self.assertEqual(module.uninstall_calls, [None])
            self.assertEqual(summary["removed"], ["zz_gadget_hook.rpy"])

    def test_install_wrapper_missing_module(self):
        with fake_renpy(None):
            with self.assertRaises(launcher_hooks.HookModuleUnavailable) as ctx:
                launcher_hooks.install_hook(r"C:\Games\AQUA")
        self.assertIn("нет функции install_hook", str(ctx.exception))
        self.assertFalse(ctx.exception.import_error)

    def test_uninstall_wrapper_missing_function(self):
        module = FakeRenpyModule()
        module.uninstall_hook = None
        with fake_renpy(module):
            with self.assertRaises(launcher_hooks.HookModuleUnavailable) as ctx:
                launcher_hooks.uninstall_hook()
        self.assertIn("нет функции uninstall_hook", str(ctx.exception))

    def test_is_hook_install_error(self):
        module = FakeRenpyModule()
        with fake_renpy(module):
            self.assertTrue(
                launcher_hooks.is_hook_install_error(module.HookInstallError("bad"))
            )
            self.assertFalse(launcher_hooks.is_hook_install_error(RuntimeError("bad")))
        with fake_renpy(None):
            self.assertFalse(launcher_hooks.is_hook_install_error(RuntimeError("bad")))

    def test_normalize_uninstall_summary(self):
        report = launcher_hooks.normalize_uninstall_summary({
            "removed": ("a.rpy",),
            "restored": ["b.rpyc"],
            "errors": ["", "ошибка 1", 2],
            "state": {"installations": []},
        })
        self.assertEqual(report["removed"], ["a.rpy"])
        self.assertEqual(report["restored"], ["b.rpyc"])
        self.assertEqual(report["errors"], ["ошибка 1", "2"])
        self.assertTrue(report["has_state"])
        self.assertEqual(report["state"], {"installations": []})

        empty = launcher_hooks.normalize_uninstall_summary({"state": None})
        self.assertEqual(empty["removed"], [])
        self.assertEqual(empty["restored"], [])
        self.assertEqual(empty["errors"], [])
        self.assertTrue(empty["has_state"])
        self.assertIsNone(empty["state"])

        garbage = launcher_hooks.normalize_uninstall_summary("чушь")
        self.assertFalse(garbage["has_state"])
        self.assertEqual(garbage["errors"], [])


class HookWrapperTests(unittest.TestCase):
    def test_installed_games_wrapper_passes_logger(self):
        logger = mock.Mock()
        stub = _LauncherStub(log=logger)
        module = FakeRenpyModule()
        module.installed_games = mock.Mock(side_effect=RuntimeError("битый state"))
        with fake_renpy(module):
            self.assertEqual(stub._installed_games(), [])
        self.assertTrue(logger.exception.called)

    def test_installed_games_wrapper_returns_module_data(self):
        stub = _LauncherStub(log=mock.Mock())
        module = FakeRenpyModule([{"exe_name": "AQUA.exe"}])
        with fake_renpy(module):
            self.assertEqual(stub._installed_games(), [{"exe_name": "AQUA.exe"}])

    def test_static_helpers_delegate(self):
        self.assertEqual(
            launcher.TranslatorLauncher._installations_from_state(
                {"installations": [{"exe_name": "AQUA.exe"}]}
            ),
            [{"exe_name": "AQUA.exe"}],
        )
        self.assertEqual(
            launcher.TranslatorLauncher._installation_exe({"exe_name": " AQUA.exe "}),
            "AQUA.exe",
        )

    def test_exe_for_game_wrapper(self):
        stub = _LauncherStub()
        games = [{"exe_name": "AQUA.exe", "game_dir": r"C:\Games\AQUA"}]
        self.assertEqual(stub._exe_for_game(games, r"C:\Games\AQUA\game"), "AQUA.exe")

    def test_clipboard_target_wrapper_uses_settings_and_installed(self):
        stub = _LauncherStub(settings={"hook_clipboard_process": "Custom.exe"})
        self.assertEqual(stub._clipboard_target(), "Custom.exe")

        stub = _LauncherStub(settings={})
        stub._installed_games = lambda: [{"exe_name": "AQUA.exe"}]
        self.assertEqual(stub._clipboard_target(), "AQUA.exe")
        self.assertEqual(stub._clipboard_target([]), "")

    def test_refresh_hook_status_uses_module_status_text(self):
        label = SimpleNamespace(configure=mock.Mock())
        button = SimpleNamespace(configure=mock.Mock())
        stub = _LauncherStub(
            settings={},
            hook_status_label=label,
            hook_uninstall_btn=button,
            hook_installations=[],
        )
        module = FakeRenpyModule([
            {"exe_name": "AQUA.exe", "renpy_version": "8.5.2.26010301"}
        ])
        with fake_renpy(module):
            stub._refresh_hook_status()
        self.assertEqual(
            label.configure.call_args.kwargs["text"],
            "Ren'Py-хук: установлен — AQUA.exe (Ren'Py 8.5.2)",
        )
        self.assertEqual(button.configure.call_args.kwargs["state"], "normal")

    def test_clipboard_hint_uses_module_hint(self):
        label = SimpleNamespace(configure=mock.Mock())
        stub = _LauncherStub(
            settings={"hook_clipboard_process": "AQUA.exe"},
            clipboard_target_hint=label,
        )
        stub._update_clipboard_hint()
        text = label.configure.call_args.kwargs["text"]
        self.assertIn("Защита", text)
        self.assertIn("AQUA.exe", text)


if __name__ == "__main__":
    unittest.main()
