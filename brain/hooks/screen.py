# brain/hooks/screen.py
"""Авто-OCR выбранной области экрана — источник текста для hook-режима (v1.7.0).

Источник периодически снимает область экрана, распознаёт текст и отдаёт
«сырой» снимок только тогда, когда результат OCR изменился. Ожидание
стабилизации текста (``hook_screen_stable_seconds``) живёт в
:class:`brain.hooks.cleaning.CleaningPipeline`: источник ничего не ждёт и не
блокируется, а лишь сообщает об изменениях. Пока текст на экране не меняется,
новых событий нет — и таймер стабильности в очистке спокойно истекает.

Снимок делается через :func:`grab_region` (``PIL.ImageGrab``). Оверлей перевода
имеет расширенный стиль ``WS_EX_LAYERED``, поэтому ``include_layered_windows=False``
исключает его из кадра: в OCR не попадёт собственная карточка перевода.
``all_screens=True`` позволяет снимать область на любом мониторе виртуального
рабочего стола, в том числе с отрицательными координатами.

Координаты области — физические пиксели. Процесс должен быть DPI-осведомлён
(main.py вызывает ``_enable_dpi_awareness`` до создания окон), иначе при
масштабе Windows 125/150% выделенная область и снимок разойдутся.

Модуль намеренно не импортирует winrt/easyocr/tkinter: OCR-объект передаётся
готовым (``ocr.extract_text(image)``), а Pillow подгружается лениво при первом
снимке. Импорт безопасен для лаунчера и тестов.
"""

from __future__ import annotations

import logging
import math
import os
import sys
import time

from .base import SOURCE_SCREEN, TextEvent, TextSource
from .cleaning import same_utterance_key, strip_ocr_tail_noise, text_key

log = logging.getLogger("brain.hooks.screen")
#: Логгер по умолчанию для экземпляров ScreenRegionSource (параметр log
#: в __init__ перекрывает его, например в тестах).
_DEFAULT_LOG = log

#: Минимальный допустимый размер области (ширина и высота), пиксели.
#: Должен совпадать с проверкой в brain/settings.py и region_select.py.
REGION_MIN_SIZE = 16

#: Разумные пределы координат и размеров — защита от мусора в settings.json.
#: Те же границы, что и в brain.settings._sanitize_region.
_MAX_ABS = 20000

#: Периодичность снимков: диапазон совпадает с hook_screen_interval в settings.py.
DEFAULT_INTERVAL = 0.7
MIN_INTERVAL = 0.2
MAX_INTERVAL = 5.0

#: Как часто максимум писать в журнал об ошибке снимка/OCR (секунды).
ERROR_LOG_INTERVAL = 10.0

#: Размер уменьшенной копии для дешёвой проверки «кадр изменился?».
FRAME_SIGNATURE_SIZE = (32, 32)
#: Средняя попиксельная разница 0..255, выше которой кадр считается новым.
#: Небольшой шум/мигающий курсор не должны перезапускать WinOCR.
FRAME_DIFF_THRESHOLD = 1.5

#: OpenProcess: доступ к полному имени образа процесса (Windows Vista+).
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000


def frame_signature(image, size=FRAME_SIGNATURE_SIZE):
    """Дешёвый «отпечаток» кадра: 32×32 grayscale bytes (или None).

    Не перцептивный хэш в строгом смысле, а уменьшенная копия: её средняя
    попиксельная разница хорошо ловит смену реплики и игнорирует мелкий шум.
    Для не-PIL объектов (тесты, неожиданный grabber) возвращает None —
    вызывающий код тогда просто делает OCR, как раньше.
    """
    try:
        from PIL import Image

        if not isinstance(image, Image.Image):
            return None
        resampling = getattr(Image, "Resampling", Image)
        method = getattr(resampling, "BILINEAR", getattr(Image, "BILINEAR", 1))
        return image.convert("L").resize(tuple(size), method).tobytes()
    except Exception:
        return None


def frame_changed(previous, current, threshold=FRAME_DIFF_THRESHOLD):
    """True, если кадр заметно изменился (или отпечаток недоступен).

    None/несовпадающие размеры/ошибки — безопасный ответ True: лучше лишний
    раз вызвать OCR, чем пропустить новую реплику.
    """
    if previous is None or current is None:
        return True
    try:
        if len(previous) != len(current) or not current:
            return True
        total = sum(abs(a - b) for a, b in zip(previous, current))
        return (total / float(len(current))) > float(threshold)
    except Exception:
        return True


def _as_int(value):
    """Приводит элемент области к int; bool и мусор считаются ошибкой."""
    if isinstance(value, bool):
        # bool — подкласс int, но True/False координатами не являются.
        raise TypeError("bool не является координатой")
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("координата не число")
        return int(value)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            raise ValueError("пустая строка")
        return int(text, 10)
    raise TypeError(f"неподдерживаемый тип: {type(value).__name__}")


