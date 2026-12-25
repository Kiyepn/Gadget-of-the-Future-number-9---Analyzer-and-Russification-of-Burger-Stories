# brain/hooks/renpy_mod.py
"""Установка и удаление Ren'Py-мода «Gadget of the Future» (hook-режим, v1.7.0).

Что делает мод
--------------
В папку ``game/`` игры кладётся один файл ``zz_gadget_of_the_future_hook.rpy``
(имя начинается с ``zz_``, чтобы Ren'Py загружал его последним). Мод:

  * перехватывает показ реплик (``renpy.character.display_say`` и
    ``renpy.exports.display_say`` — через них идут и ADV-, и NVL-реплики);
  * отправляет каждую реплику (текст + имя говорящего) на локальный сокет
    ``127.0.0.1:<port>`` с общим токеном;
  * ничего не пишет в файлы игры и не трогает сохранения.

Мод работает и в Ren'Py 7 (Python 2.7), и в Ren'Py 8 (Python 3.x); шаблон
встроен в этот модуль строкой, поэтому замороженному .exe не нужны
дополнительные файлы данных.

Где хранится состояние
----------------------
``<data>/renpy_hook.json``::

    {"version": 1, "token": "<секрет>", "port": 47823,
     "installations": [
         {"game_dir": "C:\\\\Games\\\\AQUA-1.0-pc",
          "game_subdir": "C:\\\\Games\\\\AQUA-1.0-pc\\\\game",
          "exe_name": "AQUA.exe",
          "renpy_version": "8.5.2.26010301",
          "mod_path": "C:\\\\...\\\\game\\\\zz_gadget_of_the_future_hook.rpy",
          "rpyc_path": "C:\\\\...\\\\game\\\\zz_gadget_of_the_future_hook.rpyc",
          "backup_rpy": null,
          "backup_rpyc": null,
          "installed_at": "2026-12-14T18:00:00Z"}
     ]}

Токен и порт общие для всех игр и переиспользуются при следующих установках,
поэтому уже установленные игры продолжают работать.

Чужие файлы с тем же именем (без маркера ``HOOK_MARKER``) не затираются
насовсем: перед установкой они копируются в
``<data>/hook-backups/<timestamp>/`` и возвращаются на место при удалении.
"""

from __future__ import annotations

import datetime
import json
import logging
import os
import re
import secrets
import shutil
import socket
import textwrap

from .. import paths

__all__ = [
    "HOOK_FILENAME",
    "HOOK_MARKER",
    "HOOK_RPYC_FILENAME",
    "STATE_FILENAME",
    "STATE_VERSION",
    "DEFAULT_PORT",
    "BACKUP_DIRNAME",
    "HookInstallError",
    "render_hook_script",
    "detect_renpy_game",
    "load_state",
    "install_hook",
    "uninstall_hook",
    "installed_games",
]

log = logging.getLogger(__name__)

#: Имя файла мода в папке game/ игры.
HOOK_FILENAME = "zz_gadget_of_the_future_hook.rpy"
#: Скомпилированный Ren'Py-кэш рядом с модом (создаёт сам Ren'Py при запуске).
HOOK_RPYC_FILENAME = HOOK_FILENAME + "c"
#: Маркер в первой строке мода: по нему отличаем свой файл от чужого.
HOOK_MARKER = "# GADGET_OF_THE_FUTURE_HOOK v1"
#: Файл состояния установок в папке data/.
STATE_FILENAME = "renpy_hook.json"
STATE_VERSION = 1
#: Запасной порт, если не удалось подобрать свободный.
DEFAULT_PORT = 47823
#: Подпапка data/ с резервными копиями чужих файлов.
BACKUP_DIRNAME = "hook-backups"

#: Исполняемые файлы, которые точно не являются игрой.
_IGNORED_EXE_NAMES = frozenset({
    "python.exe", "pythonw.exe", "renpy.exe", "renpyw.exe", "7z.exe",
})
_IGNORED_EXE_PREFIXES = ("unins",)

_RENPY_VERSION_RE = re.compile(r"^\s*version\s*=\s*['\"]([^'\"]+)['\"]", re.MULTILINE)
_SCRIPT_VERSION_RE = re.compile(r"\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*\)")
_SCRIPT_VERSION_PLAIN_RE = re.compile(r"\b(\d+\.\d+(?:\.\d+){0,3})\b")

_UNKNOWN_VERSION = "неизвестно"


class HookInstallError(Exception):
    """Ошибка установки/удаления Ren'Py-мода с понятным пользователю текстом.

    ``path`` — путь, на котором произошла ошибка (может быть ``None``).
    """

    def __init__(self, message, path=None):
        super().__init__(message)
        self.path = path


# ---------------------------------------------------------------------------
#  Шаблон мода (.rpy)
# ---------------------------------------------------------------------------

#: Заголовок файла мода (первая строка — маркер, по нему узнаём свой файл).
_HOOK_HEADER = HOOK_MARKER + """
# Gadget of the Future — Ren'Py hook (v1.7.0), auto-installed.
# Автоматически установленный мод переводчика «Gadget of the Future».
#
# Файл создан лаунчером; не редактируйте его вручную — при необходимости
# переустановите или удалите хук в лаунчере (раздел «Захват текста»).
#
# Совместимость: Ren'Py 7 (Python 2.7) и Ren'Py 8 (Python 3.x).
# Мод только читает реплики и отправляет их на 127.0.0.1; файлы игры и
# сохранения не изменяются. Если переводчик не запущен, реплики просто
# отбрасываются и игра работает как обычно.
"""

