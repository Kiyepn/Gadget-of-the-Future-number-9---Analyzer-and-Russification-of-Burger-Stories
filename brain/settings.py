# brain/settings.py
"""Пользовательские настройки: провайдер перевода, ключ, параметры оверлея.

Файл: <data>/settings.json (попадает в .gitignore, в релизную сборку не
копируется). API-ключ DeepSeek хранится зашифрованным через DPAPI — см.
brain/secrets_dpapi.py.

В v1.4.2 добавлены настройки оверлея, потому что интерфейс переехал из
консоли в отдельное окно поверх игры.
"""
import json
import logging
import os

from brain import secrets_dpapi
from brain.ocr_providers import DEFAULT_PROVIDER, PROVIDERS
from brain.paths import data_file, ensure_data_dir

_ENC_PREFIX = "dpapi:"

DEFAULT_SETTINGS = {
    # --- провайдер перевода ---
    "provider": "ollama",                     # "ollama" | "deepseek"
    "ollama_model": "translategemma:4b",
    "deepseek_model": "deepseek-chat",
    "api_key": "",                            # в файле лежит в виде "dpapi:<base64>"
    "ocr_provider": DEFAULT_PROVIDER,         # "windows" (по умолчанию) | "easyocr"
    "ocr_gpu": "auto",                        # "auto" | "gpu" | "cpu" (только easyocr)

    # --- оверлей перевода ---
    "overlay_enabled": True,
    "overlay_position": "bottom-center",      # см. OVERLAY_POSITIONS
    "overlay_opacity": 0.93,                  # 0.3 .. 1.0
    "overlay_font_size": 18,                  # 11 .. 40
    "overlay_width": 640,                     # 320 .. 1400
    "overlay_duration": 12.0,                 # секунд до автоскрытия
    "overlay_show_source": True,              # показывать оригинал EN
    "overlay_accent": "violet",               # = launcher_theme (единая тема)

    # --- лаунчер ---
    "launcher_theme": "violet",               # см. LAUNCHER_THEMES
    "create_shortcut": True,                  # ярлык на рабочем столе (собранный exe)

    # --- захват текста (v1.7.0) ---
    # "hook" — автоматический захват (Ren'Py-хук / буфер / авто-OCR области),
    # "screenshot" — классический Win+Shift+S. В hook-режиме Win+Shift+S
    # остаётся запасным вариантом (см. main._hook_capture_loop).
    "capture_mode": "hook",
    "hook_renpy_enabled": True,               # слушать Ren'Py-хук, если он установлен
    "hook_clipboard_enabled": False,          # явное включение захвата из буфера обмена
    "hook_clipboard_process": "",             # exe игры для защиты буфера от чужих данных
    # TextractorCLI (v1.7.0): нативные Win32-движки (Steins;Gate, Kirikiri, ...).
    # Продвинутый источник: путь к CLI, процесс игры (или PID) и H-код-фильтр.
    "hook_textractor_enabled": False,
    "hook_textractor_path": "",               # TextractorCLI.exe; пусто — поиск рядом/exe
    "hook_textractor_process": "",            # exe игры для автоопределения PID (Game.exe)
    "hook_textractor_pid": 0,                 # явный PID; 0 — искать по process
    "hook_textractor_hook": "",               # H-код или маска (HW-4*14); пусто — любой
    "hook_screen_enabled": False,             # авто-OCR выбранной области экрана
    "hook_screen_region": None,               # [x, y, w, h] в физических пикселях
    # exe игры для авто-OCR, если Ren'Py-хук не установлен (например, Game.exe
    # у Steins;Gate). Пусто — цель определяется по активному окну.
    "hook_screen_process": "",
    "hook_screen_interval": 0.7,              # как часто снимать область, секунды
    "hook_merge_delay": 0.15,                 # задержка склейки/стабилизации готового текста
    "hook_screen_stable_seconds": 0.7,        # OCR: сколько текст должен не меняться
    "hook_dedupe_window": 15.0,               # окно подавления повторов, секунды
    "hook_max_chars": 4000,                   # слишком длинный текст не переводим
    "hook_min_chars": 2,                      # слишком короткий текст не переводим

    # --- прочее ---
    "log_level": "INFO",
}

OVERLAY_POSITIONS = (
    "bottom-center", "top-center", "center",
    "top-left", "top-right", "bottom-left", "bottom-right",
    # v1.7.0: перевод поверх текста новеллы — окно занимает область
    # hook_screen_region (выбранную в лаунчере для авто-OCR).
    "region",
)
OVERLAY_ACCENTS = ("violet", "blue", "green", "orange", "crimson", "mono")
LAUNCHER_THEMES = ("violet", "blue", "green", "orange", "crimson", "mono")
CAPTURE_MODES = ("hook", "screenshot")


def _sanitize_region(value):
    """Проверяет область экрана ``[x, y, w, h]``; None, если она некорректна."""
    if not isinstance(value, (list, tuple)) or len(value) != 4:
        return None
    try:
        x, y, width, height = (int(v) for v in value)
    except (TypeError, ValueError):
        return None
    if abs(x) > 20000 or abs(y) > 20000:
        return None
    if width < 16 or height < 16 or width > 20000 or height > 20000:
        return None
    return [x, y, width, height]


