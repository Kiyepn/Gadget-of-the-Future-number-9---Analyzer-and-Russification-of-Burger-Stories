# brain/launcher_shortcuts.py
"""Ярлык лаунчера «Гаджет Будущего» на рабочем столе (Windows).

Вынесено из gui_launcher.py: экранирование для PowerShell, определение пути
рабочего стола (с учётом OneDrive), создание .lnk через WScript.Shell и путь
самого ярлыка. Модуль не импортирует Tk и CustomTkinter.
"""

import os
import subprocess
import sys
import tempfile

from brain.paths import app_root

#: Имя файла ярлыка на рабочем столе.
SHORTCUT_FILENAME = "Гаджет Будущего.lnk"


def _ps_quote(value):
    """Экранирует строку для одинарных кавычек PowerShell."""
    return str(value).replace("'", "''")


def desktop_dir():
    """Путь к рабочему столу (учитывает перенос папки в OneDrive)."""
    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes

            class _GUID(ctypes.Structure):
                _fields_ = [
                    ("Data1", wintypes.DWORD),
                    ("Data2", wintypes.WORD),
                    ("Data3", wintypes.WORD),
                    ("Data4", ctypes.c_ubyte * 8),
                ]

            folder_id = _GUID(
                0xB4BFCC3A, 0xDB2C, 0x424C,
                (ctypes.c_ubyte * 8)(0xB0, 0x29, 0x7F, 0xE9, 0x9A, 0x87, 0xC6, 0x41),
            )
            path_ptr = ctypes.c_wchar_p()
            shell32 = ctypes.windll.shell32
            shell32.SHGetKnownFolderPath.restype = ctypes.c_long
            hr = shell32.SHGetKnownFolderPath(
                ctypes.byref(folder_id), 0, None, ctypes.byref(path_ptr)
            )
            if hr == 0 and path_ptr.value:
                path = str(path_ptr.value)
                ctypes.windll.ole32.CoTaskMemFree(path_ptr)
                return path
        except Exception:
            pass
    return os.path.join(os.environ.get("USERPROFILE", ""), "Desktop")


def shortcut_path(desktop=None):
    """Путь ярлыка на рабочем столе: ``<рабочий стол>\\Гаджет Будущего.lnk``.

    ``desktop`` можно передать строкой или функцией, возвращающей путь. Это
    нужно gui_launcher: так подмена launcher.desktop_dir в тестах по-прежнему
    влияет на путь ярлыка.
    """
    if desktop is None:
        base = desktop_dir()
    elif callable(desktop):
        base = desktop()
    else:
        base = desktop
    return os.path.join(base, SHORTCUT_FILENAME)


def create_shortcut(lnk_path):
    """Создаёт .lnk на рабочем столе средствами WScript.Shell.

    Возвращает путь к ярлыку или None при ошибке. Цель — собранный .exe, а в
    dev-режиме — pythonw.exe + gui_launcher.py, чтобы ярлык тоже работал.
    """
    if os.name != "nt":
        return None

    if getattr(sys, "frozen", False):
        target = sys.executable
        arguments = ""
        icon = sys.executable
    else:
        pythonw = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
        target = pythonw if os.path.exists(pythonw) else sys.executable
        arguments = f'"{os.path.join(app_root(), "gui_launcher.py")}"'
        icon = target

    script = (
        "$ErrorActionPreference = 'Stop'\n"
        "$ws = New-Object -ComObject WScript.Shell\n"
        f"$sc = $ws.CreateShortcut('{_ps_quote(lnk_path)}')\n"
        f"$sc.TargetPath = '{_ps_quote(target)}'\n"
        f"$sc.Arguments = '{_ps_quote(arguments)}'\n"
        f"$sc.WorkingDirectory = '{_ps_quote(app_root())}'\n"
        f"$sc.IconLocation = '{_ps_quote(icon)}'\n"
        "$sc.Description = 'Гаджет Будущего - переводчик визуальных новелл'\n"
        "$sc.Save()\n"
    )

    handle, script_path = tempfile.mkstemp(prefix="gadget_lnk_", suffix=".ps1")
    try:
        with os.fdopen(handle, "w", encoding="utf-8-sig") as stream:
            stream.write(script)
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        result = subprocess.run(
            [
                "powershell.exe", "-NoProfile", "-NonInteractive",
                "-ExecutionPolicy", "Bypass", "-File", script_path,
            ],
            capture_output=True, text=True, timeout=60, creationflags=flags,
        )
        if result.returncode != 0 or not os.path.exists(lnk_path):
            return None
        return lnk_path
    except Exception:
        return None
    finally:
        try:
            os.remove(script_path)
        except OSError:
            pass