#: Тело мода: чистый Python (без Ren'Py-разметки), общий для Python 2.7 и 3.x.
#: Оборачивается в ``init 999 python:`` при генерации файла. Всё состояние
#: живёт в замыканиях, а имена в store удаляются после установки — мод не
#: оставляет следов в сохранениях и не конфликтует с переменными игры.
_HOOK_PY_BODY = r'''
def _gadget_hook_setup():
    """Ставит перехват реплик Ren'Py и запускает фоновую отправку в Gadget."""
    import json
    import socket
    import sys
    import threading
    import time

    _gadget_token = __GADGET_TOKEN__
    _gadget_port = __GADGET_PORT__
    _gadget_host = "127.0.0.1"
    _gadget_timeout = 0.35

    # Ren'Py 7 (Python 2) и Ren'Py 8 (Python 3): свои имена для текста/строк.
    try:
        _gadget_string_types = basestring
    except NameError:
        _gadget_string_types = (str, bytes)
    try:
        _gadget_text_type = unicode
    except NameError:
        _gadget_text_type = str

    def _gadget_as_text(_gadget_value):
        """Аккуратно приводит who/what к тексту, не роняя игру."""
        if _gadget_value is None:
            return ""
        if isinstance(_gadget_value, bytes):
            try:
                return _gadget_value.decode("utf-8", "replace")
            except Exception:
                return ""
        if isinstance(_gadget_value, _gadget_string_types):
            try:
                return _gadget_text_type(_gadget_value)
            except Exception:
                return ""
        if isinstance(_gadget_value, (list, tuple)):
            _gadget_parts = []
            for _gadget_item in _gadget_value:
                if _gadget_item is None:
                    continue
                if isinstance(_gadget_item, bytes):
                    try:
                        _gadget_parts.append(_gadget_item.decode("utf-8", "replace"))
                    except Exception:
                        pass
                elif isinstance(_gadget_item, _gadget_string_types):
                    try:
                        _gadget_parts.append(_gadget_text_type(_gadget_item))
                    except Exception:
                        pass
            return "".join(_gadget_parts)
        try:
            return _gadget_text_type(_gadget_value)
        except Exception:
            pass
        try:
            return repr(_gadget_value)
        except Exception:
            return ""

    # Небольшая очередь: если переводчик не успевает, старые реплики
    # вытесняются, и в очереди остаются только последние — она не растёт
    # безгранично и не тормозит игру.
    _gadget_max_pending = 8
    # Сколько секунд придерживать фрагмент с {nw} в ожидании пары {fast}.
    _gadget_hold_seconds = 0.8
    _gadget_state = {
        "pending": [],
        "held": None,
        "last_key": None,
        "last_at": 0.0,
    }
    _gadget_lock = threading.Lock()
    _gadget_wake = threading.Event()
    # Глубина перехвата в текущем потоке: do_display уже записал реплику —
    # значит display_say, вызванный изнутри него, второй раз её не пишет.
    _gadget_local = threading.local()

    def _gadget_normalize_mode(_gadget_value):
        """Режим показа: только "adv" или "nvl" (по умолчанию "adv")."""
        try:
            _gadget_mode = _gadget_as_text(_gadget_value).strip().lower()
        except Exception:
            _gadget_mode = ""
        return "nvl" if _gadget_mode == "nvl" else "adv"

    def _gadget_message(
        _gadget_type,
        _gadget_speaker,
        _gadget_text,
        _gadget_kind=None,
        _gadget_mode=None,
    ):
        _gadget_payload = {
            "v": 1,
            "token": _gadget_token,
            "type": _gadget_type,
            "speaker": _gadget_speaker,
            "text": _gadget_text,
            "engine": "renpy",
            "kind": _gadget_kind or (
                "dialogue" if _gadget_speaker else "narration"
            ),
            "meta": {"mode": _gadget_normalize_mode(_gadget_mode)},
        }
        return _gadget_payload

    def _gadget_enqueue_locked(_gadget_payload):
        # Вызывается под _gadget_lock.
        _gadget_pending = _gadget_state["pending"]
        _gadget_pending.append(_gadget_payload)
        if len(_gadget_pending) > _gadget_max_pending:
            del _gadget_pending[: len(_gadget_pending) - _gadget_max_pending]

    def _gadget_enqueue(_gadget_payload):
        try:
            with _gadget_lock:
                _gadget_enqueue_locked(_gadget_payload)
                _gadget_wake.set()
        except Exception:
            pass

    def _gadget_send_once(_gadget_payload):
        _gadget_sock = None
        try:
            _gadget_wire = json.dumps(
                _gadget_payload, ensure_ascii=True, separators=(",", ":")
            )
            if not isinstance(_gadget_wire, bytes):
                _gadget_wire = _gadget_wire.encode("utf-8")
            _gadget_wire = _gadget_wire + b"\n"
            _gadget_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                _gadget_sock.settimeout(_gadget_timeout)
            except Exception:
                pass
            _gadget_sock.connect((_gadget_host, _gadget_port))
            _gadget_sock.sendall(_gadget_wire)
            try:
                # Короткий ответ-подтверждение не обязателен: просто даём
                # переводчику шанс принять сообщение до закрытия сокета.
                _gadget_sock.settimeout(0.1)
                _gadget_sock.recv(64)
            except Exception:
                pass
        except Exception:
            pass
        finally:
            if _gadget_sock is not None:
                try:
                    _gadget_sock.close()
                except Exception:
                    pass

    def _gadget_sender_loop():
        # Одно приветствие при инициализации: по нему лаунчер видит, что хук
        # жив. Если переводчик ещё не запущен, приветствие просто теряется.
        try:
            _gadget_send_once(_gadget_message("hello", "", ""))
        except Exception:
            pass
        while True:
            try:
                _gadget_payload = None
                _gadget_wait = None
                with _gadget_lock:
                    if _gadget_state["pending"]:
                        _gadget_payload = _gadget_state["pending"].pop(0)
                    elif _gadget_state["held"] is not None:
                        # Фрагмент с {nw} придержан до 0.8 с: если пара {fast}
                        # не пришла — отправляем его по таймауту.
                        _gadget_elapsed = time.time() - _gadget_state["held"]["at"]
                        if _gadget_elapsed >= _gadget_hold_seconds:
                            _gadget_payload = _gadget_state["held"]["payload"]
                            _gadget_state["held"] = None
                        else:
                            _gadget_wait = max(
                                0.01, _gadget_hold_seconds - _gadget_elapsed
                            )
                    if (
                        _gadget_payload is None
                        and not _gadget_state["pending"]
                        and _gadget_state["held"] is None
                    ):
                        _gadget_wake.clear()
                if _gadget_payload is not None:
                    _gadget_send_once(_gadget_payload)
                    continue
                _gadget_wake.wait(_gadget_wait)
            except Exception:
                try:
                    time.sleep(0.05)
                except Exception:
                    pass

    def _gadget_substitute(_gadget_text):
        """Подставляет [переменные] Ren'Py; при сбое — исходный текст."""
        if not _gadget_text or "[" not in _gadget_text:
            return _gadget_text
        _gadget_sub = None
        try:
            if _gadget_exports is not None:
                _gadget_sub = getattr(_gadget_exports, "substitute", None)
        except Exception:
            _gadget_sub = None
        if not callable(_gadget_sub):
            try:
                _gadget_substitutions = sys.modules.get("renpy.substitutions")
                if _gadget_substitutions is None and _gadget_pkg is not None:
                    _gadget_substitutions = getattr(
                        _gadget_pkg, "substitutions", None
                    )
                _gadget_sub = getattr(_gadget_substitutions, "substitute", None)
            except Exception:
                _gadget_sub = None
        if not callable(_gadget_sub):
            return _gadget_text
        try:
            try:
                _gadget_result = _gadget_sub(_gadget_text, translate=False)
            except TypeError:
                # Старые версии Ren'Py могли не знать translate=.
                _gadget_result = _gadget_sub(_gadget_text)
        except Exception:
            return _gadget_text
        if isinstance(_gadget_result, bytes):
            try:
                _gadget_result = _gadget_result.decode("utf-8", "replace")
            except Exception:
                return _gadget_text
        # renpy.substitutions.substitute() возвращает кортеж (текст, ...);
        # exports.substitute() — строку. Поддерживаем оба варианта.
        if isinstance(_gadget_result, (list, tuple)):
            if not _gadget_result:
                return _gadget_text
            _gadget_result = _gadget_result[0]
        if not isinstance(_gadget_result, _gadget_string_types):
            return _gadget_text
        return _gadget_as_text(_gadget_result)

    _gadget_control_tags = ("w", "p", "nw", "fast", "done")

    def _gadget_tag_name(_gadget_inner):
        _gadget_name = _gadget_inner.strip().lower()
        for _gadget_sep in ("=", ":"):
            _gadget_pos = _gadget_name.find(_gadget_sep)
            if _gadget_pos >= 0:
                _gadget_name = _gadget_name[:_gadget_pos].strip()
        return _gadget_name

    def _gadget_tags(_gadget_text):
        """Список (имя, начало, конец) тегов {...}; «{{» — не тег."""
        _gadget_found = []
        _gadget_index = 0
        _gadget_length = len(_gadget_text)
        while _gadget_index < _gadget_length:
            if _gadget_text[_gadget_index] != "{":
                _gadget_index += 1
                continue
            if (
                _gadget_index + 1 < _gadget_length
                and _gadget_text[_gadget_index + 1] == "{"
            ):
                _gadget_index += 2
                continue
            _gadget_close = _gadget_text.find("}", _gadget_index + 1)
            if _gadget_close < 0:
                break
            _gadget_inner = _gadget_text[_gadget_index + 1:_gadget_close]
            if "{" in _gadget_inner:
                _gadget_index += 1
                continue
            _gadget_found.append(
                (
                    _gadget_tag_name(_gadget_inner),
                    _gadget_index,
                    _gadget_close + 1,
                )
            )
            _gadget_index = _gadget_close + 1
        return _gadget_found

    def _gadget_has_tag(_gadget_text, _gadget_name):
        for _gadget_item in _gadget_tags(_gadget_text):
            if _gadget_item[0] == _gadget_name:
                return True
        return False

    def _gadget_cut_at_done(_gadget_text):
        """Текст до {done}: всё после {done} игнорируется."""
        for _gadget_item in _gadget_tags(_gadget_text):
            if _gadget_item[0] == "done":
                return _gadget_text[:_gadget_item[1]]
        return _gadget_text

    def _gadget_clean_text(_gadget_text, _gadget_drop_all=False):
        """Убирает {w}/{p}/{nw}/{fast}/{done}; для меню — вообще все теги."""
        _gadget_out = []
        _gadget_last = 0
        for _gadget_item in _gadget_tags(_gadget_text):
            _gadget_name, _gadget_start, _gadget_end = _gadget_item
            if _gadget_name == "done":
                _gadget_out.append(_gadget_text[_gadget_last:_gadget_start])
                _gadget_last = len(_gadget_text)
                break
            if _gadget_drop_all or _gadget_name in _gadget_control_tags:
                _gadget_out.append(_gadget_text[_gadget_last:_gadget_start])
                _gadget_last = _gadget_end
        if _gadget_last < len(_gadget_text):
            _gadget_out.append(_gadget_text[_gadget_last:])
        return "".join(_gadget_out)

    def _gadget_capture(_gadget_who, _gadget_what, _gadget_mode=None):
        try:
            _gadget_speaker = _gadget_as_text(_gadget_who).strip()
            _gadget_raw = _gadget_as_text(_gadget_what)
            if not _gadget_raw.strip():
                return
            # display_say/do_display получают ещё не интерполированный what.
            _gadget_raw = _gadget_substitute(_gadget_raw)
            _gadget_raw = _gadget_cut_at_done(_gadget_raw)
            if not _gadget_raw.strip():
                return
            _gadget_has_nw = _gadget_has_tag(_gadget_raw, "nw")
            _gadget_has_fast = _gadget_has_tag(_gadget_raw, "fast")
            _gadget_text = _gadget_clean_text(_gadget_raw).strip()
            _gadget_kind = "dialogue" if _gadget_speaker else "narration"
            _gadget_mode = _gadget_normalize_mode(_gadget_mode)
            _gadget_payload = _gadget_message(
                "line", _gadget_speaker, _gadget_text, _gadget_kind, _gadget_mode
            )
            _gadget_now = time.time()
            _gadget_key = (_gadget_speaker, _gadget_text, _gadget_kind)
            with _gadget_lock:
                # Защита от двойного перехвата (алиасы display_say) и от
                # мгновенных повторов одной и той же реплики.
                if (
                    _gadget_state["held"] is None
                    and _gadget_state["last_key"] == _gadget_key
                    and (_gadget_now - _gadget_state["last_at"]) < 0.05
                ):
                    return
                _gadget_state["last_key"] = _gadget_key
                _gadget_state["last_at"] = _gadget_now
                # Предыдущий {nw}-фрагмент: пара {fast} его заменяет (полная
                # вторая реплика уже содержит нужный текст), иначе — отдаём.
                if _gadget_state["held"] is not None:
                    _gadget_held = _gadget_state["held"]
                    _gadget_state["held"] = None
                    if not _gadget_has_fast and _gadget_held["payload"]["text"]:
                        _gadget_enqueue_locked(_gadget_held["payload"])
                if _gadget_has_nw and not _gadget_has_fast:
                    if _gadget_text:
                        _gadget_state["held"] = {
                            "payload": _gadget_payload,
                            "at": _gadget_now,
                        }
                    _gadget_wake.set()
                    return
                if _gadget_text:
                    _gadget_enqueue_locked(_gadget_payload)
                _gadget_wake.set()
        except Exception:
            pass

    def _gadget_capture_choice(_gadget_items, _gadget_mode=None):
        """Одно событие kind="choice" со всеми подписями выбираемых пунктов."""
        try:
            _gadget_labels = []
            for _gadget_item in _gadget_items or ():
                try:
                    _gadget_label = _gadget_item[0]
                    _gadget_value = _gadget_item[1]
                except Exception:
                    continue
                if _gadget_value is None or _gadget_label is None:
                    continue
                _gadget_label = _gadget_as_text(_gadget_label)
                if not _gadget_label.strip():
                    continue
                _gadget_label = _gadget_substitute(_gadget_label)
                _gadget_label = _gadget_cut_at_done(_gadget_label)
                _gadget_label = _gadget_clean_text(
                    _gadget_label, True
                ).strip()
                if _gadget_label:
                    _gadget_labels.append(_gadget_label)
            if not _gadget_labels:
                return
            _gadget_enqueue(
                _gadget_message(
                    "line",
                    "",
                    "\n".join(_gadget_labels),
                    "choice",
                    _gadget_mode,
                )
            )
        except Exception:
            pass

    def _gadget_extract_who_what(_gadget_args, _gadget_kwargs):
        """Достаёт who/what из позиционных или именованных аргументов."""
        _gadget_who = _gadget_kwargs.get("who")
        _gadget_what = _gadget_kwargs.get("what")
        if len(_gadget_args) >= 1:
            _gadget_who = _gadget_args[0]
        if len(_gadget_args) >= 2:
            _gadget_what = _gadget_args[1]
        return _gadget_who, _gadget_what

    def _gadget_wrap_display_say(_gadget_original, _gadget_capture_fn):
        def _gadget_display_say(*_gadget_args, **_gadget_kwargs):
            try:
                if getattr(_gadget_local, "depth", 0) <= 0:
                    _gadget_who, _gadget_what = _gadget_extract_who_what(
                        _gadget_args, _gadget_kwargs
                    )
                    _gadget_capture_fn(
                        _gadget_who, _gadget_what, _gadget_kwargs.get("type")
                    )
            except Exception:
                pass
            return _gadget_original(*_gadget_args, **_gadget_kwargs)

        try:
            _gadget_display_say._gadget_hook_wrapper = True
        except Exception:
            pass
        return _gadget_display_say

    def _gadget_wrap_do_display(_gadget_original, _gadget_capture_fn):
        def _gadget_do_display(_gadget_self, *_gadget_args, **_gadget_kwargs):
            _gadget_local.depth = getattr(_gadget_local, "depth", 0) + 1
            try:
                try:
                    _gadget_who, _gadget_what = _gadget_extract_who_what(
                        _gadget_args, _gadget_kwargs
                    )
                    # Режим: self.mode (ADVCharacter/NVLCharacter) или type.
                    _gadget_mode = getattr(_gadget_self, "mode", None)
                    if not _gadget_mode:
                        _gadget_mode = _gadget_kwargs.get("type")
                    _gadget_capture_fn(_gadget_who, _gadget_what, _gadget_mode)
                except Exception:
                    pass
                return _gadget_original(
                    _gadget_self, *_gadget_args, **_gadget_kwargs
                )
            finally:
                _gadget_local.depth = max(
                    0, getattr(_gadget_local, "depth", 1) - 1
                )

        try:
            _gadget_do_display._gadget_hook_wrapper = True
        except Exception:
            pass
        return _gadget_do_display

    def _gadget_wrap_display_menu(_gadget_original, _gadget_choice_fn):
        """Ловит выборы; оригинал и его возвращаемое значение не меняются."""
        def _gadget_display_menu(*_gadget_args, **_gadget_kwargs):
            _gadget_menu_depth = getattr(_gadget_local, "menu_depth", 0)
            _gadget_local.menu_depth = _gadget_menu_depth + 1
            try:
                if _gadget_menu_depth <= 0:
                    try:
                        if _gadget_args:
                            _gadget_items = _gadget_args[0]
                        else:
                            _gadget_items = _gadget_kwargs.get("items")
                        _gadget_type = _gadget_kwargs.get("type")
                        if _gadget_type is None:
                            _gadget_type = _gadget_kwargs.get("mode")
                        _gadget_choice_fn(_gadget_items, _gadget_type)
                    except Exception:
                        pass
                return _gadget_original(*_gadget_args, **_gadget_kwargs)
            finally:
                _gadget_local.menu_depth = max(0, _gadget_menu_depth)

        try:
            _gadget_display_menu._gadget_hook_wrapper = True
        except Exception:
            pass
        return _gadget_display_menu

    # --- Где живёт Ren'Py: пакет renpy, renpy.exports (это же «renpy» в
    # --- .rpy-скриптах) и renpy.character (модуль с display_say).
    _gadget_pkg = sys.modules.get("renpy")
    _gadget_exports = sys.modules.get("renpy.exports")
    if _gadget_exports is None and _gadget_pkg is not None:
        try:
            _gadget_exports = getattr(_gadget_pkg, "exports", None)
        except Exception:
            _gadget_exports = None
    _gadget_character = sys.modules.get("renpy.character")
    if _gadget_character is None and _gadget_pkg is not None:
        try:
            _gadget_character = getattr(_gadget_pkg, "character", None)
        except Exception:
            _gadget_character = None

    _gadget_anchors = []
    for _gadget_module in (_gadget_pkg, _gadget_exports, _gadget_character):
        if _gadget_module is not None and _gadget_module not in _gadget_anchors:
            _gadget_anchors.append(_gadget_module)

    # Повторный запуск init (например, reload_script) не должен ставить
    # второй перехват и второй поток: узнаём прошлое состояние по атрибуту.
    _gadget_existing_state = None
    for _gadget_module in _gadget_anchors:
        try:
            _gadget_candidate = getattr(
                _gadget_module, "_gadget_of_the_future_hook_state", None
            )
        except Exception:
            _gadget_candidate = None
        if isinstance(_gadget_candidate, dict) and callable(
            _gadget_candidate.get("capture")
        ):
            _gadget_existing_state = _gadget_candidate
            break

    _gadget_capture_fn = _gadget_capture
    _gadget_shared_state = _gadget_state
    if _gadget_existing_state is not None:
        _gadget_capture_fn = _gadget_existing_state["capture"]
        _gadget_shared_state = _gadget_existing_state
    else:
        try:
            _gadget_thread = threading.Thread(target=_gadget_sender_loop)
            try:
                _gadget_thread.daemon = True
            except Exception:
                pass
            _gadget_thread.start()
            _gadget_state["capture"] = _gadget_capture
        except Exception:
            pass

    for _gadget_module in _gadget_anchors:
        try:
            setattr(
                _gadget_module,
                "_gadget_of_the_future_hook_state",
                _gadget_shared_state,
            )
        except Exception:
            pass

    # --- Перехват. ADV-реплики: ADVCharacter.do_display → display_say;
    # --- NVL-реплики: NVLCharacter.do_display → renpy.display_say.
    # --- Патчим и методы do_display (так надёжно в Ren'Py 7.x, где вызов
    # --- идёт через глобальное имя модуля), и сами display_say (для прямых
    # --- вызовов renpy.say / renpy.display_say). Счётчик глубины в
    # --- _gadget_local не даёт записать одну реплику дважды.
    _gadget_store = None
    if _gadget_pkg is not None:
        try:
            _gadget_store = getattr(_gadget_pkg, "store", None)
        except Exception:
            _gadget_store = None
    if _gadget_store is None:
        _gadget_store = sys.modules.get("store")

    _gadget_classes = []
    if _gadget_character is not None:
        try:
            _gadget_adv = getattr(_gadget_character, "ADVCharacter", None)
        except Exception:
            _gadget_adv = None
        if isinstance(_gadget_adv, type):
            _gadget_classes.append(_gadget_adv)
    if _gadget_store is not None:
        try:
            _gadget_nvl = getattr(_gadget_store, "NVLCharacter", None)
        except Exception:
            _gadget_nvl = None
        if isinstance(_gadget_nvl, type) and _gadget_nvl not in _gadget_classes:
            _gadget_classes.append(_gadget_nvl)

    for _gadget_cls in _gadget_classes:
        try:
            # Именно __dict__ класса: если NVLCharacter не переопределяет
            # do_display, он унаследует уже обёрнутый метод ADVCharacter.
            _gadget_own = _gadget_cls.__dict__["do_display"]
        except Exception:
            _gadget_own = None
        if _gadget_own is None:
            continue
        if getattr(_gadget_own, "_gadget_hook_wrapper", False):
            continue
        try:
            setattr(
                _gadget_cls,
                "do_display",
                _gadget_wrap_do_display(_gadget_own, _gadget_capture_fn),
            )
        except Exception:
            pass

    for _gadget_module in (_gadget_character, _gadget_exports, _gadget_pkg):
        if _gadget_module is None:
            continue
        try:
            _gadget_original = getattr(_gadget_module, "display_say", None)
        except Exception:
            _gadget_original = None
        if not callable(_gadget_original):
            continue
        if getattr(_gadget_original, "_gadget_hook_wrapper", False):
            continue
        try:
            setattr(
                _gadget_module,
                "display_say",
                _gadget_wrap_display_say(_gadget_original, _gadget_capture_fn),
            )
        except Exception:
            pass

    # --- Меню/выборы. В Ren'Py 8.5 menu-оператор идёт через
    # --- renpy.exports.menu → renpy.store.menu (= exports.display_menu);
    # --- экранные меню — через renpy.display_menu/exports.display_menu.
    # --- Обёртка не меняет ни аргументы, ни результат, а счётчик
    # --- menu_depth в _gadget_local не даёт записать меню дважды.
    _gadget_menuexports = None
    if _gadget_exports is not None:
        try:
            _gadget_menuexports = getattr(_gadget_exports, "menuexports", None)
        except Exception:
            _gadget_menuexports = None
    if _gadget_menuexports is None:
        _gadget_menuexports = sys.modules.get("renpy.exports.menuexports")

    _gadget_menu_targets = []
    if _gadget_store is not None:
        _gadget_menu_targets.append((_gadget_store, "menu"))
    if _gadget_exports is not None:
        _gadget_menu_targets.append((_gadget_exports, "display_menu"))
    if _gadget_pkg is not None:
        _gadget_menu_targets.append((_gadget_pkg, "display_menu"))
    if _gadget_menuexports is not None:
        _gadget_menu_targets.append((_gadget_menuexports, "display_menu"))

    for _gadget_module, _gadget_attr in _gadget_menu_targets:
        try:
            _gadget_original = getattr(_gadget_module, _gadget_attr, None)
        except Exception:
            _gadget_original = None
        if not callable(_gadget_original):
            continue
        if getattr(_gadget_original, "_gadget_hook_wrapper", False):
            continue
        try:
            setattr(
                _gadget_module,
                _gadget_attr,
                _gadget_wrap_display_menu(
                    _gadget_original, _gadget_capture_choice
                ),
            )
        except Exception:
            pass


# Запуск при init и уборка имени из store: мод не оставляет своих имён
# в сохранениях игры и не конфликтует с переменными новеллы.
try:
    _gadget_hook_setup()
except Exception:
    pass
try:
    del _gadget_hook_setup
except Exception:
    pass
'''