def settings_path():
    return data_file("settings.json")


def _clamp(value, low, high, fallback):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return fallback
    return max(low, min(high, number))


def _sanitize(settings):
    """Приводит значения к допустимым диапазонам, чтобы кривой JSON не ломал UI."""
    data = dict(DEFAULT_SETTINGS)
    data.update({k: v for k, v in settings.items() if v is not None})

    if data.get("provider") not in ("ollama", "deepseek"):
        data["provider"] = "ollama"
    ocr_provider = data.get("ocr_provider")
    if isinstance(ocr_provider, str):
        ocr_provider = ocr_provider.strip().lower()
    if ocr_provider not in PROVIDERS:
        ocr_provider = DEFAULT_PROVIDER
    data["ocr_provider"] = ocr_provider
    if data.get("ocr_gpu") not in ("auto", "gpu", "cpu"):
        data["ocr_gpu"] = "auto"
    if data.get("overlay_position") not in OVERLAY_POSITIONS:
        data["overlay_position"] = DEFAULT_SETTINGS["overlay_position"]

    # Единая система оформления: тема лаунчера задаёт и цвет карточки перевода.
    # Старые файлы могли иметь только overlay_accent — используем его как тему,
    # чтобы после обновления цвет не «сбросился» на фиолетовый.
    theme = data.get("launcher_theme")
    if not (isinstance(theme, str) and theme.strip()):
        theme = data.get("overlay_accent")
    if isinstance(theme, str):
        theme = theme.strip().lower()
    if theme not in LAUNCHER_THEMES:
        theme = DEFAULT_SETTINGS["launcher_theme"]
    data["launcher_theme"] = theme
    data["overlay_accent"] = theme
    data["create_shortcut"] = bool(data.get("create_shortcut", True))

    # --- hook-режим ---
    mode = data.get("capture_mode")
    if isinstance(mode, str):
        mode = mode.strip().lower()
    if mode not in CAPTURE_MODES:
        mode = DEFAULT_SETTINGS["capture_mode"]
    data["capture_mode"] = mode
    for key in (
        "hook_renpy_enabled", "hook_clipboard_enabled", "hook_screen_enabled",
        "hook_textractor_enabled",
    ):
        data[key] = bool(data.get(key, DEFAULT_SETTINGS[key]))
    process = data.get("hook_clipboard_process")
    if not isinstance(process, str):
        process = ""
    process = process.strip().strip('"').strip("'")
    if len(process) > 120:
        process = process[:120]
    data["hook_clipboard_process"] = process
    for key, limit in (
        ("hook_screen_process", 120),
        ("hook_textractor_path", 500),
        ("hook_textractor_process", 120),
        ("hook_textractor_hook", 120),
    ):
        value = data.get(key)
        if not isinstance(value, str):
            value = ""
        value = value.strip().strip('"').strip("'")
        data[key] = value[:limit]
    try:
        pid = int(data.get("hook_textractor_pid", 0) or 0)
    except (TypeError, ValueError):
        pid = 0
    data["hook_textractor_pid"] = max(0, min(0xFFFFFFFF, pid))
    data["hook_screen_region"] = _sanitize_region(data.get("hook_screen_region"))
    data["hook_screen_interval"] = round(
        _clamp(data.get("hook_screen_interval"), 0.2, 5.0, DEFAULT_SETTINGS["hook_screen_interval"]), 2
    )
    data["hook_merge_delay"] = round(
        _clamp(data.get("hook_merge_delay"), 0.0, 2.0, DEFAULT_SETTINGS["hook_merge_delay"]), 2
    )
    data["hook_screen_stable_seconds"] = round(
        _clamp(
            data.get("hook_screen_stable_seconds"), 0.1, 5.0,
            DEFAULT_SETTINGS["hook_screen_stable_seconds"],
        ),
        2,
    )
    data["hook_dedupe_window"] = round(
        _clamp(data.get("hook_dedupe_window"), 0.0, 300.0, DEFAULT_SETTINGS["hook_dedupe_window"]), 1
    )
    data["hook_max_chars"] = int(
        _clamp(data.get("hook_max_chars"), 100, 20000, DEFAULT_SETTINGS["hook_max_chars"])
    )
    data["hook_min_chars"] = int(
        _clamp(data.get("hook_min_chars"), 1, 50, DEFAULT_SETTINGS["hook_min_chars"])
    )

    data["overlay_enabled"] = bool(data.get("overlay_enabled", True))
    data["overlay_show_source"] = bool(data.get("overlay_show_source", True))
    data["overlay_opacity"] = round(
        _clamp(data.get("overlay_opacity"), 0.3, 1.0, DEFAULT_SETTINGS["overlay_opacity"]), 2
    )
    data["overlay_font_size"] = int(
        _clamp(data.get("overlay_font_size"), 11, 40, DEFAULT_SETTINGS["overlay_font_size"])
    )
    data["overlay_width"] = int(
        _clamp(data.get("overlay_width"), 320, 1400, DEFAULT_SETTINGS["overlay_width"])
    )
    data["overlay_duration"] = round(
        _clamp(data.get("overlay_duration"), 2.0, 120.0, DEFAULT_SETTINGS["overlay_duration"]), 1
    )

    for key in ("ollama_model", "deepseek_model"):
        if not isinstance(data.get(key), str) or not data[key].strip():
            data[key] = DEFAULT_SETTINGS[key]

    if not isinstance(data.get("api_key"), str):
        data["api_key"] = ""
    return data


