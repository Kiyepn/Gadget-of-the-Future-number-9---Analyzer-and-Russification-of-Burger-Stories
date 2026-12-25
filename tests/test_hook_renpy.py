# tests/test_hook_renpy.py
"""Тесты Ren'Py-мода (установка/удаление) и локального сервера хука (v1.7.0).

Ни одна игра (AQUA, Milk и т.п.) и ни один реальный буфер обмена здесь не
трогаются: фейковые Ren'Py-игры создаются во временных папках, данные
переводчика (``renpy_hook.json`` и бэкапы) — во временной папке data/
через ``GADGET_DATA_DIR``.

Запуск:
    python -m unittest tests.test_hook_renpy -v
"""

import json
import os
import re
import shutil
import socket
import sys
import tempfile
import textwrap
import threading
import time
import types
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from brain import paths as paths_mod  # noqa: E402
from brain.hooks import renpy_mod  # noqa: E402
from brain.hooks.base import SOURCE_RENPY  # noqa: E402
from brain.hooks.renpy_mod import (  # noqa: E402
    BACKUP_DIRNAME,
    HOOK_FILENAME,
    HOOK_MARKER,
    HOOK_RPYC_FILENAME,
    STATE_FILENAME,
    HookInstallError,
    detect_renpy_game,
    install_hook,
    installed_games,
    load_state,
    render_hook_script,
    uninstall_hook,
)
from brain.hooks.renpy_server import RenpyHookServer  # noqa: E402


# ---------------------------------------------------------------------------
#  Вспомогательные функции
# ---------------------------------------------------------------------------

def _write(path, text, newline="\n"):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline=newline) as f:
        f.write(text)


def _read(path):
    with open(path, "r", encoding="utf-8") as f:
        return f.read()


def _read_bytes(path):
    with open(path, "rb") as f:
        return f.read()


def _norm(path):
    return os.path.normcase(os.path.normpath(path))


def _make_game(
    base_dir,
    name="TestGame",
    exe="TestGame.exe",
    version="8.5.2.26010301",
    with_rpa=True,
    with_renpy=True,
    with_vc=True,
    script_version=None,
):
    """Создаёт минимальную фейковую Ren'Py-игру и возвращает её корень."""
    root = os.path.join(base_dir, name)
    game_dir = os.path.join(root, "game")
    os.makedirs(game_dir, exist_ok=True)
    if with_renpy:
        os.makedirs(os.path.join(root, "renpy"), exist_ok=True)
    if with_vc and version is not None:
        _write(
            os.path.join(root, "renpy", "vc_version.py"),
            "branch = 'fix'\nnightly = False\nofficial = True\n"
            "version = %r\nversion_name = 'Test'\n" % version,
        )
    if exe:
        _write(os.path.join(root, exe), "MZ fake exe")
    if with_rpa:
        _write(os.path.join(game_dir, "data_01.rpa"), "RPA-3.0 fake archive")
    if script_version is not None:
        _write(os.path.join(game_dir, "script_version.txt"), script_version)
    return root


def _extract_python(script):
    """Вырезает тело ``init 999 python:`` и убирает отступ блока."""
    lines = script.splitlines()
    for index, line in enumerate(lines):
        if line.strip() == "init 999 python:":
            body = "\n".join(lines[index + 1:])
            return textwrap.dedent(body).strip("\n") + "\n"
    raise AssertionError("В шаблоне нет блока init 999 python:")


def _hook_body():
    return _extract_python(render_hook_script("test-token", 47823))