#: Полный шаблон файла; подставляется в ``render_hook_script``.
_HOOK_SCRIPT_TEMPLATE = (
    _HOOK_HEADER
    + "\ninit 999 python:\n"
    + "__GADGET_BODY__\n"
)


def render_hook_script(token, port):
    """Собирает текст ``.rpy``-мода с указанными токеном и портом.

    Возвращает строку в UTF-8-совместимом виде (без BOM, переводы строк —
    только ``\\n``). Бросает ``ValueError``, если токен пуст или порт вне
    диапазона 1..65535.
    """
    token_text = "" if token is None else str(token)
    if not token_text.strip():
        raise ValueError("Не задан токен Ren'Py-хука.")
    try:
        port_number = int(port)
    except (TypeError, ValueError):
        raise ValueError("Некорректный порт Ren'Py-хука: %r" % (port,))
    if port_number < 1 or port_number > 65535:
        raise ValueError("Порт Ren'Py-хука вне диапазона 1..65535: %r" % (port,))

    # Токен вставляем как JSON-строку с префиксом u: так он безопасен и в
    # Python 2.7 (unicode-литерал), и в Python 3.x; не-ASCII экранируется.
    token_literal = "u" + json.dumps(token_text)
    # Сначала порт, потом токен: если в токене случайно встретится
    # __GADGET_PORT__, он не будет испорчен подстановкой.
    body = _HOOK_PY_BODY.replace("__GADGET_PORT__", str(port_number))
    body = body.replace("__GADGET_TOKEN__", token_literal)
    body = textwrap.dedent(body).strip("\n")
    body = textwrap.indent(body, "    ")
    script = _HOOK_SCRIPT_TEMPLATE.replace("__GADGET_BODY__", body)
    # Гарантируем отсутствие CR и BOM независимо от платформы.
    script = script.replace("\r\n", "\n").replace("\r", "\n")
    if script.startswith("\ufeff"):
        script = script.lstrip("\ufeff")
    return script