def _store_api_key(data):
    """Шифрует api_key перед записью на диск (или оставляет как есть)."""
    key = data.get("api_key") or ""
    data.pop("api_key_enc", None)
    if not key:
        data["api_key"] = ""
        return data
    if key.startswith(_ENC_PREFIX):
        # Уже зашифровано — не шифруем повторно.
        data["api_key"] = key
        return data
    encrypted = secrets_dpapi.protect(key)
    if encrypted:
        data["api_key"] = _ENC_PREFIX + encrypted
    else:
        logging.getLogger(__name__).warning(
            "DPAPI недоступен: API-ключ сохранён в открытом виде."
        )
    return data


def _load_api_key(raw):
    """Расшифровывает ключ, если он зашифрован; поддерживает старый формат."""
    if not raw:
        return ""
    if raw.startswith(_ENC_PREFIX):
        decrypted = secrets_dpapi.unprotect(raw[len(_ENC_PREFIX):])
        if decrypted is None:
            logging.getLogger(__name__).warning(
                "Не удалось расшифровать API-ключ (другой пользователь/машина)."
            )
            return ""
        return decrypted
    return raw  # старый открытый формат — читаем как есть


def _read_stored_settings():
    """Сохранённые настройки с диска (api_key расшифрован) или ``{}``."""
    path = settings_path()
    if not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            stored = json.load(f)
    except Exception as exc:
        logging.getLogger(__name__).warning(
            "Не удалось прочитать settings.json: %s", exc
        )
        return {}
    if not isinstance(stored, dict):
        return {}
    stored = dict(stored)
    raw_key = stored.pop("api_key", "")
    result = {k: v for k, v in stored.items() if v is not None}
    result["api_key"] = _load_api_key(raw_key)
    return result


def load_settings():
    """Возвращает настройки: переменные окружения > settings.json > дефолты."""
    ensure_data_dir()
    settings = dict(DEFAULT_SETTINGS)
    settings.update(_read_stored_settings())

    env = os.environ
    if env.get("GADGET_PROVIDER"):
        settings["provider"] = env["GADGET_PROVIDER"]
    if env.get("GADGET_API_KEY"):
        settings["api_key"] = env["GADGET_API_KEY"]
    if env.get("GADGET_OLLAMA_MODEL"):
        settings["ollama_model"] = env["GADGET_OLLAMA_MODEL"]
    if env.get("GADGET_DEEPSEEK_MODEL"):
        settings["deepseek_model"] = env["GADGET_DEEPSEEK_MODEL"]
    if env.get("GADGET_OCR_PROVIDER"):
        settings["ocr_provider"] = env["GADGET_OCR_PROVIDER"]

    return _sanitize(settings)


def save_settings(settings, base=None):
    """Сохраняет настройки в settings.json (атомарно) и возвращает итог.

    Перед записью перечитывает ``settings.json`` с диска и не затирает ключи,
    которых нет во входных данных (например, ``hook_textractor_*``,
    поправленные вручную, пока лаунчер открыт).

    ``base`` — снимок настроек, который лаунчер загрузил/сохранил последним.
    Если передан, работает трёхсторонний merge: ключ, который вызывающий не
    менял относительно ``base``, но который изменился на диске, сохраняется
    с диска; изменённые вызывающим ключи побеждают. Без ``base`` — обычный
    merge «диск + переданные ключи» (частичное сохранение).
    """
    ensure_data_dir()
    incoming = dict(settings or {})
    disk = _read_stored_settings()
    if base is not None:
        baseline = _sanitize(base)
        incoming_san = _sanitize(incoming)
        merged = dict(disk)
        for key, value in incoming_san.items():
            if (
                key in baseline
                and incoming_san.get(key) == baseline.get(key)
                and key in disk
                and disk.get(key) != baseline.get(key)
            ):
                # Вызывающий этот ключ не менял, а на диске он другой —
                # значит, его поправили снаружи: оставляем внешнее значение.
                continue
            merged[key] = value
    else:
        merged = dict(disk)
        merged.update(incoming)

    data = _sanitize(merged)
    data = _store_api_key(data)

    path = settings_path()
    tmp = f"{path}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except OSError as exc:
        logging.getLogger(__name__).error("Не удалось сохранить settings.json: %s", exc)
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass

    # Возвращаем настройки с расшифрованным ключом — их использует лаунчер.
    result = dict(data)
    result["api_key"] = _load_api_key(data.get("api_key", ""))
    return _sanitize(result)