class TempHookCase(unittest.TestCase):
    """Временная папка data/ + отдельная временная папка для фейковых игр."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="gadget_hook_data_")
        self.games_root = tempfile.mkdtemp(prefix="gadget_hook_games_")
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
        shutil.rmtree(self.games_root, ignore_errors=True)

    def data_path(self, *parts):
        return os.path.join(self.tmp, *parts)

    def state_path(self):
        return self.data_path(STATE_FILENAME)

    def mod_path(self, root):
        return os.path.join(root, "game", HOOK_FILENAME)

    def rpyc_path(self, root):
        return os.path.join(root, "game", HOOK_RPYC_FILENAME)


# ---------------------------------------------------------------------------
#  1. Шаблон .rpy
# ---------------------------------------------------------------------------

class RenderHookScriptTests(unittest.TestCase):
    def test_marker_is_first_line_and_newlines_are_lf(self):
        script = render_hook_script("token-abc_123", 47823)
        lines = script.splitlines()
        self.assertEqual(lines[0], HOOK_MARKER)
        self.assertIn("init 999 python:", lines)
        self.assertTrue(script.endswith("\n"))
        self.assertNotIn("\r", script)
        self.assertNotIn("\ufeff", script)
        self.assertFalse(script.startswith("\ufeff"))

    def test_contains_token_port_and_patch_targets(self):
        script = render_hook_script("tok-XYZ_123", 55555)
        self.assertIn('u"tok-XYZ_123"', script)
        self.assertIn("_gadget_port = 55555", script)
        # Перехват: ADV (renpy.character.display_say), NVL (renpy.exports /
        # renpy.display_say) и сам пакет renpy, если алиас есть.
        self.assertIn("display_say", script)
        self.assertIn("renpy.character", script)
        self.assertIn("renpy.exports", script)
        self.assertIn("127.0.0.1", script)
        self.assertIn('"hello"', script)
        self.assertIn('"line"', script)
        self.assertIn("ensure_ascii=True", script)
        self.assertIn("daemon = True", script)
        self.assertIn("0.35", script)  # таймаут подключения к переводчику
        self.assertIn("0.05", script)  # окно дедупликации
        self.assertIn("0.1", script)

    def test_python_body_compiles(self):
        body = _extract_python(render_hook_script("tok", 47823))
        compile(body, "<renpy_hook>", "exec")

    def test_python2_compat_constraints(self):
        body = _hook_body()
        # Конструкции, которых нет в Python 2.7 (Ren'Py 7).
        self.assertNotIn("nonlocal", body)
        self.assertNotIn("daemon=True", body)
        self.assertNotRegex(body, r"Thread\([^)]*daemon\s*=")
        self.assertNotRegex(body, r"(?<![A-Za-z0-9_])f[\"']")
        self.assertNotIn("yield from", body)
        self.assertNotIn("async ", body)
        self.assertNotIn("await ", body)
        self.assertNotIn(":=", body)
        # Только согласованный stdlib: json, socket, threading, time, sys.
        imports = set(
            re.findall(r"^\s*import\s+([A-Za-z_][A-Za-z0-9_]*)", body, re.MULTILINE)
        )
        self.assertEqual(
            imports, {"json", "socket", "threading", "time", "sys"}, imports
        )
        self.assertNotIn("from ", body.replace("from the", ""))

    def test_template_has_no_side_effects_on_game_files(self):
        body = _hook_body()
        self.assertNotIn("print(", body)
        self.assertNotIn("open(", body)
        self.assertNotIn("import os", body)
        self.assertNotIn(".write(", body)
        self.assertNotIn("renpy.save", body)
        self.assertNotIn("renpy.persistent", body)
        # Всё своё — с префиксом _gadget_.
        names = set(re.findall(r"\bdef\s+([A-Za-z_][A-Za-z0-9_]*)", body))
        self.assertTrue(names)
        for name in names:
            self.assertTrue(
                name.startswith("_gadget_"), "функция без префикса: %s" % name
            )

    def test_script_calls_setup_and_cleans_store_name(self):
        script = render_hook_script("tok", 47823)
        body = _extract_python(script)
        # Критично: функция должна не только определяться, но и вызываться.
        self.assertRegex(body, r"(?m)^\s*_gadget_hook_setup\(\)\s*$")
        self.assertIn("        _gadget_hook_setup()\n", script)
        self.assertIn("del _gadget_hook_setup", body)
        # Вызов идёт после определения и после всех def внутри setup.
        last_def = max(
            match.start()
            for match in re.finditer(r"(?m)^\s*def _gadget_", body)
        )
        call_positions = [
            match.start()
            for match in re.finditer(r"(?m)^\s*_gadget_hook_setup\(\)\s*$", body)
        ]
        self.assertTrue(call_positions)
        self.assertGreater(call_positions[0], last_def)

    def test_template_patches_do_display_and_display_say(self):
        body = _hook_body()
        # ADV: метод do_display + display_say; NVL: NVLCharacter.do_display +
        # renpy.display_say (renpy.exports.display_say).
        self.assertIn("ADVCharacter", body)
        self.assertIn("NVLCharacter", body)
        self.assertIn("do_display", body)
        self.assertIn("_gadget_wrap_do_display", body)
        self.assertIn("_gadget_wrap_display_say", body)
        self.assertIn("renpy.character", body)
        self.assertIn("renpy.exports", body)
        self.assertIn("threading.local()", body)

    def test_template_has_menu_hook_and_new_protocol(self):
        body = _hook_body()
        # Выборы: обёртка display_menu/store.menu, одно событие kind="choice".
        for marker in (
            "_gadget_wrap_display_menu",
            "_gadget_capture_choice",
            "_gadget_display_menu",
            "display_menu",
            "menu_depth",
        ):
            self.assertIn(marker, body)
        self.assertIn('"choice"', body)
        # Новый протокол: engine/kind/meta и режим adv/nvl.
        for marker in (
            '"engine": "renpy"',
            '"kind"',
            '"meta"',
            "_gadget_normalize_mode",
            '"nvl"',
            '"adv"',
        ):
            self.assertIn(marker, body)
        # Интерполяция [переменных] с безопасным fallback.
        self.assertIn("_gadget_substitute", body)
        self.assertIn("translate=False", body)
        self.assertIn('"substitute"', body)
        # {w}/{p}/{nw}/{fast}/{done}: одна реплика целиком, {nw} придерживается.
        for marker in (
            "_gadget_hold_seconds",
            "_gadget_has_tag",
            "_gadget_clean_text",
            "_gadget_cut_at_done",
            '"nw"',
            '"fast"',
            '"done"',
        ):
            self.assertIn(marker, body)
        self.assertIn("0.8", body)

    def test_unicode_token_is_escaped(self):
        script = render_hook_script("токен", 47823)
        self.assertNotIn("токен", script)
        self.assertIn("\\u", script)
        compile(_extract_python(script), "<renpy_hook>", "exec")

    def test_token_with_quotes_is_escaped_and_compiles(self):
        script = render_hook_script('a"b\\c', 47823)
        self.assertIn('u"a\\"b\\\\c"', script)
        compile(_extract_python(script), "<renpy_hook>", "exec")

    def test_token_with_placeholder_text_is_not_corrupted(self):
        script = render_hook_script("__GADGET_PORT__", 47823)
        body = _extract_python(script)
        self.assertIn("_gadget_port = 47823", body)
        self.assertIn('u"__GADGET_PORT__"', body)
        compile(body, "<renpy_hook>", "exec")

    def test_render_rejects_bad_arguments(self):
        for token in ("", "   ", None):
            with self.assertRaises(ValueError):
                render_hook_script(token, 47823)
        for port in (0, -1, 65536, "abc", None):
            with self.assertRaises(ValueError):
                render_hook_script("tok", port)


# ---------------------------------------------------------------------------
#  2. Определение игры
# ---------------------------------------------------------------------------

class DetectRenpyGameTests(TempHookCase):
    def setUp(self):
        super().setUp()
        self.root = _make_game(self.games_root, "TestGame")

    def test_detect_from_root(self):
        info = detect_renpy_game(self.root)
        self.assertEqual(_norm(info["game_dir"]), _norm(self.root))
        self.assertEqual(
            _norm(info["game_subdir"]), _norm(os.path.join(self.root, "game"))
        )
        self.assertEqual(info["exe_name"], "TestGame.exe")
        self.assertEqual(info["renpy_version"], "8.5.2.26010301")
        self.assertFalse(info["hook_installed"])
        self.assertEqual(
            info["mod_path"], os.path.join(info["game_subdir"], HOOK_FILENAME)
        )
        self.assertEqual(
            info["rpyc_path"], os.path.join(info["game_subdir"], HOOK_RPYC_FILENAME)
        )
        self.assertTrue(os.path.isdir(info["game_subdir"]))

    def test_detect_from_game_subdir(self):
        root_info = detect_renpy_game(self.root)
        sub_info = detect_renpy_game(os.path.join(self.root, "game"))
        self.assertEqual(_norm(sub_info["game_dir"]), _norm(root_info["game_dir"]))
        self.assertEqual(
            _norm(sub_info["game_subdir"]), _norm(root_info["game_subdir"])
        )
        self.assertEqual(sub_info["exe_name"], "TestGame.exe")

    def test_other_subdirs_of_game_root_are_not_taken_for_game_dir(self):
        # saves/, lib/, renpy/ лежат в корне игры, но это не папка game/:
        # хук туда ставиться не должен.
        for name in ("saves", "lib", "renpy", "game/cache"):
            path = os.path.join(self.root, *name.split("/"))
            os.makedirs(path, exist_ok=True)
            with self.assertRaises(HookInstallError, msg=name):
                detect_renpy_game(path)

    def test_detect_from_rpa_file_and_from_exe_file(self):
        rpa_info = detect_renpy_game(
            os.path.join(self.root, "game", "data_01.rpa")
        )
        self.assertEqual(_norm(rpa_info["game_dir"]), _norm(self.root))
        self.assertEqual(_norm(rpa_info["game_subdir"]), _norm(
            os.path.join(self.root, "game")
        ))
        exe_info = detect_renpy_game(os.path.join(self.root, "TestGame.exe"))
        self.assertEqual(_norm(exe_info["game_dir"]), _norm(self.root))
        self.assertEqual(exe_info["exe_name"], "TestGame.exe")

    def test_detect_path_with_rpa_but_without_engine(self):
        # Папка с .rpa/.rpyc без renpy/ рядом — тоже принимается (как game/).
        root = _make_game(
            self.games_root, "OnlyRpa", exe=None, with_renpy=False, with_vc=False
        )
        info = detect_renpy_game(root)
        self.assertEqual(_norm(info["game_dir"]), _norm(root))
        self.assertEqual(info["exe_name"], "")
        self.assertEqual(info["renpy_version"], "неизвестно")
        # И напрямую папка game/.
        info2 = detect_renpy_game(os.path.join(root, "game"))
        self.assertEqual(_norm(info2["game_subdir"]), _norm(
            os.path.join(root, "game")
        ))

    def test_invalid_paths_raise(self):
        empty = os.path.join(self.games_root, "EmptyDir")
        os.makedirs(empty)
        with self.assertRaises(HookInstallError) as ctx:
            detect_renpy_game(empty)
        self.assertIn("Ren'Py", str(ctx.exception))
        self.assertEqual(
            _norm(ctx.exception.path), _norm(os.path.abspath(empty))
        )

        missing = os.path.join(self.games_root, "NoSuchGame")
        with self.assertRaises(HookInstallError) as ctx:
            detect_renpy_game(missing)
        self.assertIn("не найдена", str(ctx.exception))

        for bad in (None, "", "   "):
            with self.assertRaises(HookInstallError):
                detect_renpy_game(bad)

    def test_version_fallback_to_script_version(self):
        root = _make_game(
            self.games_root,
            "ScriptVerGame",
            exe="ScriptVer.exe",
            with_renpy=False,
            with_vc=False,
            script_version="(8, 5, 2)\n",
        )
        info = detect_renpy_game(root)
        self.assertEqual(info["renpy_version"], "8.5.2")
        self.assertEqual(info["exe_name"], "ScriptVer.exe")

    def test_version_unknown(self):
        root = _make_game(
            self.games_root, "NoVersion", exe="NoVersion.exe", with_vc=False
        )
        self.assertEqual(detect_renpy_game(root)["renpy_version"], "неизвестно")

    def test_exe_choice_prefers_name_matching_folder(self):
        root = _make_game(
            self.games_root, "AQUA-1.0-pc", exe="AQUA.exe"
        )
        # Лишние exe: один «игровой», служебные и установщик.
        for name in ("Game.exe", "unins000.exe", "python.exe", "renpy.exe",
                     "uninstall.exe"):
            _write(os.path.join(root, name), "MZ")
        info = detect_renpy_game(root)
        self.assertEqual(info["exe_name"], "AQUA.exe")

        root2 = _make_game(self.games_root, "TestGame", exe="TestGame.exe")
        _write(os.path.join(root2, "Game.exe"), "MZ")
        self.assertEqual(detect_renpy_game(root2)["exe_name"], "TestGame.exe")

    def test_exe_may_be_absent(self):
        root = _make_game(self.games_root, "NoExe", exe=None)
        info = detect_renpy_game(root)
        self.assertEqual(info["exe_name"], "")
        self.assertEqual(info["renpy_version"], "8.5.2.26010301")

    def test_detects_existing_hook(self):
        mod = os.path.join(self.root, "game", HOOK_FILENAME)
        _write(mod, "# чужой файл с тем же именем\n")
        self.assertFalse(detect_renpy_game(self.root)["hook_installed"])
        _write(mod, HOOK_MARKER + "\n# наш мод\n")
        self.assertTrue(detect_renpy_game(self.root)["hook_installed"])

    def test_unwritable_game_dir_raises(self):
        with mock.patch.object(renpy_mod, "_is_writable_dir", return_value=False):
            with self.assertRaises(HookInstallError) as ctx:
                detect_renpy_game(self.root)
        message = str(ctx.exception)
        self.assertIn("запись", message)
        self.assertEqual(
            _norm(ctx.exception.path),
            _norm(os.path.join(self.root, "game")),
        )


# ---------------------------------------------------------------------------
#  3. Установка
# ---------------------------------------------------------------------------

INSTALL_KEYS = {
    "game_dir",
    "game_subdir",
    "exe_name",
    "renpy_version",
    "mod_path",
    "rpyc_path",
    "backup_rpy",
    "backup_rpyc",
    "installed_at",
}


class InstallHookTests(TempHookCase):
    def setUp(self):
        super().setUp()
        self.root = _make_game(self.games_root, "TestGame")

    def test_install_creates_mod_and_state(self):
        state = install_hook(self.root)
        self.assertEqual(state["version"], 1)
        self.assertTrue(state["token"])
        self.assertGreaterEqual(len(state["token"]), 20)
        self.assertTrue(1 <= int(state["port"]) <= 65535)
        self.assertEqual(len(state["installations"]), 1)
        self.assertEqual(state["token"], state["token"].strip())

        entry = state["installations"][0]
        self.assertEqual(set(entry), INSTALL_KEYS)
        self.assertEqual(_norm(entry["game_dir"]), _norm(self.root))
        self.assertEqual(
            _norm(entry["game_subdir"]), _norm(os.path.join(self.root, "game"))
        )
        self.assertEqual(entry["exe_name"], "TestGame.exe")
        self.assertEqual(entry["renpy_version"], "8.5.2.26010301")
        mod = self.mod_path(self.root)
        rpyc = self.rpyc_path(self.root)
        self.assertEqual(_norm(entry["mod_path"]), _norm(mod))
        self.assertEqual(_norm(entry["rpyc_path"]), _norm(rpyc))
        self.assertIsNone(entry["backup_rpy"])
        self.assertIsNone(entry["backup_rpyc"])
        self.assertTrue(entry["installed_at"].endswith("Z"))
        self.assertRegex(entry["installed_at"], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")

        # Файл мода: UTF-8 без BOM, только \n, маркер первой строкой.
        self.assertTrue(os.path.isfile(mod))
        raw = _read_bytes(mod)
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"))
        self.assertNotIn(b"\r", raw)
        text = raw.decode("utf-8")
        self.assertTrue(text.startswith(HOOK_MARKER + "\n"))
        self.assertIn(state["token"], text)
        self.assertIn("_gadget_port = %d" % state["port"], text)
        self.assertFalse(os.path.exists(rpyc))

        # Состояние на диске совпадает с возвращённым.
        with open(self.state_path(), "r", encoding="utf-8") as f:
            saved = json.load(f)
        self.assertEqual(saved, state)
        self.assertEqual(installed_games(), state["installations"])
        self.assertEqual(detect_renpy_game(self.root)["hook_installed"], True)

    def test_install_from_game_subdir_and_rpa_file(self):
        root2 = _make_game(self.games_root, "SecondGame", exe="Second.exe")
        state = install_hook(os.path.join(root2, "game"))
        self.assertEqual(len(state["installations"]), 1)
        self.assertEqual(_norm(state["installations"][0]["game_dir"]), _norm(root2))

        root3 = _make_game(self.games_root, "ThirdGame", exe="Third.exe")
        state = install_hook(os.path.join(root3, "game", "data_01.rpa"))
        self.assertEqual(len(state["installations"]), 2)
        self.assertEqual(_norm(state["installations"][1]["game_dir"]), _norm(root3))

    def test_token_and_port_are_reused_for_second_game(self):
        root2 = _make_game(self.games_root, "OtherGame", exe="OtherGame.exe")
        first = install_hook(self.root)
        mod1_text = _read(self.mod_path(self.root))
        second = install_hook(root2)
        self.assertEqual(first["token"], second["token"])
        self.assertEqual(first["port"], second["port"])
        self.assertEqual(len(second["installations"]), 2)
        # Мод первой игры остался прежним (тот же токен/порт/содержимое).
        self.assertEqual(_read(self.mod_path(self.root)), mod1_text)
        mod2_text = _read(self.mod_path(root2))
        self.assertIn(second["token"], mod2_text)
        self.assertIn("_gadget_port = %d" % second["port"], mod2_text)

    def test_foreign_hook_backed_up_before_install(self):
        mod = self.mod_path(self.root)
        rpyc = self.rpyc_path(self.root)
        foreign_rpy = "# пользовательский хук\nlabel gadget_test:\n    return\n"
        foreign_rpyc = "FOREIGN-RPYC-BYTES"
        _write(mod, foreign_rpy)
        _write(rpyc, foreign_rpyc)

        state = install_hook(self.root)
        entry = state["installations"][0]
        self.assertIsNotNone(entry["backup_rpy"])
        self.assertIsNotNone(entry["backup_rpyc"])
        self.assertEqual(_read(entry["backup_rpy"]), foreign_rpy)
        self.assertEqual(_read(entry["backup_rpyc"]), foreign_rpyc)
        self.assertIn(
            _norm(os.path.join(self.tmp, BACKUP_DIRNAME)),
            _norm(os.path.dirname(entry["backup_rpy"])),
        )
        self.assertEqual(
            os.path.basename(entry["backup_rpy"]), HOOK_FILENAME
        )
        self.assertEqual(
            os.path.basename(entry["backup_rpyc"]), HOOK_RPYC_FILENAME
        )
        # На месте — наш мод, старый .rpyc убран, чтобы Ren'Py перекомпилировал.
        self.assertIn(HOOK_MARKER, _read(mod))
        self.assertFalse(os.path.exists(rpyc))

    def test_foreign_rpy_without_rpyc_backs_up_only_rpy(self):
        _write(self.mod_path(self.root), "# чужой хук без .rpyc\n")
        state = install_hook(self.root)
        entry = state["installations"][0]
        self.assertIsNotNone(entry["backup_rpy"])
        self.assertIsNone(entry["backup_rpyc"])

    def test_orphan_rpyc_is_backed_up_and_removed(self):
        rpyc = self.rpyc_path(self.root)
        _write(rpyc, "ORPHAN-RPYC")
        state = install_hook(self.root)
        entry = state["installations"][0]
        self.assertIsNone(entry["backup_rpy"])
        self.assertIsNotNone(entry["backup_rpyc"])
        self.assertEqual(_read(entry["backup_rpyc"]), "ORPHAN-RPYC")
        self.assertIn(HOOK_MARKER, _read(self.mod_path(self.root)))
        self.assertFalse(os.path.exists(rpyc))

    def test_reinstall_replaces_entry_and_keeps_original_backups(self):
        mod = self.mod_path(self.root)
        _write(mod, "# оригинальный чужой хук\n")
        _write(self.rpyc_path(self.root), "ORIGINAL-RPYC")

        first = install_hook(self.root)
        entry1 = first["installations"][0]
        second = install_hook(self.root)
        self.assertEqual(len(second["installations"]), 1)
        entry2 = second["installations"][0]
        self.assertEqual(second["token"], first["token"])
        self.assertEqual(second["port"], first["port"])
        # Поля бэкапов не перезаписаны на наш собственный мод.
        self.assertEqual(entry2["backup_rpy"], entry1["backup_rpy"])
        self.assertEqual(entry2["backup_rpyc"], entry1["backup_rpyc"])
        self.assertTrue(os.path.isfile(entry2["backup_rpy"]))
        self.assertTrue(os.path.isfile(entry2["backup_rpyc"]))
        self.assertIn(HOOK_MARKER, _read(mod))
        self.assertFalse(os.path.exists(self.rpyc_path(self.root)))

        summary = uninstall_hook(self.root)
        self.assertEqual(summary["errors"], [])
        self.assertEqual(_read(mod), "# оригинальный чужой хук\n")
        self.assertEqual(_read(self.rpyc_path(self.root)), "ORIGINAL-RPYC")

    def test_reinstall_without_previous_backup_keeps_none(self):
        first = install_hook(self.root)
        second = install_hook(self.root)
        self.assertEqual(len(second["installations"]), 1)
        entry = second["installations"][0]
        self.assertIsNone(entry["backup_rpy"])
        self.assertIsNone(entry["backup_rpyc"])
        self.assertEqual(first["token"], second["token"])

    def test_install_invalid_game_raises_and_writes_no_state(self):
        bad = os.path.join(self.games_root, "NotAGame")
        os.makedirs(bad)
        with self.assertRaises(HookInstallError) as ctx:
            install_hook(bad)
        self.assertIn("Ren'Py", str(ctx.exception))
        self.assertIn("авто-OCR", str(ctx.exception))
        self.assertIn("Steins;Gate", str(ctx.exception))
        self.assertIsNone(load_state())
        self.assertFalse(os.path.exists(self.state_path()))
        self.assertEqual(installed_games(), [])

    def test_install_rolls_back_on_mod_write_error(self):
        with mock.patch.object(
            renpy_mod, "_write_text_atomic", side_effect=PermissionError("denied")
        ):
            with self.assertRaises(HookInstallError):
                install_hook(self.root)
        self.assertFalse(os.path.exists(self.mod_path(self.root)))
        self.assertIsNone(load_state())
        self.assertFalse(os.path.exists(self.state_path()))

    def test_install_rolls_back_on_state_save_error(self):
        with mock.patch.object(
            renpy_mod, "_save_state", side_effect=OSError("disk full")
        ):
            with self.assertRaises(HookInstallError) as ctx:
                install_hook(self.root)
        self.assertIn("состояние", str(ctx.exception))
        self.assertFalse(os.path.exists(self.mod_path(self.root)))
        self.assertIsNone(load_state())

    def test_install_restores_foreign_file_when_state_save_fails(self):
        mod = self.mod_path(self.root)
        foreign = "# чужой хук, который нельзя потерять\n"
        _write(mod, foreign)
        with mock.patch.object(
            renpy_mod, "_save_state", side_effect=OSError("disk full")
        ):
            with self.assertRaises(HookInstallError):
                install_hook(self.root)
        self.assertEqual(_read(mod), foreign)
        self.assertFalse(os.path.exists(self.rpyc_path(self.root)))
        self.assertIsNone(load_state())

    def test_state_is_written_atomically_without_tmp_leftovers(self):
        install_hook(self.root)
        leftovers = [
            name for name in os.listdir(self.tmp)
            if name.endswith(".tmp") or ".gadget_tmp" in name
        ]
        self.assertEqual(leftovers, [])

    def test_installed_games_returns_copies(self):
        state = install_hook(self.root)
        games = installed_games()
        games[0]["exe_name"] = "Hacked.exe"
        self.assertEqual(installed_games()[0]["exe_name"], state["installations"][0]["exe_name"])


# ---------------------------------------------------------------------------
#  4. Удаление
# ---------------------------------------------------------------------------

class UninstallHookTests(TempHookCase):
    def setUp(self):
        super().setUp()
        self.root = _make_game(self.games_root, "TestGame")
        self.other = _make_game(self.games_root, "OtherGame", exe="OtherGame.exe")

    def test_uninstall_single_removes_only_that_game(self):
        first = install_hook(self.root)
        install_hook(self.other)
        other_mod = self.mod_path(self.other)
        other_text = _read(other_mod)

        summary = uninstall_hook(self.root)
        self.assertEqual(summary["errors"], [])
        self.assertEqual(
            [_norm(p) for p in summary["removed"]],
            [_norm(self.mod_path(self.root))],
        )
        self.assertEqual(summary["restored"], [])
        self.assertFalse(os.path.exists(self.mod_path(self.root)))
        self.assertTrue(os.path.isfile(other_mod))
        self.assertEqual(_read(other_mod), other_text)
        self.assertTrue(os.path.isfile(self.state_path()))

        state = summary["state"]
        self.assertIsNotNone(state)
        self.assertEqual(state["token"], first["token"])
        self.assertEqual(state["port"], first["port"])
        self.assertEqual(len(state["installations"]), 1)
        self.assertEqual(
            _norm(state["installations"][0]["game_dir"]), _norm(self.other)
        )
        self.assertEqual(installed_games(), state["installations"])

    def test_uninstall_all_removes_mods_and_state_file(self):
        install_hook(self.root)
        install_hook(self.other)
        # Сымитируем .rpyc, который Ren'Py создаёт при запуске игры.
        _write(self.rpyc_path(self.root), "COMPILED")

        summary = uninstall_hook()
        self.assertEqual(summary["errors"], [])
        self.assertIsNone(summary["state"])
        removed_norm = {_norm(p) for p in summary["removed"]}
        self.assertEqual(
            removed_norm,
            {
                _norm(self.mod_path(self.root)),
                _norm(self.rpyc_path(self.root)),
                _norm(self.mod_path(self.other)),
            },
        )
        self.assertFalse(os.path.exists(self.mod_path(self.root)))
        self.assertFalse(os.path.exists(self.rpyc_path(self.root)))
        self.assertFalse(os.path.exists(self.mod_path(self.other)))
        self.assertFalse(os.path.exists(self.state_path()))
        self.assertEqual(installed_games(), [])
        self.assertIsNone(load_state())

    def test_uninstall_restores_foreign_files(self):
        mod = self.mod_path(self.root)
        rpyc = self.rpyc_path(self.root)
        foreign_rpy = "# оригинал\n"
        foreign_rpyc = "ORIGINAL-RPYC"
        _write(mod, foreign_rpy)
        _write(rpyc, foreign_rpyc)
        install_hook(self.root)

        summary = uninstall_hook(self.root)
        self.assertEqual(summary["errors"], [])
        self.assertIsNone(summary["state"])
        self.assertEqual(_read(mod), foreign_rpy)
        self.assertEqual(_read(rpyc), foreign_rpyc)
        restored_norm = {_norm(p) for p in summary["restored"]}
        self.assertEqual(restored_norm, {_norm(mod), _norm(rpyc)})
        # Перед удалением .rpyc уже не было (его убрала установка), поэтому
        # в removed только .rpy, а .rpyc появляется в restored из бэкапа.
        removed_norm = {_norm(p) for p in summary["removed"]}
        self.assertEqual(removed_norm, {_norm(mod)})
        self.assertFalse(os.path.exists(self.state_path()))

    def test_uninstall_restores_orphan_rpyc(self):
        rpyc = self.rpyc_path(self.root)
        _write(rpyc, "ORPHAN-RPYC")
        install_hook(self.root)
        self.assertFalse(os.path.exists(rpyc))

        summary = uninstall_hook(self.root)
        self.assertEqual(summary["errors"], [])
        self.assertIsNone(summary["state"])
        self.assertFalse(os.path.exists(self.mod_path(self.root)))
        self.assertEqual(_read(rpyc), "ORPHAN-RPYC")
        self.assertEqual(
            [_norm(p) for p in summary["restored"]], [_norm(rpyc)]
        )

    def test_uninstall_orphan_rpyc_without_rpy(self):
        install_hook(self.root)
        os.remove(self.mod_path(self.root))
        rpyc = self.rpyc_path(self.root)
        _write(rpyc, "STALE-COMPILED")

        summary = uninstall_hook(self.root)
        self.assertEqual(summary["errors"], [])
        self.assertIsNone(summary["state"])
        self.assertFalse(os.path.exists(rpyc))
        self.assertEqual(summary["removed"], [rpyc])

    def test_uninstall_foreign_without_marker_is_not_deleted(self):
        install_hook(self.root)
        mod = self.mod_path(self.root)
        rpyc = self.rpyc_path(self.root)
        foreign = "# чужой файл без маркера\n"
        _write(mod, foreign)
        _write(rpyc, "FOREIGN")

        summary = uninstall_hook(self.root)
        # Ошибка про маркер, файлы целы, запись осталась.
        self.assertTrue(any("маркер" in message for message in summary["errors"]))
        self.assertEqual(summary["removed"], [])
        self.assertEqual(summary["restored"], [])
        self.assertEqual(_read(mod), foreign)
        self.assertEqual(_read(rpyc), "FOREIGN")
        self.assertEqual(summary["state"]["installations"][0]["exe_name"], "TestGame.exe")
        self.assertEqual(len(installed_games()), 1)
        self.assertTrue(os.path.isfile(self.state_path()))

        # Пользователь вернул наш мод — удаление проходит.
        token = summary["state"]["token"]
        port = summary["state"]["port"]
        _write(mod, render_hook_script(token, port))
        summary2 = uninstall_hook(self.root)
        self.assertEqual(summary2["errors"], [])
        self.assertIsNone(summary2["state"])
        self.assertFalse(os.path.exists(mod))

    def test_uninstall_missing_backup_reports_error_but_drops_state(self):
        mod = self.mod_path(self.root)
        _write(mod, "# чужой хук\n")
        install_hook(self.root)
        entry = installed_games()[0]
        os.remove(entry["backup_rpy"])

        summary = uninstall_hook(self.root)
        self.assertTrue(
            any("Резервная копия не найдена" in message for message in summary["errors"]),
            summary["errors"],
        )
        self.assertFalse(os.path.exists(mod))
        self.assertEqual(summary["restored"], [])
        self.assertIsNone(summary["state"])
        self.assertFalse(os.path.exists(self.state_path()))

    def test_uninstall_missing_game_dir_drops_entry_and_keeps_other(self):
        install_hook(self.root)
        install_hook(self.other)
        shutil.rmtree(self.root)

        summary = uninstall_hook()
        self.assertTrue(
            any("Папка игры не найдена" in message for message in summary["errors"]),
            summary["errors"],
        )
        self.assertIsNone(summary["state"])
        self.assertFalse(os.path.exists(self.mod_path(self.other)))
        self.assertFalse(os.path.exists(self.state_path()))

    def test_uninstall_missing_game_dir_single_keeps_other(self):
        install_hook(self.root)
        install_hook(self.other)
        shutil.rmtree(self.root)

        summary = uninstall_hook(self.root)
        self.assertTrue(
            any("Папка игры не найдена" in message for message in summary["errors"])
        )
        self.assertEqual(summary["removed"], [])
        state = summary["state"]
        self.assertIsNotNone(state)
        self.assertEqual(len(state["installations"]), 1)
        self.assertEqual(
            _norm(state["installations"][0]["game_dir"]), _norm(self.other)
        )
        self.assertTrue(os.path.isfile(self.mod_path(self.other)))
        self.assertTrue(os.path.isfile(self.state_path()))

    def test_uninstall_without_state_reports_error(self):
        summary = uninstall_hook()
        self.assertEqual(summary["removed"], [])
        self.assertEqual(summary["restored"], [])
        self.assertTrue(summary["errors"])
        self.assertIsNone(summary["state"])

        summary2 = uninstall_hook(self.root)
        self.assertTrue(summary2["errors"])
        self.assertIsNone(summary2["state"])

    def test_uninstall_unknown_game_keeps_state(self):
        install_hook(self.root)
        install_hook(self.other)
        missing = os.path.join(self.games_root, "NeverInstalled")
        summary = uninstall_hook(missing)
        self.assertTrue(summary["errors"])
        self.assertEqual(summary["removed"], [])
        self.assertIsNotNone(summary["state"])
        self.assertEqual(len(summary["state"]["installations"]), 2)
        self.assertTrue(os.path.isfile(self.mod_path(self.root)))

    def test_uninstall_by_game_subdir_and_by_rpa_file(self):
        install_hook(self.root)
        summary = uninstall_hook(os.path.join(self.root, "game"))
        self.assertEqual(summary["errors"], [])
        self.assertIsNone(summary["state"])
        self.assertFalse(os.path.exists(self.mod_path(self.root)))

        install_hook(self.other)
        summary2 = uninstall_hook(
            os.path.join(self.other, "game", "data_01.rpa")
        )
        self.assertEqual(summary2["errors"], [])
        self.assertIsNone(summary2["state"])
        self.assertFalse(os.path.exists(self.mod_path(self.other)))

    def test_uninstall_twice_reports_nothing_to_remove(self):
        install_hook(self.root)
        self.assertIsNone(uninstall_hook(self.root)["state"])
        second = uninstall_hook(self.root)
        self.assertTrue(second["errors"])
        self.assertIsNone(second["state"])
        self.assertEqual(second["removed"], [])

    def test_uninstall_deletes_only_our_files(self):
        game_dir = os.path.join(self.root, "game")
        foreign_script = os.path.join(game_dir, "script.rpy")
        foreign_other_rpyc = os.path.join(game_dir, "other.rpyc")
        _write(foreign_script, "label start:\n    return\n")
        _write(foreign_other_rpyc, "OTHER")
        install_hook(self.root)
        summary = uninstall_hook(self.root)
        self.assertEqual(summary["errors"], [])
        self.assertTrue(os.path.isfile(foreign_script))
        self.assertTrue(os.path.isfile(foreign_other_rpyc))
        self.assertFalse(os.path.exists(self.mod_path(self.root)))

    def test_uninstall_keeps_entry_when_file_cannot_be_removed(self):
        install_hook(self.root)
        mod = self.mod_path(self.root)
        real_remove = os.remove

        def fake_remove(path):
            if _norm(path) == _norm(mod):
                raise PermissionError("denied")
            return real_remove(path)

        with mock.patch.object(renpy_mod.os, "remove", side_effect=fake_remove):
            summary = uninstall_hook(self.root)
        self.assertTrue(summary["errors"])
        self.assertEqual(summary["removed"], [])
        self.assertTrue(os.path.isfile(mod))
        self.assertIsNotNone(summary["state"])
        self.assertEqual(len(summary["state"]["installations"]), 1)
        self.assertTrue(os.path.isfile(self.state_path()))

        # После снятия блокировки удаление проходит.
        summary2 = uninstall_hook(self.root)
        self.assertEqual(summary2["errors"], [])
        self.assertIsNone(summary2["state"])
        self.assertFalse(os.path.exists(mod))


# ---------------------------------------------------------------------------
#  5. Состояние
# ---------------------------------------------------------------------------

class StateTests(TempHookCase):
    def setUp(self):
        super().setUp()
        self.root = _make_game(self.games_root, "TestGame")

    def test_missing_state(self):
        self.assertIsNone(load_state())
        self.assertEqual(installed_games(), [])

    def test_corrupt_state_returns_none(self):
        for broken in ("{not json", "", "null", "[1, 2, 3]", '"text"'):
            with open(self.state_path(), "w", encoding="utf-8") as f:
                f.write(broken)
            self.assertIsNone(load_state(), broken)
            self.assertEqual(installed_games(), [])

    def test_corrupt_state_does_not_block_new_install(self):
        with open(self.state_path(), "w", encoding="utf-8") as f:
            f.write("{broken")
        state = install_hook(self.root)
        self.assertEqual(len(state["installations"]), 1)
        self.assertTrue(state["token"])
        self.assertEqual(len(installed_games()), 1)
        self.assertIsNotNone(load_state())

    def test_state_is_sanitized_and_defaults_are_filled(self):
        game_subdir = os.path.join(self.root, "game")
        raw = {
            "version": 99,
            "token": "  tok  ",
            "port": "47823",
            "extra": "ignored",
            "installations": [
                {
                    "game_dir": self.root,
                    "game_subdir": game_subdir,
                    "exe_name": "  TestGame.exe  ",
                },
                "мусор",
                {"game_dir": "", "game_subdir": ""},
            ],
        }
        with open(self.state_path(), "w", encoding="utf-8") as f:
            json.dump(raw, f)

        state = load_state()
        self.assertEqual(state["version"], 1)
        self.assertEqual(state["token"], "tok")
        self.assertEqual(state["port"], 47823)
        self.assertEqual(len(state["installations"]), 1)
        entry = state["installations"][0]
        self.assertEqual(entry["exe_name"], "TestGame.exe")
        self.assertEqual(entry["renpy_version"], "неизвестно")
        self.assertEqual(entry["mod_path"], os.path.join(game_subdir, HOOK_FILENAME))
        self.assertEqual(entry["rpyc_path"], os.path.join(game_subdir, HOOK_RPYC_FILENAME))
        self.assertIsNone(entry["backup_rpy"])
        self.assertIsNone(entry["backup_rpyc"])
        self.assertEqual(entry["installed_at"], "")

    def test_state_with_invalid_port_is_sanitized(self):
        with open(self.state_path(), "w", encoding="utf-8") as f:
            json.dump({"token": "tok", "port": "не число", "installations": []}, f)
        state = load_state()
        self.assertEqual(state["port"], 0)
        self.assertEqual(state["installations"], [])

    def test_state_file_location_is_data_dir(self):
        install_hook(self.root)
        self.assertTrue(os.path.isfile(self.state_path()))
        self.assertEqual(
            _norm(self.state_path()), _norm(paths_mod.data_file(STATE_FILENAME))
        )


# ---------------------------------------------------------------------------
#  6. Шаблон в деле: перехват display_say + отправка на реальный сервер
# ---------------------------------------------------------------------------

class _FakeRenpy:
    """Фейковые модули renpy/renpy.character/renpy.exports для exec шаблона."""

    def __init__(self, shared=None, raising=False, substitute_error=False):
        self.calls = []
        self.menu_calls = []
        self.menu_result = "menu-result"
        self.raising = raising
        self.substitute_error = substitute_error
        self.package = types.ModuleType("renpy")
        self.exports = types.ModuleType("renpy.exports")
        self.character = types.ModuleType("renpy.character")
        self.store = types.ModuleType("store")
        self.store.player_name = "Alice"
        if shared is not None:
            self.package.display_say = shared
            self.exports.display_say = shared
            self.character.display_say = shared
        else:
            self.character.display_say = self._make_original("character")
            self.exports.display_say = self._make_original("exports")
            self.package.display_say = self._make_original("package")
        self.package.exports = self.exports
        self.package.character = self.character
        self.package.store = self.store
        self.exports.substitute = self._make_substitute()
        self.menuexports = types.ModuleType("renpy.exports.menuexports")
        self.exports.menuexports = self.menuexports
        self._build_menu()
        self._build_characters()

    def _make_substitute(self):
        store = self.store
        substitute_error = self.substitute_error

        def substitute(text, translate=True, **kwargs):
            if substitute_error:
                raise RuntimeError("substitute сломан")

            def replace(match):
                name = match.group(1)
                if hasattr(store, name):
                    return str(getattr(store, name))
                raise NameError(name)

            return re.sub(r"\[([A-Za-z_][A-Za-z0-9_]*)\]", replace, text)

        return substitute

    def _build_menu(self):
        """display_menu как в Ren'Py: store.menu = exports/renpy.display_menu."""
        calls = self.menu_calls
        result = lambda: self.menu_result  # noqa: E731

        def original(items, **kwargs):
            calls.append({"items": items, "kwargs": dict(kwargs)})
            return result()

        self.exports.display_menu = original
        self.package.display_menu = original
        self.store.menu = original
        self.menuexports.display_menu = original

        def menu_operator(items, **kwargs):
            # menu-оператор → exports.menu → store.menu (как в Ren'Py 8.5).
            return self.store.menu(items, **kwargs)

        self.exports.menu = menu_operator

    def _build_characters(self):
        """Классы как в Ren'Py: ADV do_display → display_say, NVL → exports."""
        character = self.character
        exports = self.exports

        class ADVCharacter(object):
            mode = "adv"

            def __init__(self, name=None):
                self.name = name
                self.do_show = lambda *args, **kwargs: None

            def do_display(self, who, what, **display_args):
                # Как в Ren'Py: вызов глобального display_say модуля character.
                return character.display_say(
                    who, what, self.do_show, **display_args
                )

        class NVLCharacter(ADVCharacter):
            mode = "nvl"

            def do_display(self, who, what, multiple=None, retain=None, **display_args):
                # Как в 00nvl_mode.rpy: renpy.display_say = exports.display_say.
                return exports.display_say(
                    who,
                    what,
                    self.do_show,
                    multiple=multiple,
                    **display_args
                )

        self.character.ADVCharacter = ADVCharacter
        self.store.NVLCharacter = NVLCharacter
        self.store.ADVCharacter = ADVCharacter

    def _make_original(self, tag):
        calls = self.calls
        raising = self.raising

        def original(who, what, show_function=None, **kwargs):
            calls.append(
                {
                    "tag": tag,
                    "who": who,
                    "what": what,
                    "show_function": show_function,
                    "kwargs": dict(kwargs),
                }
            )
            if raising:
                raise RuntimeError("ошибка внутри Ren'Py")
            return ("shown", tag)

        return original

    def modules(self):
        return {
            "renpy": self.package,
            "renpy.exports": self.exports,
            "renpy.character": self.character,
            "store": self.store,
        }