def normalize_region(region):
    """Проверяет область ``[x, y, w, h]`` и возвращает ``(x, y, w, h)``.

    Принимает список или кортеж из четырёх чисел. ``x``/``y`` могут быть
    отрицательными (монитор левее или выше основного). ``w``/``h`` — не меньше
    :data:`REGION_MIN_SIZE` и не больше 20000. При любых некорректных данных
    возвращает ``None`` (а не бросает исключение) — вызывающий код решает, что
    делать: молча выключить источник или показать подсказку.
    """
    if not isinstance(region, (list, tuple)) or len(region) != 4:
        return None
    try:
        x, y, width, height = (_as_int(value) for value in region)
    except (TypeError, ValueError, OverflowError):
        return None
    if abs(x) > _MAX_ABS or abs(y) > _MAX_ABS:
        return None
    if width < REGION_MIN_SIZE or height < REGION_MIN_SIZE:
        return None
    if width > _MAX_ABS or height > _MAX_ABS:
        return None
    return (x, y, width, height)


def _iter_mask_rects(bounds):
    """Приводит маску (один прямоугольник / список / вложенные) к списку."""
    if bounds is None:
        return []
    if isinstance(bounds, (list, tuple)):
        if len(bounds) == 4 and all(
            isinstance(value, (int, float)) and not isinstance(value, bool)
            for value in bounds
        ):
            return [tuple(bounds)]
        result = []
        for item in bounds:
            result.extend(_iter_mask_rects(item))
        return result
    return []


def region_to_text(region):
    """Человекочитаемое описание области: ``x=100, y=700, 800×240``."""
    normalized = normalize_region(region)
    if normalized is None:
        return "не выбрана"
    x, y, width, height = normalized
    return f"x={x}, y={y}, {width}×{height}"


def launcher_window_title(title):
    """True, если заголовок окна — лаунчер «Гаджета Будущего»."""
    low = str(title or "").strip().lower()
    if not low:
        return False
    has_app = ("гаджет" in low) or ("gadget" in low) or ("будущего" in low)
    has_launcher = ("лаунчер" in low) or ("launcher" in low)
    return has_app and has_launcher


def _configure_user32(user32):
    """Задаёт явные прототипы Win32-функций user32 (64-bit safe).

    Без ``argtypes``/``restype`` ctypes считает аргументы и результат ``int``
    (32 бита): на 64-битной Windows HWND обрезается, а POINT/RECT передаются
    неверно. Прототипы общие для :func:`find_own_window_rects`,
    :func:`find_game_window_rects` и :func:`game_window_visible`, поэтому
    настраиваются в одном месте. Вызывающие функции оборачивают настройку в
    ``try/except`` и при ошибке возвращают безопасное значение.
    """
    import ctypes
    import ctypes.wintypes as wt

    enum_proc = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
    prototypes = {
        "WindowFromPoint": ([wt.POINT], wt.HWND),
        "GetWindowThreadProcessId": (
            [wt.HWND, ctypes.POINTER(wt.DWORD)], wt.DWORD,
        ),
        "IsWindowVisible": ([wt.HWND], wt.BOOL),
        "GetWindowRect": ([wt.HWND, ctypes.POINTER(wt.RECT)], wt.BOOL),
        "IsIconic": ([wt.HWND], wt.BOOL),
        "GetAncestor": ([wt.HWND, wt.UINT], wt.HWND),
        "GetWindow": ([wt.HWND, wt.UINT], wt.HWND),
        "GetWindowTextLengthW": ([wt.HWND], ctypes.c_int),
        "GetWindowTextW": ([wt.HWND, wt.LPWSTR, ctypes.c_int], ctypes.c_int),
        "GetClassNameW": ([wt.HWND, wt.LPWSTR, ctypes.c_int], ctypes.c_int),
        "GetForegroundWindow": ([], wt.HWND),
        # EnumWindows получает указатель на callback: на 64-битной Windows его
        # тип тоже должен быть явным.
        "EnumWindows": ([enum_proc, wt.LPARAM], wt.BOOL),
    }
    for name, (argtypes, restype) in prototypes.items():
        function = getattr(user32, name)
        function.argtypes = argtypes
        function.restype = restype


def _configure_kernel32(kernel32):
    """Явные прототипы kernel32 для чтения имени exe по PID (64-bit safe)."""
    import ctypes
    import ctypes.wintypes as wt

    kernel32.OpenProcess.restype = wt.HANDLE
    kernel32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
    kernel32.QueryFullProcessImageNameW.restype = wt.BOOL
    kernel32.QueryFullProcessImageNameW.argtypes = [
        wt.HANDLE, wt.DWORD, wt.LPWSTR, ctypes.POINTER(wt.DWORD),
    ]
    kernel32.CloseHandle.restype = wt.BOOL
    kernel32.CloseHandle.argtypes = [wt.HANDLE]


