# brain/hooks/runtime.py
"""Сборка hook-источников по настройкам (для main.py и тестов).

Порядок источников в списке = приоритет при одновременной выдаче: последний
обработанный кандидат побеждает в пределах задержки склейки. Поэтому
Ren'Py-мод (самый точный источник, знает говорящего) идёт последним.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

from .base import SOURCE_LABELS
from .cleaning import CleaningConfig, CleaningPipeline
from .manager import HookManager

log = logging.getLogger(__name__)

DEFAULT_HOOK_SOURCES_ORDER = ("clipboard", "screen", "textractor", "renpy")


def is_hook_mode(settings):
    """True, если выбран hook-режим (по умолчанию — он)."""
    mode = str((settings or {}).get("capture_mode") or "hook").strip().lower()
    return mode != "screenshot"


def describe_sources(labels):
    labels = [label for label in (labels or []) if label]
    return ", ".join(labels) if labels else "нет"


@dataclass
class HookRuntime:
    """Результат сборки: менеджер, подписи активных источников и ошибки."""

    manager: HookManager
    source_labels: list = field(default_factory=list)
    errors: list = field(default_factory=list)
    screen_targets: list = field(default_factory=list)

    def start(self):
        """Запускает источники; ошибки старта добавляет в ``errors``."""
        failed = self.manager.start()
        for source in failed:
            label = getattr(source, "name", None) or getattr(source, "source", None) or "?"
            message = f"источник «{label}» не запустился"
            if message not in self.errors:
                self.errors.append(message)
        return list(self.errors)

    def close(self):
        self.manager.stop()


def _load_renpy_state(loader=None):
    if loader is not None:
        try:
            return loader()
        except Exception:
            log.exception("Не удалось прочитать состояние Ren'Py-хука")
            return None
    try:
        from .renpy_mod import load_state
    except Exception:
        log.debug("Модуль Ren'Py-хука недоступен", exc_info=True)
        return None
    try:
        return load_state()
    except Exception:
        log.exception("Не удалось прочитать состояние Ren'Py-хука")
        return None


def _installations(state):
    if not isinstance(state, dict):
        return []
    items = state.get("installations")
    if not isinstance(items, list):
        return []
    return [item for item in items if isinstance(item, dict)]


def resolve_textractor_exe(configured=""):
    """Ищет TextractorCLI.exe: явный путь, рядом с лаунчером, в data/ или PATH.

    ``configured`` может быть путём к TextractorCLI.exe или папке с ним.
    Возвращает абсолютный путь к существующему файлу или ``""``.
    """
    import os
    import shutil

    value = str(configured or "").strip().strip('"').strip("'")
    candidates = []
    if value:
        value = os.path.expandvars(os.path.expanduser(value))
        candidates.append(value)
        if not value.lower().endswith(".exe"):
            candidates.append(os.path.join(value, "TextractorCLI.exe"))
    else:
        try:
            from brain.paths import app_root, data_file

            root = app_root()
            candidates.extend([
                os.path.join(root, "TextractorCLI.exe"),
                os.path.join(root, "Textractor", "TextractorCLI.exe"),
                data_file("TextractorCLI.exe"),
            ])
        except Exception:
            pass
        found = shutil.which("TextractorCLI.exe") or shutil.which("TextractorCLI")
        if found:
            candidates.append(found)
    for candidate in candidates:
        try:
            if candidate and os.path.isfile(candidate):
                return os.path.abspath(candidate)
        except OSError:
            continue
    return ""


def configured_screen_process(settings):
    """Явная игра для авто-OCR, если Ren'Py-хук не установлен.

    Приоритет: ``hook_screen_process`` → ``hook_textractor_process`` →
    ``hook_clipboard_process`` (если это не LunaTranslator/Textractor).
    Пустая строка — exe неизвестен, runtime будет ориентироваться на
    активное (переднее) окно и пропускать лаунчер/браузер/рабочий стол.
    """
    settings = settings or {}
    for key in ("hook_screen_process", "hook_textractor_process"):
        value = str(settings.get(key) or "").strip().strip('"').strip("'")
        if value:
            return value
    value = str(settings.get("hook_clipboard_process") or "").strip()
    if not value:
        return ""
    try:
        from .clipboard import CAPTURE_HELPER_PROCESSES, process_key

        helper_keys = {process_key(name) for name in CAPTURE_HELPER_PROCESSES}
        if process_key(value) in helper_keys:
            return ""
    except Exception:
        pass
    return value


def build_hook_manager(
    settings,
    ocr=None,
    clock=None,
    logger=None,
    *,
    load_state=None,
    server_cls=None,
    clipboard_cls=None,
    screen_cls=None,
    region_normalizer=None,
    overlay_bounds=None,
    mask_rects=None,
    window_rects_finder=None,
    textractor_cls=None,
):
    """Собирает HookManager из настроек. Не запускает источники (см. start())."""
    settings = dict(settings or {})
    errors = []
    sources = []
    labels = []
    screen_targets = []

    state = _load_renpy_state(load_state)
    installations = _installations(state)

    # --- 1. Буфер обмена (только при явном включении) ---
    if bool(settings.get("hook_clipboard_enabled")):
        target = str(settings.get("hook_clipboard_process") or "").strip()
        if not target and installations:
            target = str(installations[0].get("exe_name") or "").strip()
        try:
            if clipboard_cls is None:
                from .clipboard import ClipboardSource as clipboard_cls
            source = clipboard_cls(target_process=target)
            sources.append(source)
            labels.append(SOURCE_LABELS["clipboard"])
        except Exception as exc:
            log.exception("Не удалось создать источник «буфер обмена»")
            errors.append(f"буфер обмена: {exc}")

    # --- 2. Авто-OCR области экрана ---
    if bool(settings.get("hook_screen_enabled")):
        region = settings.get("hook_screen_region")
        normalizer = region_normalizer
        if normalizer is None:
            try:
                from .screen import normalize_region as normalizer
            except Exception as exc:
                log.exception("Не удалось загрузить модуль авто-OCR области")
                normalizer = None
                errors.append(f"авто-OCR области: {exc}")
        region = normalizer(region) if normalizer is not None else None
        selected_region = region
        exes = [
            str(item.get("exe_name") or "")
            for item in installations if isinstance(item, dict)
        ] if installations else []
        exes = [exe for exe in exes if exe]
        if not exes:
            configured = configured_screen_process(settings)
            if configured:
                exes = [configured]
        clip_region_to_game = None
        game_window_visible = None
        if region is not None and exes:
            # Если игра известна (Ren'Py-хук, hook_screen_process, Textractor/
            # clipboard-target), ограничиваем область её окном: так в OCR не
            # попадут рабочий стол/панель задач/чужие окна, даже если
            # пользователь выделил полосу шире игры.
            try:
                from .screen import clip_region_to_game, game_window_visible
            except Exception:
                clip_region_to_game = None
                game_window_visible = None
            if clip_region_to_game is not None and any(exes):
                clipped, game_rect, found = clip_region_to_game(
                    region, exes, finder=window_rects_finder
                )
                if found:
                    if clipped is None:
                        # Окно игры найдено, но выбранная область сейчас вне
                        # него. Источник не выключаем: region_provider на каждом
                        # кадре вернёт None (кадры пропускаются), а когда окно
                        # переедет в область — OCR подхватит пересечение без
                        # перезапуска переводчика.
                        log.info(
                            "Авто-OCR: выделенная область %s пока не пересекается "
                            "с окном игры %s — кадры будут пропускаться, пока окно "
                            "не переместится в область.",
                            region,
                            ", ".join(exe for exe in exes if exe),
                        )
                        # Стартовая область — выбранная пользователем; при
                        # первом же пересечении provider подставит clipped.
                        region = selected_region
                    else:
                        if clipped != region:
                            log.info(
                                "Авто-OCR: область ограничена окном игры %s: %s",
                                ", ".join(exe for exe in exes if exe),
                                clipped,
                            )
                        region = clipped
                else:
                    log.debug(
                        "Авто-OCR: окно игры не найдено — OCR подождёт его "
                        "появления на переднем плане."
                    )
        if region is None:
            if not any("авто-OCR области" in err for err in errors):
                errors.append("авто-OCR области: область экрана не выбрана")
        elif not exes:
            # Без известной игры авто-OCR не должен угадывать активное окно:
            # иначе он читает лаунчер, DSH/браузер или рабочий стол. Цель
            # задаётся Ren'Py-хуком, hook_screen_process (в т.ч. автоматически
            # при выборе области над игрой) или Textractor/clipboard-target.
            message = (
                "авто-OCR области: не задана игра — установи Ren'Py-хук, укажи "
                "hook_screen_process (например, Game.exe) или выбери область "
                "заново при открытой игре на переднем плане"
            )
            errors.append(message)
            log.warning(message)
        elif ocr is None:
            errors.append("авто-OCR области: OCR недоступен")
        else:
            try:
                if screen_cls is None:
                    from .screen import ScreenRegionSource as screen_cls
                interval = settings.get("hook_screen_interval", 0.7)
                kwargs = {"interval": interval}
                mask_provider = None
                if overlay_bounds is not None or mask_rects is not None:
                    def mask_provider():
                        rects = []
                        if overlay_bounds is not None:
                            try:
                                bounds = overlay_bounds()
                            except Exception:
                                bounds = None
                            if bounds:
                                rects.append(bounds)
                        if mask_rects is not None:
                            try:
                                rects.extend(mask_rects() or [])
                            except Exception:
                                pass
                        return rects
                if mask_provider is not None:
                    # Авто-OCR маскирует карточку перевода и окна нашей
                    # оболочки (лаунчер, панель задач): иначе они попадают в
                    # кадр и переводятся по кругу.
                    kwargs["mask_provider"] = mask_provider
                if (
                    selected_region is not None
                    and exes
                    and clip_region_to_game is not None
                ):
                    rects_finder = window_rects_finder
                    if rects_finder is None:
                        try:
                            from .screen import find_game_window_rects as rects_finder
                        except Exception:
                            rects_finder = lambda _exes: []

                    def region_provider(_base=selected_region, _exes=exes):
                        # На каждом кадре: если окно игры найдено — ограничиваем
                        # область им (вне окна — None, кадр пропускается); если
                        # игра ещё не запущена — оставляем выбранную область как
                        # есть. Так OCR подхватит игру, даже если её запустили
                        # после переводчика или окно переехало.
                        clipped, _rect, found = clip_region_to_game(
                            _base, _exes, finder=window_rects_finder
                        )
                        if found and clipped is None:
                            return None
                        return clipped or _base
                    kwargs["region_provider"] = region_provider
                    if game_window_visible is not None:
                        def visibility_check(_base=selected_region, _exes=exes):
                            # Пока окно игры не найдено или перекрыто чужим
                            # окном (лаунчер, браузер, рабочий стол), OCR
                            # пропускает кадры; иначе при выключенной игре он
                            # читал бы рабочий стол.
                            try:
                                if not rects_finder(_exes):
                                    return False
                            except Exception:
                                return False
                            return game_window_visible(
                                _base, _exes, finder=rects_finder
                            )
                        kwargs["visibility_check"] = visibility_check
                source = screen_cls(region, ocr, **kwargs)
                sources.append(source)
                labels.append(SOURCE_LABELS["screen"])
                screen_targets = list(exes)
            except Exception as exc:
                log.exception("Не удалось создать источник «авто-OCR области»")
                errors.append(f"авто-OCR области: {exc}")

    # --- 2b. TextractorCLI (нативные Win32-движки: Steins;Gate, Kirikiri…) ---
    if bool(settings.get("hook_textractor_enabled")):
        configured = str(settings.get("hook_textractor_path") or "").strip()
        exe = resolve_textractor_exe(configured)
        try:
            pid = int(settings.get("hook_textractor_pid") or 0)
        except (TypeError, ValueError):
            pid = 0
        process_name = str(settings.get("hook_textractor_process") or "").strip()
        hook = str(settings.get("hook_textractor_hook") or "").strip()
        if not exe:
            if configured:
                message = (
                    "Textractor: TextractorCLI.exe не найден по пути "
                    f"«{configured}» — проверь hook_textractor_path"
                )
            else:
                message = (
                    "Textractor: TextractorCLI.exe не найден — положи его рядом "
                    "с лаунчером или укажи hook_textractor_path"
                )
            errors.append(message)
            log.warning(message)
        elif not pid and not process_name:
            message = (
                "Textractor: не задан процесс игры — укажи hook_textractor_process "
                "(например, Game.exe) или hook_textractor_pid"
            )
            errors.append(message)
            log.warning(message)
        else:
            try:
                if textractor_cls is None:
                    from .textractor import TextractorSource as textractor_cls
                source = textractor_cls(
                    exe, pid=pid, process_name=process_name, hook=hook
                )
                sources.append(source)
                labels.append(SOURCE_LABELS["textractor"])
            except Exception as exc:
                log.exception("Не удалось создать источник «Textractor»")
                errors.append(f"Textractor: {exc}")

    # --- 3. Ren'Py-хук (если установлен в игру) ---
    if bool(settings.get("hook_renpy_enabled", True)):
        token = str((state or {}).get("token") or "")
        try:
            port = int((state or {}).get("port") or 0)
        except (TypeError, ValueError):
            port = 0
        if installations and token and port:
            try:
                if server_cls is None:
                    from .renpy_server import RenpyHookServer as server_cls
                source = server_cls(token, port)
                sources.append(source)
                labels.append(SOURCE_LABELS["renpy"])
            except Exception as exc:
                log.exception("Не удалось создать источник «Ren'Py-хук»")
                errors.append(f"Ren'Py-хук: {exc}")
        else:
            log.info(
                "Ren'Py-хук не установлен (нет данных установки) — источник пропущен."
            )

    pipeline = CleaningPipeline(CleaningConfig.from_settings(settings), clock=clock)
    manager = HookManager(
        sources, pipeline=pipeline, clock=clock, logger=logger
    )
    return HookRuntime(
        manager=manager, source_labels=labels, errors=errors,
        screen_targets=screen_targets,
    )