class HookTemplateRuntimeTests(TempHookCase):
    """Исполняет Python-тело шаблона в фейковом Ren'Py и ловит реплики сервером."""

    TOKEN = "hook-test-token-123"

    def setUp(self):
        super().setUp()
        self.server = RenpyHookServer(self.TOKEN, 0)
        self.assertTrue(self.server.start(), "тестовый сервер не запустился")
        self.addCleanup(self.server.stop)
        self._saved_modules = {
            key: sys.modules.get(key)
            for key in ("renpy", "renpy.exports", "renpy.character", "store")
        }
        self.addCleanup(self._restore_modules)
        self.fake = None
        self._install_fake()

    def _restore_modules(self):
        for key, value in self._saved_modules.items():
            if value is None:
                sys.modules.pop(key, None)
            else:
                sys.modules[key] = value

    def _install_fake(self, shared=None, raising=False, substitute_error=False):
        fake = _FakeRenpy(
            shared=shared,
            raising=raising,
            substitute_error=substitute_error,
        )
        sys.modules.update(fake.modules())
        body = _extract_python(render_hook_script(self.TOKEN, self.server.port))
        namespace = {"__name__": "gadget_store"}
        exec(compile(body, "<renpy_hook>", "exec"), namespace)
        self.fake = fake
        self.namespace = namespace
        return fake

    def _wait(self, predicate, timeout=3.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return True
            time.sleep(0.01)
        return predicate()

    def _collect(self, count, timeout=3.0):
        events = []
        deadline = time.monotonic() + timeout
        while len(events) < count and time.monotonic() < deadline:
            events.extend(self.server.poll(timeout=0.05))
        return events

    def _wait_hello(self):
        self.assertTrue(
            self._wait(lambda: self.server.hellos >= 1),
            "хук не прислал hello (hellos=%r)" % (self.server.hellos,),
        )

    def _parse_raw(self, event):
        self.assertIsInstance(event.raw, str)
        payload = json.loads(event.raw)
        self.assertEqual(payload["v"], 1)
        self.assertEqual(payload["token"], self.TOKEN)
        self.assertEqual(payload["type"], "line")
        return payload

    # --- тесты ------------------------------------------------------------

    def test_hello_is_sent_on_init_and_store_is_clean(self):
        self._wait_hello()
        self.assertEqual(self.server.hellos, 1)
        self.assertEqual(self.server.poll(timeout=0.15), [])
        self.assertEqual(self.fake.calls, [])
        # Всё состояние — в замыканиях; имён в store после init не осталось.
        self.assertNotIn("_gadget_hook_setup", self.namespace)
        self.assertEqual(
            [name for name in self.namespace if name.startswith("_gadget_")], []
        )

    def test_adv_display_say_is_captured_and_forwarded(self):
        self._wait_hello()
        show = lambda *args, **kwargs: None  # noqa: E731
        result = self.fake.character.display_say(
            "Bree", "Hello {w}world", show, interact=True
        )
        # Возвращаемое значение и аргументы оригинала не изменены.
        self.assertEqual(result, ("shown", "character"))
        self.assertEqual(len(self.fake.calls), 1)
        call = self.fake.calls[0]
        self.assertEqual(call["tag"], "character")
        self.assertEqual(call["who"], "Bree")
        self.assertEqual(call["what"], "Hello {w}world")
        self.assertIs(call["show_function"], show)
        self.assertEqual(call["kwargs"], {"interact": True})

        events = self._collect(1)
        self.assertEqual(len(events), 1)
        event = events[0]
        self.assertEqual(event.source, SOURCE_RENPY)
        self.assertEqual(event.speaker, "Bree")
        # {w} — управляющий тег паузы: мод шлёт реплику целиком, без него.
        self.assertEqual(event.text, "Hello world")
        self.assertIsInstance(event.raw, str)
        payload = self._parse_raw(event)
        self.assertEqual(payload["speaker"], "Bree")
        self.assertEqual(payload["text"], "Hello world")
        self.assertEqual(payload["engine"], "renpy")
        self.assertEqual(payload["kind"], "dialogue")
        self.assertEqual(payload["meta"], {"mode": "adv"})
        self.assertEqual(event.display_text(), "Bree: Hello world")

    def test_nvl_path_via_exports_is_captured_once(self):
        self._wait_hello()
        nvl_show = lambda *args, **kwargs: None  # noqa: E731
        result = self.fake.exports.display_say(
            "Narrator", "NVL line", nvl_show, checkpoint=True, multiple=None
        )
        self.assertEqual(result, ("shown", "exports"))
        self.assertEqual(len(self.fake.calls), 1)
        self.assertEqual(self.fake.calls[0]["tag"], "exports")
        self.assertIs(self.fake.calls[0]["show_function"], nvl_show)
        self.assertEqual(
            self.fake.calls[0]["kwargs"], {"checkpoint": True, "multiple": None}
        )
        events = self._collect(1)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].speaker, "Narrator")
        self.assertEqual(events[0].text, "NVL line")
        self._parse_raw(events[0])

    def test_package_level_display_say_is_captured(self):
        self._wait_hello()
        result = self.fake.package.display_say("Pak", "Package line")
        self.assertEqual(result, ("shown", "package"))
        events = self._collect(1)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].speaker, "Pak")
        self.assertEqual(events[0].text, "Package line")

    def test_adv_do_display_path_captures_once(self):
        self._wait_hello()
        adv = self.fake.character.ADVCharacter("Eileen")
        result = adv.do_display("Eileen", "ADV through do_display", interact=True)
        self.assertEqual(result, ("shown", "character"))
        # Оригинал вызван ровно один раз: do_display → display_say → оригинал.
        self.assertEqual(len(self.fake.calls), 1)
        call = self.fake.calls[0]
        self.assertEqual(call["tag"], "character")
        self.assertEqual(call["who"], "Eileen")
        self.assertEqual(call["what"], "ADV through do_display")
        self.assertIs(call["show_function"], adv.do_show)
        self.assertEqual(call["kwargs"], {"interact": True})
        events = self._collect(1)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].speaker, "Eileen")
        self.assertEqual(events[0].text, "ADV through do_display")
        self.assertEqual(self.server.poll(timeout=0.3), [])  # без дубля

    def test_nvl_do_display_path_captures_once(self):
        self._wait_hello()
        nvl = self.fake.store.NVLCharacter("Narrator")
        result = nvl.do_display("Narrator", "NVL through do_display", multiple=None)
        self.assertEqual(result, ("shown", "exports"))
        self.assertEqual(len(self.fake.calls), 1)
        call = self.fake.calls[0]
        self.assertEqual(call["tag"], "exports")
        self.assertIs(call["show_function"], nvl.do_show)
        self.assertEqual(call["kwargs"]["multiple"], None)
        events = self._collect(1)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].speaker, "Narrator")
        self.assertEqual(events[0].text, "NVL through do_display")
        self.assertEqual(self.server.poll(timeout=0.3), [])  # без дубля

    def test_direct_display_say_still_captured_outside_do_display(self):
        self._wait_hello()
        self.fake.exports.display_say(
            "Ann", "Direct display_say", lambda *args, **kwargs: None
        )
        self.assertEqual(len(self.fake.calls), 1)
        events = self._collect(1)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].speaker, "Ann")
        self.assertEqual(events[0].text, "Direct display_say")
        self.assertEqual(self.server.poll(timeout=0.3), [])

    def test_aliased_display_say_does_not_double_capture(self):
        # В настоящем Ren'Py renpy.exports.display_say — алиас на
        # renpy.character.display_say. Один вызов должен дать одно событие.
        self._wait_hello()
        calls = []

        def shared(who, what, show_function=None, **kwargs):
            calls.append((who, what))
            return "shared-result"

        fake = self._install_fake(shared=shared)
        self.assertTrue(
            getattr(fake.exports.display_say, "_gadget_hook_wrapper", False)
        )
        self.assertTrue(
            getattr(fake.character.display_say, "_gadget_hook_wrapper", False)
        )
        self.assertTrue(
            getattr(fake.package.display_say, "_gadget_hook_wrapper", False)
        )
        self.assertEqual(
            fake.character.display_say("A", "ADV line", lambda: None),
            "shared-result",
        )
        self.assertEqual(
            fake.exports.display_say("B", "NVL line", lambda: None),
            "shared-result",
        )
        self.assertEqual(calls, [("A", "ADV line"), ("B", "NVL line")])
        events = self._collect(2)
        self.assertEqual(len(events), 2)
        self.assertEqual(
            sorted((event.speaker, event.text) for event in events),
            [("A", "ADV line"), ("B", "NVL line")],
        )
        # Третьего (двойного) события нет.
        self.assertEqual(self.server.poll(timeout=0.25), [])

    def test_repeated_same_line_is_deduped(self):
        self._wait_hello()
        # Фиксируем время: окно дедупликации не должно зависеть от нагрузки.
        with mock.patch.object(time, "time", return_value=1234567.0):
            self.fake.character.display_say("Bree", "Same line", lambda: None)
            self.fake.character.display_say("Bree", "Same line", lambda: None)
        # Оригинал вызван оба раза (игра не затронута), а отправлена одна реплика.
        self.assertEqual(len(self.fake.calls), 2)
        events = self._collect(1)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].text, "Same line")
        self.assertEqual(self.server.poll(timeout=0.3), [])

    def test_different_lines_both_arrive(self):
        self._wait_hello()
        self.fake.character.display_say("Bree", "First", lambda: None)
        self.fake.character.display_say("Bree", "Second", lambda: None)
        events = self._collect(2)
        self.assertEqual(sorted(event.text for event in events), ["First", "Second"])

    def test_burst_of_lines_arrives_in_order(self):
        self._wait_hello()
        lines = ["Line %d" % index for index in range(5)]
        for text in lines:
            self.fake.character.display_say("Bree", text, lambda: None)
        events = self._collect(len(lines))
        self.assertEqual(len(events), len(lines))
        self.assertEqual([event.text for event in events], lines)

    def test_narrator_and_tags_and_unicode(self):
        self._wait_hello()
        self.fake.character.display_say(None, "Narration {i}here{/i}: «Привет»",
                                        lambda: None)
        events = self._collect(1)
        self.assertEqual(len(events), 1)
        event = events[0]
        self.assertEqual(event.speaker, "")
        self.assertEqual(event.text, "Narration {i}here{/i}: «Привет»")
        self.assertEqual(event.display_text(), "Narration {i}here{/i}: «Привет»")
        payload = self._parse_raw(event)
        self.assertEqual(payload["speaker"], "")
        self.assertEqual(payload["text"], "Narration {i}here{/i}: «Привет»")

    def test_empty_text_is_not_sent_and_list_what_is_joined(self):
        self._wait_hello()
        self.fake.character.display_say("Bree", "   ", lambda: None)
        self.assertEqual(self.server.poll(timeout=0.25), [])
        self.assertEqual(len(self.fake.calls), 1)

        self.fake.character.display_say(
            123, ["Part one ", "Part two"], lambda: None
        )
        events = self._collect(1)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].speaker, "123")
        self.assertEqual(events[0].text, "Part one Part two")
        # Оригинал получил исходные значения без изменений.
        last = self.fake.calls[-1]
        self.assertEqual(last["who"], 123)
        self.assertEqual(last["what"], ["Part one ", "Part two"])

    def test_keyword_arguments_are_forwarded(self):
        self._wait_hello()
        show = lambda *args, **kwargs: None  # noqa: E731
        result = self.fake.character.display_say(
            who="Bree", what="By keyword", show_function=show,
            interact=False, slow=True,
        )
        self.assertEqual(result, ("shown", "character"))
        call = self.fake.calls[0]
        self.assertEqual(call["who"], "Bree")
        self.assertEqual(call["what"], "By keyword")
        self.assertIs(call["show_function"], show)
        self.assertEqual(call["kwargs"], {"interact": False, "slow": True})
        events = self._collect(1)
        self.assertEqual(events[0].text, "By keyword")

    def test_second_init_does_not_double_patch_or_restart_thread(self):
        self._wait_hello()
        patched_character = self.fake.character.display_say
        patched_exports = self.fake.exports.display_say
        # Повторный init (как при reload_script): тот же namespace, те же модули.
        body = _extract_python(render_hook_script(self.TOKEN, self.server.port))
        exec(compile(body, "<renpy_hook>", "exec"), self.namespace)
        self.assertIs(self.fake.character.display_say, patched_character)
        self.assertIs(self.fake.exports.display_say, patched_exports)
        self.fake.character.display_say("Bree", "After reload", lambda: None)
        events = self._collect(1)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].text, "After reload")
        self.assertEqual(self.server.poll(timeout=0.25), [])
        self.assertEqual(self.server.hellos, 1)  # второй поток не запускался

    def test_hook_does_not_break_game_when_gadget_is_absent(self):
        self._wait_hello()
        self.server.stop()
        self.assertFalse(self.server.running)
        # Переводчик выключен: оригинал всё равно вызывается, исключений нет.
        result = self.fake.character.display_say("Bree", "No gadget here", lambda: None)
        self.assertEqual(result, ("shown", "character"))
        self.assertEqual(len(self.fake.calls), 1)
        self.assertEqual(self.server.poll(timeout=0.1), [])

    def test_original_exception_propagates(self):
        self._wait_hello()
        fake = self._install_fake(raising=True)
        with self.assertRaises(RuntimeError):
            fake.character.display_say("Bree", "Boom", lambda: None)
        # Реплика успела попасть в очередь до падения оригинала.
        events = self._collect(1)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].text, "Boom")

    # --- engine/kind/meta, интерполяция, {w}/{p}/{nw}/{fast}/{done} --------

    def test_line_event_has_engine_kind_and_meta(self):
        self._wait_hello()
        self.fake.character.display_say("Bree", "Plain line", lambda: None)
        events = self._collect(1)
        self.assertEqual(len(events), 1)
        event = events[0]
        self.assertEqual(event.engine, "renpy")
        self.assertEqual(event.kind, "dialogue")
        self.assertEqual(event.meta, {"mode": "adv"})
        payload = self._parse_raw(event)
        self.assertEqual(payload["engine"], "renpy")
        self.assertEqual(payload["kind"], "dialogue")
        self.assertEqual(payload["meta"], {"mode": "adv"})
        # Сервер принял ровно одно событие (kind/engine/meta дошли).
        self.assertEqual(self.server.poll(timeout=0.2), [])

    def test_narration_kind_when_who_is_empty(self):
        self._wait_hello()
        self.fake.character.display_say(None, "No speaker here", lambda: None)
        events = self._collect(1)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].speaker, "")
        self.assertEqual(events[0].kind, "narration")
        self.assertEqual(events[0].meta, {"mode": "adv"})
        self._parse_raw(events[0])

    def test_nvl_mode_is_taken_from_character_mode_and_type(self):
        self._wait_hello()
        nvl = self.fake.store.NVLCharacter("Narrator")
        nvl.do_display("Narrator", "NVL through do_display", multiple=None)
        events = self._collect(1)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].kind, "dialogue")
        self.assertEqual(events[0].meta, {"mode": "nvl"})

        self.fake.character.display_say(
            "Bree", "Explicit nvl type", lambda: None, type="nvl"
        )
        events = self._collect(1)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].meta, {"mode": "nvl"})
        self.assertEqual(events[0].kind, "dialogue")

        self.fake.character.display_say(
            None, "Narration nvl", lambda: None, type="nvl"
        )
        events = self._collect(1)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].kind, "narration")
        self.assertEqual(events[0].meta, {"mode": "nvl"})

    def test_variables_are_interpolated_before_sending(self):
        self._wait_hello()
        self.fake.character.display_say(
            "Bree", "Hi, [player_name]! Welcome.", lambda: None
        )
        events = self._collect(1)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].text, "Hi, Alice! Welcome.")
        self._parse_raw(events[0])
        # Оригинал Ren'Py получил исходный, ещё не подставленный текст.
        self.assertEqual(
            self.fake.calls[-1]["what"], "Hi, [player_name]! Welcome."
        )

    def test_interpolation_failure_falls_back_to_source_text(self):
        self._wait_hello()
        fake = self._install_fake(substitute_error=True)
        fake.character.display_say("Bree", "Hi, [player_name]!", lambda: None)
        events = self._collect(1)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].text, "Hi, [player_name]!")

    def test_pause_tags_are_removed_and_line_sent_whole(self):
        self._wait_hello()
        self.fake.character.display_say(
            "Bree", "One {w}two {p=0.5}three {w=1.0}four{p}five", lambda: None
        )
        events = self._collect(1)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].text, "One two three fourfive")
        # Одна реплика целиком, а не несколько обрывков.
        self.assertEqual(self.server.poll(timeout=0.25), [])

    def test_nw_fragment_is_replaced_by_paired_fast_line(self):
        self._wait_hello()
        self.fake.character.display_say("Ann", "Part one{nw}", lambda: None)
        self.fake.character.display_say(
            "Ann", "Part one and two{fast}", lambda: None
        )
        events = self._collect(1)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].text, "Part one and two")
        # Придержанный фрагмент отброшен: второго события нет и позже.
        time.sleep(0.95)
        self.assertEqual(self.server.poll(timeout=0.2), [])

    def test_nw_fast_pair_with_same_text_is_sent_once_promptly(self):
        self._wait_hello()
        self.fake.character.display_say("Ann", "Same{nw}", lambda: None)
        self.fake.character.display_say("Ann", "Same{fast}", lambda: None)
        # Пара {nw}/{fast} с одинаковым текстом: одно событие и без ожидания
        # 0.8-секундного таймаута.
        events = self._collect(1, timeout=0.6)
        self.assertEqual([event.text for event in events], ["Same"])
        time.sleep(0.9)
        self.assertEqual(self.server.poll(timeout=0.15), [])

    def test_nw_without_fast_is_flushed_by_timeout(self):
        self._wait_hello()
        self.fake.character.display_say("Ann", "Wait for it{nw}", lambda: None)
        # Сразу фрагмент не отправляется.
        self.assertEqual(self.server.poll(timeout=0.3), [])
        events = self._collect(1, timeout=2.0)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].text, "Wait for it")
        self.assertEqual(events[0].kind, "dialogue")
        self.assertEqual(events[0].meta, {"mode": "adv"})

    def test_fast_without_pair_sends_full_line(self):
        self._wait_hello()
        self.fake.character.display_say(
            "Ann", "Whole {fast}line stays", lambda: None
        )
        events = self._collect(1)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].text, "Whole line stays")
        time.sleep(0.9)
        self.assertEqual(self.server.poll(timeout=0.15), [])

    def test_done_discards_text_after_tag(self):
        self._wait_hello()
        self.fake.character.display_say(
            "Ann", "Visible{done}hidden tail", lambda: None
        )
        events = self._collect(1)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].text, "Visible")
        # Если до {done} текста нет — событие вообще не отправляется.
        self.fake.character.display_say("Ann", "{done}only hidden", lambda: None)
        self.assertEqual(self.server.poll(timeout=0.3), [])

    # --- выборы/меню -------------------------------------------------------

    def test_display_menu_sends_one_choice_event(self):
        self._wait_hello()
        items = [
            ("Go north", "north"),
            ("Caption without value", None),
            ("Go with [player_name] {i}now{/i}", "south"),
            ("Third {w}option", "third"),
        ]
        result = self.fake.store.menu(items, type="adv")
        self.assertEqual(result, "menu-result")
        self.assertEqual(len(self.fake.menu_calls), 1)
        call = self.fake.menu_calls[0]
        self.assertIs(call["items"], items)
        self.assertEqual(call["kwargs"], {"type": "adv"})

        events = self._collect(1)
        self.assertEqual(len(events), 1)
        event = events[0]
        self.assertEqual(event.kind, "choice")
        self.assertEqual(event.engine, "renpy")
        self.assertEqual(event.speaker, "")
        self.assertEqual(event.meta, {"mode": "adv"})
        self.assertEqual(
            event.text, "Go north\nGo with Alice now\nThird option"
        )
        payload = self._parse_raw(event)
        self.assertEqual(payload["kind"], "choice")
        self.assertEqual(payload["engine"], "renpy")
        self.assertEqual(payload["meta"], {"mode": "adv"})
        self.assertEqual(payload["speaker"], "")
        self.assertEqual(self.server.poll(timeout=0.3), [])

    def test_menu_operator_chain_and_nvl_mode(self):
        self._wait_hello()
        result = self.fake.exports.menu(
            [("Yes", True), ("No", False)], type="nvl"
        )
        self.assertEqual(result, "menu-result")
        events = self._collect(1)
        self.assertEqual(len(events), 1)
        event = events[0]
        self.assertEqual(event.kind, "choice")
        self.assertEqual(event.text, "Yes\nNo")
        self.assertEqual(event.meta, {"mode": "nvl"})
        self.assertEqual(len(self.fake.menu_calls), 1)
        self.assertEqual(self.server.poll(timeout=0.3), [])

    def test_display_menu_without_choices_sends_nothing(self):
        self._wait_hello()
        result = self.fake.exports.display_menu(
            [("Only a caption", None), (None, "no label")], type="adv"
        )
        self.assertEqual(result, "menu-result")
        self.assertEqual(len(self.fake.menu_calls), 1)
        self.assertEqual(self.server.poll(timeout=0.3), [])