def find_own_window_rects():
    """Прямоугольники видимых окон лаунчера и панели задач (физ. пиксели).

    Нужны авто-OCR, чтобы не распознавать собственную оболочку: если
    пользователь выделил область, захватившую лаунчер или панель задач, OCR
    иначе переводил бы кнопки/журнал/иконки. Окно перевода (оверлей) исключается
    отдельно через ``WDA_EXCLUDEFROMCAPTURE``/маску; здесь — только лаунчер и
    taskbar. На не-Windows и при любой ошибке возвращается пустой список.
    """
    if sys.platform != "win32":
        return []
    try:
        import ctypes
        import ctypes.wintypes as wt

        user32 = ctypes.windll.user32
        _configure_user32(user32)
        rects = []

        def _visible_cell_rects(hwnd, left, top, width, height, cols=8, rows=8):
            """Клетки окна, которые реально видны сверху (не перекрыты игрой).

            Лаунчер может быть просто видимым окном ПОД игрой — маскировать его
            целиком тогда нельзя (закроем диалог игры под ним). Поэтому берём
            сетку 8×8 и маскируем только те клетки, где WindowFromPoint
            возвращает это окно (или его дочерний элемент). Так видимая часть
            лаунчера/панели задач исчезает из OCR, а перекрытая — нет.
            """
            cells = []
            try:
                for row in range(rows):
                    y0 = top + height * row // rows
                    y1 = top + height * (row + 1) // rows
                    if y1 - y0 < 8:
                        continue
                    for col in range(cols):
                        x0 = left + width * col // cols
                        x1 = left + width * (col + 1) // cols
                        if x1 - x0 < 8:
                            continue
                        point = wt.POINT((x0 + x1) // 2, (y0 + y1) // 2)
                        hit = user32.WindowFromPoint(point)
                        if not hit:
                            continue
                        root = user32.GetAncestor(ctypes.c_void_p(int(hit)), 2)
                        if int(root or hit) == int(hwnd):
                            cells.append((x0, y0, x1 - x0, y1 - y0))
            except Exception:
                return []
            return cells

        def _add(hwnd):
            try:
                if not user32.IsWindowVisible(hwnd) or user32.IsIconic(hwnd):
                    return
                rect = wt.RECT()
                if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
                    return
                width = int(rect.right - rect.left)
                height = int(rect.bottom - rect.top)
                if width < 8 or height < 8:
                    return
                for item in _visible_cell_rects(
                    hwnd, int(rect.left), int(rect.top), width, height
                ):
                    if item not in rects:
                        rects.append(item)
            except Exception:
                return

        @ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
        def _enum(hwnd, _lparam):
            try:
                # Панель задач (включая вторичные мониторы) — по классу окна.
                buf = ctypes.create_unicode_buffer(128)
                user32.GetClassNameW(hwnd, buf, 128)
                cls = buf.value
                if cls in ("Shell_TrayWnd", "Shell_SecondaryTrayWnd"):
                    _add(hwnd)
                    return True
                # Лаунчер — по заголовку (он уникален и есть только у нашего
                # процесса; translator-процесс рисует только оверлей).
                length = user32.GetWindowTextLengthW(hwnd)
                if length > 0:
                    text = ctypes.create_unicode_buffer(length + 1)
                    user32.GetWindowTextW(hwnd, text, length + 1)
                    if launcher_window_title(text.value):
                        _add(hwnd)
            except Exception:
                pass
            return True

        user32.EnumWindows(_enum, 0)
        return rects
    except Exception:
        return []


def _norm_exe_name(name):
    """«C:\\Games\\AQUA.exe» -> «aqua»; «AQUA» -> «aqua»."""
    value = str(name or "").strip().strip('"').strip("'")
    if not value:
        return ""
    base = os.path.basename(value.replace("\\", "/")).lower()
    if base.endswith(".exe"):
        base = base[:-4]
    return base


def _intersect_region(region, rect):
    """Пересечение области ``(x,y,w,h)`` с окном; None, если оно слишком мало."""
    try:
        rx, ry, rw, rh = (int(v) for v in region)
        ax, ay, aw, ah = (int(v) for v in rect)
    except (TypeError, ValueError):
        return None
    left = max(rx, ax)
    top = max(ry, ay)
    right = min(rx + rw, ax + aw)
    bottom = min(ry + rh, ay + ah)
    if right - left < REGION_MIN_SIZE or bottom - top < REGION_MIN_SIZE:
        return None
    return (left, top, right - left, bottom - top)


def _intersection_area(region, rect):
    """Площадь пересечения области и окна (0, если не пересекаются)."""
    try:
        rx, ry, rw, rh = (int(v) for v in region)
        ax, ay, aw, ah = (int(v) for v in rect)
    except (TypeError, ValueError):
        return 0
    w = max(0, min(rx + rw, ax + aw) - max(rx, ax))
    h = max(0, min(ry + rh, ay + ah) - max(ry, ay))
    return w * h


def find_game_window_rects(exe_names):
    """Видимые окна процессов игры (по именам exe из Ren'Py-хука).

    Нужны, чтобы ограничить область авто-OCR окном игры: если пользователь
    выделил полосу, захватившую рабочий стол/панель задач, OCR не должен
    переводить иконки и чужие окна. Если окно игры не найдено (игра не запущена,
    другой движок) — пустой список, область остаётся как выбрана.
    """
    if sys.platform != "win32":
        return []
    wanted = {_norm_exe_name(name) for name in (exe_names or []) if name}
    wanted.discard("")
    if not wanted:
        return []
    try:
        import ctypes
        import ctypes.wintypes as wt

        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        _configure_user32(user32)
        _configure_kernel32(kernel32)
        rects = []
        cache = {}

        def _exe_for_pid(pid):
            if pid in cache:
                return cache[pid]
            name = ""
            handle = None
            try:
                handle = kernel32.OpenProcess(
                    _PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid)
                )
                if handle:
                    size = wt.DWORD(1024)
                    buf = ctypes.create_unicode_buffer(1024)
                    if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
                        name = _norm_exe_name(buf.value)
            except Exception:
                name = ""
            finally:
                if handle:
                    try:
                        kernel32.CloseHandle(handle)
                    except Exception:
                        pass
            cache[pid] = name
            return name

        @ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
        def _enum(hwnd, _lparam):
            try:
                if not user32.IsWindowVisible(hwnd) or user32.IsIconic(hwnd):
                    return True
                pid = wt.DWORD()
                user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                if _exe_for_pid(pid.value) not in wanted:
                    return True
                rect = wt.RECT()
                if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
                    return True
                width = int(rect.right - rect.left)
                height = int(rect.bottom - rect.top)
                # Мелкие служебные окна игры (сплэши, всплывашки) не считаем
                # окном новеллы: иначе область авто-OCR может «уехать» на них.
                if width >= 160 and height >= 120:
                    item = (int(rect.left), int(rect.top), width, height)
                    if item not in rects:
                        rects.append(item)
            except Exception:
                pass
            return True

        user32.EnumWindows(_enum, 0)
        return rects
    except Exception:
        return []