# ---------------------------------------------------------------------------
#  Мелкие утилиты (пути, версия, exe, свободный порт)
# ---------------------------------------------------------------------------

def _norm_abs(path):
    """Нормализованный абсолютный путь (без проверки существования)."""
    return os.path.normpath(os.path.abspath(path))


def _clean_path(value):
    """Строка-путь из JSON состояния или пустая строка."""
    if not isinstance(value, str):
        return ""
    text = value.strip().strip('"').strip("'").strip()
    if not text:
        return ""
    try:
        return _norm_abs(os.path.expanduser(text))
    except (OSError, ValueError):
        return ""


def _to_int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _new_token():
    """Новый секретный токен (URL-safe, только ASCII)."""
    return secrets.token_urlsafe(24)


def _pick_free_port():
    """Свободный TCP-порт на 127.0.0.1 (или DEFAULT_PORT, если не вышло)."""
    for _ in range(5):
        sock = None
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.bind(("127.0.0.1", 0))
            return int(sock.getsockname()[1])
        except OSError:
            continue
        finally:
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass
    return DEFAULT_PORT


def _state_path():
    return paths.data_file(STATE_FILENAME)


def _now_iso_utc():
    now = datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0)
    return now.isoformat().replace("+00:00", "Z")


def _read_text_head(path, limit=8192):
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            return f.read(limit)
    except (OSError, ValueError):
        return ""


