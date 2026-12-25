# brain/launcher_hooks.py
"""Управление Ren'Py-хуком для лаунчера «Гаджет Будущего».

Модуль не импортирует Tk и не тянет brain.hooks.renpy_mod на старте: доступ к
renpy_mod — ленивый, внутри функций. Это важно и для тестов (fake_renpy
подменяет brain.hooks.renpy_mod в sys.modules и на пакете), и для лаунчера:
если модуль хука недоступен или сломан, лаунчер всё равно открывается, а
installed_games() возвращает пустой список.
"""

import os

#: Подсказка, когда цель защиты буфера обмена не задана.
CLIPBOARD_HINT_OPEN = (
    "Цель не задана: принимается текст из любого приложения, кроме самого гаджета; "
    "ссылки/код/русский текст отбрасываются. В Ren'Py нажми Shift+C в игре один "
    "раз — после этого реплики начнут копироваться в буфер."
)


class HookModuleUnavailable(RuntimeError):
    """brain.hooks.renpy_mod не импортируется или в нём нет нужной функции."""

    def __init__(self, message, import_error=False):
        super().__init__(message)
        self.import_error = bool(import_error)


def _log(logger, level, message, *args, **kwargs):
    """Пишет в logger, если он передан; у тестовых заглушек логгера может не быть."""
    if logger is None:
        return
    try:
        getattr(logger, level, logger.info)(message, *args, **kwargs)
    except Exception:
        pass


def installed_games(logger=None):
    """Установки Ren'Py-хука (ленивый импорт; никогда не бросает исключений).

    Основной путь — brain.hooks.renpy_mod.installed_games(); если модуль ещё
    не готов или упал, пробуем load_state()["installations"]. Любая проблема
    означает «хук не установлен» — лаунчер должен открываться всегда.
    """
    try:
        from brain.hooks import renpy_mod
    except Exception:
        _log(logger, "debug", "Модуль Ren'Py-хука недоступен", exc_info=True)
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
        _log(logger, "exception", "Не удалось прочитать состояние Ren'Py-хука")
        return []
    if not isinstance(games, (list, tuple)):
        return []
    return [item for item in games if isinstance(item, dict)]


def installations_from_state(state):
    """Список установок из состояния install_hook/uninstall_hook; None — непонятно."""
    if isinstance(state, list):
        return [item for item in state if isinstance(item, dict)]
    if isinstance(state, dict) and isinstance(state.get("installations"), list):
        return [item for item in state["installations"] if isinstance(item, dict)]
    return None


def installation_exe(item):
    """Имя exe игры из записи установки (или пустая строка)."""
    if not isinstance(item, dict):
        return ""
    return str(item.get("exe_name") or "").strip()


def exe_for_game(installations, path="", exe_getter=None):
    """Имя exe установленной игры: по пути, иначе единственная/самая свежая."""
    exe_getter = installation_exe if exe_getter is None else exe_getter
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
            exe = exe_getter(item)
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
        return exe_getter(games[0])
    newest = max(games, key=lambda item: str(item.get("installed_at") or ""))
    return exe_getter(newest)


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
            f"Защита: текст из процесса {target} или из Textractor/LunaTranslator "
            f"(они могут копировать оригинал). Чужие данные игнорируются. "
            f"Чтобы игра копировала реплики, нажми в ней Shift+C один раз "
            f"(появится «Clipboard voicing enabled»)."
        )
    return CLIPBOARD_HINT_OPEN


def clipboard_target(settings=None, installations=None, get_installations=None):
    """Эффективная цель защиты буфера: из настроек или первая установленная игра."""
    settings = settings if isinstance(settings, dict) else {}
    target = str(settings.get("hook_clipboard_process") or "").strip()
    if target:
        return target
    if installations is None:
        getter = installed_games if get_installations is None else get_installations
        installations = getter()
    for item in installations or []:
        if not isinstance(item, dict):
            continue
        exe = str(item.get("exe_name") or "").strip()
        if exe:
            return exe
    return ""


def install_hook(game_path):
    """Ставит Ren'Py-хук в папку игры через brain.hooks.renpy_mod.install_hook.

    Возвращает состояние установки (как renpy_mod.install_hook). Если модуль
    недоступен, бросает HookModuleUnavailable; ошибки самого установщика
    (включая HookInstallError) пробрасываются как есть.
    """
    try:
        from brain.hooks import renpy_mod
    except Exception as exc:
        raise HookModuleUnavailable(str(exc), import_error=True) from exc
    installer = getattr(renpy_mod, "install_hook", None)
    if not callable(installer):
        raise HookModuleUnavailable("нет функции install_hook.")
    return installer(game_path)


def uninstall_hook():
    """Удаляет Ren'Py-хук из всех игр через brain.hooks.renpy_mod.uninstall_hook.

    Возвращает summary (dict) как renpy_mod.uninstall_hook. Если модуль
    недоступен, бросает HookModuleUnavailable; ошибки установщика пробрасываются.
    """
    try:
        from brain.hooks import renpy_mod
    except Exception as exc:
        raise HookModuleUnavailable(str(exc), import_error=True) from exc
    uninstaller = getattr(renpy_mod, "uninstall_hook", None)
    if not callable(uninstaller):
        raise HookModuleUnavailable("нет функции uninstall_hook.")
    return uninstaller()


def is_hook_install_error(exc):
    """True, если исключение — ожидаемая HookInstallError из renpy_mod."""
    try:
        from brain.hooks import renpy_mod
    except Exception:
        return False
    hook_error = getattr(renpy_mod, "HookInstallError", None)
    return isinstance(hook_error, type) and isinstance(exc, hook_error)


def normalize_uninstall_summary(summary):
    """Нормализует ответ uninstall_hook() для интерфейса лаунчера.

    Возвращает dict с ключами removed, restored, errors (все — списки), state и
    has_state (True, если в summary вообще был ключ "state": state=None означает
    «установок не осталось», а не «прочитать состояние заново»).
    """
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
    has_state = "state" in summary
    return {
        "removed": removed,
        "restored": restored,
        "errors": errors,
        "state": summary.get("state") if has_state else None,
        "has_state": has_state,
    }