def clip_region_to_game(region, exe_names, finder=None):
    """Ограничивает область окном игры.

    Возвращает ``(итоговая_область_или_None, окно_игры_или_None,
    найдены_ли_окна)``:
      * окон игры нет — ``(region, None, False)`` (игра не запущена/не Ren'Py);
      * окно есть, пересечение слишком маленькое — ``(None, rect, True)``;
      * иначе — ``(пересечение, rect, True)``.
    """
    normalized = normalize_region(region)
    if normalized is None:
        return None, None, False
    finder = finder if finder is not None else find_game_window_rects
    try:
        rects = finder(exe_names) or []
    except Exception:
        rects = []
    if not rects:
        return normalized, None, False
    best = max(rects, key=lambda rect: _intersection_area(normalized, rect))
    intersection = _intersect_region(normalized, best)
    if intersection is None:
        return None, best, True
    return intersection, best, True


def game_window_visible(region, exe_names, finder=None):
    """Видно ли окно игры в выбранной области (не перекрыто другими окнами).

    Если игра на Ren'Py и её окно найдено, проверяем несколько точек внутри
    пересечения области с окном: в большинстве точек верхним окном должен быть
    процесс игры. Иначе OCR пропускает кадр — так он не переводит рабочий стол,
    лаунчер, браузер или чат, случайно оказавшиеся поверх игры.

    Свои окна (оверлей перевода в этом же процессе) при проверке z-порядка
    пропускаются: оверлей click-through и не должен блокировать OCR.
    Если окно игры не найдено (игра не запущена/не Ren'Py) — True: источник
    работает как обычный авто-OCR выбранной области.
    """
    if sys.platform != "win32":
        return True
    wanted = {_norm_exe_name(name) for name in (exe_names or []) if name}
    wanted.discard("")
    if not wanted:
        return True
    normalized = normalize_region(region)
    if normalized is None:
        return True
    finder = finder if finder is not None else find_game_window_rects
    try:
        rects = finder(exe_names) or []
    except Exception:
        return True
    if not rects:
        return True
    try:
        import ctypes
        import ctypes.wintypes as wt

        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        _configure_user32(user32)
        _configure_kernel32(kernel32)
        own_pid = os.getpid()
        cache = {}

        def _exe_for_pid(pid):
            pid = int(pid)
            if pid in cache:
                return cache[pid]
            name = ""
            handle = None
            try:
                handle = kernel32.OpenProcess(
                    _PROCESS_QUERY_LIMITED_INFORMATION, False, pid
                )
                if handle:
                    size = wt.DWORD(1024)
                    buf = ctypes.create_unicode_buffer(1024)
                    if kernel32.QueryFullProcessImageNameW(
                        handle, 0, buf, ctypes.byref(size)
                    ):
                        name = _norm_exe_name(buf.value)
            except Exception:
                name = ""
            finally:
                if handle:
                    try:
                        kernel32.CloseHandle(handle)
                    except Exception:
                        pass
            cache[pid] = name
            return name

        def _top_exe_at(px, py):
            """Exe верхнего НЕ-своего окна в точке (свои окна пропускаем)."""
            try:
                hit = user32.WindowFromPoint(wt.POINT(int(px), int(py)))
                if not hit:
                    return ""
                root = user32.GetAncestor(hit, 2) or hit
                current = int(root)
                for _ in range(16):
                    if not current:
                        return ""
                    pid = wt.DWORD()
                    user32.GetWindowThreadProcessId(current, ctypes.byref(pid))
                    if int(pid.value) != own_pid:
                        return _exe_for_pid(pid.value)
                    # GetWindow возвращает HWND (int/None), поэтому для
                    # следующего шага снова приводим его к int, а не .value.
                    current = int(user32.GetWindow(current, 2) or 0)  # GW_HWNDNEXT
                return ""
            except Exception:
                return ""

        samples = 0
        matches = 0
        for rect in rects:
            inter = _intersect_region(normalized, rect)
            if inter is None:
                continue
            x, y, w, h = inter
            for fx, fy in (
                (0.5, 0.5), (0.2, 0.2), (0.8, 0.2), (0.2, 0.8), (0.8, 0.8),
            ):
                samples += 1
                if _top_exe_at(x + w * fx, y + h * fy) in wanted:
                    matches += 1
        if samples == 0:
            return True
        return matches >= 3
    except Exception:
        return True