def _is_our_hook(path):
    """True, если файл существует и содержит маркер нашего мода."""
    if not path or not os.path.isfile(path):
        return False
    return HOOK_MARKER in _read_text_head(path)


def _is_writable_dir(path):
    """Проверяет запись в папку пробным файлом (создаёт и сразу удаляет)."""
    if not path or not os.path.isdir(path):
        return False
    probe = os.path.join(
        path, ".gadget_write_test_%d_%s.tmp" % (os.getpid(), secrets.token_hex(4))
    )
    try:
        with open(probe, "wb") as f:
            f.write(b"ok")
    except OSError:
        return False
    try:
        os.remove(probe)
    except OSError:
        pass
    return True


def _read_renpy_version(root, game_subdir):
    """Версия Ren'Py: renpy/vc_version.py → game/script_version.txt → «неизвестно»."""
    vc_path = os.path.join(root, "renpy", "vc_version.py")
    match = _RENPY_VERSION_RE.search(_read_text_head(vc_path, limit=65536))
    if match:
        value = match.group(1).strip()
        if value:
            return value

    script_version = os.path.join(game_subdir, "script_version.txt")
    text = _read_text_head(script_version, limit=4096)
    if text:
        match = _SCRIPT_VERSION_RE.search(text)
        if match:
            return ".".join(match.groups())
        match = _SCRIPT_VERSION_PLAIN_RE.search(text)
        if match:
            return match.group(1)
    return _UNKNOWN_VERSION


def _exe_score(name, folder_name):
    """Насколько имя exe похоже на имя папки игры (больше — лучше)."""
    stem = os.path.splitext(name)[0]
    folder_key = re.sub(r"[^0-9a-z]+", "", folder_name.lower())
    stem_key = re.sub(r"[^0-9a-z]+", "", stem.lower())
    score = 0
    if stem.lower() == folder_name.lower():
        score += 120
    if stem_key and folder_key:
        if folder_key == stem_key:
            score += 100
        elif folder_key.startswith(stem_key):
            score += 80
        elif stem_key in folder_key:
            score += 40
    return score


def _find_exe(root):
    """Лучший exe в корне игры; пустая строка, если подходящего нет."""
    folder = os.path.basename(os.path.normpath(root))
    try:
        names = os.listdir(root)
    except OSError:
        return ""
    candidates = []
    for name in names:
        lower = name.lower()
        if not lower.endswith(".exe"):
            continue
        if lower in _IGNORED_EXE_NAMES or lower.startswith(_IGNORED_EXE_PREFIXES):
            continue
        full = os.path.join(root, name)
        try:
            if not os.path.isfile(full):
                continue
        except OSError:
            continue
        candidates.append((-_exe_score(name, folder), lower, name))
    if not candidates:
        return ""
    candidates.sort()
    return candidates[0][2]


# ---------------------------------------------------------------------------
#  Определение игры
# ---------------------------------------------------------------------------

def _looks_like_game_root(root):
    """Корень игры: есть game/ и (renpy/ или exe)."""
    if not root or not os.path.isdir(root):
        return False
    if not os.path.isdir(os.path.join(root, "game")):
        return False
    if os.path.isdir(os.path.join(root, "renpy")):
        return True
    return bool(_find_exe(root))


def _looks_like_game_subdir(game_subdir, root):
    """Похожа ли папка на game/ Ren'Py-игры.

    Признаки: имя ``game`` + (рядом renpy/ или exe, либо внутри .rpa/.rpyc,
    либо файлы проекта); любое имя с .rpa/.rpyc; папка с файлами проекта рядом
    с движком/игровым exe. Просто «какая-то подпапка корня игры» (saves/, lib/,
    renpy/) сюда не попадает.
    """
    if not game_subdir or not os.path.isdir(game_subdir):
        return False
    parent_ok = os.path.isdir(os.path.join(root, "renpy")) or bool(_find_exe(root))
    try:
        names = os.listdir(game_subdir)
    except OSError:
        return False
    has_archive = False
    for name in names:
        lower = name.lower()
        if lower.endswith(".rpa") or lower.endswith(".rpyc"):
            has_archive = True
            break
    has_project_file = False
    for marker in ("script_version.txt", "options.rpy", "screens.rpy", "script.rpy"):
        if os.path.isfile(os.path.join(game_subdir, marker)):
            has_project_file = True
            break
    base_name = os.path.basename(os.path.normpath(game_subdir)).lower()
    if base_name == "game":
        return parent_ok or has_archive or has_project_file
    if has_archive:
        return True
    return has_project_file and parent_ok


def _normalize_input_path(path):
    """Приводит пользовательский путь к абсолютному; ошибки — HookInstallError."""
    if path is None:
        raise HookInstallError("Не указан путь к игре Ren'Py.")
    try:
        raw = os.fspath(path)
    except TypeError:
        raise HookInstallError("Некорректный путь к игре Ren'Py: %r" % (path,))
    if isinstance(raw, bytes):
        try:
            raw = raw.decode("utf-8", "replace")
        except Exception:
            raise HookInstallError("Некорректный путь к игре Ren'Py.")
    text = str(raw).strip().strip('"').strip("'").strip()
    if not text:
        raise HookInstallError("Не указан путь к игре Ren'Py.")
    try:
        return _norm_abs(os.path.expanduser(text))
    except (OSError, ValueError) as exc:
        raise HookInstallError("Некорректный путь к игре Ren'Py: %s" % exc)


def detect_renpy_game(path):
    """Определяет Ren'Py-игру по корню, папке game/ или файлу .rpa/.rpyc.

    Возвращает dict с нормализованными абсолютными путями::

        {"game_dir": "...", "game_subdir": "...", "exe_name": "AQUA.exe",
         "renpy_version": "8.5.2.26010301", "hook_installed": False,
         "mod_path": "...\\game\\zz_gadget_of_the_future_hook.rpy",
         "rpyc_path": "...\\game\\zz_gadget_of_the_future_hook.rpyc"}

    ``exe_name`` — лучший exe в корне (пустая строка, если не нашли).
    ``renpy_version`` — из renpy/vc_version.py, иначе из
    game/script_version.txt, иначе «неизвестно». ``hook_installed`` — в
    папке game/ уже лежит наш мод (файл с маркером).

    Бросает ``HookInstallError`` с русским текстом, если это не Ren'Py-игра,
    путь не существует или в папку game/ нельзя писать.
    """
    normalized = _normalize_input_path(path)
    if not os.path.exists(normalized):
        raise HookInstallError("Папка игры не найдена: " + normalized, path=normalized)
    if os.path.isfile(normalized):
        # Передан файл (.rpa/.rpyc/.rpy/.exe) — работаем с его папкой.
        normalized = os.path.dirname(normalized)
    if not os.path.isdir(normalized):
        raise HookInstallError("Папка игры не найдена: " + normalized, path=normalized)

    parent = os.path.dirname(normalized)
    base_name = os.path.basename(normalized).lower()

    # (корень, папка game, это_корень_ли)
    candidates = []
    # 1) пользователь указал папку game/ (или она так называется). Корень
    # игры, у которого случайно завалялся .rpa рядом с game/, сюда не попадёт.
    if base_name == "game" or (
        not _looks_like_game_root(normalized)
        and _looks_like_game_subdir(normalized, parent)
    ):
        candidates.append((parent, normalized, False))
    # 2) пользователь указал корень игры
    candidates.append((normalized, os.path.join(normalized, "game"), True))
    # 3) запасной вариант: папка с другим именем, но с .rpa/.rpyc и renpy/ рядом
    if parent and parent != normalized and _looks_like_game_subdir(normalized, parent):
        candidates.append((parent, normalized, False))

    chosen = None
    for root_candidate, game_candidate, as_root in candidates:
        root_norm = _norm_abs(root_candidate)
        game_norm = _norm_abs(game_candidate)
        if not os.path.isdir(root_norm) or not os.path.isdir(game_norm):
            continue
        if as_root:
            looks_ok = _looks_like_game_root(root_norm) or _looks_like_game_subdir(
                game_norm, root_norm
            )
        else:
            # Для «это папка game/» недостаточно, что родитель — корень игры:
            # иначе saves/, lib/ и renpy/ принимались бы за папку game/.
            looks_ok = _looks_like_game_subdir(game_norm, root_norm)
        if looks_ok:
            chosen = (root_norm, game_norm)
            break

    if chosen is None:
        raise HookInstallError(
            "Это не Ren'Py-игра: %s. Хук поддерживает только Ren'Py 7/8 "
            "(папка игры с game/ и renpy/ или сама game/ с .rpa/.rpyc). "
            "Для Steins;Gate (MAGES.), Unity и других движков используй "
            "авто-OCR области в лаунчере — он работает с любой игрой."
            % normalized,
            path=normalized,
        )

    game_dir, game_subdir = chosen
    if not _is_writable_dir(game_subdir):
        raise HookInstallError(
            "Нет прав на запись в папку game: %s. Запустите переводчик от имени "
            "администратора или выберите другую игру." % game_subdir,
            path=game_subdir,
        )

    mod_path = os.path.join(game_subdir, HOOK_FILENAME)
    rpyc_path = os.path.join(game_subdir, HOOK_RPYC_FILENAME)
    return {
        "game_dir": game_dir,
        "game_subdir": game_subdir,
        "exe_name": _find_exe(game_dir),
        "renpy_version": _read_renpy_version(game_dir, game_subdir),
        "hook_installed": _is_our_hook(mod_path),
        "mod_path": mod_path,
        "rpyc_path": rpyc_path,
    }


