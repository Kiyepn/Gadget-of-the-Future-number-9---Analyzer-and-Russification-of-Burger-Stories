# gui_launcher.py
"""Графический лаунчер «Гаджет Будущего» v1.7.0.

Что изменилось в v1.7.0 (режим захвата текста):

* **Карточка «Захват текста».** Пользователь выбирает, как переводчик получает
  текст: «Хуки (рекомендовано)» — Ren'Py-мод, буфер обмена и авто-OCR области
  подхватывают реплики сами, или классический «Win+Shift+S». В режиме хуков
  Win+Shift+S остаётся запасным вариантом.
* **Ren'Py-хук из лаунчера.** Кнопки «Установить в игру…» и «Удалить хук»:
  мод ставится в папку game/ выбранной игры с резервной копией исходных
  файлов; при удалении файлы игры восстанавливаются из бэкапа.
* **Буфер обмена.** Явное включение захвата (в Ren'Py — Shift+C) с защитой по
  процессу игры: текст из других приложений игнорируется.
* **Авто-OCR области экрана.** Кнопка «Выбрать область…» запускает отдельный
  процесс ``main.py --select-region``; выбранная область сохраняется в
  настройках и используется переводчиком в режиме хуков.
* **Статус запуска** зависит от выбранного режима (см. launch_status_text).

Что было раньше (v1.5.1):

* **Проверка Ollama.** При старте и при выборе «Ollama (локально)» лаунчер
  проверяет CLI (`shutil.which`) и сервис (`http://127.0.0.1:11434`). Если
  Ollama нет — вместо строки в журнале показывается баннер с кнопкой «Скачать
  Ollama», которая открывает https://ollama.com/download/windows.
* **Загрузка модели с прогрессом.** Вместо скрытого `ollama pull` — потоковая
  загрузка через `POST /api/pull` (NDJSON): полоска прогресса, проценты, объём
  в ГБ и консоль со стадиями («pulling manifest», «verifying sha256 digest»…).
  Есть отмена. Если API недоступен, используется CLI с определением прогресса
  по `ollama list`.
* **Ярлык на рабочем столе** создаётся при первом запуске собранного .exe
  (настройка «Создавать ярлык на рабочем столе» + кнопка «Создать ярлык»).
* **Оформление лаунчера**: темы (фиолетовая/синяя/зелёная/оранжевая/багровая/
  моно) применяются ко всему окну, а не только к карточке перевода.

Что было раньше (v1.4.2):

* Переводчик больше не печатает перевод в консоль: он показывает его в
  оверлее поверх игры (brain/overlay.py), а лаунчер показывает живой лог.
* Лаунчер не запрашивает права администратора: иначе UIPI делал оверлей
  невидимым поверх обычных окон.
"""

import json
import logging
import os
import queue
import shutil
import subprocess
import sys
import threading
import time
import webbrowser
from collections import deque

import requests

# Гарантируем, что корень проекта в sys.path (нужно для импорта пакета brain).
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

# Собранный .exe — это лаунчер. Чтобы флаги переводчика работали и в нём,
# передаём их main.py: --run-translator (запуск переводчика), --overlay-test
# (проверка оверлея), --no-overlay и --select-region (выбор области авто-OCR).
_DELEGATED_FLAGS = (
    "--run-translator", "--overlay-test", "--no-overlay", "--select-region",
)
if any(flag in sys.argv for flag in _DELEGATED_FLAGS):
    import main  # noqa: E402

    sys.exit(main.main(sys.argv[1:]))

try:
    import customtkinter as ctk
except ImportError:
    sys.stderr.write(
        "Не установлен CustomTkinter.\n"
        "Установите его командой:  pip install customtkinter\n"
    )
    sys.exit(1)

from brain.logging_setup import log_file_path, setup_logging
from brain.paths import app_root, data_file, data_location_hint
from brain.settings import LAUNCHER_THEMES, load_settings, save_settings
from brain.version import __version__

ctk.set_appearance_mode("dark")
ctk.set_default_color_theme("dark-blue")

# --- Ollama ---
OLLAMA_HOST = "http://127.0.0.1:11434"
OLLAMA_DOWNLOAD_URL = "https://ollama.com/download/windows"
OLLAMA_PING_TIMEOUT = 1.5
OLLAMA_MODEL_TIMEOUT = 2.5

# --- Палитры лаунчера -------------------------------------------------------
# Тема меняет оформление самого лаунчера (фон, карточки, акцент), а не только
# карточки перевода. Значения подставляются в модульные глобалы ниже, поэтому
# после смены темы интерфейс пересобирается (см. _rebuild_ui).
THEMES = {
    "violet": {
        "bg": "#12121a", "card": "#1c1c28", "border": "#2a2a3a",
        "text": "#e6e6ef", "muted": "#8a8aa0",
        "accent": "#7c3aed", "accent_hover": "#8f52ff",
    },
    "blue": {
        "bg": "#0e1621", "card": "#16222f", "border": "#233648",
        "text": "#e4eef7", "muted": "#8aa0b4",
        "accent": "#2563eb", "accent_hover": "#3b82f6",
    },
    "green": {
        "bg": "#0f1714", "card": "#17251f", "border": "#264034",
        "text": "#e4f2ea", "muted": "#8cb09c",
        "accent": "#16a34a", "accent_hover": "#22c55e",
    },
    "orange": {
        "bg": "#1a1410", "card": "#251b14", "border": "#3d2b1e",
        "text": "#f5e9dd", "muted": "#b39a83",
        "accent": "#ea580c", "accent_hover": "#f97316",
    },
    "crimson": {
        "bg": "#1a1013", "card": "#251519", "border": "#3d2229",
        "text": "#f7e4e8", "muted": "#b4878f",
        "accent": "#dc2626", "accent_hover": "#ef4444",
    },
    "mono": {
        "bg": "#101012", "card": "#1a1a1d", "border": "#2c2c31",
        "text": "#e8e8ea", "muted": "#9a9aa2",
        "accent": "#6b7280", "accent_hover": "#9ca3af",
    },
}

THEME_LABELS = {
    "Фиолетовая": "violet",
    "Синяя": "blue",
    "Зелёная": "green",
    "Оранжевая": "orange",
    "Багровая": "crimson",
    "Монохромная": "mono",
}
THEME_KEYS = {v: k for k, v in THEME_LABELS.items()}

# Значения по умолчанию; apply_theme() перезаписывает их при старте и при
# смене темы, а интерфейс строится уже с новыми цветами.
BG = THEMES["violet"]["bg"]
CARD = THEMES["violet"]["card"]
CARD_BORDER = THEMES["violet"]["border"]
TEXT = THEMES["violet"]["text"]
MUTED = THEMES["violet"]["muted"]
ACCENT = THEMES["violet"]["accent"]
ACCENT_HOVER = THEMES["violet"]["accent_hover"]

SUCCESS = "#4ade80"
ERROR = "#f87171"
WARN = "#fbbf24"


def apply_theme(name):
    """Применяет палитру лаунчера. Возвращает фактическое имя темы."""
    global BG, CARD, CARD_BORDER, TEXT, MUTED, ACCENT, ACCENT_HOVER
    name = (name or "violet").lower()
    if name not in THEMES:
        name = "violet"
    theme = THEMES[name]
    BG = theme["bg"]
    CARD = theme["card"]
    CARD_BORDER = theme["border"]
    TEXT = theme["text"]
    MUTED = theme["muted"]
    ACCENT = theme["accent"]
    ACCENT_HOVER = theme["accent_hover"]
    return name


def normalize_model_name(name):
    """«translategemma:4b» -> («translategemma», «4b»); без тега — «latest»."""
    raw = (name or "").strip().lower()
    if not raw:
        return "", ""
    if ":" in raw:
        base, tag = raw.rsplit(":", 1)
        return base, (tag or "latest")
    return raw, "latest"


def model_names_match(left, right):
    """Сравнивает имена моделей Ollama с учётом неявного тега «latest»."""
    return normalize_model_name(left) == normalize_model_name(right)


def format_bytes(value):
    """Человекочитаемый объём для прогресса загрузки."""
    try:
        value = float(value)
    except (TypeError, ValueError):
        return "?"
    if value >= 1024 ** 3:
        return f"{value / 1024 ** 3:.2f} ГБ"
    if value >= 1024 ** 2:
        return f"{value / 1024 ** 2:.0f} МБ"
    if value >= 1024:
        return f"{value / 1024:.0f} КБ"
    return f"{int(value)} Б"


def format_speed(value):
    """Скорость загрузки: «12.3 МБ/с», «800 КБ/с»."""
    try:
        value = float(value)
    except (TypeError, ValueError):
        return "?"
    if value <= 0:
        return "0 КБ/с"
    if value >= 1024 ** 3:
        return f"{value / 1024 ** 3:.2f} ГБ/с"
    if value >= 1024 ** 2:
        return f"{value / 1024 ** 2:.1f} МБ/с"
    return f"{value / 1024:.0f} КБ/с"


def format_duration(seconds):
    """Сколько осталось: «~15 с», «~4 мин», «~1 ч 5 мин»."""
    try:
        seconds = int(round(float(seconds)))
    except (TypeError, ValueError):
        return "?"
    if seconds < 1:
        return "меньше секунды"
    if seconds < 60:
        return f"~{seconds} с"
    minutes, sec = divmod(seconds, 60)
    if minutes < 60:
        return f"~{minutes} мин {sec:02d} с" if sec else f"~{minutes} мин"
    hours, minutes = divmod(minutes, 60)
    return f"~{hours} ч {minutes:02d} мин"


class DownloadTracker:
    """Общий прогресс, скорость и ETA загрузки модели по событиям /api/pull.

    Ollama присылает прогресс по слоям: у каждого свой ``digest``, ``completed``
    и ``total``. Поэтому «общий процент» считается как сумма по всем слоям, а
    скорость — по скользящему окну последних секунд (мгновенная скорость скачет
    на старте каждого слоя).
    """

    WINDOW_SECONDS = 8.0

    def __init__(self):
        self.layers = {}        # digest -> [completed, total]
        self.samples = deque()  # (monotonic_ts, completed_bytes)
        self.started_at = None

    def update(self, digest=None, completed=None, total=None, now=None):
        now = time.monotonic() if now is None else float(now)
        if self.started_at is None:
            self.started_at = now

        if digest:
            entry = self.layers.setdefault(str(digest), [0, 0])
            if total:
                entry[1] = max(entry[1], int(total))
            if completed is not None:
                entry[0] = max(entry[0], int(completed))

        total_all = sum(size for _done, size in self.layers.values())
        done_all = sum(min(done, size) for done, size in self.layers.values())

        if total_all:
            if not self.samples or done_all != self.samples[-1][1]:
                self.samples.append((now, done_all))
            while (
                len(self.samples) > 1
                and now - self.samples[0][0] > self.WINDOW_SECONDS
            ):
                self.samples.popleft()

        speed = 0.0
        if len(self.samples) >= 2:
            first_ts, first_done = self.samples[0]
            last_ts, last_done = self.samples[-1]
            span = last_ts - first_ts
            if span >= 0.5:
                speed = max(0.0, (last_done - first_done) / span)

        fraction = (done_all / total_all) if total_all else None
        remaining = max(0, total_all - done_all) if total_all else None
        eta = (remaining / speed) if (remaining is not None and speed > 0) else None
        return {
            "completed": done_all or None,
            "total": total_all or None,
            "fraction": fraction,
            "speed": speed,
            "remaining": remaining,
            "eta": eta,
        }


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

    import tempfile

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


PROVIDER_LABELS = {
    "Ollama (локально)": "ollama",
    "DeepSeek (облако)": "deepseek",
}
PROVIDER_KEYS = {v: k for k, v in PROVIDER_LABELS.items()}

# Доступные модели Ollama. Один список-источник правды: из него строятся
# подписи для выпадающего меню, проверка «модель из списка» и подсказка о типе.
#
# kind: "переводчик" — специализированная модель перевода (translategemma);
#       "универсальная" — общая модель (qwen2.5 и подобные): может быть живее
#       в разговоре, но хуже держит формат и род (проверено на qwen2.5:3b).
# size — примерный объём памяти, нужный модели (не размер загрузки).
OLLAMA_MODEL_CATALOG = (
    {"model": "qwen2.5:3b", "tier": "Лёгкая", "size": "4 ГБ", "kind": "универсальная"},
    {"model": "translategemma:4b", "tier": "Баланс", "size": "6–8 ГБ", "kind": "переводчик"},
    {"model": "translategemma:12b", "tier": "Мощная", "size": "12 ГБ", "kind": "переводчик"},
    {
        "model": "translategemma:12b-it-q8_0",
        "tier": "Максимум",
        "size": "16 ГБ",
        "kind": "переводчик",
    },
)

#: Модель по умолчанию, если в настройках лежит что-то неизвестное.
DEFAULT_OLLAMA_MODEL = "translategemma:4b"


def _ollama_model_label(item):
    """Подпись пункта меню: «translategemma:4b (Баланс / 6–8 ГБ)»."""
    return f"{item['model']} ({item['tier']} / {item['size']})"


# Имя модели -> подпись для выпадающего списка (порядок каталога сохраняется).
OLLAMA_MODELS = {
    item["model"]: _ollama_model_label(item) for item in OLLAMA_MODEL_CATALOG
}
OLLAMA_MODEL_LABELS = [OLLAMA_MODELS[item["model"]] for item in OLLAMA_MODEL_CATALOG]
MODEL_BY_LABEL = {label: model for model, label in OLLAMA_MODELS.items()}
#: Тип модели («переводчик» / «универсальная») — для подсказки в интерфейсе.
OLLAMA_MODEL_KINDS = {
    item["model"]: item["kind"] for item in OLLAMA_MODEL_CATALOG
}

POSITION_LABELS = {
    "Сверху по центру": "top-center",
    "Снизу по центру": "bottom-center",
    "По центру экрана": "center",
    "Слева сверху": "top-left",
    "Справа сверху": "top-right",
    "Слева снизу": "bottom-left",
    "Справа снизу": "bottom-right",
    "Поверх текста игры (по области)": "region",
}
POSITION_KEYS = {v: k for k, v in POSITION_LABELS.items()}