def clip_region_to_rect(region, rect):
    """Пересечение области с прямоугольником окна (или None, если слишком мало)."""
    normalized = normalize_region(region)
    if normalized is None or not rect:
        return None
    return _intersect_region(normalized, rect)


#: Процессы, которые НЕ считаются игрой, когда авто-OCR без известного exe
#: определяет цель по активному окну. Это оболочка/система, браузеры,
#: мессенджеры и программы-хукеры: если активно такое окно, кадр пропускается,
#: а не переводится рабочий стол/чат/лаунчер.
FOREGROUND_NON_GAME_EXES = frozenset({
    "gadgetofthefuture", "python", "pythonw",
    "explorer", "deepseek harness", "deepseek-harness",
    "waterfox", "firefox", "chrome", "msedge", "brave", "opera", "yandex",
    "vivaldi", "discord", "discordptb", "discordcanary", "telegram",
    "telegramdesktop", "ayugram", "whatsapp", "viber", "signal", "element",
    "slack", "teams", "ms-teams", "zoom", "obs64", "obs32", "spotify",
    "steam", "steamwebhelper",
    # 1.8.0: интеграция с LunaTranslator перенесена в 1.8.0.
    # "lunatranslator", "lunatranslator_admin", "lunatranslator_debug",
    "textractor", "textractorcli",
    "systemsettings", "applicationframehost", "searchhost",
    "startmenuexperiencehost", "shellexperiencehost", "textinputhost",
    "cmd", "powershell", "pwsh", "windowsterminal", "taskmgr", "code", "devenv",
    "notepad", "notepad++", "explorer",
    "powertoys", "powertoys.quickaccess", "microsoft.cmdpal.ui",
    "nvidia overlay", "nvidia geforce overlay", "nvidia share",
    "xboxgamebar", "gamebar", "xboxapp", "overwolf", "wallpaperengine",
    "rtss", "msiafterburner",
})

_FOREGROUND_NON_GAME_CLASSES = frozenset({
    "Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd",
})