# ---------------------------------------------------------------------------
#  7. Сервер RenpyHookServer
# ---------------------------------------------------------------------------

class _FakeLog:
    """Логгер-шпион: складывает сообщения в список."""

    def __init__(self):
        self.records = []

    def _record(self, level, message, args):
        try:
            text = message % args if args else str(message)
        except Exception:
            text = "%s %r" % (message, args)
        self.records.append((level, text))

    def debug(self, message, *args, **kwargs):
        self._record("debug", message, args)

    def info(self, message, *args, **kwargs):
        self._record("info", message, args)

    def warning(self, message, *args, **kwargs):
        self._record("warning", message, args)

    def error(self, message, *args, **kwargs):
        self._record("error", message, args)

    def exception(self, message, *args, **kwargs):
        self._record("error", message, args)

    def messages(self, level=None):
        return [
            text for lvl, text in self.records if level is None or lvl == level
        ]


class _FakeClock:
    def __init__(self, now=1000.0):
        self.now = now

    def __call__(self):
        return self.now


class _Client:
    """Клиент тестового сокета: шлёт строки и читает ack-строки."""

    def __init__(self, sock):
        self.sock = sock
        self.reader = sock.makefile("rb")

    def send(self, payload):
        if isinstance(payload, (bytes, bytearray)):
            data = bytes(payload)
        else:
            data = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        self.sock.sendall(data)

    def send_raw(self, data):
        self.sock.sendall(data)

    def ack(self):
        line = self.reader.readline()
        if not line:
            return None
        return json.loads(line.decode("utf-8"))

    def close(self):
        try:
            self.reader.close()
        except Exception:
            pass
        try:
            self.sock.close()
        except Exception:
            pass