# ---------------------------------------------------------------------------
#  Состояние (renpy_hook.json)
# ---------------------------------------------------------------------------

def _normalize_installation(item):
    """Приводит запись установки из JSON к ожидаемому виду (или None)."""
    if not isinstance(item, dict):
        return None
    game_dir = _clean_path(item.get("game_dir"))
    game_subdir = _clean_path(item.get("game_subdir"))
    if not game_dir or not game_subdir:
        return None
    mod_path = _clean_path(item.get("mod_path")) or os.path.join(
        game_subdir, HOOK_FILENAME
    )
    rpyc_path = _clean_path(item.get("rpyc_path")) or os.path.join(
        game_subdir, HOOK_RPYC_FILENAME
    )
    backup_rpy = _clean_path(item.get("backup_rpy")) or None
    backup_rpyc = _clean_path(item.get("backup_rpyc")) or None

    exe_name = item.get("exe_name")
    exe_name = exe_name.strip() if isinstance(exe_name, str) else ""
    renpy_version = item.get("renpy_version")
    if not isinstance(renpy_version, str) or not renpy_version.strip():
        renpy_version = _UNKNOWN_VERSION
    else:
        renpy_version = renpy_version.strip()
    installed_at = item.get("installed_at")
    if not isinstance(installed_at, str):
        installed_at = ""

    return {
        "game_dir": game_dir,
        "game_subdir": game_subdir,
        "exe_name": exe_name,
        "renpy_version": renpy_version,
        "mod_path": mod_path,
        "rpyc_path": rpyc_path,
        "backup_rpy": backup_rpy,
        "backup_rpyc": backup_rpyc,
        "installed_at": installed_at,
    }


def _sanitize_state(raw):
    """Чистит состояние: не падаем на кривых полях, но и не доверяем им."""
    if not isinstance(raw, dict):
        return None
    token = raw.get("token")
    token = token.strip() if isinstance(token, str) else ""
    port = _to_int(raw.get("port"), 0)
    if port < 0 or port > 65535:
        port = 0
    installations = []
    raw_installations = raw.get("installations")
    if isinstance(raw_installations, list):
        for item in raw_installations:
            entry = _normalize_installation(item)
            if entry is not None:
                installations.append(entry)
    return {
        "version": STATE_VERSION,
        "token": token,
        "port": port,
        "installations": installations,
    }


def load_state():
    """Читает состояние из ``<data>/renpy_hook.json``.

    Возвращает dict (``version``, ``token``, ``port``, ``installations``) или
    ``None``, если файла нет или JSON повреждён. Никогда не бросает исключений.
    """
    try:
        path = _state_path()
        with open(path, "r", encoding="utf-8") as f:
            raw = json.load(f)
    except Exception:
        return None
    return _sanitize_state(raw)


def _save_state(state):
    """Атомарно пишет состояние (временный файл + os.replace).

    Бросает ``OSError`` при проблемах записи — вызывающий код превращает его
    в ``HookInstallError``/строку ошибки.
    """
    path = _state_path()
    tmp = path + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
            f.flush()
            try:
                os.fsync(f.fileno())
            except OSError:
                pass
        os.replace(tmp, path)
    except OSError:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass
        raise


def _remove_state_file():
    """Удаляет файл состояния. True, если его больше нет."""
    path = _state_path()
    try:
        os.remove(path)
        return True
    except FileNotFoundError:
        return True
    except OSError:
        return False


def installed_games():
    """Список установок из состояния (``[]``, если состояния нет).

    Каждый элемент — dict с ключами ``game_dir``, ``game_subdir``, ``exe_name``,
    ``renpy_version``, ``mod_path``, ``rpyc_path``, ``backup_rpy``,
    ``backup_rpyc``, ``installed_at``. Возвращаются копии; исключений не бывает.
    """
    try:
        state = load_state()
    except Exception:
        return []
    if not isinstance(state, dict):
        return []
    items = state.get("installations")
    if not isinstance(items, list):
        return []
    return [dict(item) for item in items if isinstance(item, dict)]


def _same_path(a, b):
    if not a or not b:
        return False
    return os.path.normcase(os.path.normpath(a)) == os.path.normcase(
        os.path.normpath(b)
    )


def _find_installation(installations, info):
    """Находит запись об установке той же игры, что и ``info`` из detect."""
    for entry in installations:
        if not isinstance(entry, dict):
            continue
        if _same_path(entry.get("game_subdir"), info.get("game_subdir")):
            return entry
        if _same_path(entry.get("game_dir"), info.get("game_dir")):
            return entry
    return None


def _path_variants(path):
    """Варианты нормализованных путей для поиска установки по вводу пользователя."""
    normalized = _normalize_input_path(path)
    variants = {os.path.normcase(os.path.normpath(normalized))}
    base = os.path.basename(normalized).lower()
    if base == "game":
        parent = os.path.dirname(normalized)
        if parent:
            variants.add(os.path.normcase(os.path.normpath(parent)))
    try:
        is_file = os.path.isfile(normalized)
    except OSError:
        is_file = False
    if is_file or base.endswith((".rpa", ".rpyc", ".rpy", ".exe")):
        directory = os.path.dirname(normalized)
        if directory:
            variants.add(os.path.normcase(os.path.normpath(directory)))
            if os.path.basename(directory).lower() == "game":
                grand = os.path.dirname(directory)
                if grand:
                    variants.add(os.path.normcase(os.path.normpath(grand)))
    return variants


def _find_installation_by_path(installations, path):
    """Ищет установку по пути, который ввёл пользователь (корень/game/файл)."""
    variants = _path_variants(path)
    for entry in installations:
        if not isinstance(entry, dict):
            continue
        keys = []
        for field in ("game_dir", "game_subdir", "mod_path", "rpyc_path"):
            value = entry.get(field)
            if isinstance(value, str) and value:
                keys.append(os.path.normcase(os.path.normpath(value)))
        if any(key in variants for key in keys):
            return entry
        # Пользователь мог указать папку/файл внутри game/ (например, saves/).
        game_subdir = entry.get("game_subdir")
        if isinstance(game_subdir, str) and game_subdir:
            prefix = os.path.normcase(os.path.normpath(game_subdir)) + os.sep
            for variant in variants:
                if variant.startswith(prefix):
                    return entry
        # Пользователь указал корень, а в состоянии записан только game/.
        game_dir = entry.get("game_dir")
        if isinstance(game_dir, str) and game_dir:
            prefix = os.path.normcase(os.path.normpath(game_dir)) + os.sep
            for variant in variants:
                if variant.startswith(prefix):
                    return entry
    return None