def foreground_game_info(exclude_exes=None, user32=None, kernel32=None):
    """Информация об активном окне, если это похоже на игру; иначе ``None``.

    Возвращает ``{"exe": "Game.exe", "exe_key": "game", "title": "...",
    "hwnd": ..., "rect": (x, y, w, h)}``. Используется при выборе области
    (запоминаем exe игры, чтобы авто-OCR не читал лаунчер/браузер/рабочий стол)
    и как вспомогательная эвристика.

    Активное окно лаунчера/оверлея, системы, рабочего стола, браузера,
    мессенджера или Textractor → ``None``.
    ``user32``/``kernel32`` можно подменить в тестах.
    """
    if sys.platform != "win32" and user32 is None:
        return None
    try:
        import ctypes
        import ctypes.wintypes as wt

        u = user32 if user32 is not None else ctypes.windll.user32
        k = kernel32 if kernel32 is not None else ctypes.windll.kernel32
        _configure_user32(u)
        _configure_kernel32(k)

        hwnd = int(u.GetForegroundWindow() or 0)
        if not hwnd:
            return None
        if not u.IsWindowVisible(hwnd) or u.IsIconic(hwnd):
            return None
        title = ""
        try:
            length = int(u.GetWindowTextLengthW(hwnd))
            if length > 0:
                title_buf = ctypes.create_unicode_buffer(length + 1)
                u.GetWindowTextW(hwnd, title_buf, length + 1)
                title = title_buf.value
                low_title = title.strip().lower()
                if launcher_window_title(title) or (
                    "гаджет будущего" in low_title
                    or "gadget of the future" in low_title
                ):
                    return None
        except Exception:
            pass

        try:
            class_buf = ctypes.create_unicode_buffer(128)
            u.GetClassNameW(hwnd, class_buf, 128)
            if class_buf.value in _FOREGROUND_NON_GAME_CLASSES:
                return None
        except Exception:
            pass

        pid = wt.DWORD()
        u.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        exe = ""
        raw_exe = ""
        handle = None
        try:
            handle = k.OpenProcess(
                _PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid.value)
            )
            if handle:
                size = wt.DWORD(1024)
                buf = ctypes.create_unicode_buffer(1024)
                if k.QueryFullProcessImageNameW(
                    handle, 0, buf, ctypes.byref(size)
                ):
                    raw_exe = buf.value
                    exe = _norm_exe_name(raw_exe)
        finally:
            if handle:
                try:
                    k.CloseHandle(handle)
                except Exception:
                    pass
        if not exe:
            return None
        excluded = set(FOREGROUND_NON_GAME_EXES)
        excluded.add(_norm_exe_name(sys.executable))
        try:
            excluded.update(
                _norm_exe_name(name) for name in (exclude_exes or []) if name
            )
        except Exception:
            pass
        if exe in excluded:
            return None

        rect = wt.RECT()
        if not u.GetWindowRect(hwnd, ctypes.byref(rect)):
            return None
        width = int(rect.right - rect.left)
        height = int(rect.bottom - rect.top)
        if width < REGION_MIN_SIZE or height < REGION_MIN_SIZE:
            return None
        exe_name = os.path.basename(str(raw_exe).replace("/", "\\"))
        return {
            "exe": exe_name,
            "exe_key": exe,
            "title": title,
            "hwnd": hwnd,
            "rect": (int(rect.left), int(rect.top), width, height),
        }
    except Exception:
        return None


def foreground_game_rect(exclude_exes=None, user32=None, kernel32=None):
    """Прямоугольник активного окна, если это игра; иначе ``None``."""
    info = foreground_game_info(
        exclude_exes=exclude_exes, user32=user32, kernel32=kernel32
    )
    return info["rect"] if info else None


def grab_region(region, all_screens=True):
    """Снимает область экрана и возвращает ``PIL.Image``.

    ``bbox=(x, y, x+w, y+h)``. ``include_layered_windows=False`` исключает
    слоистые окна (наш оверлей ``WS_EX_LAYERED``), ``all_screens=True`` —
    разрешает области за пределами основного монитора.

    В разных версиях Pillow набор аргументов ``ImageGrab.grab`` отличается,
    поэтому пробуем сначала полный вариант, затем упрощённые. Ошибки снимка
    (нет доступа к экрану, неверная область) пробрасываются вызывающему.
    """
    normalized = normalize_region(region)
    if normalized is None:
        raise ValueError(f"Некорректная область экрана: {region!r}")
    x, y, width, height = normalized
    bbox = (x, y, x + width, y + height)

    # Ленивый импорт: без Pillow модуль всё равно импортируется (тесты, лаунчер).
    from PIL import ImageGrab

    try:
        return ImageGrab.grab(
            bbox=bbox, include_layered_windows=False, all_screens=all_screens
        )
    except TypeError:
        pass
    try:
        return ImageGrab.grab(bbox=bbox, all_screens=all_screens)
    except TypeError:
        pass
    return ImageGrab.grab(bbox=bbox)