def _port_is_closed(port, timeout=1.5):
    """True, если на 127.0.0.1:port больше никто не принимает соединения."""
    deadline = time.monotonic() + timeout
    while True:
        try:
            sock = socket.create_connection(("127.0.0.1", port), timeout=0.3)
        except OSError:
            return True
        else:
            sock.close()
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.02)


class RenpyHookServerTests(unittest.TestCase):
    TOKEN = "test-token-123"

    def setUp(self):
        self._servers = []
        self._clients = []
        self.log = _FakeLog()

    def tearDown(self):
        for client in self._clients:
            client.close()
        for server in self._servers:
            try:
                server.stop()
            except Exception:
                pass

    # --- помощники --------------------------------------------------------

    def _server(self, token=TOKEN, port=0, start=True, **kwargs):
        kwargs.setdefault("log", self.log)
        server = RenpyHookServer(token, port, **kwargs)
        self._servers.append(server)
        if start:
            self.assertTrue(server.start(), "сервер не запустился")
        return server

    def _client(self, server):
        deadline = time.monotonic() + 2.0
        last_error = None
        while time.monotonic() < deadline:
            try:
                sock = socket.create_connection(
                    ("127.0.0.1", server.port), timeout=1.0
                )
            except OSError as exc:
                last_error = exc
                time.sleep(0.01)
                continue
            sock.settimeout(3.0)
            client = _Client(sock)
            self._clients.append(client)
            return client
        raise AssertionError("не удалось подключиться к серверу: %r" % (last_error,))

    def _collect(self, server, count, timeout=3.0):
        events = []
        deadline = time.monotonic() + timeout
        while len(events) < count and time.monotonic() < deadline:
            events.extend(server.poll(timeout=0.05))
        return events

    def _line(self, text, speaker="Bree", token=None):
        return {
            "v": 1,
            "token": self.TOKEN if token is None else token,
            "type": "line",
            "speaker": speaker,
            "text": text,
        }

    def _hello(self, token=None):
        return {
            "v": 1,
            "token": self.TOKEN if token is None else token,
            "type": "hello",
            "speaker": "",
            "text": "",
        }

    # --- старт/стоп/адрес -------------------------------------------------

    def test_start_on_ephemeral_port_and_address(self):
        server = self._server()
        self.assertTrue(server.running)
        self.assertGreater(server.port, 0)
        self.assertEqual(server.address, ("127.0.0.1", server.port))
        self.assertEqual(server.name, "Ren'Py-хук")
        self.assertEqual(server.source, SOURCE_RENPY)
        client = self._client(server)
        client.send(self._line("Hi"))
        self.assertEqual(client.ack(), {"ok": True})
        events = self._collect(server, 1)
        self.assertEqual([event.text for event in events], ["Hi"])

    def test_empty_token_refuses_start(self):
        server = RenpyHookServer("", 0, log=self.log)
        self._servers.append(server)
        self.assertFalse(server.start())
        self.assertFalse(server.running)
        self.assertTrue(any("токен" in text for text in self.log.messages("error")))
        # stop() на незапущенном сервере безопасен.
        server.stop()
        server.stop()

    def test_start_twice_is_safe(self):
        server = self._server()
        port = server.port
        self.assertTrue(server.start())
        self.assertEqual(server.port, port)
        self.assertTrue(server.running)
        client = self._client(server)
        client.send(self._line("Still works"))
        self.assertEqual(client.ack(), {"ok": True})
        self.assertEqual(
            [event.text for event in self._collect(server, 1)], ["Still works"]
        )

    def test_stop_closes_port_and_is_idempotent(self):
        server = self._server()
        port = server.port
        client = self._client(server)
        server.stop()
        self.assertFalse(server.running)
        self.assertTrue(_port_is_closed(port))
        server.stop()  # повторный вызов безопасен
        self.assertFalse(server.running)
        # Клиент после остановки сервера не получает данных/получает EOF.
        try:
            tail = client.reader.readline()
        except OSError:
            tail = b""
        self.assertIn(tail, (b"", None))

    def test_stop_with_idle_client_is_fast(self):
        server = self._server()
        self._client(server)
        started = time.monotonic()
        server.stop()
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 2.0, "stop() слишком долго ждал клиента")
        self.assertFalse(server.running)

    def test_restart_works(self):
        server = self._server()
        first_port = server.port
        client = self._client(server)
        client.send(self._line("Before restart"))
        self.assertEqual(client.ack(), {"ok": True})
        self.assertEqual(
            [event.text for event in self._collect(server, 1)], ["Before restart"]
        )
        server.stop()
        self.assertTrue(_port_is_closed(first_port))
        self.assertTrue(server.start(), "сервер не перезапустился")
        self.assertTrue(server.running)
        self.assertGreater(server.port, 0)
        client2 = self._client(server)
        client2.send(self._line("After restart"))
        self.assertEqual(client2.ack(), {"ok": True})
        self.assertEqual(
            [event.text for event in self._collect(server, 1)], ["After restart"]
        )

    def test_bind_failure_returns_false_without_exception(self):
        blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.addCleanup(blocker.close)
        blocker.bind(("127.0.0.1", 0))
        blocker.listen(1)
        busy_port = blocker.getsockname()[1]

        server = RenpyHookServer(self.TOKEN, busy_port, log=self.log)
        self._servers.append(server)
        self.assertFalse(server.start())
        self.assertFalse(server.running)
        self.assertTrue(
            any("порт" in text for text in self.log.messages("error")),
            self.log.records,
        )
        server.stop()

    def test_host_is_forced_to_loopback(self):
        server = self._server(host="0.0.0.0")
        self.assertEqual(server.address, ("127.0.0.1", server.port))
        self.assertTrue(
            any("127.0.0.1" in text for text in self.log.messages("warning"))
        )
        client = self._client(server)
        client.send(self._line("Loopback only"))
        self.assertEqual(client.ack(), {"ok": True})
        self.assertEqual(
            [event.text for event in self._collect(server, 1)], ["Loopback only"]
        )

    # --- протокол ---------------------------------------------------------

    def test_valid_line_event(self):
        server = self._server()
        client = self._client(server)
        payload = self._line("Hello {w}world", speaker="Bree")
        client.send(payload)
        self.assertEqual(client.ack(), {"ok": True})

        events = self._collect(server, 1)
        self.assertEqual(len(events), 1)
        event = events[0]
        self.assertEqual(event.text, "Hello {w}world")
        self.assertEqual(event.speaker, "Bree")
        self.assertEqual(event.source, SOURCE_RENPY)
        self.assertIsInstance(event.raw, str)
        self.assertEqual(json.loads(event.raw), payload)
        self.assertEqual(event.display_text(), "Bree: Hello {w}world")
        self.assertIsInstance(event.received_at, float)

    def test_hello_increments_counter_without_event(self):
        server = self._server()
        client = self._client(server)
        self.assertEqual(server.hellos, 0)
        client.send(self._hello())
        self.assertEqual(client.ack(), {"ok": True})
        self.assertEqual(server.hellos, 1)
        self.assertEqual(server.poll(timeout=0.15), [])
        client.send(self._hello())
        self.assertEqual(client.ack(), {"ok": True})
        self.assertEqual(server.hellos, 2)
        self.assertEqual(server.poll(timeout=0.1), [])
        self.assertTrue(
            any("подключился" in text for text in self.log.messages("warning"))
        )

    def test_hello_logging_is_rate_limited(self):
        clock = _FakeClock()
        server = self._server(clock=clock)
        client = self._client(server)
        for _ in range(3):
            client.send(self._hello())
            self.assertEqual(client.ack(), {"ok": True})
        self.assertEqual(server.hellos, 3)
        hello_logs = [
            text for text in self.log.messages("warning") if "подключился" in text
        ]
        self.assertEqual(len(hello_logs), 1)
        clock.now += 6.0
        client.send(self._hello())
        self.assertEqual(client.ack(), {"ok": True})
        hello_logs = [
            text for text in self.log.messages("warning") if "подключился" in text
        ]
        self.assertEqual(len(hello_logs), 2)

    def test_invalid_or_missing_token_is_rejected(self):
        server = self._server()
        client = self._client(server)
        bad_messages = [
            self._line("Wrong token", token="wrong-token"),
            self._line("Missing token", token=None),
            {"v": 1, "type": "line", "speaker": "", "text": "No token at all"},
            {"v": 1, "token": 123, "type": "line", "text": "Numeric token"},
            {"v": 1, "token": None, "type": "line", "text": "Null token"},
        ]
        # Для первых двух _line(None) подставляет TOKEN — заменяем явно.
        bad_messages[1].pop("token")
        for payload in bad_messages:
            client.send(payload)
            self.assertEqual(client.ack(), {"ok": False}, payload)
        self.assertEqual(server.poll(timeout=0.2), [])
        # Валидное сообщение на том же соединении всё ещё принимается.
        client.send(self._line("Valid after bad"))
        self.assertEqual(client.ack(), {"ok": True})
        self.assertEqual(
            [event.text for event in self._collect(server, 1)], ["Valid after bad"]
        )
        auth_logs = [
            text for text in self.log.messages("warning") if "токен" in text
        ]
        self.assertEqual(len(auth_logs), 1, "предупреждение о токене не rate-limited")

    def test_auth_warning_repeats_after_interval(self):
        clock = _FakeClock()
        server = self._server(clock=clock)
        client = self._client(server)
        client.send(self._line("Bad", token="nope"))
        self.assertEqual(client.ack(), {"ok": False})
        client.send(self._line("Bad again", token="nope"))
        self.assertEqual(client.ack(), {"ok": False})
        auth_logs = [
            text for text in self.log.messages("warning") if "токен" in text
        ]
        self.assertEqual(len(auth_logs), 1)
        clock.now += 6.0
        client.send(self._line("Bad after pause", token="nope"))
        self.assertEqual(client.ack(), {"ok": False})
        auth_logs = [
            text for text in self.log.messages("warning") if "токен" in text
        ]
        self.assertEqual(len(auth_logs), 2)

    def test_absent_type_with_text_is_treated_as_line(self):
        server = self._server()
        client = self._client(server)
        client.send({"v": 1, "token": self.TOKEN, "speaker": "Ann", "text": "No type"})
        self.assertEqual(client.ack(), {"ok": True})
        events = self._collect(server, 1)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].speaker, "Ann")
        self.assertEqual(events[0].text, "No type")

    def test_absent_type_without_text_is_rejected(self):
        server = self._server()
        client = self._client(server)
        client.send({"v": 1, "token": self.TOKEN})
        self.assertEqual(client.ack(), {"ok": False})
        self.assertEqual(server.poll(timeout=0.15), [])

    def test_unknown_type_is_rejected(self):
        server = self._server()
        client = self._client(server)
        client.send(self._line("x") | {"type": "bogus"})
        self.assertEqual(client.ack(), {"ok": False})
        self.assertEqual(server.poll(timeout=0.15), [])

    def test_malformed_and_non_utf8_are_rejected(self):
        server = self._server()
        client = self._client(server)
        for raw in (
            b"not json\n",
            b"\xff\xfe\n",
            b"[1, 2, 3]\n",
            b'"just a string"\n',
            b"{}\n",
        ):
            client.send_raw(raw)
            self.assertEqual(client.ack(), {"ok": False}, raw)
        # type="line" без текста — пустая реплика: подтверждаем, но не отдаём.
        client.send_raw(b'{"token": "test-token-123", "type": "line"}\n')
        self.assertEqual(client.ack(), {"ok": True})
        self.assertEqual(server.poll(timeout=0.2), [])
        client.send(self._line("Still alive"))
        self.assertEqual(client.ack(), {"ok": True})
        self.assertEqual(
            [event.text for event in self._collect(server, 1)], ["Still alive"]
        )

    def test_oversize_message_is_rejected_but_connection_survives(self):
        server = self._server(max_message_bytes=256)
        client = self._client(server)
        big = self._line("x" * 400)
        client.send(big)
        self.assertEqual(client.ack(), {"ok": False})
        self.assertEqual(server.poll(timeout=0.2), [])
        client.send(self._line("Small enough"))
        self.assertEqual(client.ack(), {"ok": True})
        self.assertEqual(
            [event.text for event in self._collect(server, 1)], ["Small enough"]
        )

    def test_oversize_without_newline_closes_connection(self):
        server = self._server(max_message_bytes=128)
        client = self._client(server)
        client.send_raw(b"x" * 512)
        self.assertEqual(client.ack(), {"ok": False})
        self.assertEqual(client.reader.readline(), b"")
        self.assertEqual(server.poll(timeout=0.1), [])
        # Сервер продолжает принимать новые соединения.
        client2 = self._client(server)
        client2.send(self._line("Fresh connection"))
        self.assertEqual(client2.ack(), {"ok": True})
        self.assertEqual(
            [event.text for event in self._collect(server, 1)], ["Fresh connection"]
        )

    def test_unicode_text_and_speaker_roundtrip(self):
        server = self._server()
        client = self._client(server)
        payload = self._line("Привет, мир! «Ёлка»", speaker="Иван")
        client.send(payload)  # ensure_ascii=False → настоящий UTF-8 в сокете
        self.assertEqual(client.ack(), {"ok": True})
        events = self._collect(server, 1)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].text, "Привет, мир! «Ёлка»")
        self.assertEqual(events[0].speaker, "Иван")
        self.assertEqual(json.loads(events[0].raw), payload)

    def test_non_string_text_and_speaker_are_coerced(self):
        server = self._server()
        client = self._client(server)
        client.send(
            {"v": 1, "token": self.TOKEN, "type": "line", "speaker": None,
             "text": 12345}
        )
        self.assertEqual(client.ack(), {"ok": True})
        events = self._collect(server, 1)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].text, "12345")
        self.assertEqual(events[0].speaker, "")

    def test_empty_text_is_acked_but_not_emitted(self):
        server = self._server()
        client = self._client(server)
        client.send(self._line("   "))
        self.assertEqual(client.ack(), {"ok": True})
        self.assertEqual(server.poll(timeout=0.15), [])

    def test_text_and_speaker_are_truncated(self):
        server = self._server()
        client = self._client(server)
        client.send(self._line("t" * 20000, speaker="s" * 500))
        self.assertEqual(client.ack(), {"ok": True})
        events = self._collect(server, 1)
        self.assertEqual(len(events), 1)
        self.assertEqual(len(events[0].text), 16000)
        self.assertEqual(len(events[0].speaker), 200)

    def test_multiple_messages_on_one_connection_keep_order(self):
        server = self._server()
        client = self._client(server)
        texts = ["One", "Two", "Three"]
        for index, text in enumerate(texts):
            client.send(self._line(text))
            self.assertEqual(client.ack(), {"ok": True})
        events = self._collect(server, 3)
        self.assertEqual([event.text for event in events], texts)

    def test_messages_split_across_tcp_chunks(self):
        server = self._server()
        client = self._client(server)
        data = (json.dumps(self._line("Split across chunks")) + "\n").encode("utf-8")
        for index in range(0, len(data), 7):
            client.send_raw(data[index:index + 7])
        self.assertEqual(client.ack(), {"ok": True})
        self.assertEqual(
            [event.text for event in self._collect(server, 1)],
            ["Split across chunks"],
        )

    def test_multiple_connections_are_handled(self):
        server = self._server()
        client1 = self._client(server)
        client2 = self._client(server)
        client1.send(self._line("From one", speaker="A"))
        self.assertEqual(client1.ack(), {"ok": True})
        client2.send(self._line("From two", speaker="B"))
        self.assertEqual(client2.ack(), {"ok": True})
        events = self._collect(server, 2)
        self.assertEqual(
            sorted((event.speaker, event.text) for event in events),
            [("A", "From one"), ("B", "From two")],
        )

    # --- poll/reset -------------------------------------------------------

    def test_poll_timeout_with_empty_queue(self):
        server = self._server()
        started = time.monotonic()
        events = server.poll(timeout=0.15)
        elapsed = time.monotonic() - started
        self.assertEqual(events, [])
        self.assertGreaterEqual(elapsed, 0.1)

    def test_poll_waits_for_first_event(self):
        server = self._server()
        client = self._client(server)

        def send_later():
            time.sleep(0.12)
            client.send(self._line("Later"))

        worker = threading.Thread(target=send_later)
        worker.start()
        started = time.monotonic()
        events = server.poll(timeout=2.0)
        elapsed = time.monotonic() - started
        worker.join(timeout=2.0)
        self.assertEqual([event.text for event in events], ["Later"])
        self.assertGreaterEqual(elapsed, 0.08)

    def test_poll_drains_all_pending(self):
        server = self._server()
        client = self._client(server)
        for text in ("A", "B", "C"):
            client.send(self._line(text))
            self.assertEqual(client.ack(), {"ok": True})
        events = server.poll(timeout=1.0)
        self.assertEqual([event.text for event in events], ["A", "B", "C"])
        self.assertEqual(server.poll(timeout=0.0), [])

    def test_reset_drains_queue(self):
        server = self._server()
        client = self._client(server)
        for text in ("First", "Second"):
            client.send(self._line(text))
            self.assertEqual(client.ack(), {"ok": True})
        server.reset()
        self.assertEqual(server.poll(timeout=0.1), [])
        client.send(self._line("After reset"))
        self.assertEqual(client.ack(), {"ok": True})
        self.assertEqual(
            [event.text for event in self._collect(server, 1)], ["After reset"]
        )

    def test_constructor_rejects_bad_port(self):
        for bad in ("abc", -1, 70000, None):
            with self.assertRaises(ValueError):
                RenpyHookServer(self.TOKEN, bad)


if __name__ == "__main__":
    unittest.main(verbosity=2)