# ---------------------------------------------------------------------------
#  Резервные копии и атомарная запись
# ---------------------------------------------------------------------------

def _make_backup_dir():
    """Создаёт уникальную папку ``<data>/hook-backups/<timestamp>/``."""
    base = os.path.join(paths.data_dir(), BACKUP_DIRNAME)
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%d-%H%M%S")
    candidate = os.path.join(base, stamp)
    suffix = 1
    while os.path.exists(candidate):
        candidate = os.path.join(base, "%s-%d" % (stamp, suffix))
        suffix += 1
    try:
        os.makedirs(candidate, exist_ok=True)
    except OSError as exc:
        raise HookInstallError(
            "Не удалось создать папку для резервных копий: %s: %s" % (candidate, exc),
            path=candidate,
        )
    return candidate


def _backup_file(src, backup_dir):
    """Копирует файл в папку бэкапа и возвращает путь к копии."""
    dst = os.path.join(backup_dir, os.path.basename(src))
    try:
        shutil.copy2(src, dst)
    except (OSError, shutil.Error) as exc:
        raise HookInstallError(
            "Не удалось сохранить резервную копию %s: %s" % (src, exc), path=src
        )
    return dst


def _write_text_atomic(path, text):
    """Пишет UTF-8 без BOM с ``\\n`` через временный файл и os.replace."""
    tmp = path + ".gadget_tmp"
    try:
        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
            f.flush()
            try:
                os.fsync(f.fileno())
            except OSError:
                pass
        os.replace(tmp, path)
    except OSError:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass
        raise


def _write_bytes_atomic(path, data):
    tmp = path + ".gadget_tmp"
    try:
        with open(tmp, "wb") as f:
            f.write(data)
            f.flush()
            try:
                os.fsync(f.fileno())
            except OSError:
                pass
        os.replace(tmp, path)
    except OSError:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass
        raise


def _read_file_bytes(path, limit=8 * 1024 * 1024):
    """Читает файл целиком (для отката); None, если не вышло или он огромный."""
    try:
        if not os.path.isfile(path):
            return None
        if os.path.getsize(path) > limit:
            return None
        with open(path, "rb") as f:
            return f.read()
    except OSError:
        return None


def _restore_after_failed_install(
    mod_path, rpyc_path, old_rpy, old_rpyc, had_rpy, had_rpyc, backup_rpy, backup_rpyc
):
    """Возвращает файлы игры в исходное состояние после сбоя установки."""
    def _restore(path, old_bytes, had_file, backup_path):
        try:
            if not had_file:
                if os.path.isfile(path):
                    os.remove(path)
                return
            if old_bytes is not None:
                try:
                    _write_bytes_atomic(path, old_bytes)
                    return
                except OSError:
                    pass
            if backup_path and os.path.isfile(backup_path):
                try:
                    shutil.copy2(backup_path, path)
                except (OSError, shutil.Error):
                    pass
        except (OSError, shutil.Error):
            pass

    _restore(mod_path, old_rpy, had_rpy, backup_rpy)
    _restore(rpyc_path, old_rpyc, had_rpyc, backup_rpyc)


# ---------------------------------------------------------------------------
#  Установка
# ---------------------------------------------------------------------------

def install_hook(game_path):
    """Устанавливает (или переустанавливает) мод в Ren'Py-игру.

    ``game_path`` — корень игры, папка ``game/`` или путь к файлу
    ``.rpa``/``.rpyc``/``.exe``.

    Возвращает **полное состояние** после установки::

        {"version": 1, "token": "...", "port": 47823,
         "installations": [ {...}, ... ]}

    (то же, что лежит в ``<data>/renpy_hook.json``; список установок —
    ``result["installations"]``).

    Поведение:
      * токен и порт берутся из существующего состояния (общие для всех игр);
        если состояния нет — генерируются новые;
      * чужой файл с именем мода (без ``HOOK_MARKER``) и его ``.rpyc``
        сохраняются в ``<data>/hook-backups/<timestamp>/`` и записываются в
        ``backup_rpy``/``backup_rpyc``; при переустановке нашего мода старые
        поля бэкапов сохраняются;
      * устаревший ``<mod>.rpyc`` удаляется, чтобы Ren'Py перекомпилировал мод;
      * запись о той же игре заменяется, другие игры остаются;
      * состояние пишется атомарно.

    Бросает ``HookInstallError`` при проблемах с путём/правами/записью. Если
    запись не удалась, файлы игры и состояние откатываются к исходным.
    """
    info = detect_renpy_game(game_path)
    mod_path = info["mod_path"]
    rpyc_path = info["rpyc_path"]

    state = load_state()
    installations = list(state.get("installations") or []) if state else []
    prev = _find_installation(installations, info)

    old_token = state.get("token", "") if state else ""
    old_port = _to_int(state.get("port", 0), 0) if state else 0
    token = old_token or _new_token()
    port = old_port if 1 <= old_port <= 65535 else _pick_free_port()

    rpy_exists = os.path.isfile(mod_path)
    rpyc_exists = os.path.isfile(rpyc_path)
    rpy_ours = rpy_exists and _is_our_hook(mod_path)

    # --- резервные копии чужих файлов -------------------------------------
    backup_rpy = prev.get("backup_rpy") if prev else None
    backup_rpyc = prev.get("backup_rpyc") if prev else None
    backup_dir = None
    if rpy_exists and not rpy_ours:
        # Чужой файл с нашим именем: сохраняем его и (если есть) его .rpyc.
        backup_dir = _make_backup_dir()
        backup_rpy = _backup_file(mod_path, backup_dir)
        backup_rpyc = _backup_file(rpyc_path, backup_dir) if rpyc_exists else None
    elif not rpy_exists and rpyc_exists and prev is None:
        # Осиротевший .rpyc без .rpy и без записи в состоянии — тоже сохраняем.
        backup_dir = _make_backup_dir()
        backup_rpy = None
        backup_rpyc = _backup_file(rpyc_path, backup_dir)
    # Если наш .rpy уже на месте (переустановка/обновление) — не трогаем
    # исходные backup-поля: они указывают на настоящий чужой файл.

    script = render_hook_script(token, port)

    old_rpy_bytes = _read_file_bytes(mod_path) if rpy_exists else None
    old_rpyc_bytes = _read_file_bytes(rpyc_path) if rpyc_exists else None

    entry = {
        "game_dir": info["game_dir"],
        "game_subdir": info["game_subdir"],
        "exe_name": info["exe_name"],
        "renpy_version": info["renpy_version"],
        "mod_path": mod_path,
        "rpyc_path": rpyc_path,
        "backup_rpy": backup_rpy,
        "backup_rpyc": backup_rpyc,
        "installed_at": _now_iso_utc(),
    }

    try:
        try:
            _write_text_atomic(mod_path, script)
        except OSError as exc:
            raise HookInstallError(
                "Не удалось записать мод в папку игры: %s: %s" % (mod_path, exc),
                path=mod_path,
            )
        if rpyc_exists:
            try:
                os.remove(rpyc_path)
            except OSError as exc:
                raise HookInstallError(
                    "Не удалось удалить устаревший файл %s: %s" % (rpyc_path, exc),
                    path=rpyc_path,
                )

        new_installations = []
        replaced = False
        for item in installations:
            if _same_path(item.get("game_subdir"), info["game_subdir"]) or _same_path(
                item.get("game_dir"), info["game_dir"]
            ):
                if not replaced:
                    new_installations.append(entry)
                    replaced = True
            else:
                new_installations.append(item)
        if not replaced:
            new_installations.append(entry)

        new_state = {
            "version": STATE_VERSION,
            "token": token,
            "port": port,
            "installations": new_installations,
        }
        try:
            _save_state(new_state)
        except OSError as exc:
            raise HookInstallError(
                "Не удалось сохранить состояние Ren'Py-хука: %s" % exc,
                path=_state_path(),
            )
    except Exception:
        _restore_after_failed_install(
            mod_path,
            rpyc_path,
            old_rpy_bytes,
            old_rpyc_bytes,
            rpy_exists,
            rpyc_exists,
            backup_rpy,
            backup_rpyc,
        )
        raise

    # Токен/порт сменились (например, состояние было повреждено) — обновляем
    # моды остальных установленных игр, чтобы они продолжили работать.
    if old_token != token or old_port != port:
        _refresh_other_installations(new_installations, info, script)

    log.info(
        "Ren'Py-хук установлен: %s (exe=%s, Ren'Py %s, порт %s).",
        info["game_dir"],
        info["exe_name"] or "?",
        info["renpy_version"],
        port,
    )
    return new_state