def _clamp_interval(value):
    """Приводит интервал к диапазону 0.2..5.0; мусор заменяет на 0.7."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return DEFAULT_INTERVAL
    if not math.isfinite(number):
        return DEFAULT_INTERVAL
    return max(MIN_INTERVAL, min(MAX_INTERVAL, number))


def _error_text(exc):
    """Короткое описание исключения: «Тип: сообщение» (без пустого хвоста)."""
    name = type(exc).__name__
    message = str(exc).strip()
    return f"{name}: {message}" if message else name


class ScreenRegionSource(TextSource):
    """Источник текста: периодический OCR выбранной области экрана.

    Поведение ``poll()``:

    * пока источник не запущен или не прошёл интервал — ``[]``;
    * снимок/OCR упали — ``[]``, в журнал пишется не чаще раза в 10 секунд;
    * OCR вернул пустой/пробельный текст — запоминаем «пусто», событий нет;
    * текст совпал с прошлым — ``[]`` (таймер стабильности в очистке не
      сбрасывается, потому что нового события нет);
    * текст изменился — одно событие ``TextEvent`` с сырым текстом как есть
      (нормализацию и фильтры делает CleaningPipeline).

    ``interval``, ``grabber``, ``clock`` и ``log`` можно подменить — это
    используется в тестах, чтобы не трогать реальный экран и OCR.
    """

    name = "Авто-OCR области"
    source = SOURCE_SCREEN

    def __init__(
        self,
        region,
        ocr,
        interval=DEFAULT_INTERVAL,
        grabber=None,
        clock=None,
        log=None,
        mask_provider=None,
        region_provider=None,
        visibility_check=None,
    ):
        self._region = normalize_region(region)
        self._ocr = ocr
        self._interval = _clamp_interval(interval)
        self._grabber = grabber if grabber is not None else grab_region
        self._clock = clock if clock is not None else time.monotonic
        self._log = log if log is not None else _DEFAULT_LOG
        #: Необязательный callable, возвращающий (x, y, w, h) видимой карточки
        #: перевода или None. Карточка замаскируется в снимке, чтобы OCR не
        #: распознавал собственный перевод и не зацикливался (см. _mask_overlay).
        self._mask_provider = mask_provider
        #: Необязательный callable, возвращающий актуальную область (или None).
        #: Позволяет ограничивать область окном игры на каждом кадре: если игра
        #: запущена позже переводчика или окно переехало, OCR подстроится.
        self._region_provider = region_provider
        #: Необязательный callable: видно ли окно игры в области (не перекрыто
        #: чужими окнами). False — кадр пропускается, чтобы OCR не переводил
        #: рабочий стол/лаунчер/браузер, случайно оказавшиеся поверх игры.
        self._visibility_check = visibility_check
        self._running = False
        # None — ещё ни разу не читали; "" — последний кадр был пустым.
        self._last_text = None
        self._last_tick = None
        # Отпечаток последнего успешно распознанного кадра (32×32 grayscale).
        # Если новый снимок не отличается, WinOCR не вызываем.
        self._frame_signature = None
        # Время последней записи в журнал по каждому виду ошибки ("grab"/"ocr").
        self._error_logged_at = {}

    @property
    def running(self):
        return self._running

    @property
    def region(self):
        """Нормализованная область ``(x, y, w, h)`` или None."""
        return self._region

    @property
    def interval(self):
        """Фактический интервал снимков после ограничения 0.2..5.0 с."""
        return self._interval

    def start(self):
        """Включает источник. False — если область или OCR недоступны."""
        if self._region is None:
            self._log.warning(
                "OCR области: область не выбрана или некорректна — источник выключен."
            )
            return False
        if self._ocr is None:
            self._log.warning(
                "OCR области: OCR-движок недоступен — источник выключен."
            )
            return False
        self._running = True
        # Сброс состояния: первый снимок делается сразу, а не через interval.
        self._last_text = None
        self._last_tick = None
        self._frame_signature = None
        self._log.info(
            "OCR области: запуск (%s, интервал %.2f с).",
            region_to_text(self._region),
            self._interval,
        )
        return True

    def stop(self):
        """Выключает источник. Состояние сбрасывается при следующем start()."""
        if self._running:
            self._log.info("OCR области: остановлен.")
        self._running = False

    def reset(self):
        """Забывает прошлый текст и время снимка (пауза/продолжение).

        Следующий ``poll()`` сразу перечитает экран и, если текст есть,
        отдаст его как новое событие — даже если он не менялся с прошлого
        раза. Состояние ``running`` не меняется.
        """
        self._last_text = None
        self._last_tick = None
        self._frame_signature = None

    def poll(self, timeout=0.0):
        """Неблокирующе возвращает список новых событий (0 или 1)."""
        # timeout намеренно игнорируется: источник опрашивается в общем цикле
        # захвата и не должен задерживать другие источники.
        if self._region_provider is not None:
            try:
                provided = normalize_region(self._region_provider())
            except Exception as exc:
                self._warn_rate_limited(
                    "region", "OCR области: не удалось определить окно игры: %s",
                    exc, self._clock(),
                )
                provided = self._region
            if provided != self._region:
                self._region = provided
                self._frame_signature = None
                if provided is not None:
                    self._log.info(
                        "OCR области: область ограничена окном игры (%s).",
                        region_to_text(provided),
                    )
                else:
                    self._log.debug(
                        "OCR области: выбранная область вне окна игры — кадр пропущен."
                    )
        if not self._running or self._region is None or self._ocr is None:
            return []

        now = self._clock()
        if self._visibility_check is not None:
            try:
                visible = bool(self._visibility_check())
            except Exception:
                visible = True
            if not visible:
                self._warn_rate_limited(
                    "hidden",
                    "OCR области: активное окно — не игра (лаунчер/браузер/"
                    "рабочий стол) или окно игры перекрыто — кадр пропущен; "
                    "подними игру на передний план.",
                    None,
                    now,
                )
                return []
        if self._last_tick is not None:
            elapsed = now - self._last_tick
            if 0.0 <= elapsed < self._interval:
                return []
        # Отмечаем тик до снимка: даже если снимок/OCR упал, следующий будет
        # не раньше interval, а не в каждом проходе цикла.
        self._last_tick = now

        try:
            image = self._grabber(self._region)
        except Exception as exc:
            self._warn_rate_limited("grab", "OCR области: снимок не удался: %s", exc, now)
            return []

        try:
            image = self._mask_overlay(image)
        except Exception as exc:
            self._warn_rate_limited(
                "mask", "OCR области: не удалось замаскировать карточку: %s", exc, now
            )

        # Дешёвая проверка до OCR: на статичном кадре WinOCR не вызываем.
        # Сравниваем уменьшенные grayscale-копии; мелкий шум не считается
        # изменением. Если подменить grabber не-PIL объектом (тесты), signature
        # равен None и поведение остаётся прежним.
        signature = frame_signature(image)
        if signature is not None and not frame_changed(
            self._frame_signature, signature
        ):
            self._log.debug(
                "OCR области: кадр не изменился — OCR пропущен."
            )
            return []

        try:
            raw = self._ocr.extract_text(image)
        except Exception as exc:
            # Не кэшируем подпись: при временной ошибке OCR повторим и на том
            # же кадре, а не сочтём его «уже обработанным».
            self._frame_signature = None
            self._warn_rate_limited(
                "ocr", "OCR области: распознавание не удалось: %s", exc, now
            )
            return []

        self._frame_signature = signature
        text = "" if raw is None else str(raw)
        if not text.strip():
            # Пустой кадр запоминаем: когда текст появится снова, это будет
            # изменение и событие уйдёт, даже если текст тот же, что раньше.
            self._last_text = ""
            return []
        if text == self._last_text:
            # Тот же текст — не шлём событие. Таймер стабильности в
            # CleaningPipeline при этом не сбрасывается и может истечь.
            return []

        # OCR на статичном кадре «дрожит»: то потеряет хвост строки/имя
        # говорящего, то вернёт его, то сменит регистр. Это не новая реплика —
        # не отдаём её в перевод (иначе один и тот же текст анализируется
        # заново каждые несколько секунд). Канонизируем более полный вариант.
        if self._last_text:
            # Сравниваем без хвостового мусора OCR (O/C/U после кавычки и т.п.).
            previous_key = text_key("", strip_ocr_tail_noise(self._last_text))
            current_key = text_key("", strip_ocr_tail_noise(text))
            if same_utterance_key(previous_key, current_key):
                if len(current_key) > len(previous_key):
                    self._last_text = text
                self._log.debug(
                    "OCR области: вариант той же реплики пропущен: %r",
                    text[:160],
                )
                return []

        self._last_text = text
        return [
            TextEvent(
                text=text,
                speaker="",
                source=SOURCE_SCREEN,
                raw=text,
                received_at=now,
            )
        ]

    def _mask_overlay(self, image):
        """Закрашивает в копии снимка области собственных окон (карточка/лаунчер).

        ``PIL.ImageGrab.grab(include_layered_windows=False)`` на практике всё
        равно захватывает слоистый оверлей (DWM композитит его в экран), поэтому
        без маски OCR читал бы собственный перевод и переводил его по кругу.
        Провайдер может вернуть один прямоугольник ``(x, y, w, h)``, список
        прямоугольников или None. Обычно это карточка перевода (если
        ``WDA_EXCLUDEFROMCAPTURE`` недоступен), лаунчер и панель задач.
        Маска не влияет на остальную часть области: игра под перекрытием просто
        не распознаётся.
        """
        provider = self._mask_provider
        if provider is None:
            return image
        bounds = provider()
        rects = _iter_mask_rects(bounds)
        if not rects:
            return image
        rx, ry, rw, rh = self._region
        from PIL import ImageDraw

        masked = None
        for rect in rects:
            try:
                ox, oy, ow, oh = (int(value) for value in rect)
            except (TypeError, ValueError):
                continue
            if ow <= 0 or oh <= 0:
                continue
            left = max(ox, rx)
            top = max(oy, ry)
            right = min(ox + ow, rx + rw)
            bottom = min(oy + oh, ry + rh)
            if right <= left or bottom <= top:
                continue
            if masked is None:
                masked = image.copy()
            ImageDraw.Draw(masked).rectangle(
                [left - rx, top - ry, right - rx - 1, bottom - ry - 1],
                fill=(0, 0, 0),
            )
        return masked if masked is not None else image

    def _warn_rate_limited(self, key, message, exc, now):
        """Пишет предупреждение об ошибке не чаще раза в ERROR_LOG_INTERVAL."""
        last = self._error_logged_at.get(key)
        if last is not None:
            elapsed = now - last
            if 0.0 <= elapsed < ERROR_LOG_INTERVAL:
                return
        self._error_logged_at[key] = now
        if exc is None:
            self._log.warning(message)
        else:
            self._log.warning(message, _error_text(exc))