# --- захват текста (v1.7.0) -------------------------------------------------
# Подписи сегментированной кнопки и обратное соответствие. Значения совпадают
# с capture_mode в brain/settings.py: "hook" | "screenshot".
CAPTURE_MODE_LABELS = {
    "Хуки (рекомендовано)": "hook",
    "Win+Shift+S": "screenshot",
}
CAPTURE_MODE_KEYS = {v: k for k, v in CAPTURE_MODE_LABELS.items()}

CAPTURE_HINTS = {
    "hook": (
        "Хуки сами подхватывают текст: Ren'Py-мод (только для Ren'Py 7/8), буфер "
        "обмена (в игре Shift+C) или авто-OCR области (для любой игры). "
        "Win+Shift+S остаётся запасным вариантом."
    ),
    "screenshot": (
        "Классический режим: Win+Shift+S → OCR → перевод. Хуки в этом режиме выключены."
    ),
}

#: Важное ограничение Ren'Py-хука: он не универсальный. Показываем прямо в
#: карточке, чтобы не искали «Установить в игру» для Steins;Gate/Unity.
HOOK_SCOPE_HINT = (
    "Ren'Py-хук работает только с играми на Ren'Py 7/8 (папка с game/ и renpy/). "
    "Для Steins;Gate (MAGES.), Unity и других движков используй авто-OCR области: "
    "он работает с любой игрой и может показывать перевод поверх текста."
)

CLIPBOARD_HINT_OPEN = (
    "Цель не задана: принимается текст из любого приложения, кроме самого гаджета; "
    "ссылки/код/русский текст отбрасываются. В Ren'Py нажми Shift+C в игре один "
    "раз — после этого реплики начнут копироваться в буфер."
)


def launch_status_text(settings):
    """Текст статуса после запуска переводчика — зависит от режима захвата."""
    settings = settings if isinstance(settings, dict) else {}
    mode = str(settings.get("capture_mode") or "hook").strip().lower()
    if mode == "screenshot":
        return (
            "Переводчик запущен БЕЗ прав администратора. Win+Shift+S — скриншот, "
            "F6 — повторить перевод, F7 — скрыть оверлей, F8 — пауза, F9 — очистить память."
        )
    parts = [
        "Переводчик запущен БЕЗ прав администратора. Хук-режим: Ren'Py-хук / "
        "буфер обмена / авто-OCR подхватывают текст сами."
    ]
    if settings.get("hook_clipboard_enabled"):
        parts.append("Для буфера нажми Shift+C в игре один раз.")
    if settings.get("hook_screen_enabled"):
        parts.append(
            "Авто-OCR читает только окно игры — подними игру на передний план."
        )
    parts.append(
        "Win+Shift+S — запасной вариант. F6 — повторить, F7 — скрыть, "
        "F8 — пауза, F9 — очистить память."
    )
    return " ".join(parts)


def _region_values(region):
    """Проверенная область ``(x, y, w, h)`` или None.

    Границы те же, что в brain/settings._sanitize_region и brain/hooks/screen.py:
    так подпись в лаунчере не разойдётся с тем, что реально сохранит settings.
    """
    if not isinstance(region, (list, tuple)) or len(region) != 4:
        return None
    if any(isinstance(value, bool) for value in region):
        return None
    try:
        x, y, width, height = (int(value) for value in region)
    except (TypeError, ValueError, OverflowError):
        return None
    if abs(x) > 20000 or abs(y) > 20000:
        return None
    if width < 16 or height < 16 or width > 20000 or height > 20000:
        return None
    return x, y, width, height


def format_region(region):
    """Область авто-OCR для интерфейса: «800×240 в (100, 700)» / «не выбрана»."""
    values = _region_values(region)
    if values is None:
        return "не выбрана"
    x, y, width, height = values
    return f"{width}×{height} в ({x}, {y})"


def _short_renpy_version(value):
    """«8.5.2.26010301» -> «8.5.2»; «неизвестно»/пусто -> «»."""
    text = str(value or "").strip()
    if not text or text.lower() in ("неизвестно", "unknown", "none", "?"):
        return ""
    parts = text.split(".")
    if len(parts) >= 3 and all(part.isdigit() for part in parts[:3]):
        return ".".join(parts[:3])
    return text


def _games_word(count):
    """Склонение слова «игра» для числа установленных игр."""
    count = abs(int(count))
    if count % 10 == 1 and count % 100 != 11:
        return "игра"
    if 2 <= count % 10 <= 4 and not 12 <= count % 100 <= 14:
        return "игры"
    return "игр"


def hook_status_text(installations):
    """Строка статуса Ren'Py-хука по списку установок (см. installed_games())."""
    games = [item for item in (installations or []) if isinstance(item, dict)]
    if not games:
        return "Ren'Py-хук: не установлен"
    names = []
    for item in games:
        name = str(item.get("exe_name") or "").strip()
        if not name:
            game_dir = str(item.get("game_dir") or "").strip()
            name = os.path.basename(game_dir.rstrip("\\/")) if game_dir else ""
        if name and name not in names:
            names.append(name)
    if not names:
        names = ["игра"]
    if len(games) == 1:
        version = _short_renpy_version(games[0].get("renpy_version"))
        suffix = f" (Ren'Py {version})" if version else ""
        return f"Ren'Py-хук: установлен — {names[0]}{suffix}"
    return (
        f"Ren'Py-хук: установлен — {', '.join(names)} "
        f"({len(games)} {_games_word(len(games))})"
    )


def clipboard_target_hint_text(target):
    """Подсказка о защите буфера обмена для выбранной цели (exe игры)."""
    target = str(target or "").strip()
    if target:
        return (
            f"Защита: только текст из процесса {target}. Чужие данные игнорируются. "
            f"Чтобы игра копировала реплики, нажми в ней Shift+C один раз "
            f"(появится «Clipboard voicing enabled»)."
        )
    return CLIPBOARD_HINT_OPEN


def _self_attr(owner, name, default=None):
    """Безопасное чтение атрибута экземпляра для виджетов лаунчера.

    У Tk/CustomTkinter-виджетов ``getattr(self, "имя", None)`` для отсутствующего
    атрибута уходит в ``tkinter.Misc.__getattr__`` и может зациклиться, если окно
    ещё не создано. Все виджеты и переменные лаунчер хранит в ``__dict__``
    экземпляра, поэтому смотрим только туда — это работает и для тестовых
    заглушек, и для недостроенного окна.
    """
    try:
        return owner.__dict__.get(name, default)
    except AttributeError:
        return default


def _log_to(owner, level, message, *args, **kwargs):
    """Пишет в self.log, если он есть: у тестовых заглушек логгера может не быть."""
    logger = _self_attr(owner, "log")
    if logger is None:
        return
    try:
        getattr(logger, level, logger.info)(message, *args, **kwargs)
    except Exception:
        pass


def _is_windows():
    return os.name == "nt"


def _is_elevated():
    """True, если лаунчер запущен с правами администратора."""
    if not _is_windows():
        return False
    try:
        import ctypes

        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