def _refresh_other_installations(installations, current_info, script):
    """Перезаписывает мод у остальных установок (после смены токена/порта)."""
    for item in installations:
        if _same_path(item.get("game_subdir"), current_info.get("game_subdir")):
            continue
        path = item.get("mod_path")
        if not path or not _is_our_hook(path):
            continue
        try:
            _write_text_atomic(path, script)
            log.info("Ren'Py-хук обновлён в другой игре: %s", item.get("game_dir"))
        except OSError as exc:
            log.warning(
                "Не удалось обновить Ren'Py-хук в %s: %s", item.get("game_dir"), exc
            )


# ---------------------------------------------------------------------------
#  Удаление
# ---------------------------------------------------------------------------

def _summary(removed, restored, errors, state):
    return {
        "removed": removed,
        "restored": restored,
        "errors": errors,
        "state": state,
    }


def uninstall_hook(game_path=None):
    """Удаляет мод из одной игры (``game_path``) или из всех (``None``).

    Возвращает сводку::

        {"removed": [пути удалённых файлов],
         "restored": [пути восстановленных из бэкапа файлов],
         "errors": [русские сообщения],
         "state": новое состояние или None, если установок не осталось}

    Правила безопасности:
      * удаляются только файлы с именами ``zz_gadget_of_the_future_hook.rpy``
        и ``.rpyc`` строго внутри записанной ``game_subdir``;
      * ``.rpy`` удаляется только если содержит ``HOOK_MARKER``; если маркера
        нет — файл не трогаем, пишем ошибку, запись остаётся в состоянии;
      * если папки игры уже нет — пишем ошибку и всё равно убираем запись;
      * после удаления восстанавливаются бэкапы ``backup_rpy``/``backup_rpyc``
        (``.rpyc`` — только если бэкап есть);
      * когда установок не остаётся, файл состояния удаляется.

    Для отсутствующих файлов/папок не бросает исключений — всё попадает в
    ``errors``.
    """
    removed = []
    restored = []
    errors = []

    state = load_state()
    installations = list(state.get("installations") or []) if state else []

    if not installations:
        if game_path is None:
            if state is not None:
                if not _remove_state_file():
                    errors.append(
                        "Не удалось удалить файл состояния: " + _state_path()
                    )
                else:
                    state = None
            errors.append("Установки Ren'Py-хука не найдены — удалять нечего.")
        else:
            errors.append("Установка Ren'Py-хука для указанной игры не найдена.")
        return _summary(removed, restored, errors, state)

    if game_path is None:
        targets = list(installations)
    else:
        try:
            entry = _find_installation_by_path(installations, game_path)
        except HookInstallError as exc:
            errors.append(str(exc))
            return _summary(removed, restored, errors, state)
        if entry is None:
            errors.append(
                "Установка Ren'Py-хука для указанной игры не найдена: %s"
                % (_normalize_input_path(game_path),)
            )
            return _summary(removed, restored, errors, state)
        targets = [entry]

    dropped = []
    for entry in targets:
        game_subdir = _clean_path(entry.get("game_subdir"))
        if not game_subdir:
            errors.append(
                "Пропущена некорректная запись установки (нет game_subdir): %r"
                % (entry,)
            )
            continue
        # Пути строим только от записанной game_subdir и только с нашими
        # именами — так исключаем удаление чужих файлов из подделанного JSON.
        mod_path = os.path.join(game_subdir, HOOK_FILENAME)
        rpyc_path = os.path.join(game_subdir, HOOK_RPYC_FILENAME)
        if (
            os.path.basename(mod_path) != HOOK_FILENAME
            or os.path.basename(rpyc_path) != HOOK_RPYC_FILENAME
            or not _same_path(os.path.dirname(mod_path), game_subdir)
        ):
            errors.append(
                "Пропущена некорректная запись установки: %r" % (entry,)
            )
            continue

        if not os.path.isdir(game_subdir):
            errors.append(
                "Папка игры не найдена: %s. Запись об установке удалена."
                % game_subdir
            )
            dropped.append(entry)
            continue

        rpy_exists = os.path.isfile(mod_path)
        rpyc_exists = os.path.isfile(rpyc_path)
        delete_ok = True

        if rpy_exists:
            if not _is_our_hook(mod_path):
                errors.append(
                    "Файл %s не содержит маркера хука — не удалён. Удалите его "
                    "вручную, если это не нужно игре." % mod_path
                )
                delete_ok = False
            else:
                try:
                    os.remove(mod_path)
                    removed.append(mod_path)
                except OSError as exc:
                    errors.append(
                        "Не удалось удалить %s: %s" % (mod_path, exc)
                    )
                    delete_ok = False

        if delete_ok and rpyc_exists:
            # .rpyc — производный файл Ren'Py; удаляем, только когда .rpy наш
            # либо его уже нет (тогда это осиротевший кэш нашей установки).
            try:
                os.remove(rpyc_path)
                removed.append(rpyc_path)
            except OSError as exc:
                errors.append("Не удалось удалить %s: %s" % (rpyc_path, exc))
                delete_ok = False

        if not delete_ok:
            # Оставляем запись: пользователь сможет повторить удаление.
            continue

        # Наши файлы удалены — установка состоялась; восстанавливаем бэкапы.
        backup_rpy = _clean_path(entry.get("backup_rpy"))
        backup_rpyc = _clean_path(entry.get("backup_rpyc"))
        if backup_rpy:
            if os.path.isfile(backup_rpy):
                try:
                    shutil.copy2(backup_rpy, mod_path)
                    restored.append(mod_path)
                except (OSError, shutil.Error) as exc:
                    errors.append(
                        "Не удалось восстановить %s из резервной копии %s: %s"
                        % (mod_path, backup_rpy, exc)
                    )
            else:
                errors.append(
                    "Резервная копия не найдена: %s (файл %s не восстановлен)."
                    % (backup_rpy, mod_path)
                )
        if backup_rpyc:
            if os.path.isfile(backup_rpyc):
                try:
                    shutil.copy2(backup_rpyc, rpyc_path)
                    restored.append(rpyc_path)
                except (OSError, shutil.Error) as exc:
                    errors.append(
                        "Не удалось восстановить %s из резервной копии %s: %s"
                        % (rpyc_path, backup_rpyc, exc)
                    )
            else:
                errors.append(
                    "Резервная копия не найдена: %s (файл %s не восстановлен)."
                    % (backup_rpyc, rpyc_path)
                )

        dropped.append(entry)

    dropped_ids = {id(item) for item in dropped}
    remaining = [item for item in installations if id(item) not in dropped_ids]

    if not remaining:
        if _remove_state_file():
            state = None
        else:
            state = {
                "version": STATE_VERSION,
                "token": (state or {}).get("token", ""),
                "port": (state or {}).get("port", 0),
                "installations": [],
            }
            errors.append(
                "Не удалось удалить файл состояния Ren'Py-хука: %s"
                % _state_path()
            )
    elif dropped:
        new_state = {
            "version": STATE_VERSION,
            "token": (state or {}).get("token", ""),
            "port": (state or {}).get("port", 0),
            "installations": remaining,
        }
        try:
            _save_state(new_state)
            state = new_state
        except OSError as exc:
            errors.append(
                "Не удалось сохранить состояние Ren'Py-хука: %s" % exc
            )
            state = new_state

    if dropped:
        log.info(
            "Ren'Py-хук удалён: игр обработано %d, файлов удалено %d, "
            "восстановлено %d, ошибок %d.",
            len(dropped),
            len(removed),
            len(restored),
            len(errors),
        )
    for message in errors:
        log.warning("Ren'Py-хук: %s", message)
    return _summary(removed, restored, errors, state)