class TranslatorLauncher(ctk.CTk):
    def __init__(self):
        super().__init__()

        setup_logging()
        self.settings = load_settings()
        self._theme = apply_theme(self.settings.get("launcher_theme", "violet"))

        self.process = None
        self.ollama_pull_proc = None
        self._test_process = None
        self._persist_job = None
        self._log_sig = None
        # --- захват текста (v1.7.0): выбор области и установленный Ren'Py-хук ---
        self._region_selecting = False
        self._region_proc = None
        self._hook_installations = []

        # --- состояние проверки Ollama и загрузки модели ---
        self._ollama_state = None       # {"cli": bool, "api": bool, "version": str}
        self._ollama_checking = False
        self._ollama_checked_at = 0.0
        self._downloading_model = None
        self._download_cancel = threading.Event()
        self._shortcut_announced = False
        # Запуск инициирован, но процесс ещё не создан (идёт проверка модели).
        self._launch_pending = False
        # Плавная полоска загрузки: цель (0..1) и текущее отображаемое значение.
        self._dl_target = 0.0
        self._dl_shown = 0.0
        self._dl_anim_job = None
        # Очередь «сделать в UI-потоке»: фоновые потоки НЕ трогают Tk напрямую
        # (after() из чужого потока может упасть с «main thread is not in main
        # loop»), а кладут сюда колбэк — его выполняет _drain_ui_queue.
        self._ui_queue = queue.Queue()
        self.log = logging.getLogger(__name__)

        self.title(f"Гаджет Будущего — лаунчер v{__version__}")
        self.geometry("640x920")
        self.minsize(600, 720)
        self.configure(fg_color=BG)

        self._build_ui()
        self._apply_settings_to_ui()
        self._refresh_data_location()
        self._refresh_log()
        self._poll_state()
        self._drain_ui_queue()

        # Стартовые проверки — в фоне, чтобы окно открывалось мгновенно.
        self.after(300, self._check_ollama_async)
        self.after(800, self._ensure_shortcut_async)

        self.protocol("WM_DELETE_WINDOW", self._on_close)

        # Карточка перевода — TOPMOST-окно другого процесса. Пока лаунчер в фокусе,
        # поднимаем его выше, чтобы перевод не накрывал кнопки и настройки.
        # Только <Activate>/<Deactivate> (события окна): <FocusIn>/<FocusOut>
        # срабатывают и при переходе фокуса между полями ввода и заставляли окно
        # мигать topmost-состоянием.
        self.bind("<Activate>", self._on_window_activate)
        self.bind("<Deactivate>", self._on_window_deactivate)
        self._topmost_for_focus = False

    def _on_window_activate(self, _event=None):
        try:
            if not self._topmost_for_focus:
                self.attributes("-topmost", True)
                self._topmost_for_focus = True
        except Exception:
            pass

    def _on_window_deactivate(self, _event=None):
        try:
            if self._topmost_for_focus:
                self.attributes("-topmost", False)
                self._topmost_for_focus = False
        except Exception:
            pass

    # ------------------------------------------------------------------ UI
    def _build_ui(self):
        header = ctk.CTkFrame(self, fg_color="transparent")
        header.pack(fill="x", padx=24, pady=(20, 6))

        ctk.CTkLabel(
            header, text="ГАДЖЕТ БУДУЩЕГО",
            font=ctk.CTkFont(size=24, weight="bold"), text_color=TEXT,
        ).pack(anchor="w")

        ctk.CTkLabel(
            header, text=f"Локализация визуальных новелл · EN → RU · v{__version__}",
            font=ctk.CTkFont(size=13), text_color=MUTED,
        ).pack(anchor="w", pady=(2, 0))

        # Баннер «Ollama не установлена» живёт в отдельном контейнере между
        # заголовком и телом: так его можно показать/скрыть, не трогая порядок
        # pack-виджетов (у CTkScrollableFrame нельзя указать before=).
        self.banner_host = ctk.CTkFrame(self, fg_color="transparent", height=0)
        self.banner_host.pack(fill="x", padx=24)
        self._build_ollama_banner()

        self.body = ctk.CTkScrollableFrame(self, fg_color=BG)
        self.body.pack(fill="both", expand=True, padx=16, pady=(4, 0))

        self._build_provider_card()
        self._build_capture_card()
        self._build_download_card()
        self._build_overlay_card()
        self._build_data_card()
        self._build_log_card()
        self._build_footer()

    # -------------------------------------------------- баннер состояния Ollama
    def _build_ollama_banner(self):
        self.ollama_banner = ctk.CTkFrame(
            self.banner_host, fg_color="#2a2110", corner_radius=12,
            border_width=1, border_color=WARN,
        )
        row = ctk.CTkFrame(self.ollama_banner, fg_color="transparent")
        row.pack(fill="x", padx=14, pady=12)

        self.ollama_banner_label = ctk.CTkLabel(
            row, text="", font=ctk.CTkFont(size=12), text_color=TEXT,
            wraplength=380, justify="left",
        )
        self.ollama_banner_label.pack(side="left", fill="x", expand=True)

        buttons = ctk.CTkFrame(row, fg_color="transparent")
        buttons.pack(side="right", padx=(10, 0))

        self.ollama_download_btn = ctk.CTkButton(
            buttons, text="Скачать Ollama", command=self._open_ollama_download,
            height=32, corner_radius=8, width=150,
            fg_color=ACCENT, hover_color=ACCENT_HOVER,
            font=ctk.CTkFont(size=12, weight="bold"), text_color="#ffffff",
        )
        self.ollama_download_btn.pack(pady=(0, 4))

        ctk.CTkButton(
            buttons, text="Проверить снова", command=self._check_ollama_async,
            height=28, corner_radius=8, width=150,
            fg_color="#2a2a3a", hover_color="#3a3a4c",
            font=ctk.CTkFont(size=11), text_color=TEXT,
        ).pack()
        # В дерево не пакуем — появится, когда проверка скажет, что есть проблема.
        self.ollama_banner.pack_forget()

    # ------------------------------------------------------ карточка загрузки
    def _build_download_card(self):
        self.download_card = ctk.CTkFrame(
            self.body, fg_color=CARD, corner_radius=16,
            border_width=1, border_color=ACCENT,
        )

        ctk.CTkLabel(
            self.download_card, text="Загрузка модели",
            font=ctk.CTkFont(size=14, weight="bold"), text_color=TEXT,
        ).pack(anchor="w", padx=20, pady=(14, 6))

        self.dl_status = ctk.CTkLabel(
            self.download_card, text="", font=ctk.CTkFont(size=12),
            text_color=TEXT, anchor="w", justify="left", wraplength=520,
        )
        self.dl_status.pack(fill="x", padx=20)

        self.dl_progress = ctk.CTkProgressBar(
            self.download_card, height=10, corner_radius=6,
            progress_color=ACCENT, fg_color="#2a2a3a", mode="determinate",
        )
        self.dl_progress.pack(fill="x", padx=20, pady=(8, 4))
        self.dl_progress.set(0)

        self.dl_percent = ctk.CTkLabel(
            self.download_card, text="", font=ctk.CTkFont(size=11), text_color=MUTED,
        )
        self.dl_percent.pack(anchor="w", padx=20)

        self.dl_eta = ctk.CTkLabel(
            self.download_card, text="", font=ctk.CTkFont(size=11), text_color=MUTED,
        )
        self.dl_eta.pack(anchor="w", padx=20)

        self.dl_log = ctk.CTkTextbox(
            self.download_card, height=84, fg_color=BG, border_width=1,
            border_color=CARD_BORDER, text_color=MUTED,
            font=ctk.CTkFont(family="Consolas", size=11), wrap="word",
        )
        self.dl_log.pack(fill="x", padx=20, pady=(8, 6))
        self.dl_log.configure(state="disabled")

        row = ctk.CTkFrame(self.download_card, fg_color="transparent")
        row.pack(fill="x", padx=20, pady=(0, 14))
        self.dl_hint = ctk.CTkLabel(
            row, text="Можно продолжать настройку — загрузка идёт в фоне.",
            font=ctk.CTkFont(size=11), text_color=MUTED,
        )
        self.dl_hint.pack(side="left")
        self.dl_cancel_btn = ctk.CTkButton(
            row, text="Отмена", command=self._cancel_download,
            height=28, corner_radius=8, width=100,
            fg_color="#2a2a3a", hover_color="#3a3a4c",
            font=ctk.CTkFont(size=11), text_color=TEXT, state="disabled",
        )
        self.dl_cancel_btn.pack(side="right")

        self.download_card.pack_forget()

    # ------------------------------------------------------- карточка модели
    def _build_provider_card(self):
        card = self._card("Модель перевода")
        self._provider_card = card

        self.provider_seg = ctk.CTkSegmentedButton(
            card,
            values=list(PROVIDER_LABELS.keys()),
            command=self._on_provider_changed,
            fg_color=BG,
            selected_color=ACCENT,
            selected_hover_color=ACCENT_HOVER,
            unselected_color=BG,
            unselected_hover_color="#2a2a3a",
            text_color=TEXT,
            font=ctk.CTkFont(size=13),
        )
        self.provider_seg.pack(fill="x", padx=20)

        self.fields = ctk.CTkFrame(card, fg_color="transparent")
        self.fields.pack(fill="x", padx=20, pady=14)
        self.fields.grid_columnconfigure(1, weight=1)

        self.ollama_model_var = ctk.StringVar(
            value=self.settings.get("ollama_model")
        )
        self.deepseek_model_var = ctk.StringVar(
            value=self.settings.get("deepseek_model")
        )
        self.api_key_var = ctk.StringVar(value=self.settings.get("api_key", ""))
        self.show_key_var = ctk.BooleanVar(value=False)

        self.ollama_label = self._field_label("Модель Ollama")
        self.ollama_menu = ctk.CTkOptionMenu(
            self.fields,
            values=OLLAMA_MODEL_LABELS,
            command=self._on_ollama_model_changed,
            fg_color=BG,
            button_color="#2a2a3a",
            button_hover_color="#3a3a4c",
            dropdown_fg_color=CARD,
            dropdown_hover_color="#2a2a3a",
            text_color=TEXT,
            font=ctk.CTkFont(size=13),
        )
        self._preselect_ollama_model()

        self.deepseek_label = self._field_label("Модель DeepSeek")
        self.deepseek_entry = self._field_entry(self.deepseek_model_var, "deepseek-chat")

        self.api_label = self._field_label("API-ключ DeepSeek")
        self.api_entry = self._field_entry(self.api_key_var, "sk-...", show="*")
        self.api_show = ctk.CTkCheckBox(
            self.fields, text="Показать", variable=self.show_key_var,
            command=self._toggle_key_visibility,
            font=ctk.CTkFont(size=12), text_color=MUTED,
            checkbox_width=16, checkbox_height=16,
            fg_color=ACCENT, hover_color=ACCENT_HOVER,
        )

        self._grid_field(0, self.ollama_label, self.ollama_menu, None)
        self._grid_field(1, self.deepseek_label, self.deepseek_entry, None)
        self._grid_field(2, self.api_label, self.api_entry, self.api_show)

        self.hint = ctk.CTkLabel(
            card, text="", font=ctk.CTkFont(size=11), text_color=MUTED,
            wraplength=520, justify="left",
        )
        self.hint.pack(fill="x", padx=20, pady=(0, 14))

    # ---------------------------------------------------- карточка «Захват текста»
    def _build_capture_card(self):
        """Карточка v1.7.0: режим захвата, Ren'Py-хук, буфер обмена, авто-OCR."""
        card = self._card("Захват текста")
        self._capture_card = card

        ctk.CTkLabel(
            card, text="Режим захвата", font=ctk.CTkFont(size=12), text_color=MUTED,
        ).pack(anchor="w", padx=20, pady=(0, 4))

        self.capture_mode_seg = ctk.CTkSegmentedButton(
            card,
            values=list(CAPTURE_MODE_LABELS.keys()),
            command=self._on_capture_mode_changed,
            fg_color=BG,
            selected_color=ACCENT,
            selected_hover_color=ACCENT_HOVER,
            unselected_color=BG,
            unselected_hover_color="#2a2a3a",
            text_color=TEXT,
            font=ctk.CTkFont(size=13),
        )
        self.capture_mode_seg.pack(fill="x", padx=20)

        self.capture_hint = ctk.CTkLabel(
            card, text=CAPTURE_HINTS["hook"], font=ctk.CTkFont(size=11),
            text_color=MUTED, wraplength=520, justify="left",
        )
        self.capture_hint.pack(fill="x", padx=20, pady=(8, 0))

        self._capture_divider(card)

        # --- Ren'Py-хук: установка в игру с резервной копией файлов ---
        self.hook_status_label = ctk.CTkLabel(
            card, text=hook_status_text([]), font=ctk.CTkFont(size=12),
            text_color=MUTED, anchor="w", justify="left", wraplength=520,
        )
        self.hook_status_label.pack(fill="x", padx=20)

        hook_buttons = ctk.CTkFrame(card, fg_color="transparent")
        hook_buttons.pack(fill="x", padx=20, pady=(8, 4))
        self.hook_install_btn = ctk.CTkButton(
            hook_buttons, text="Установить Ren'Py-хук…", command=self._install_renpy_hook,
            height=30, corner_radius=8, width=190,
            fg_color="#2a2a3a", hover_color="#3a3a4c",
            font=ctk.CTkFont(size=12), text_color=TEXT,
        )
        self.hook_install_btn.pack(side="left")
        self.hook_uninstall_btn = ctk.CTkButton(
            hook_buttons, text="Удалить хук", command=self._uninstall_renpy_hook,
            height=30, corner_radius=8, width=130,
            fg_color="#2a2a3a", hover_color="#3a3a4c",
            font=ctk.CTkFont(size=12), text_color=TEXT, state="disabled",
        )
        self.hook_uninstall_btn.pack(side="left", padx=(8, 0))

        self.hook_scope_hint = ctk.CTkLabel(
            card, text=HOOK_SCOPE_HINT, font=ctk.CTkFont(size=11),
            text_color=MUTED, wraplength=520, justify="left",
        )
        self.hook_scope_hint.pack(fill="x", padx=20, pady=(2, 6))

        ctk.CTkLabel(
            card,
            text=(
                "Мод ставится в папку game/ выбранной игры; при удалении исходные "
                "файлы восстанавливаются из резервной копии."
            ),
            font=ctk.CTkFont(size=11), text_color=MUTED,
            wraplength=520, justify="left",
        ).pack(fill="x", padx=20, pady=(0, 4))

        self._capture_divider(card)

        # --- буфер обмена (Ren'Py Shift+C) с защитой по процессу игры ---
        self.clipboard_hook_var = ctk.BooleanVar(value=False)
        ctk.CTkCheckBox(
            card, text="Ловить текст из буфера обмена (в Ren'Py: нажми Shift+C)",
            variable=self.clipboard_hook_var, command=self._on_clipboard_toggle,
            font=ctk.CTkFont(size=12), text_color=TEXT,
            checkbox_width=16, checkbox_height=16,
            fg_color=ACCENT, hover_color=ACCENT_HOVER,
        ).pack(anchor="w", padx=20)
        self.clipboard_target_hint = ctk.CTkLabel(
            card, text="", font=ctk.CTkFont(size=11), text_color=MUTED,
            wraplength=520, justify="left",
        )
        self.clipboard_target_hint.pack(fill="x", padx=20, pady=(4, 4))

        self._capture_divider(card)

        # --- авто-OCR выбранной области экрана ---
        self.screen_hook_var = ctk.BooleanVar(value=False)
        ctk.CTkCheckBox(
            card, text="Авто-OCR области экрана",
            variable=self.screen_hook_var, command=self._on_screen_toggle,
            font=ctk.CTkFont(size=12), text_color=TEXT,
            checkbox_width=16, checkbox_height=16,
            fg_color=ACCENT, hover_color=ACCENT_HOVER,
        ).pack(anchor="w", padx=20)

        region_row = ctk.CTkFrame(card, fg_color="transparent")
        region_row.pack(fill="x", padx=20, pady=(6, 4))
        ctk.CTkLabel(
            region_row, text="Область:", font=ctk.CTkFont(size=12), text_color=MUTED,
        ).pack(side="left")
        self.screen_region_label = ctk.CTkLabel(
            region_row, text=format_region(None), font=ctk.CTkFont(size=12),
            text_color=TEXT, anchor="w",
        )
        self.screen_region_label.pack(side="left", padx=(6, 8), fill="x", expand=True)

        self.clear_region_btn = ctk.CTkButton(
            region_row, text="Сбросить", command=self._clear_screen_region,
            height=30, corner_radius=8, width=100,
            fg_color="#2a2a3a", hover_color="#3a3a4c",
            font=ctk.CTkFont(size=12), text_color=TEXT, state="disabled",
        )
        self.clear_region_btn.pack(side="right")
        self.select_region_btn = ctk.CTkButton(
            region_row, text="Выбрать область…", command=self._select_screen_region,
            height=30, corner_radius=8, width=160,
            fg_color="#2a2a3a", hover_color="#3a3a4c",
            font=ctk.CTkFont(size=12), text_color=TEXT,
        )
        self.select_region_btn.pack(side="right", padx=(0, 8))

        ctk.CTkLabel(
            card,
            text=(
                "Выдели только область с диалогом внутри окна игры — переводчик сам "
                "распознает её и покажет перевод. Лаунчер на время выбора "
                "скрывается; лаунчер и панель задач в OCR маскируются. Работает "
                "в режиме «Хуки». Эту же область можно включить как место для "
                "перевода поверх текста: «Оформление» → «Позиция» → «Поверх "
                "текста игры (по области)»."
            ),
            font=ctk.CTkFont(size=11), text_color=MUTED,
            wraplength=520, justify="left",
        ).pack(fill="x", padx=20, pady=(0, 14))

    @staticmethod
    def _capture_divider(parent):
        """Тонкая разделительная линия между блоками карточки захвата."""
        ctk.CTkFrame(
            parent, height=1, corner_radius=0, fg_color=CARD_BORDER,
        ).pack(fill="x", padx=20, pady=(10, 10))

    # ------------------------------------------------- карточка «Оформление»
    def _build_overlay_card(self):
        # Одна карточка на всё оформление: оверлей, тема и ярлык. Отдельная
        # «Оформление лаунчера» дублировала выбор темы и выглядела как лишний блок.
        card = self._card("Оформление")

        self.overlay_enabled_var = ctk.BooleanVar(value=True)
        self.overlay_source_var = ctk.BooleanVar(value=True)

        top = ctk.CTkFrame(card, fg_color="transparent")
        top.pack(fill="x", padx=20, pady=(0, 6))
        ctk.CTkSwitch(
            top, text="Показывать перевод в оверлее",
            variable=self.overlay_enabled_var, command=self._schedule_persist,
            font=ctk.CTkFont(size=13), text_color=TEXT,
            progress_color=ACCENT, button_color="#c9c9d6",
        ).pack(anchor="w")

        grid = ctk.CTkFrame(card, fg_color="transparent")
        grid.pack(fill="x", padx=20)
        grid.grid_columnconfigure(1, weight=1)

        ctk.CTkLabel(
            grid, text="Позиция", font=ctk.CTkFont(size=12), text_color=MUTED,
        ).grid(row=0, column=0, sticky="w", pady=4)
        self.position_menu = ctk.CTkOptionMenu(
            grid, values=list(POSITION_LABELS.keys()),
            command=self._on_overlay_position_changed,
            fg_color=BG, button_color="#2a2a3a", button_hover_color="#3a3a4c",
            dropdown_fg_color=CARD, dropdown_hover_color="#2a2a3a",
            text_color=TEXT, font=ctk.CTkFont(size=13),
        )
        self.position_menu.grid(row=0, column=1, sticky="ew", padx=(12, 0), pady=4)

        # Подсказка для режима «Поверх текста игры»: он использует область,
        # выбранную в карточке «Захват текста». Для обычных позиций пустая.
        self.position_hint = ctk.CTkLabel(
            card, text="", font=ctk.CTkFont(size=11), text_color=MUTED,
            wraplength=520, justify="left",
        )
        self.position_hint.pack(fill="x", padx=20, pady=(2, 0))

        # Тема — единая настройка: и лаунчер, и карточка перевода.
        ctk.CTkLabel(
            grid, text="Тема", font=ctk.CTkFont(size=12), text_color=MUTED,
        ).grid(row=1, column=0, sticky="w", pady=4)
        self.theme_menu = ctk.CTkOptionMenu(
            grid, values=list(THEME_LABELS.keys()),
            command=self._on_theme_changed,
            fg_color=BG, button_color="#2a2a3a", button_hover_color="#3a3a4c",
            dropdown_fg_color=CARD, dropdown_hover_color="#2a2a3a",
            text_color=TEXT, font=ctk.CTkFont(size=13),
        )
        self.theme_menu.grid(row=1, column=1, sticky="ew", padx=(12, 0), pady=4)

        self.opacity_value = self._slider_row(
            grid, 2, "Прозрачность", 0.3, 1.0, 0.01,
            lambda v: f"{int(round(v * 100))}%",
        )
        self.font_value = self._slider_row(
            grid, 3, "Размер текста", 11, 40, 1, lambda v: f"{int(round(v))} px",
        )
        self.duration_value = self._slider_row(
            grid, 4, "Время показа", 2, 60, 1, lambda v: f"{int(round(v))} с",
        )

        bottom = ctk.CTkFrame(card, fg_color="transparent")
        bottom.pack(fill="x", padx=20, pady=(8, 10))
        ctk.CTkCheckBox(
            bottom, text="Показывать оригинал (EN)", variable=self.overlay_source_var,
            command=self._schedule_persist,
            font=ctk.CTkFont(size=12), text_color=MUTED,
            checkbox_width=16, checkbox_height=16,
            fg_color=ACCENT, hover_color=ACCENT_HOVER,
        ).pack(side="left")
        self.test_overlay_btn = ctk.CTkButton(
            bottom, text="Проверить оверлей", command=self.test_overlay,
            height=32, corner_radius=8, width=150,
            fg_color="#2a2a3a", hover_color="#3a3a4c",
            font=ctk.CTkFont(size=12), text_color=TEXT,
        )
        self.test_overlay_btn.pack(side="right")

        # --- ярлык на рабочем столе ---
        self.create_shortcut_var = ctk.BooleanVar(
            value=bool(self.settings.get("create_shortcut", True))
        )
        ctk.CTkCheckBox(
            card, text="Создавать ярлык на рабочем столе при запуске",
            variable=self.create_shortcut_var, command=self._schedule_persist,
            font=ctk.CTkFont(size=12), text_color=MUTED,
            checkbox_width=16, checkbox_height=16,
            fg_color=ACCENT, hover_color=ACCENT_HOVER,
        ).pack(anchor="w", padx=20, pady=(0, 4))

        shortcut_row = ctk.CTkFrame(card, fg_color="transparent")
        shortcut_row.pack(fill="x", padx=20, pady=(0, 10))
        ctk.CTkButton(
            shortcut_row, text="Создать ярлык сейчас", command=self._create_shortcut_now,
            height=30, corner_radius=8, width=180,
            fg_color="#2a2a3a", hover_color="#3a3a4c",
            font=ctk.CTkFont(size=12), text_color=TEXT,
        ).pack(side="left")
        self.shortcut_hint = ctk.CTkLabel(
            shortcut_row, text="", font=ctk.CTkFont(size=11), text_color=MUTED,
        )
        self.shortcut_hint.pack(side="left", padx=(10, 0))

        self.theme_hint = ctk.CTkLabel(
            card, text=(
                "Тема применяется к лаунчеру и к карточке перевода сразу, "
                "без перезапуска переводчика."
            ),
            font=ctk.CTkFont(size=11), text_color=MUTED, wraplength=520, justify="left",
        )
        self.theme_hint.pack(fill="x", padx=20, pady=(0, 14))

    def _slider_row(self, parent, row, title, low, high, step, fmt):
        ctk.CTkLabel(
            parent, text=title, font=ctk.CTkFont(size=12), text_color=MUTED,
        ).grid(row=row, column=0, sticky="w", pady=4)

        holder = ctk.CTkFrame(parent, fg_color="transparent")
        holder.grid(row=row, column=1, sticky="ew", padx=(12, 0), pady=4)
        holder.grid_columnconfigure(0, weight=1)

        value_label = ctk.CTkLabel(
            holder, text="", width=58, anchor="e",
            font=ctk.CTkFont(size=12), text_color=TEXT,
        )
        value_label.grid(row=0, column=1, sticky="e", padx=(8, 0))

        slider = ctk.CTkSlider(
            holder, from_=low, to=high, number_of_steps=int((high - low) / step),
            command=lambda v, sv=step, fv=fmt, vl=value_label: self._on_slider(v, sv, fv, vl),
            progress_color=ACCENT, button_color=ACCENT, button_hover_color=ACCENT_HOVER,
            fg_color="#2a2a3a",
        )
        slider.grid(row=0, column=0, sticky="ew")
        slider._value_label = value_label
        slider._step = step
        slider._fmt = fmt
        return slider

    def _on_slider(self, value, step, fmt, label):
        snapped = round(float(value) / step) * step
        label.configure(text=fmt(snapped))
        self._schedule_persist()

    # --------------------------------------------------------- карточка данных
    def _build_data_card(self):
        card = self._card("Где лежат данные")
        self.data_label = ctk.CTkLabel(
            card, text="", font=ctk.CTkFont(size=11), text_color=MUTED,
            wraplength=520, justify="left",
        )
        self.data_label.pack(fill="x", padx=20)
        ctk.CTkButton(
            card, text="Открыть папку данных", command=self._open_data_dir,
            height=30, corner_radius=8, width=190,
            fg_color="#2a2a3a", hover_color="#3a3a4c",
            font=ctk.CTkFont(size=12), text_color=TEXT,
        ).pack(anchor="w", padx=20, pady=(10, 16))

    # ----------------------------------------------------------- карточка лога
    def _build_log_card(self):
        card = self._card("Журнал переводчика")
        self.log_box = ctk.CTkTextbox(
            card, height=150, fg_color=BG, border_width=1, border_color=CARD_BORDER,
            text_color=MUTED, font=ctk.CTkFont(family="Consolas", size=11),
            wrap="word",
        )
        self.log_box.pack(fill="both", expand=True, padx=20, pady=(0, 8))
        self.log_box.configure(state="disabled")

        row = ctk.CTkFrame(card, fg_color="transparent")
        row.pack(fill="x", padx=20, pady=(0, 14))
        self.log_hint = ctk.CTkLabel(
            row, text="", font=ctk.CTkFont(size=11), text_color=MUTED,
        )
        self.log_hint.pack(side="left")
        ctk.CTkButton(
            row, text="Открыть файл лога", command=self._open_log_file,
            height=28, corner_radius=8, width=150,
            fg_color="#2a2a3a", hover_color="#3a3a4c",
            font=ctk.CTkFont(size=11), text_color=TEXT,
        ).pack(side="right")

    # --------------------------------------------------------------- подвал
    def _build_footer(self):
        footer = ctk.CTkFrame(self, fg_color=BG)
        footer.pack(fill="x", padx=24, pady=(6, 18))

        self.status = ctk.CTkLabel(
            footer, text="Готов к запуску.",
            font=ctk.CTkFont(size=12), text_color=MUTED, wraplength=560,
            justify="left",
        )
        self.status.pack(anchor="w", pady=(0, 8))

        buttons = ctk.CTkFrame(footer, fg_color="transparent")
        buttons.pack(fill="x")

        self.launch_btn = ctk.CTkButton(
            buttons, text="Запустить переводчик", command=self.launch,
            height=44, corner_radius=10,
            fg_color=ACCENT, hover_color=ACCENT_HOVER,
            font=ctk.CTkFont(size=15, weight="bold"), text_color="#ffffff",
        )
        self.launch_btn.pack(side="left", fill="x", expand=True)

        self.stop_btn = ctk.CTkButton(
            buttons, text="Остановить", command=self.stop,
            height=44, corner_radius=10, width=120,
            fg_color="#2a2a3a", hover_color="#3a3a4c",
            font=ctk.CTkFont(size=13), text_color=TEXT, state="disabled",
        )
        self.stop_btn.pack(side="left", padx=(10, 0))

    def _card(self, title):
        card = ctk.CTkFrame(
            self.body, fg_color=CARD, corner_radius=16,
            border_width=1, border_color=CARD_BORDER,
        )
        card.pack(fill="x", padx=8, pady=6)

        ctk.CTkLabel(
            card, text=title,
            font=ctk.CTkFont(size=14, weight="bold"), text_color=TEXT,
        ).pack(anchor="w", padx=20, pady=(16, 8))
        return card

    # ----------------------------------------------------------- хелперы UI
    def _field_label(self, text):
        return ctk.CTkLabel(
            self.fields, text=text,
            font=ctk.CTkFont(size=12), text_color=MUTED,
        )

    def _field_entry(self, var, placeholder, show=""):
        return ctk.CTkEntry(
            self.fields, textvariable=var, placeholder_text=placeholder,
            height=38, corner_radius=8, show=show,
            fg_color=BG, border_color=CARD_BORDER, border_width=1,
            text_color=TEXT, font=ctk.CTkFont(size=13),
        )

    def _grid_field(self, row, label, entry, extra):
        label.grid(row=row, column=0, sticky="w", pady=6)
        entry.grid(row=row, column=1, sticky="ew", padx=(12, 0), pady=6)
        if extra is not None:
            extra.grid(row=row, column=2, sticky="w", padx=(10, 0))

    # ------------------------------------------- позиция оверлея / поверх текста
    def _overlay_position_value(self):
        """Текущее значение overlay_position из меню (с безопасным фолбэком)."""
        try:
            return POSITION_LABELS.get(self.position_menu.get(), "bottom-center")
        except Exception:
            return "bottom-center"

    def _on_overlay_position_changed(self, label=None):
        """Смена позиции оверлея: сохранить и подсказать про область."""
        self._schedule_persist()
        self._update_position_hint()
        try:
            current = label if label is not None else self.position_menu.get()
            position = POSITION_LABELS.get(current, "bottom-center")
        except Exception:
            position = "bottom-center"
        if position != "region":
            return
        region = _region_values(
            (_self_attr(self, "settings", None) or {}).get("hook_screen_region")
        )
        if not region:
            self._set_status(
                "Чтобы перевод лёг поверх текста игры, сначала выбери область "
                "в карточке «Захват текста» → «Выбрать область…».",
                kind="warn",
            )
        else:
            self._set_status(
                f"Перевод будет показан поверх текста игры в области "
                f"{format_region(region)}. Держи окно игры на переднем плане.",
                kind="info",
            )

    def _update_position_hint(self):
        """Обновляет пояснение под выбором позиции (только для «поверх текста»)."""
        hint = _self_attr(self, "position_hint", None)
        if hint is None:
            return
        try:
            current = self.position_menu.get()
            position = POSITION_LABELS.get(current, "bottom-center")
        except Exception:
            position = "bottom-center"
        if position != "region":
            text = ""
        else:
            region = _region_values(
                (_self_attr(self, "settings", None) or {}).get("hook_screen_region")
            )
            if region:
                text = (
                    f"Перевод займёт область {format_region(region)} — ровно поверх "
                    "текста новеллы; под оверлеем его по-прежнему читает авто-OCR "
                    "(нужен Windows 10 2004+). Показывается до следующей реплики, "
                    "F7 — скрыть. Размер текста — ползунком «Размер текста» в "
                    "«Оформлении». Если текст приходит из Ren'Py-хука, авто-OCR "
                    "можно выключить: область останется местом для перевода."
                )
            else:
                text = (
                    "Сначала выбери область в карточке «Захват текста» → "
                    "«Выбрать область…»."
                )
        try:
            hint.configure(text=text)
        except Exception:
            pass

    # ------------------------------------------------------- настройки -> UI
    def _apply_settings_to_ui(self):
        provider = self.settings.get("provider", "ollama")
        self.provider_seg.set(PROVIDER_KEYS.get(provider, "Ollama (локально)"))
        self._apply_provider(provider)

        self.overlay_enabled_var.set(bool(self.settings.get("overlay_enabled", True)))
        self.overlay_source_var.set(bool(self.settings.get("overlay_show_source", True)))

        position = self.settings.get("overlay_position", "bottom-center")
        self.position_menu.set(POSITION_KEYS.get(position, "Снизу по центру"))

        theme = self.settings.get("launcher_theme", "violet")
        self.theme_menu.set(THEME_KEYS.get(theme, "Фиолетовая"))

        self._set_slider(self.opacity_value, self.settings.get("overlay_opacity", 0.93))
        self._set_slider(self.font_value, self.settings.get("overlay_font_size", 18))
        self._set_slider(self.duration_value, self.settings.get("overlay_duration", 12))

        self.create_shortcut_var.set(bool(self.settings.get("create_shortcut", True)))

        # Карточка «Захват текста»: режим, чекбоксы, область, статус Ren'Py-хука.
        try:
            self._apply_capture_settings_to_ui()
        except Exception:
            pass
        try:
            self._update_position_hint()
        except Exception:
            pass

        if _is_elevated():
            self._set_status(
                "ВНИМАНИЕ: лаунчер запущен с правами администратора. Из-за UIPI "
                "оверлей не сможет рисовать поверх обычных окон. Перезапусти "
                "лаунчер без прав администратора (обычный двойной клик).",
                kind="warn",
            )

    @staticmethod
    def _set_slider(slider, value):
        try:
            slider.set(float(value))
        except (TypeError, ValueError):
            pass
        label = getattr(slider, "_value_label", None)
        if label is not None:
            label.configure(text=slider._fmt(float(slider.get())))

    def _overlay_settings(self):
        return {
            "overlay_enabled": bool(self.overlay_enabled_var.get()),
            "overlay_show_source": bool(self.overlay_source_var.get()),
            "overlay_position": self._overlay_position_value(),
            "overlay_accent": self._theme,  # единая тема лаунчера и карточки перевода
            "overlay_opacity": round(float(self.opacity_value.get()), 2),
            "overlay_font_size": int(round(float(self.font_value.get()))),
            "overlay_duration": float(round(float(self.duration_value.get()))),
        }

    def _persist_overlay(self):
        """Сохраняет настройки оверлея в settings.json (применяются на лету)."""
        merged = dict(self.settings)
        merged.update(self._overlay_settings())
        merged.update(self._capture_settings())
        merged.update({
            "provider": self._provider(),
            "api_key": self.api_key_var.get().strip(),
            "ollama_model": self.ollama_model_var.get().strip() or DEFAULT_OLLAMA_MODEL,
            "deepseek_model": self.deepseek_model_var.get().strip() or "deepseek-chat",
            "launcher_theme": self._theme,
            "create_shortcut": bool(self.create_shortcut_var.get()),
        })
        try:
            self.settings = save_settings(merged)
        except Exception as exc:
            self._set_status(f"Не удалось сохранить настройки: {exc}", kind="error")

    def _store_settings(self, updates):
        """Дописывает updates в self.settings и сохраняет файл.

        Возвращает True при успехе; при ошибке сам показывает статус. Нужен для
        операций с хуком и областью экрана: они меняют настройки не через виджеты,
        а из кода (установка/удаление мода, выбор области), и не должны терять
        уже сделанные правки UI — вызывающий код сначала зовёт _persist_overlay().
        """
        merged = dict(self.settings)
        merged.update(updates or {})
        try:
            self.settings = save_settings(merged)
            return True
        except Exception as exc:
            _log_to(self, "exception", "Не удалось сохранить настройки")
            self._set_status(f"Не удалось сохранить настройки: {exc}", kind="error")
            return False

    def _schedule_persist(self, delay_ms=450):
        """Отложенная запись настроек: слайдеры не должны писать файл на каждый пиксель."""
        if self._persist_job is not None:
            try:
                self.after_cancel(self._persist_job)
            except Exception:
                pass
        self._persist_job = self.after(delay_ms, self._persist_now)

    def _persist_now(self):
        self._persist_job = None
        self._persist_overlay()

    # ------------------------------------------------------------- логика
    def _on_provider_changed(self, label):
        self._apply_provider(PROVIDER_LABELS.get(label, "ollama"))
        self._schedule_persist()

    def _apply_provider(self, provider):
        is_deepseek = (provider == "deepseek")

        for w in (
            self.ollama_label, self.ollama_menu,
            self.deepseek_label, self.deepseek_entry,
            self.api_label, self.api_entry, self.api_show,
        ):
            w.grid_remove()

        if is_deepseek:
            self.deepseek_label.grid()
            self.deepseek_entry.grid()
            self.api_label.grid()
            self.api_entry.grid()
            self.api_show.grid()
            self.api_entry.configure(state="normal")
            self.api_show.configure(state="normal")
            self.hint.configure(
                text="DeepSeek работает через облачный API. Вставь свой API-ключ "
                     "(https://platform.deepseek.com). Ключ хранится зашифрованным "
                     "через Windows DPAPI. Лор персонажей пойдёт через эту же модель."
            )
        else:
            self.ollama_label.grid()
            self.ollama_menu.grid()
            self.api_entry.configure(state="disabled")
            self.api_show.configure(state="disabled")
            self.hint.configure(
                text="Ollama работает локально и не требует ключа. Убедись, что "
                     "сервис Ollama запущен (порт 11434). Лор персонажей считает "
                     "эта же модель. translategemma — специализированные модели "
                     "перевода, qwen2.5 — универсальная: быстрее, но слабее в лоре "
                     "и роде."
            )

        # Баннер про Ollama: показать/скрыть и при необходимости проверить заново.
        try:
            self._update_ollama_banner()
            if not is_deepseek and self._ollama_state is None:
                self._check_ollama_async()
        except Exception:
            pass

    def _toggle_key_visibility(self):
        self.api_entry.configure(show="" if self.show_key_var.get() else "*")

    def _provider(self):
        return PROVIDER_LABELS.get(self.provider_seg.get(), "ollama")

    def _set_status(self, text, kind="info"):
        color = {"ok": SUCCESS, "error": ERROR, "warn": WARN}.get(kind, MUTED)
        self.status.configure(text=text, text_color=color)

    # ------------------------------------------------------- захват текста
    def _process_running(self):
        """True, если переводчик сейчас работает (процесс жив)."""
        process = _self_attr(self, "process", None)
        if process is None:
            return False
        try:
            return process.poll() is None
        except Exception:
            return False

    def _apply_capture_settings_to_ui(self):
        """Переносит настройки захвата в виджеты карточки «Захват текста»."""
        settings = _self_attr(self, "settings", None) or {}
        mode = str(settings.get("capture_mode") or "hook").strip().lower()
        if mode not in CAPTURE_MODE_KEYS:
            mode = "hook"
        seg = _self_attr(self, "capture_mode_seg", None)
        if seg is not None:
            try:
                seg.set(CAPTURE_MODE_KEYS[mode])
            except Exception:
                pass
        self._update_capture_hint()
        for attr, key in (
            ("clipboard_hook_var", "hook_clipboard_enabled"),
            ("screen_hook_var", "hook_screen_enabled"),
        ):
            var = _self_attr(self, attr, None)
            if var is None:
                continue
            try:
                var.set(bool(settings.get(key, False)))
            except Exception:
                pass
        self._update_region_label()
        self._refresh_hook_status()

    def _capture_mode(self):
        """Текущий режим захвата: из сегментированной кнопки или из настроек."""
        seg = _self_attr(self, "capture_mode_seg", None)
        if seg is not None:
            try:
                label = seg.get()
            except Exception:
                label = None
            if label in CAPTURE_MODE_LABELS:
                return CAPTURE_MODE_LABELS[label]
        settings = _self_attr(self, "settings", None) or {}
        mode = str(settings.get("capture_mode") or "hook").strip().lower()
        return mode if mode in CAPTURE_MODE_KEYS else "hook"

    def _capture_settings(self):
        """Настройки захвата из виджетов (добавляются в _persist_overlay).

        Остальные hook-ключи (область, цель буфера, hook_renpy_enabled и
        продвинутые тайминги) уже лежат в self.settings и сохраняются как есть.
        """
        settings = _self_attr(self, "settings", None) or {}
        result = {"capture_mode": self._capture_mode()}
        for attr, key in (
            ("clipboard_hook_var", "hook_clipboard_enabled"),
            ("screen_hook_var", "hook_screen_enabled"),
        ):
            var = _self_attr(self, attr, None)
            value = None
            if var is not None:
                try:
                    value = bool(var.get())
                except Exception:
                    value = None
            if value is None:
                value = bool(settings.get(key, False))
            result[key] = value
        return result

    def _update_capture_hint(self):
        """Подсказка под переключателем режима захвата."""
        label = _self_attr(self, "capture_hint", None)
        if label is None:
            return
        mode = self._capture_mode()
        try:
            label.configure(text=CAPTURE_HINTS.get(mode, CAPTURE_HINTS["hook"]))
        except Exception:
            pass

    def _on_capture_mode_changed(self, label):
        """Пользователь переключил «Хуки» / «Win+Shift+S»."""
        mode = CAPTURE_MODE_LABELS.get(label)
        if mode is None:
            return
        try:
            self.settings["capture_mode"] = mode
        except Exception:
            pass
        self._update_capture_hint()
        self._schedule_persist()
        if mode == "hook":
            text = (
                "Режим захвата: хуки. Ren'Py-мод, буфер обмена и авто-OCR "
                "подхватывают текст сами; Win+Shift+S — запасной вариант."
            )
            kind = "ok"
        else:
            text = (
                "Режим захвата: Win+Shift+S. Хуки выключены — текст распознаётся "
                "из скриншота."
            )
            kind = "info"
        if self._process_running():
            text += " Перезапусти переводчик, чтобы применить режим."
        self._set_status(text, kind=kind)

    # ------------------------------------------------ Ren'Py-хук из лаунчера
    def _installed_games(self):
        """Установки Ren'Py-хука (ленивый импорт; никогда не бросает исключений).

        Основной путь — brain.hooks.renpy_mod.installed_games(); если модуль ещё
        не готов или упал, пробуем load_state()["installations"]. Любая проблема
        означает «хук не установлен» — лаунчер должен открываться всегда.
        """
        try:
            from brain.hooks import renpy_mod
        except Exception:
            _log_to(self, "debug", "Модуль Ren'Py-хука недоступен", exc_info=True)
            return []
        if renpy_mod is None:
            return []
        try:
            getter = getattr(renpy_mod, "installed_games", None)
            if callable(getter):
                games = getter()
            else:
                loader = getattr(renpy_mod, "load_state", None)
                state = loader() if callable(loader) else None
                games = state.get("installations") if isinstance(state, dict) else []
        except Exception:
            _log_to(self, "exception", "Не удалось прочитать состояние Ren'Py-хука")
            return []
        if not isinstance(games, (list, tuple)):
            return []
        return [item for item in games if isinstance(item, dict)]

    @staticmethod
    def _installations_from_state(state):
        """Список установок из состояния install_hook/uninstall_hook; None — непонятно."""
        if isinstance(state, list):
            return [item for item in state if isinstance(item, dict)]
        if isinstance(state, dict) and isinstance(state.get("installations"), list):
            return [item for item in state["installations"] if isinstance(item, dict)]
        return None

    @staticmethod
    def _installation_exe(item):
        if not isinstance(item, dict):
            return ""
        return str(item.get("exe_name") or "").strip()

    def _exe_for_game(self, installations, path=""):
        """Имя exe установленной игры: по пути, иначе единственная/самая свежая."""
        games = [item for item in (installations or []) if isinstance(item, dict)]
        if not games:
            return ""
        path_norm = ""
        if path:
            try:
                path_norm = os.path.normcase(os.path.abspath(str(path)))
            except (OSError, ValueError):
                path_norm = ""
        if path_norm:
            for item in games:
                exe = self._installation_exe(item)
                if not exe:
                    continue
                for key in ("game_dir", "game_subdir"):
                    location = str(item.get(key) or "").strip()
                    if not location:
                        continue
                    try:
                        loc_norm = os.path.normcase(os.path.abspath(location))
                    except (OSError, ValueError):
                        continue
                    if (
                        path_norm == loc_norm
                        or path_norm.startswith(loc_norm + os.sep)
                        or loc_norm.startswith(path_norm + os.sep)
                    ):
                        return exe
        if len(games) == 1:
            return self._installation_exe(games[0])
        newest = max(games, key=lambda item: str(item.get("installed_at") or ""))
        return self._installation_exe(newest)

    def _refresh_hook_status(self, installations=None):
        """Обновляет статус Ren'Py-хука, кнопку удаления и подсказку буфера."""
        if installations is None:
            installations = self._installed_games()
        else:
            installations = [
                item for item in installations if isinstance(item, dict)
            ]
        self._hook_installations = installations
        label = _self_attr(self, "hook_status_label", None)
        if label is not None:
            try:
                label.configure(
                    text=hook_status_text(installations),
                    text_color=SUCCESS if installations else MUTED,
                )
            except Exception:
                pass
        uninstall_btn = _self_attr(self, "hook_uninstall_btn", None)
        if uninstall_btn is not None:
            try:
                uninstall_btn.configure(
                    state="normal" if installations else "disabled"
                )
            except Exception:
                pass
        self._update_clipboard_hint(installations)

    def _install_renpy_hook(self):
        """Установка Ren'Py-хука в выбранную папку игры (с бэкапом файлов)."""
        try:
            from tkinter import filedialog
        except Exception as exc:
            self._set_status(f"Диалог выбора папки недоступен: {exc}", kind="error")
            return
        try:
            path = filedialog.askdirectory(
                parent=self,
                title="Выбери папку Ren'Py-игры (где лежит .exe)",
            )
        except Exception as exc:
            self._set_status(
                f"Не удалось открыть диалог выбора папки: {exc}", kind="error"
            )
            return
        if not path:
            self._set_status("Установка Ren'Py-хука отменена.")
            return

        try:
            from brain.hooks import renpy_mod
        except Exception as exc:
            self._set_status(f"Модуль Ren'Py-хука недоступен: {exc}", kind="error")
            _log_to(self, "warning", "Модуль Ren'Py-хука недоступен: %s", exc)
            return
        installer = getattr(renpy_mod, "install_hook", None)
        if not callable(installer):
            self._set_status(
                "Модуль Ren'Py-хука недоступен: нет функции install_hook.",
                kind="error",
            )
            return

        self._set_status("Устанавливаю Ren'Py-хук…")
        hook_error = getattr(renpy_mod, "HookInstallError", None)
        try:
            state = installer(path)
        except Exception as exc:
            if hook_error is not None and isinstance(exc, hook_error):
                _log_to(self, "warning", "Ren'Py-хук не установлен: %s", exc)
            else:
                _log_to(self, "exception", "Ошибка установки Ren'Py-хука")
            self._set_status(f"Не удалось установить Ren'Py-хук: {exc}", kind="error")
            return

        installations = self._installations_from_state(state)
        if installations is None:
            installations = self._installed_games()
        exe = self._exe_for_game(installations, path)

        # Сначала сохраняем текущие правки UI, затем — цель буфера и режим.
        self._persist_overlay()
        mode_changed = self._capture_mode() != "hook"
        updates = {}
        if exe:
            updates["hook_clipboard_process"] = exe
        if mode_changed:
            updates["capture_mode"] = "hook"
        saved = self._store_settings(updates)

        if mode_changed:
            seg = _self_attr(self, "capture_mode_seg", None)
            if seg is not None:
                try:
                    seg.set(CAPTURE_MODE_KEYS["hook"])
                except Exception:
                    pass
            self._update_capture_hint()
        self._refresh_hook_status(installations)

        if not saved:
            return
        where = f": {exe}" if exe else ""
        text = (
            f"Ren'Py-хук установлен{where}. Запусти игру заново, если она уже открыта."
        )
        if mode_changed:
            text += " Режим захвата переключён на «Хуки»."
        self._set_status(text, kind="ok")
        _log_to(self, "info", "Ren'Py-хук установлен: %s (%s)", exe or "?", path)

    def _uninstall_renpy_hook(self):
        """Удаляет Ren'Py-хук из всех игр и восстанавливает файлы из бэкапа."""
        try:
            from brain.hooks import renpy_mod
        except Exception as exc:
            self._set_status(f"Модуль Ren'Py-хука недоступен: {exc}", kind="error")
            return
        uninstaller = getattr(renpy_mod, "uninstall_hook", None)
        if not callable(uninstaller):
            self._set_status(
                "Модуль Ren'Py-хука недоступен: нет функции uninstall_hook.",
                kind="error",
            )
            return

        before = self._installed_games()
        before_exes = {
            self._installation_exe(item).lower()
            for item in before
            if self._installation_exe(item)
        }
        hook_error = getattr(renpy_mod, "HookInstallError", None)
        try:
            summary = uninstaller()
        except Exception as exc:
            if hook_error is not None and isinstance(exc, hook_error):
                _log_to(self, "warning", "Ren'Py-хук не удалён: %s", exc)
            else:
                _log_to(self, "exception", "Ошибка удаления Ren'Py-хука")
            self._set_status(f"Не удалось удалить Ren'Py-хук: {exc}", kind="error")
            self._refresh_hook_status()
            return

        summary = summary if isinstance(summary, dict) else {}
        raw_errors = summary.get("errors")
        errors = (
            [str(err) for err in raw_errors if str(err).strip()]
            if isinstance(raw_errors, (list, tuple))
            else []
        )
        raw_removed = summary.get("removed")
        removed = list(raw_removed) if isinstance(raw_removed, (list, tuple)) else []
        raw_restored = summary.get("restored")
        restored = list(raw_restored) if isinstance(raw_restored, (list, tuple)) else []
        if "state" in summary:
            after = self._installations_from_state(summary.get("state")) or []
        else:
            after = self._installed_games()
        after_exes = {
            self._installation_exe(item).lower()
            for item in after
            if self._installation_exe(item)
        }
        removed_exes = before_exes - after_exes

        # Если установок не осталось или цель буфера указывала на удалённую игру —
        # сбрасываем hook_clipboard_process, иначе он указывал бы на несуществующий
        # процесс и буфер перестал бы ловиться.
        self._persist_overlay()
        settings = _self_attr(self, "settings", None) or {}
        target = str(settings.get("hook_clipboard_process") or "").strip()
        updates = {}
        if not after or (target and target.lower() in removed_exes):
            if target:
                updates["hook_clipboard_process"] = ""
        saved = self._store_settings(updates)
        self._refresh_hook_status(after)

        if not saved:
            return
        if errors:
            detail = "; ".join(errors[:3])
            if len(errors) > 3:
                detail += f" и ещё {len(errors) - 3}"
            # Запись могла быть снята из состояния, даже если файлы игры уже
            # отсутствовали (тогда removed пуст, но after пуст — хука больше нет).
            if removed or restored or not before or not after:
                self._set_status(
                    f"Ren'Py-хук удалён, но не всё прошло гладко: {detail}",
                    kind="warn",
                )
            else:
                self._set_status(
                    f"Не удалось удалить Ren'Py-хук: {detail}", kind="error"
                )
        elif not before and not after:
            self._set_status("Ren'Py-хук не установлен — удалять нечего.")
        elif restored:
            self._set_status(
                "Ren'Py-хук удалён. Файлы игры восстановлены из резервной копии.",
                kind="ok",
            )
        else:
            self._set_status("Ren'Py-хук удалён.", kind="ok")
        _log_to(
            self, "info",
            "Ren'Py-хук удалён: removed=%s restored=%s errors=%s",
            removed, restored, errors,
        )

    # --------------------------------------------------- буфер обмена
    def _clipboard_target(self, installations=None):
        """Эффективная цель защиты буфера: из настроек или первая игра."""
        settings = _self_attr(self, "settings", None) or {}
        target = str(settings.get("hook_clipboard_process") or "").strip()
        if target:
            return target
        if installations is None:
            installations = self._installed_games()
        for item in installations or []:
            if not isinstance(item, dict):
                continue
            exe = str(item.get("exe_name") or "").strip()
            if exe:
                return exe
        return ""

    def _update_clipboard_hint(self, installations=None):
        label = _self_attr(self, "clipboard_target_hint", None)
        if label is None:
            return
        try:
            target = self._clipboard_target(installations)
            label.configure(text=clipboard_target_hint_text(target))
        except Exception:
            pass

    # ------------------------------------------------ авто-OCR области экрана
    def _update_region_label(self):
        """Подпись области, доступность кнопок «Сбросить» и «Выбрать область…»."""
        settings = _self_attr(self, "settings", None) or {}
        region = settings.get("hook_screen_region")
        label = _self_attr(self, "screen_region_label", None)
        if label is not None:
            try:
                label.configure(text=format_region(region))
            except Exception:
                pass
        clear_btn = _self_attr(self, "clear_region_btn", None)
        if clear_btn is not None:
            try:
                clear_btn.configure(
                    state="normal" if _region_values(region) else "disabled"
                )
            except Exception:
                pass
        select_btn = _self_attr(self, "select_region_btn", None)
        if select_btn is not None:
            try:
                select_btn.configure(
                    state=(
                        "disabled"
                        if _self_attr(self, "_region_selecting", False)
                        else "normal"
                    )
                )
            except Exception:
                pass

    def _on_screen_toggle(self):
        """Чекбокс «Авто-OCR области экрана»: сохранить и подсказать, если рано."""
        var = _self_attr(self, "screen_hook_var", None)
        enabled = False
        if var is not None:
            try:
                enabled = bool(var.get())
            except Exception:
                enabled = False
        region = (_self_attr(self, "settings", None) or {}).get("hook_screen_region")
        if enabled and not _region_values(region):
            self._set_status(
                "Сначала выбери область экрана кнопкой «Выбрать область…».",
                kind="warn",
            )
        elif enabled and self._capture_mode() != "hook":
            self._set_status(
                "Авто-OCR работает только в режиме «Хуки». Переключи режим "
                "захвата на «Хуки (рекомендовано)».",
                kind="warn",
            )
        elif enabled:
            self._set_status(
                "Авто-OCR области включён — переводчик сам распознает текст "
                "в выбранной области.",
                kind="ok",
            )
        else:
            self._set_status("Авто-OCR области выключен.")
        self._schedule_persist()

    def _on_clipboard_toggle(self):
        """Чекбокс буфера: явно напомнить про Shift+C в Ren'Py-игре."""
        var = _self_attr(self, "clipboard_hook_var", None)
        enabled = False
        if var is not None:
            try:
                enabled = bool(var.get())
            except Exception:
                enabled = False
        if enabled:
            target = self._clipboard_target()
            if target:
                text = (
                    f"Буфер обмена включён. В игре {target} нажми Shift+C один "
                    "раз (появится «Clipboard voicing enabled»)."
                )
            else:
                text = (
                    "Буфер обмена включён. В Ren'Py нажми Shift+C в игре один раз; "
                    "в других играх — скопируй текст (Ctrl+C)."
                )
            try:
                if self._installed_games():
                    text += " Ren'Py-хук уже присылает реплики и без буфера."
            except Exception:
                pass
            self._set_status(text, kind="info")
        else:
            self._set_status("Буфер обмена выключен.")
        self._schedule_persist()

    def _select_screen_region(self):
        """Запускает окно выбора области (main.py --select-region) в отдельном процессе."""
        if _self_attr(self, "_region_selecting", False):
            self._set_status("Окно выбора области уже открыто.", kind="warn")
            return
        try:
            result_path = data_file("region_select.json")
        except Exception as exc:
            self._set_status(
                f"Не удалось подготовить файл результата: {exc}", kind="error"
            )
            return
        # Старый результат мог остаться от прошлой попытки — убираем, чтобы не
        # принять его за новый выбор, если окно закроется без записи.
        try:
            os.remove(result_path)
        except OSError:
            pass

        if getattr(sys, "frozen", False):
            cmd = [sys.executable, "--select-region", result_path]
        else:
            cmd = [
                sys.executable,
                os.path.join(app_root(), "main.py"),
                "--select-region",
                result_path,
            ]

        self._region_selecting = True
        self._region_proc = None
        select_btn = _self_attr(self, "select_region_btn", None)
        if select_btn is not None:
            try:
                select_btn.configure(state="disabled")
            except Exception:
                pass
        self._set_status(
            "Выдели ТОЛЬКО область с текстом диалога в окне игры (не лаунчер и "
            "не рабочий стол). Esc — отмена."
        )
        # Скрываем лаунчер на время выбора: иначе он занимает экран, и пользователь
        # легко выделяет вместо диалога собственный лаунчер/рабочий стол.
        self._hide_launcher_for_region()

        def worker():
            # -2 — не удалось запустить, -1 — таймаут, иначе код возврата процесса.
            returncode = -2
            try:
                proc = subprocess.Popen(
                    cmd, cwd=app_root(), creationflags=self._hidden_flags()
                )
                self._region_proc = proc
                try:
                    returncode = proc.wait(timeout=120)
                except subprocess.TimeoutExpired:
                    try:
                        proc.terminate()
                    except Exception:
                        pass
                    try:
                        proc.wait(timeout=5)
                    except Exception:
                        try:
                            proc.kill()
                        except Exception:
                            pass
                    returncode = -1
            except Exception:
                _log_to(self, "exception", "Не удалось запустить окно выбора области")
                returncode = -2
            finally:
                self._region_proc = None
            self._ui_call(self._on_region_selected, result_path, returncode)

        try:
            threading.Thread(target=worker, daemon=True).start()
        except Exception as exc:
            self._region_selecting = False
            self._restore_launcher_after_region()
            if select_btn is not None:
                try:
                    select_btn.configure(state="normal")
                except Exception:
                    pass
            self._set_status(
                f"Не удалось запустить выбор области: {exc}", kind="error"
            )

    def _hide_launcher_for_region(self):
        """Прячет окно лаунчера на время выбора области (Tk withdraw)."""
        try:
            self.withdraw()
        except Exception:
            pass

    def _restore_launcher_after_region(self):
        """Возвращает окно лаунчера после выбора области/ошибки."""
        try:
            self.deiconify()
        except Exception:
            pass
        try:
            self.lift()
        except Exception:
            pass

    def _on_region_selected(self, result_path, returncode=0):
        """Завершает выбор области: читает JSON, сохраняет регион и обновляет UI."""
        try:
            payload = None
            try:
                with open(result_path, "r", encoding="utf-8-sig") as handle:
                    data = json.load(handle)
                if isinstance(data, dict):
                    payload = data
            except (OSError, ValueError, TypeError):
                payload = None

            region = _region_values(payload.get("region")) if payload else None
            if region is not None:
                self._persist_overlay()
                saved = self._store_settings({
                    "hook_screen_region": [int(value) for value in region],
                    "hook_screen_enabled": True,
                })
                if saved:
                    var = _self_attr(self, "screen_hook_var", None)
                    if var is not None:
                        try:
                            var.set(True)
                        except Exception:
                            pass
                    text = f"Область сохранена: {format_region(region)}."
                    text += (
                        " Хочешь перевод поверх текста игры? Выбери "
                        "«Оформление» → «Позиция» → «Поверх текста игры»."
                    )
                    if self._capture_mode() != "hook":
                        self._set_status(
                            text + " Сейчас режим «Win+Shift+S» — переключи на "
                            "«Хуки», чтобы авто-OCR работал.",
                            kind="warn",
                        )
                    else:
                        self._set_status(
                            text + " Авто-OCR области включён.", kind="ok"
                        )
                    _log_to(
                        self, "info", "Область авто-OCR сохранена: %s",
                        format_region(region),
                    )
                    self._update_position_hint()
                return

            if payload and payload.get("cancelled"):
                self._set_status("Выбор области отменён.")
                return
            error = str((payload or {}).get("error") or "").strip()
            if error:
                self._set_status(
                    f"Не удалось выбрать область: {error}", kind="error"
                )
                return
            if returncode == -1:
                self._set_status(
                    "Окно выбора области не закрылось за 2 минуты — попробуй ещё раз.",
                    kind="warn",
                )
            elif returncode == -2:
                self._set_status(
                    "Не удалось запустить окно выбора области.", kind="error"
                )
            elif returncode == 0:
                self._set_status(
                    "Не удалось прочитать результат выбора области — попробуй ещё раз.",
                    kind="error",
                )
            else:
                self._set_status("Выбор области отменён.")
        except Exception as exc:
            _log_to(self, "exception", "Ошибка обработки выбора области")
            self._set_status(
                f"Не удалось сохранить область экрана: {exc}", kind="error"
            )
        finally:
            self._region_selecting = False
            self._restore_launcher_after_region()
            self._update_region_label()

    def _clear_screen_region(self):
        """Сбрасывает выбранную область и выключает авто-OCR области."""
        self._persist_overlay()
        saved = self._store_settings({
            "hook_screen_region": None,
            "hook_screen_enabled": False,
        })
        if not saved:
            return
        var = _self_attr(self, "screen_hook_var", None)
        if var is not None:
            try:
                var.set(False)
            except Exception:
                pass
        self._update_region_label()
        self._update_position_hint()
        if self._overlay_position_value() == "region":
            self._set_status(
                "Область экрана сброшена. Авто-OCR области выключен, а режиму "
                "«Поверх текста игры» снова нужна область — выбери её заново.",
                kind="warn",
            )
        else:
            self._set_status(
                "Область экрана сброшена. Авто-OCR области выключен.", kind="ok"
            )

    # ------------------------------------------------ Ollama: модель и скачивание
    def _preselect_ollama_model(self):
        model = self.settings.get("ollama_model", DEFAULT_OLLAMA_MODEL)
        if model not in OLLAMA_MODELS:
            # В старых настройках могла остаться модель, которой больше нет в
            # списке (например gemma2:9b) — молча переходим на «Баланс».
            model = DEFAULT_OLLAMA_MODEL
        self.ollama_model_var.set(model)
        self.ollama_menu.set(OLLAMA_MODELS[model])

    def _on_ollama_model_changed(self, label):
        model = MODEL_BY_LABEL.get(label)
        if model is None:
            return
        self.ollama_model_var.set(model)
        self._schedule_persist()
        self._set_status("Проверяю Ollama и модель...")
        self._check_ollama_async(
            lambda state: self._after_model_selected(model, state)
        )

    def _after_model_selected(self, model, state):
        if not state.get("api"):
            self._set_status(
                "Ollama не запущена — сначала установи и запусти её.", kind="warn"
            )
            return
        self._check_ollama_model_async(
            model, lambda installed: self._on_model_checked(model, installed)
        )

    def _on_model_checked(self, model, installed):
        if installed:
            model_kind = OLLAMA_MODEL_KINDS.get(model, "")
            note = (
                " Это универсальная модель: лор и род могут определяться хуже."
                if model_kind == "универсальная"
                else ""
            )
            self._set_status(f"Модель {model} готова к использованию.{note}", kind="ok")
        else:
            self._set_status(f"Модели {model} нет — начинаю загрузку.", kind="info")
            self._start_model_download()

    # ------------------------------------------------------- Ollama: проверка
    def _ollama_status(self):
        """CLI + сервис Ollama. Блокирующая проверка — вызывать из потока."""
        cli_path = shutil.which("ollama")
        api_ok = False
        version = ""
        try:
            response = requests.get(
                f"{OLLAMA_HOST}/api/version", timeout=OLLAMA_PING_TIMEOUT
            )
            if response.status_code == 200:
                api_ok = True
                version = str((response.json() or {}).get("version") or "")
        except Exception:
            api_ok = False
        return {"cli": cli_path, "api": api_ok, "version": version}

    def _check_ollama_async(self, on_done=None):
        if self._ollama_checking:
            return
        self._ollama_checking = True

        def worker():
            state = self._ollama_status()
            self._ui_call(self._on_ollama_state, state, on_done)

        threading.Thread(target=worker, daemon=True).start()

    def _on_ollama_state(self, state, on_done=None):
        self._ollama_checking = False
        self._ollama_state = state
        self._ollama_checked_at = time.time()
        self._update_ollama_banner()
        if callable(on_done):
            on_done(state)

    def _update_ollama_banner(self):
        """Показывает баннер, если для Ollama что-то не готово."""
        state = self._ollama_state
        if self._provider() != "ollama" or not state:
            self.ollama_banner.pack_forget()
            return
        if state.get("api"):
            self.ollama_banner.pack_forget()
            return

        if state.get("cli"):
            text = (
                "Ollama установлена, но сервис не запущен. Запусти Ollama "
                "(из меню «Пуск») и нажми «Проверить снова»."
            )
        else:
            text = (
                "Ollama не установлена. Скачайте для локального перевода. "
                "После установки запусти Ollama и нажми «Проверить снова»."
            )
        self.ollama_banner_label.configure(text=text)
        self.ollama_banner.pack(fill="x", pady=(0, 8))

    def _open_ollama_download(self):
        try:
            webbrowser.open(OLLAMA_DOWNLOAD_URL, new=2)
            self._set_status(
                "Открыл страницу загрузки Ollama. После установки нажми «Проверить снова».",
            )
        except Exception as exc:
            self._set_status(f"Не удалось открыть браузер: {exc}", kind="error")

    # --------------------------------------------------- Ollama: список моделей
    def _ollama_models(self):
        try:
            response = requests.get(f"{OLLAMA_HOST}/api/tags", timeout=OLLAMA_MODEL_TIMEOUT)
            if response.status_code != 200:
                return []
            payload = response.json() or {}
            return [
                str(item.get("name") or item.get("model") or "")
                for item in (payload.get("models") or [])
            ]
        except Exception:
            return []

    def _ollama_installed(self, model):
        """True, если модель уже скачана. API — основной путь, CLI — запасной."""
        for name in self._ollama_models():
            if model_names_match(name, model):
                return True
        if self._ollama_state and self._ollama_state.get("api"):
            return False
        try:
            result = subprocess.run(
                ["ollama", "list"], capture_output=True, text=True, timeout=20
            )
            return model in (result.stdout or "")
        except Exception:
            return False

    def _check_ollama_model_async(self, model, callback):
        def worker():
            installed = self._ollama_installed(model)
            self._ui_call(callback, installed)

        threading.Thread(target=worker, daemon=True).start()

    # ------------------------------------------------- Ollama: загрузка модели
    def _show_download_card(self, model):
        self._dl_target = 0.0
        self._dl_shown = 0.0
        if self._dl_anim_job is not None:
            try:
                self.after_cancel(self._dl_anim_job)
            except Exception:
                pass
            self._dl_anim_job = None
        self.dl_status.configure(
            text=f"Скачиваю модель {model} — можно продолжать настройку.",
            text_color=TEXT,
        )
        self.dl_percent.configure(text="0%")
        self.dl_eta.configure(text="")
        self.dl_progress.configure(mode="determinate")
        self.dl_progress.set(0)
        self.dl_cancel_btn.configure(state="normal")
        self.dl_hint.configure(text="Можно продолжать настройку — загрузка идёт в фоне.")
        self._dl_clear_log()
        try:
            # Карточка загрузки встаёт после «Захвата текста», чтобы выбор режима
            # и настройка хуков оставались на виду во время скачивания модели.
            anchor = _self_attr(self, "_capture_card", None) or self._provider_card
            self.download_card.pack(fill="x", padx=8, pady=6, after=anchor)
            self.body._parent_canvas.yview_moveto(0.0)
        except Exception:
            pass
        self._dl_log(f"Модель: {model}")
        self._dl_log("Соединяюсь с Ollama (POST /api/pull)...")

    def _dl_clear_log(self):
        self.dl_log.configure(state="normal")
        self.dl_log.delete("1.0", "end")
        self.dl_log.configure(state="disabled")

    def _dl_log(self, line):
        if not line:
            return
        try:
            self.dl_log.configure(state="normal")
            self.dl_log.insert("end", f"{time.strftime('%H:%M:%S')}  {line}\n")
            self.dl_log.see("end")
            self.dl_log.configure(state="disabled")
        except Exception:
            pass

    def _dl_tracker_update(self, info):
        """Обновляет цифры прогресса; полоска двигается плавно в _dl_animate."""
        try:
            fraction = info.get("fraction")
            if fraction is None:
                self._dl_target = 0.0
                if str(self.dl_progress.cget("mode")) != "indeterminate":
                    self.dl_progress.configure(mode="indeterminate")
                    self.dl_progress.start()
                self.dl_percent.configure(text="…")
                self.dl_eta.configure(text="")
                return

            fraction = max(0.0, min(1.0, float(fraction)))
            # Только вперёд: когда Ollama объявляет новый слой, знаменатель растёт
            # и «честный» процент падает — визуально это и было дёрганьем.
            self._dl_target = max(self._dl_target, fraction)

            parts = [
                f"{format_bytes(info.get('completed'))} / {format_bytes(info.get('total'))}",
                f"{fraction * 100:.0f}%",
            ]
            if info.get("speed"):
                parts.append(format_speed(info["speed"]))
            self.dl_percent.configure(text="   ·   ".join(parts))

            extra = []
            if info.get("remaining") is not None:
                extra.append(f"осталось {format_bytes(info['remaining'])}")
            if info.get("eta") is not None:
                extra.append(format_duration(info["eta"]))
            self.dl_eta.configure(text="   ·   ".join(extra) if extra else "")

            if self._dl_anim_job is None:
                self._dl_animate()
        except Exception:
            pass

    def _dl_animate(self):
        """Плавно подтягивает полоску к цели (шаг ~80 мс) вместо скачков."""
        try:
            if self._dl_shown < self._dl_target - 0.0005:
                step = max(0.004, (self._dl_target - self._dl_shown) * 0.2)
                self._dl_shown = min(self._dl_target, self._dl_shown + step)
                self.dl_progress.configure(mode="determinate")
                self.dl_progress.set(self._dl_shown)
                self._dl_anim_job = self.after(80, self._dl_animate)
            else:
                self._dl_anim_job = None
        except Exception:
            self._dl_anim_job = None

    def _dl_progress_update(self, status=None, completed=None, total=None):
        try:
            if status:
                self.dl_status.configure(text=status)
            if total:
                fraction = max(0.0, min(1.0, float(completed or 0) / float(total)))
                self.dl_progress.configure(mode="determinate")
                self.dl_progress.set(fraction)
                self.dl_percent.configure(
                    text=(
                        f"{format_bytes(completed)} / {format_bytes(total)}"
                        f"   ·   {fraction * 100:.0f}%"
                    )
                )
            else:
                if str(self.dl_progress.cget("mode")) != "indeterminate":
                    self.dl_progress.configure(mode="indeterminate")
                    self.dl_progress.start()
                self.dl_percent.configure(text="…")
        except Exception:
            pass

    def _start_model_download(self):
        model = self.ollama_model_var.get().strip()
        if not model:
            return
        if self._downloading_model:
            self._set_status(
                f"Уже скачивается модель {self._downloading_model}.", kind="warn"
            )
            return

        state = self._ollama_state
        if not state or not state.get("api"):
            self._set_status(
                "Ollama не запущена: установи/запусти её и нажми «Проверить снова».",
                kind="error",
            )
            self._update_ollama_banner()
            return

        self._downloading_model = model
        self._download_cancel.clear()
        self._show_download_card(model)
        self._set_status(f"Скачивание модели {model}...")

        def worker():
            try:
                self._download_via_api(model)
            except Exception as exc:
                self._ui_call(self._dl_log, f"Загрузка через API не удалась: {exc}")
                self._download_via_cli(model)

        threading.Thread(target=worker, daemon=True).start()

    def _download_via_api(self, model):
        """Потоковая загрузка через Ollama API: прогресс, объём, скорость, ETA."""
        payload = {"model": model, "name": model, "stream": True}
        tracker = DownloadTracker()
        last_status = None
        last_emit = 0.0
        with requests.post(
            f"{OLLAMA_HOST}/api/pull", json=payload, stream=True, timeout=(5, 60)
        ) as response:
            if response.status_code != 200:
                body = (response.text or "")[:200]
                raise RuntimeError(f"HTTP {response.status_code}: {body}")
            for raw in response.iter_lines():
                if self._download_cancel.is_set():
                    self._ui_call(self._dl_log, "Отменено пользователем.")
                    self._ui_call(self._finish_download, False, "Загрузка отменена.")
                    return
                if not raw:
                    continue
                try:
                    event = json.loads(raw.decode("utf-8", "replace"))
                except ValueError:
                    continue
                if event.get("error"):
                    raise RuntimeError(str(event["error"]))

                status = str(event.get("status") or "")
                digest = str(event.get("digest") or "")
                info = tracker.update(
                    digest=digest,
                    completed=event.get("completed"),
                    total=event.get("total"),
                )
                if status and status != last_status:
                    last_status = status
                    self._ui_call(self._dl_log, status)

                # Обновляем полоску не чаще 5 раз в секунду, иначе очередь
                # UI-колбэков забивается тысячами событий Ollama.
                now = time.monotonic()
                if now - last_emit >= 0.2:
                    last_emit = now
                    self._ui_call(self._dl_tracker_update, info)

        self._ui_call(self._dl_log, "Загрузка завершена.")
        self._ui_call(self._finish_download, True, "")

    def _download_via_cli(self, model):
        """Запасной путь: `ollama pull` без API (прогресс — по списку моделей)."""
        executable = shutil.which("ollama")
        if not executable:
            self._ui_call(self._finish_download, False, "Ollama не найдена — установите её.")
            return
        self._ui_call(self._dl_log, "Пробую запасной путь: ollama pull (CLI)...")
        self._ui_call(self._dl_progress_update, "Загрузка через CLI...", None, None)
        try:
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            proc = subprocess.Popen(
                [executable, "pull", model],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                creationflags=flags,
            )
            self.ollama_pull_proc = proc
            while proc.poll() is None:
                if self._download_cancel.is_set():
                    proc.terminate()
                    break
                time.sleep(3)
                if self._ollama_installed(model):
                    break
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except Exception:
                    proc.kill()

            if self._download_cancel.is_set():
                self._ui_call(self._finish_download, False, "Загрузка отменена.")
                return
            if self._ollama_installed(model):
                self._ui_call(self._dl_log, "Модель появилась в списке Ollama.")
                self._ui_call(self._finish_download, True, "")
            else:
                self.after(
                    0, self._finish_download, False,
                    "Не удалось скачать модель через CLI — проверь журнал.",
                )
        except Exception as exc:
            self._ui_call(self._finish_download, False, f"Ошибка CLI-загрузки: {exc}")
        finally:
            self.ollama_pull_proc = None

    def _cancel_download(self):
        if not self._downloading_model:
            return
        self._download_cancel.set()
        self.dl_cancel_btn.configure(state="disabled")
        self.dl_status.configure(text="Останавливаю загрузку...")

    def _finish_download(self, ok, message=""):
        model = self._downloading_model or self.ollama_model_var.get().strip()
        self._downloading_model = None
        self._download_cancel.clear()
        if self._dl_anim_job is not None:
            try:
                self.after_cancel(self._dl_anim_job)
            except Exception:
                pass
            self._dl_anim_job = None
        self._dl_target = 1.0 if ok else self._dl_shown
        try:
            self.dl_progress.stop()
        except Exception:
            pass
        try:
            self.dl_progress.configure(mode="determinate")
            self.dl_cancel_btn.configure(state="disabled")
        except Exception:
            pass

        if ok:
            self._dl_shown = 1.0
            self.dl_progress.set(1.0)
            self.dl_percent.configure(text="100% · готово")
            self.dl_eta.configure(text="")
            self.dl_status.configure(text=f"Модель {model} скачана.", text_color=SUCCESS)
            self.dl_hint.configure(text="Теперь можно нажать «Запустить переводчик».")
            self._dl_log("Готово.")
            self._set_status(
                f"Модель {model} готова. Нажми «Запустить переводчик».", kind="ok"
            )
        else:
            self.dl_eta.configure(text="")
            self.dl_status.configure(
                text=message or "Загрузка не удалась.", text_color=ERROR
            )
            self.dl_hint.configure(text="Проверь консоль выше и попробуй ещё раз.")
            self._set_status(message or "Не удалось скачать модель.", kind="error")

    # ------------------------------------------------------------ оформление
    def _on_theme_changed(self, label):
        if self._downloading_model:
            self._set_status("Дождись окончания загрузки — потом сменим тему.", kind="warn")
            try:
                self.theme_menu.set(THEME_KEYS.get(self._theme, "Фиолетовая"))
            except Exception:
                pass
            return

        name = THEME_LABELS.get(label, "violet")
        if name == self._theme:
            return

        self._persist_now()  # сначала сохраняем текущие правки
        merged = dict(self.settings)
        merged["launcher_theme"] = name
        try:
            self.settings = save_settings(merged)
        except Exception as exc:
            self._set_status(f"Не удалось сохранить тему: {exc}", kind="error")
            return

        self._rebuild_ui()
        self._set_status(f"Тема «{label}» применена.", kind="ok")

    def _get_scroll_position(self):
        """Текущая позиция прокрутки (0..1) или 0.0, если окна ещё нет."""
        try:
            return float(self.body._parent_canvas.yview()[0])
        except Exception:
            return 0.0

    def _set_scroll_position(self, position):
        try:
            self.update_idletasks()
            value = max(0.0, min(1.0, float(position)))
            self.body._parent_canvas.yview_moveto(value)
        except Exception:
            pass

    def _rebuild_ui(self):
        """Пересобирает окно после смены палитры, сохраняя позицию прокрутки."""
        position = self._get_scroll_position()
        self._theme = apply_theme(self.settings.get("launcher_theme", "violet"))
        for child in self.winfo_children():
            child.destroy()
        self.configure(fg_color=BG)
        self._build_ui()
        self._apply_settings_to_ui()
        self._refresh_data_location()
        self._refresh_log()
        self._update_ollama_banner()
        # Виджеты созданы заново со стоковыми состояниями: если переводчик уже
        # работает, надо вернуть disabled/«Остановить» — иначе его не остановить.
        self._sync_run_buttons()
        # Раньше здесь был yview_moveto(0.0) — смена темы отбрасывала к началу.
        self._set_scroll_position(position)

    # ------------------------------------------------------------------ ярлык
    def _shortcut_path(self):
        return os.path.join(desktop_dir(), "Гаджет Будущего.lnk")

    def _ensure_shortcut_async(self):
        """Создаёт ярлык при первом запуске собранного exe (если включено)."""
        if not bool(self.settings.get("create_shortcut", True)):
            return
        if not getattr(sys, "frozen", False):
            return
        lnk = self._shortcut_path()
        if os.path.exists(lnk):
            return

        def worker():
            path = create_shortcut(lnk)
            self._ui_call(self._on_shortcut_created, path, False)

        threading.Thread(target=worker, daemon=True).start()

    def _create_shortcut_now(self):
        lnk = self._shortcut_path()
        try:
            self.shortcut_hint.configure(text="Создаю ярлык...", text_color=MUTED)
        except Exception:
            pass

        def worker():
            path = create_shortcut(lnk)
            self._ui_call(self._on_shortcut_created, path, True)

        threading.Thread(target=worker, daemon=True).start()

    def _on_shortcut_created(self, path, manual):
        if path:
            try:
                self.shortcut_hint.configure(
                    text="Ярлык на рабочем столе создан.", text_color=SUCCESS
                )
            except Exception:
                pass
            if manual:
                self._set_status("Ярлык создан на рабочем столе.", kind="ok")
        else:
            try:
                self.shortcut_hint.configure(
                    text="Не удалось создать ярлык.", text_color=ERROR
                )
            except Exception:
                pass
            if manual:
                self._set_status(
                    "Не удалось создать ярлык. Проверь, что рабочий стол доступен "
                    "на запись и что PowerShell не заблокирован политикой.",
                    kind="error",
                )

    # --------------------------------------------------------- запуск/остановка
    def _hidden_flags(self):
        return subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0

    def _spawn_process(self, cmd):
        try:
            self.process = subprocess.Popen(
                cmd, cwd=app_root(), creationflags=self._hidden_flags()
            )
        except Exception as e:
            self._launch_pending = False
            self._set_status(f"Ошибка запуска: {e}", kind="error")
            self._sync_run_buttons()
            return False
        self._launch_pending = False
        self._sync_run_buttons()
        # Текст зависит от режима захвата: в hook-режиме Win+Shift+S — запасной
        # вариант, а не основной способ (см. launch_status_text).
        self._set_status(launch_status_text(self.settings), kind="ok")
        self._scroll_to_log()
        return True

    def _scroll_to_log(self):
        """Прокручивает лаунчер к карточке журнала после запуска."""
        try:
            self.update_idletasks()
            self.body._parent_canvas.yview_moveto(1.0)
        except Exception:
            pass

    def _launch_with_model(self, cmd, installed):
        if not self._launch_pending:
            # Пользователь успел нажать «Остановить», пока шла проверка модели.
            self._set_status("Запуск отменён.", kind="warn")
            return
        model = self.ollama_model_var.get().strip()
        if not installed:
            self._launch_pending = False
            self._sync_run_buttons()
            self._set_status(
                f"Модели {model} нет — запускаю загрузку. После окончания нажми "
                "«Запустить» ещё раз.",
                kind="warn",
            )
            self._start_model_download()
            return
        self._spawn_process(cmd)

    def launch(self):
        if self.process and self.process.poll() is None:
            self._set_status("Переводчик уже запущен.", kind="warn")
            return
        if self._launch_pending:
            self._set_status(
                "Запуск уже выполняется — дождись проверки модели.", kind="warn"
            )
            return

        provider = self._provider()
        api_key = self.api_key_var.get().strip()

        if provider == "deepseek" and not api_key:
            self._set_status("Для DeepSeek нужен API-ключ.", kind="error")
            return

        self._persist_overlay()

        cmd = self._build_translator_command()
        if not cmd:
            self._set_status("Не найден main.py или GadgetOfTheFuture.exe.", kind="error")
            return

        if self.settings.get("overlay_enabled", True) is False:
            self._set_status(
                "Оверлей выключен в настройках — перевод будет только в журнале.",
                kind="warn",
            )

        # С этого момента запуск «в процессе»: кнопки должны это показывать,
        # даже если проверка модели ещё идёт в фоне.
        self._launch_pending = True
        self._sync_run_buttons()

        if provider == "ollama":
            state = self._ollama_state
            if state is None:
                # Ещё не проверяли (или проверка ещё идёт) — не блокируем UI.
                self._launch_pending = False
                self._sync_run_buttons()
                self._set_status("Проверяю Ollama, нажми «Запустить» ещё раз.", kind="warn")
                self._check_ollama_async()
                return
            if not state.get("api"):
                self._launch_pending = False
                self._sync_run_buttons()
                self._update_ollama_banner()
                self._set_status(
                    "Ollama не запущена. Установи её (кнопка «Скачать Ollama») или "
                    "запусти сервис и нажми «Проверить снова».",
                    kind="error",
                )
                return
            self._set_status("Проверка модели...")
            self._check_ollama_model_async(
                self.settings.get("ollama_model", ""),
                lambda installed: self._launch_with_model(cmd, installed),
            )
            return

        self._spawn_process(cmd)

    def test_overlay(self):
        """Показывает тестовую карточку оверлея (отдельный короткий процесс)."""
        if self._test_process and self._test_process.poll() is None:
            return
        self._persist_overlay()
        if getattr(sys, "frozen", False):
            cmd = [sys.executable, "--overlay-test", "--seconds", "5"]
        else:
            cmd = [sys.executable, os.path.join(app_root(), "main.py"),
                   "--overlay-test", "--seconds", "5"]
        try:
            self._test_process = subprocess.Popen(
                cmd, cwd=app_root(), creationflags=self._hidden_flags()
            )
            self.test_overlay_btn.configure(state="disabled")
            self._set_status(
                "Тестовый оверлей показан на 5 секунд. Если его не видно — "
                "проверь, не запущен ли лаунчер с правами администратора.",
            )
            self.after(6000, lambda: self.test_overlay_btn.configure(state="normal"))
        except Exception as exc:
            self._set_status(f"Не удалось показать оверлей: {exc}", kind="error")

    def _terminate_process(self):
        proc = self.process
        self.process = None
        if not proc or proc.poll() is not None:
            return
        try:
            proc.terminate()
        except Exception:
            pass
        try:
            proc.wait(timeout=3)
        except Exception:
            try:
                proc.kill()
                proc.wait(timeout=2)
            except Exception:
                pass

    def stop(self):
        # Если запуск ещё идёт (проверка модели), процесса может не быть:
        # отменяем ожидание, чтобы фоновая проверка его не запустила.
        cancelled_pending = False
        if self._launch_pending and not (self.process and self.process.poll() is None):
            self._launch_pending = False
            cancelled_pending = True
        self._terminate_process()
        self._sync_run_buttons()
        if cancelled_pending:
            self._set_status("Запуск отменён.", kind="warn")
        else:
            self._set_status("Остановлено.", kind="ok")

    def _on_close(self):
        if self._downloading_model:
            self._download_cancel.set()
            proc = self.ollama_pull_proc
            if proc and proc.poll() is None:
                try:
                    proc.terminate()
                except Exception:
                    pass
        self._terminate_process()
        if self._test_process and self._test_process.poll() is None:
            try:
                self._test_process.terminate()
            except Exception:
                pass
        region_proc = _self_attr(self, "_region_proc", None)
        if region_proc is not None and region_proc.poll() is None:
            try:
                region_proc.terminate()
            except Exception:
                pass
        self.destroy()

    def _build_translator_command(self):
        if getattr(sys, "frozen", False):
            # В собранном .exe нет отдельного main.py — запускаем самих себя
            # с флагом --run-translator (main.py при импорте начнёт перевод).
            return [sys.executable, "--run-translator"]
        main_py = os.path.join(app_root(), "main.py")
        if not os.path.exists(main_py):
            return None
        return [sys.executable, main_py]

    # ------------------------------------------------------------- данные/лог
    def _refresh_data_location(self):
        try:
            hint = data_location_hint()
        except Exception as exc:
            hint = f"(не удалось определить: {exc})"
        self.data_label.configure(
            text="Память диалога, персонажи, глоссарий, настройки и журнал "
                 f"лежат здесь: {hint}"
        )
        self.log_hint.configure(text=os.path.basename(log_file_path()))

    def _open_data_dir(self):
        from brain.paths import ensure_data_dir

        path = ensure_data_dir()
        try:
            os.startfile(path)  # noqa: S606  (Открыть папку в Проводнике)
        except Exception as exc:
            self._set_status(f"Не удалось открыть папку: {exc}", kind="error")

    def _open_log_file(self):
        path = log_file_path()
        try:
            if not os.path.exists(path):
                open(path, "a", encoding="utf-8").close()
            os.startfile(path)  # noqa: S606
        except Exception as exc:
            self._set_status(f"Не удалось открыть лог: {exc}", kind="error")

    def _read_log_tail(self, lines=40):
        path = log_file_path()
        if not os.path.exists(path):
            return ""
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                content = f.readlines()
            return "".join(content[-lines:]).strip()
        except OSError:
            return ""

    def _refresh_log(self):
        text = self._read_log_tail()
        signature = (len(text), text[-80:])
        if signature == self._log_sig:
            return
        self._log_sig = signature
        self.log_box.configure(state="normal")
        self.log_box.delete("1.0", "end")
        self.log_box.insert("1.0", text or "Журнал пока пуст. Запусти переводчик.")
        self.log_box.configure(state="disabled")
        self.log_box.see("end")

    def _sync_run_buttons(self):
        """Приводит кнопки в соответствие с реальным состоянием запуска.

        Учитывает три состояния:
        * переводчик работает (процесс жив) — «Остановить» доступна;
        * запуск в процессе (проверяется модель) — «Запустить» заблокирована,
          «Остановить» доступна и отменяет ожидание;
        * ничего не запущено — как обычно.

        Нужно после пересборки окна (смена темы): новые виджеты создаются
        активными, и раньше при работающем переводчике «Остановить» оказывалась
        недоступной, а нажатие «Запустить» просто писало «уже запущен».
        """
        running = self.process is not None and self.process.poll() is None
        pending = bool(_self_attr(self, "_launch_pending", False)) and not running
        testing = self._test_process is not None and self._test_process.poll() is None

        try:
            self.launch_btn.configure(state="disabled" if (running or pending) else "normal")
            self.stop_btn.configure(state="normal" if (running or pending) else "disabled")
        except Exception:
            pass
        try:
            self.test_overlay_btn.configure(state="disabled" if testing else "normal")
        except Exception:
            pass

        if running:
            self._set_status(
                "Переводчик уже запущен. Остановить можно кнопкой «Остановить».",
                kind="ok",
            )
        elif pending:
            self._set_status(
                "Запускаю переводчик: проверяю модель. «Остановить» отменит запуск.",
                kind="info",
            )

    def _poll_state(self):
        """Обновляет журнал и следит за завершением процесса."""
        self._refresh_log()
        if self.process is not None and self.process.poll() is not None:
            code = self.process.returncode
            self.process = None
            self._sync_run_buttons()
            self._set_status(
                f"Переводчик завершился (код {code}). Подробности — в журнале.",
                kind="warn" if code else "info",
            )
        try:
            self.after(1200, self._poll_state)
        except Exception:
            pass

    # ------------------------------------------------ безопасные UI-колбэки
    def _ui_call(self, fn, *args):
        """Ставит колбэк в очередь: выполнится в UI-потоке (см. _drain_ui_queue)."""
        try:
            self._ui_queue.put((fn, args))
        except Exception:
            pass

    def _drain_ui_queue(self):
        while True:
            try:
                fn, args = self._ui_queue.get_nowait()
            except queue.Empty:
                break
            try:
                fn(*args)
            except Exception:
                self.log.exception("Ошибка UI-колбэка из фонового потока")
        try:
            self.after(80, self._drain_ui_queue)
        except Exception:
            pass


if __name__ == "__main__":
    app = TranslatorLauncher()
    app.mainloop()
