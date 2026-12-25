# brain/overlay.py
"""Оверлей перевода «Гаджет Будущего» поверх игры (always-on-top, click-through).

Почему оверлей нужен и почему раньше его не было видно:
``build.bat`` собирал exe с флагом PyInstaller ``--uac-admin``, поэтому приложение
запускалось с повышенными правами (high integrity). Windows UIPI (User Interface
Privilege Isolation) запрещает high-integrity процессу рисовать свои окна ПОВЕРХ
окон low/medium integrity (игры, браузеры, блокнот). Окно оверлея создавалось и
текст переводился, но оно физически не могло оказаться выше обычных окон.

Решение архитектурное: переводчик должен работать с обычными правами (без
администратора). Захват скриншота через буфер обмена, глобальные хоткеи, EasyOCR
и HTTP-перевод нормально работают без прав. Оверлею дополнительно нужны явные
расширенные стили Win32 (layered, transparent, toolwindow, noactivate, topmost),
чтобы он был «прозрачным» для кликов, не забирал фокус и был поверх всего.

Все операции с Tk выполняются в отдельном daemon-потоке; вызывающий код общается
с оверлеем только через потокобезопасную очередь. Если Tk недоступен или не
может стартовать, класс тихо отключается, и приложение продолжает работать.
"""

import ctypes
import logging
import os
import queue
import threading

from brain.version import __version__

log = logging.getLogger(__name__)

try:
    import tkinter as tk
except Exception:  # tkinter может отсутствовать (headless-сервер и т.п.)
    tk = None

# --- палитра карточки ---
TRANSPARENT_KEY = "#010203"  # цвет, который никогда не встречается в карточке
CARD = "#12121A"
CARD_BORDER = "#2A2A3A"
TEXT = "#E6E6EF"
MUTED = "#8A8AA0"
BG = None

ACCENTS = {
    "violet": "#7C3AED",
    "blue": "#2563EB",
    "green": "#16A34A",
    "orange": "#EA580C",
    "crimson": "#DC2626",
    "mono": "#6B7280",
}
STATUS_ERROR = "#F87171"

_SHADOW_OFFSET = 3
_CARD_RADIUS = 18
_PAD_X = 18
_PAD_Y = 16

# --- Win32-константы (применяются только на Windows) ---
_GWL_EXSTYLE = -20
_WDA_EXCLUDEFROMCAPTURE = 0x00000011
_WS_EX_LAYERED = 0x00080000
_WS_EX_TRANSPARENT = 0x00000020
_WS_EX_TOOLWINDOW = 0x00000080
_WS_EX_NOACTIVATE = 0x08000000
_WS_EX_TOPMOST = 0x00000008
_EX_STYLE_MASK = (
    _WS_EX_LAYERED | _WS_EX_TRANSPARENT | _WS_EX_TOOLWINDOW
    | _WS_EX_NOACTIVATE | _WS_EX_TOPMOST
)

# ВАЖНО (исправление v1.4.2+): WS_EX_LAYERED нельзя вешать на дочернее окно Tk.
# DWM композитит layered-child без собственных layered-атрибутов сплошным
# чёрным прямоугольником — именно из-за этого оверлей был «чёрным». Слой
# (layering) задаёт только обёртка TkTopLevel; дочернему окну нужны лишь
# click-through/toolwindow/noactivate.
_CLIENT_EX_STYLE_MASK = _EX_STYLE_MASK & ~_WS_EX_LAYERED
_HWND_TOPMOST = -1
_SWP_NOSIZE = 0x0001
_SWP_NOMOVE = 0x0002
_SWP_NOACTIVATE = 0x0010
_SWP_SHOWWINDOW = 0x0040

_DEFAULTS = {
    "overlay_position": "bottom-center",
    "overlay_opacity": 0.93,
    "overlay_font_size": 18,
    "overlay_width": 640,
    "overlay_duration": 12.0,
    "overlay_show_source": True,
    "overlay_accent": "violet",
    "hook_screen_region": None,
}

_POSITIONS = (
    "bottom-center", "top-center", "center",
    "top-left", "top-right", "bottom-left", "bottom-right",
    # v1.7.0+: перевод поверх текста новеллы — окно занимает область,
    # выбранную для авто-OCR (hook_screen_region).
    "region",
)


def _is_windows():
    return os.name == "nt"


def _clamp_float(value, low, high, fallback):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return fallback
    return max(low, min(high, number))


def _clamp_int(value, low, high, fallback):
    try:
        number = int(value)
    except (TypeError, ValueError):
        return fallback
    return max(low, min(high, number))


def _normalize_region(value):
    """Проверяет ``[x, y, w, h]`` (физические пиксели) как в brain/settings."""
    if not isinstance(value, (list, tuple)) or len(value) != 4:
        return None
    try:
        x, y, width, height = (
            int(item) for item in value
        )
    except (TypeError, ValueError, OverflowError):
        return None
    if any(isinstance(item, bool) for item in value):
        return None
    if abs(x) > 20000 or abs(y) > 20000:
        return None
    if width < 16 or height < 16 or width > 20000 or height > 20000:
        return None
    return (x, y, width, height)


def _physical_screen_size():
    """Физический размер основного экрана (не зависит от DPI-виртуализации)."""
    if not _is_windows():
        return None
    try:
        import ctypes.wintypes as wt

        class _DEVMODEW(ctypes.Structure):
            _fields_ = [
                ("dmDeviceName", wt.WCHAR * 32),
                ("dmSpecVersion", wt.WORD),
                ("dmDriverVersion", wt.WORD),
                ("dmSize", wt.WORD),
                ("dmDriverExtra", wt.WORD),
                ("dmFields", wt.DWORD),
                ("dmPositionX", ctypes.c_long),
                ("dmPositionY", ctypes.c_long),
                ("dmDisplayOrientation", wt.DWORD),
                ("dmDisplayFixedOutput", wt.DWORD),
                ("dmColor", wt.SHORT),
                ("dmDuplex", wt.SHORT),
                ("dmYResolution", wt.SHORT),
                ("dmTTOption", wt.SHORT),
                ("dmCollate", wt.SHORT),
                ("dmFormName", wt.WCHAR * 32),
                ("dmLogPixels", wt.WORD),
                ("dmBitsPerPel", wt.DWORD),
                ("dmPelsWidth", wt.DWORD),
                ("dmPelsHeight", wt.DWORD),
                ("dmDisplayFlags", wt.DWORD),
                ("dmDisplayFrequency", wt.DWORD),
                ("dmICMMethod", wt.DWORD),
                ("dmICMIntent", wt.DWORD),
                ("dmMediaType", wt.DWORD),
                ("dmDitherType", wt.DWORD),
                ("dmReserved1", wt.DWORD),
                ("dmReserved2", wt.DWORD),
                ("dmPanningWidth", wt.DWORD),
                ("dmPanningHeight", wt.DWORD),
            ]

        dm = _DEVMODEW()
        dm.dmSize = ctypes.sizeof(_DEVMODEW)
        user32 = ctypes.windll.user32
        if user32.EnumDisplaySettingsW(None, -1, ctypes.byref(dm)):
            width, height = int(dm.dmPelsWidth), int(dm.dmPelsHeight)
            if width > 0 and height > 0:
                return (width, height)
    except Exception:
        pass
    return None


def _screen_scale_factors(tk_width, tk_height):
    """Множители physical -> Tk-координаты для основного экрана.

    В DPI-осведомлённом процессе (main.py вызывает SetProcessDpiAwareness)
    Tk уже работает в физических пикселях — множитель 1.0. В тестах и
    сторонних запусках без DPI awareness Tk возвращает логические пиксели
    (например, 2048×1152 при экране 2560×1440) — пересчитываем область.
    """
    try:
        tk_width = int(tk_width)
        tk_height = int(tk_height)
    except (TypeError, ValueError):
        return (1.0, 1.0)
    physical = _physical_screen_size()
    if not physical or tk_width <= 0 or tk_height <= 0:
        return (1.0, 1.0)
    fx = float(tk_width) / float(physical[0])
    fy = float(tk_height) / float(physical[1])
    # Защита от неожиданных значений (виртуальный экран, смена разрешения).
    if not (0.25 <= fx <= 4.0 and 0.25 <= fy <= 4.0):
        return (1.0, 1.0)
    return (fx, fy)


def _physical_region_to_tk(region, scale=(1.0, 1.0)):
    """Переводит область physical-пикселей в координаты Tk."""
    x, y, width, height = region
    fx, fy = scale
    return (
        int(round(x * fx)),
        int(round(y * fy)),
        max(16, int(round(width * fx))),
        max(16, int(round(height * fy))),
    )


def _user32():
    if not _is_windows():
        return None
    try:
        return ctypes.windll.user32
    except Exception:
        return None


def _set_window_long(hwnd, index, value):
    user32 = _user32()
    if user32 is None:
        return 0
    fn = getattr(user32, "SetWindowLongPtrW", None) or getattr(user32, "SetWindowLongW", None)
    if fn is None:
        return 0
    fn.restype = ctypes.c_ssize_t
    fn.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_ssize_t]
    return fn(ctypes.c_void_p(hwnd), index, value)


def _get_window_long(hwnd, index):
    user32 = _user32()
    if user32 is None:
        return 0
    fn = getattr(user32, "GetWindowLongPtrW", None) or getattr(user32, "GetWindowLongW", None)
    if fn is None:
        return 0
    fn.restype = ctypes.c_ssize_t
    fn.argtypes = [ctypes.c_void_p, ctypes.c_int]
    return fn(ctypes.c_void_p(hwnd), index)


def _set_window_pos_topmost(hwnd):
    user32 = _user32()
    if user32 is None:
        return
    try:
        user32.SetWindowPos.restype = ctypes.c_bool
        user32.SetWindowPos.argtypes = [
            ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int,
            ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_uint,
        ]
        user32.SetWindowPos(
            ctypes.c_void_p(hwnd), ctypes.c_void_p(_HWND_TOPMOST), 0, 0, 0, 0,
            _SWP_NOMOVE | _SWP_NOSIZE | _SWP_NOACTIVATE | _SWP_SHOWWINDOW,
        )
    except Exception:
        pass


def _exclude_from_capture(hwnd, user32=None):
    """Исключает окно из захвата экрана (Windows 10 2004+).

    ``SetWindowDisplayAffinity(hwnd, WDA_EXCLUDEFROMCAPTURE)`` делает окно
    невидимым для BitBlt/ImageGrab и Windows Graphics Capture: пользователь
    карточку видит, а авто-OCR — нет. Так карточка перевода не попадает в
    снимок и не перекрывает текст игры в OCR. На старых Windows функция может
    быть недоступна/вернуть False — тогда остаётся запасная маска в
    ScreenRegionSource (см. Overlay.get_bounds).
    """
    user32 = user32 if user32 is not None else _user32()
    if not hwnd or user32 is None:
        return False
    try:
        fn = user32.SetWindowDisplayAffinity
        try:
            fn.restype = ctypes.c_bool
            fn.argtypes = [ctypes.c_void_p, ctypes.c_uint]
        except Exception:
            # У тестовых/обёрнутых функций атрибуты могут быть недоступны —
            # это не мешает самому вызову.
            pass
        return bool(fn(ctypes.c_void_p(hwnd), _WDA_EXCLUDEFROMCAPTURE))
    except Exception:
        return False


# ============ класс Overlay ============

class Overlay:
    """Потокобезопасный оверлей перевода на tkinter (полноценен только на Windows)."""

    def __init__(self, settings=None):
        self._settings = dict(_DEFAULTS)
        if settings:
            for key, value in settings.items():
                if value is not None:
                    self._settings[key] = value

        self._queue = queue.Queue()
        self._thread = None
        self._ready = threading.Event()
        self._stop_requested = threading.Event()
        self._running = False

        # Всё, что ниже, принадлежит только Tk-потоку.
        self.root = None
        self.canvas = None
        self._hwnd = 0
        self._parent_hwnd = 0
        #: True, если окно исключено из захвата экрана (WDA_EXCLUDEFROMCAPTURE).
        self._capture_excluded = False
        self._visible = False
        self._mode = None
        self._translation = ""
        self._source = ""
        #: kind/engine/meta последней реплики (dialogue/choice/narration).
        self._kind = "dialogue"
        self._engine = ""
        self._meta = {}
        self._status_text = ""
        self._status_kind = "info"
        self._auto_hide_ms = 0
        self._hide_after_id = None
        self._fade_after_id = None
        self._card_width = 640
        self._card_height = 80
        #: Последняя геометрия карточки на экране (физические пиксели):
        #: (x, y, width, height). Нужна авто-OCR, чтобы замаскировать
        #: собственную карточку в снимке (см. ScreenRegionSource).
        self._bounds = None
        self._opacity = 0.93
        self._font_size = 18
        self._width = 640
        self._duration = 12.0
        self._show_source = True
        self._accent = "violet"
        self._position = "bottom-center"
        #: Область для режима «Поверх текста игры»: физические пиксели и
        #: прямоугольник окна в координатах Tk (None, пока не показано).
        self._region = None
        self._region_window = None
        self._warned_no_wda = False
        self._last_font_size = 18

    def start(self, timeout=8.0):
        if self._running and self._thread and self._thread.is_alive():
            return True
        self._ready.clear()
        self._stop_requested.clear()
        self._running = True
        self._thread = threading.Thread(
            target=self._thread_main, name="overlay-tk", daemon=True
        )
        self._thread.start()
        self._ready.wait(timeout)
        return self._running and self._ready.is_set()

    def show_translation(
        self, source, translation, kind="dialogue", engine="", meta=None
    ):
        if not self._running:
            return
        self._queue.put((
            "show_translation", source, translation,
            str(kind or "dialogue"), str(engine or ""), dict(meta or {}),
        ))

    def show_status(self, text, kind="info", duration=None):
        if not self._running:
            return
        self._queue.put(("show_status", text, kind, duration))

    def update_config(self, settings):
        if not settings:
            return
        if not self._running:
            for key, value in settings.items():
                if value is not None:
                    self._settings[key] = value
            return
        self._queue.put(("update_config", dict(settings)))

    def hide(self):
        if not self._running:
            return
        self._queue.put(("hide",))

    def toggle_visible(self):
        if not self._running:
            return
        self._queue.put(("toggle_visible",))

    def stop(self):
        if not self._running:
            self._running = False
            return
        self._stop_requested.set()
        try:
            self._queue.put(("stop",))
        except Exception:
            pass
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=3.0)
        self._running = False

    def debug_hwnd_info(self):
        result = {
            "running": self._running,
            "visible": False,
            "hwnd": 0,
            "parent": 0,
            "ex_style": 0,
            "layered": False,
            "click_through": False,
            "toolwindow": False,
            "noactivate": False,
            "topmost": False,
            "geometry": "",
            "opacity": self._settings.get("overlay_opacity", 0.93),
            "position": self._settings.get("overlay_position", "bottom-center"),
            "last_text": "",
            "region_mode": False,
            "region": None,
            "region_tk": None,
            "auto_hide_ms": 0,
            "font_size": self._settings.get("overlay_font_size", 18),
            "card_width": 0,
            "card_height": 0,
            "tk_screen": None,
            "physical_screen": None,
        }
        if not self._running:
            return result
        event = threading.Event()
        self._queue.put(("debug", result, event))
        event.wait(2.0)
        return result

    @property
    def is_running(self):
        return self._running

    def get_bounds(self):
        """Прямоугольник видимой карточки ``(x, y, w, h)`` или None.

        Вызывается из потока захвата (не Tk). Чтение кортежа атомарно, а
        обновляется он только в Tk-потоке; блокировка не нужна. Если карточка
        скрыта/свёрнута, возвращается None — маскировать нечего.
        """
        if not self._visible:
            return None
        # Если окно исключено из захвата (Windows 10 2004+), маскировать нечего:
        # ImageGrab и так не видит карточку, а маска закрыла бы текст игры под ней.
        if self._capture_excluded:
            return None
        bounds = self._bounds
        if not bounds:
            return None
        return bounds

    def _region_mode_active(self):
        """Активен ли режим «перевод поверх текста» (только Tk-поток)."""
        return self._position == "region" and self._region is not None


# ============ Tk-поток ============

    def _thread_main(self):
        if tk is None:
            log.error("tkinter недоступен — оверлей отключён.")
            self._running = False
            self._ready.set()
            return
        try:
            root = tk.Tk()
        except Exception as exc:
            log.error("Не удалось создать окно оверлея (нет GUI/дисплея): %s", exc)
            self._running = False
            self._ready.set()
            return

        self.root = root
        try:
            self._read_settings()
            self._build_window()
            self._ready.set()
            root.after(30, self._poll)
            root.mainloop()
        except Exception:
            log.exception("Критическая ошибка в потоке оверлея")
        finally:
            self._running = False
            try:
                self._cancel_hide()
                self._cancel_fade()
            except Exception:
                pass
            try:
                root.destroy()
            except Exception:
                pass
            # Убираем все ссылки на Tk-объекты именно в этом потоке, чтобы
            # Tcl-интерпретатор удалился здесь же, а не в главном потоке при
            # завершении процесса. Иначе Tcl аварийно завершает процесс:
            # «Tcl_AsyncDelete: async handler deleted by the wrong thread».
            try:
                tk._default_root = None
            except Exception:
                pass
            self.root = None
            self.canvas = None

    def _read_settings(self):
        settings = self._settings
        position = str(settings.get("overlay_position") or "bottom-center")
        self._position = position if position in _POSITIONS else "bottom-center"
        self._opacity = _clamp_float(settings.get("overlay_opacity"), 0.3, 1.0, 0.93)
        self._font_size = _clamp_int(settings.get("overlay_font_size"), 11, 40, 18)
        self._width = _clamp_int(settings.get("overlay_width"), 320, 1400, 640)
        self._duration = _clamp_float(settings.get("overlay_duration"), 2.0, 120.0, 12.0)
        self._show_source = bool(settings.get("overlay_show_source", True))
        accent = str(settings.get("overlay_accent") or "violet")
        self._accent = accent if accent in ACCENTS else "violet"
        self._region = _normalize_region(settings.get("hook_screen_region"))
        if self._position == "region" and self._region is None:
            log.warning(
                "Оверлей: выбрано «Поверх текста игры», но область не задана — "
                "использую обычную позицию."
            )

    def _build_window(self):
        root = self.root
        root.overrideredirect(True)
        try:
            root.attributes("-topmost", True)
        except Exception:
            pass
        try:
            root.attributes("-alpha", self._opacity)
        except Exception:
            pass
        root.configure(bg=TRANSPARENT_KEY)
        try:
            root.wm_attributes("-transparentcolor", TRANSPARENT_KEY)
        except Exception:
            pass

        self.canvas = tk.Canvas(root, bg=TRANSPARENT_KEY, highlightthickness=0, bd=0)
        self.canvas.pack(fill="both", expand=False)

        root.update_idletasks()
        self._apply_win32_styles()
        root.withdraw()

    def _apply_win32_styles(self):
        if not _is_windows():
            return
        try:
            self.root.update_idletasks()
            hwnd = self.root.winfo_id()
        except Exception as exc:
            log.warning("Не удалось получить HWND оверлея: %s", exc)
            return
        try:
            user32 = _user32()
            user32.GetParent.restype = ctypes.c_void_p
            user32.GetParent.argtypes = [ctypes.c_void_p]
            parent = user32.GetParent(hwnd) or 0

            # Обёртка — настоящий layered-верхнеуровневый окно: полная маска.
            if parent:
                current = _get_window_long(parent, _GWL_EXSTYLE)
                _set_window_long(parent, _GWL_EXSTYLE, current | _EX_STYLE_MASK)
                _set_window_pos_topmost(parent)
                self._capture_excluded = _exclude_from_capture(parent, user32)
                if (
                    self._region_mode_active()
                    and not self._capture_excluded
                    and not self._warned_no_wda
                ):
                    self._warned_no_wda = True
                    log.warning(
                        "Оверлей поверх текста: WDA_EXCLUDEFROMCAPTURE недоступен "
                        "(нужна Windows 10 2004+). Авто-OCR под оверлеем не сможет "
                        "читать игру; Ren'Py-хук и буфер обмена продолжат работать."
                    )

            # Дочернее окно: всё, кроме WS_EX_LAYERED (см. комментарий выше).
            current = _get_window_long(hwnd, _GWL_EXSTYLE)
            _set_window_long(
                hwnd, _GWL_EXSTYLE,
                (current | _CLIENT_EX_STYLE_MASK) & ~_WS_EX_LAYERED,
            )
            _set_window_pos_topmost(hwnd)

            self._hwnd = hwnd
            self._parent_hwnd = parent or 0
        except Exception as exc:
            log.warning("Не удалось применить Win32-стили оверлея: %s", exc)

    def _ensure_styles(self):
        self._apply_win32_styles()

    def _poll(self):
        try:
            while True:
                item = self._queue.get_nowait()
                if item[0] == "stop":
                    self._stop_requested.set()
                    try:
                        self._cancel_hide()
                        self._cancel_fade()
                    except Exception:
                        pass
                    self.root.quit()
                    return
                try:
                    self._handle(item)
                except Exception:
                    log.exception("Ошибка обработки команды оверлея")
        except queue.Empty:
            pass
        if not self._stop_requested.is_set():
            self.root.after(30, self._poll)

    def _handle(self, item):
        command = item[0]
        if command == "show_translation":
            self._handle_show_translation(
                item[1], item[2],
                item[3] if len(item) > 3 else "dialogue",
                item[4] if len(item) > 4 else "",
                item[5] if len(item) > 5 else None,
            )
        elif command == "show_status":
            self._handle_show_status(item[1], item[2], item[3])
        elif command == "update_config":
            self._handle_update_config(item[1])
        elif command == "hide":
            self._hide_now()
        elif command == "toggle_visible":
            self._handle_toggle()
        elif command == "debug":
            self._handle_debug(item[1], item[2])


# ============ обработчики ============

    def _handle_show_translation(
        self, source, translation, kind="dialogue", engine="", meta=None
    ):
        self._mode = "translation"
        self._translation = translation or ""
        self._source = source or ""
        self._kind = str(kind or "dialogue").strip().lower()
        self._engine = str(engine or "").strip().lower()
        self._meta = dict(meta or {})
        self._status_text = ""
        self._status_kind = "info"
        # Поверх текста новеллы перевод — это «заплатка» на тексте: держим её
        # до следующей реплики/F7, а не прячем по таймеру.
        # Выборы/меню ждут решения игрока — карточка не должна исчезать по
        # таймеру, даже если оверлей не в режиме «поверх текста».
        self._auto_hide_ms = (
            0 if (self._region_mode_active() or self._kind == "choice")
            else int(self._duration * 1000)
        )
        self._show()

    def _handle_show_status(self, text, kind, duration):
        self._mode = "status"
        self._status_text = text or ""
        self._status_kind = kind if kind in ("info", "ok", "error") else "info"
        self._translation = ""
        self._source = ""
        self._kind = "dialogue"
        self._engine = ""
        self._meta = {}
        if duration is None:
            self._auto_hide_ms = int(self._duration * 1000)
        elif duration > 0:
            self._auto_hide_ms = int(duration * 1000)
        else:
            self._auto_hide_ms = 0
        self._show()

    def _handle_update_config(self, settings):
        if not settings:
            return
        self._cancel_fade()
        for key in (
            "overlay_position", "overlay_opacity", "overlay_font_size",
            "overlay_width", "overlay_duration", "overlay_show_source", "overlay_accent",
            "hook_screen_region",
        ):
            if key in settings and (key == "hook_screen_region" or settings[key] is not None):
                self._settings[key] = settings[key]
        self._read_settings()
        if self._visible and self._mode == "translation":
            # Переключение в «поверх текста» / обратно должно сразу менять
            # поведение автоскрытия, не дожидаясь следующей реплики.
            self._cancel_hide()
            self._auto_hide_ms = (
                0 if self._region_mode_active() else int(self._duration * 1000)
            )
            if self._auto_hide_ms > 0:
                self._hide_after_id = self.root.after(
                    int(self._auto_hide_ms), self._on_auto_hide
                )
        if self._visible:
            try:
                self.root.attributes("-alpha", self._opacity)
            except Exception:
                pass
        self._draw()
        if self._visible:
            self._ensure_styles()

    def _handle_toggle(self):
        if self._visible:
            self._hide_now()
        elif self._mode in ("translation", "status"):
            self._show()

    def _handle_debug(self, result, event):
        result["running"] = self._running
        result["visible"] = self._visible
        result["position"] = self._position
        result["opacity"] = self._opacity
        result["last_text"] = (
            self._translation if self._mode == "translation" else self._status_text
        )
        result["region_mode"] = self._region_mode_active()
        result["region"] = self._region
        result["region_tk"] = self._region_window
        result["auto_hide_ms"] = self._auto_hide_ms
        result["font_size"] = self._last_font_size
        result["card_width"] = self._card_width
        result["card_height"] = self._card_height
        try:
            result["tk_screen"] = (
                int(self.root.winfo_screenwidth()),
                int(self.root.winfo_screenheight()),
            )
        except Exception:
            result["tk_screen"] = None
        result["physical_screen"] = _physical_screen_size()
        result["geometry"] = ""
        result["hwnd"] = 0
        result["parent"] = self._parent_hwnd or 0
        result["ex_style"] = 0
        combined = 0
        try:
            result["geometry"] = self.root.geometry()
            self.root.update_idletasks()
            hwnd = self.root.winfo_id()
            result["hwnd"] = hwnd
            parent = self._parent_hwnd or 0
            result["parent"] = parent
            client_style = _get_window_long(hwnd, _GWL_EXSTYLE) if hwnd else 0
            parent_style = _get_window_long(parent, _GWL_EXSTYLE) if parent else 0
            combined = client_style | parent_style
            result["ex_style"] = client_style & 0xFFFFFFFF
        except Exception:
            pass
        result["layered"] = bool(combined & _WS_EX_LAYERED)
        result["click_through"] = bool(combined & _WS_EX_TRANSPARENT)
        result["toolwindow"] = bool(combined & _WS_EX_TOOLWINDOW)
        result["noactivate"] = bool(combined & _WS_EX_NOACTIVATE)
        result["topmost"] = bool(combined & _WS_EX_TOPMOST)
        event.set()


# ============ показ/скрытие ============

    def _show(self):
        self._cancel_hide()
        self._cancel_fade()
        self._draw()
        try:
            self.root.deiconify()
        except Exception:
            pass
        self.root.update_idletasks()
        self._ensure_styles()
        self._visible = True
        self._fade_in()
        if self._auto_hide_ms > 0:
            self._hide_after_id = self.root.after(int(self._auto_hide_ms), self._on_auto_hide)

    def _on_auto_hide(self):
        self._hide_after_id = None
        self._fade_out(self._withdraw)

    def _withdraw(self):
        self._visible = False
        try:
            self.root.withdraw()
        except Exception:
            pass

    def _hide_now(self):
        self._cancel_hide()
        self._cancel_fade()
        self._visible = False
        if self.root is not None:
            try:
                self.root.withdraw()
            except Exception:
                pass

    def _cancel_hide(self):
        if self._hide_after_id is not None and self.root is not None:
            try:
                self.root.after_cancel(self._hide_after_id)
            except Exception:
                pass
        self._hide_after_id = None

    def _cancel_fade(self):
        if self._fade_after_id is not None and self.root is not None:
            try:
                self.root.after_cancel(self._fade_after_id)
            except Exception:
                pass
        self._fade_after_id = None

    def _fade_in(self):
        self._cancel_fade()
        target = self._opacity
        start = max(0.0, target * 0.55)
        try:
            self.root.attributes("-alpha", start)
        except Exception:
            return
        self._fade_step(start, target, 6, None)

    def _fade_out(self, then=None):
        self._cancel_fade()
        try:
            current = float(self.root.attributes("-alpha"))
        except Exception:
            current = 0.0
        if current <= 0.0:
            if then:
                then()
            return
        self._fade_step(current, 0.0, 12, then)

    def _fade_step(self, current, target, remaining, then):
        if remaining <= 0 or self._stop_requested.is_set():
            try:
                self.root.attributes("-alpha", target)
            except Exception:
                pass
            if then:
                then()
            return
        delta = (target - current) / remaining
        nxt = current + delta
        done = False
        if (target >= current and nxt >= target) or (target <= current and nxt <= target):
            nxt = target
            done = True
        try:
            self.root.attributes("-alpha", nxt)
        except Exception:
            done = True
        if done:
            if then:
                then()
            return
        self._fade_after_id = self.root.after(20, self._fade_step, nxt, target, remaining - 1, then)


# ============ отрисовка ============

    def _accent_color(self):
        # Статусы «ok»/«info» красятся темой, как и карточка перевода: раньше
        # «Готово. F6…» и «Продолжаю» были зелёными независимо от темы.
        if self._mode == "status" and self._status_kind == "error":
            return STATUS_ERROR
        return ACCENTS.get(self._accent, ACCENTS["violet"])

    def _truncate_source(self, text, wrap, font_size=None):
        if not text:
            return ""
        if font_size is None:
            font_size = max(11, self._font_size - 5)
        else:
            font_size = max(11, int(font_size))
        chars_per_line = max(20, int(wrap / (font_size * 0.55)))
        limit = chars_per_line * 2
        if len(text) > limit:
            return text[: max(1, limit - 1)].rstrip() + "…"
        return text

    def _draw(self):
        if self.canvas is None:
            return
        self._region_window = None
        if self._position == "region" and self._region is not None:
            region_rect = self._region_tk_rect()
            if region_rect is not None:
                self._draw_region(region_rect)
                return
        canvas = self.canvas
        canvas.delete("all")

        screen_w = self.root.winfo_screenwidth()
        self._card_width = max(160, min(self._width, screen_w - 64))
        width = self._card_width
        wrap = width - 2 * _PAD_X
        accent = self._accent_color()

        # Индикатор-кружочек убран: он всегда был цвета акцента и ничего не
        # сообщал о состоянии (состояние и так видно по тексту карточки).
        header = "ГАДЖЕТ БУДУЩЕГО · v" + __version__
        canvas.create_text(
            _PAD_X, _PAD_Y + 4, text=header, anchor="nw",
            font=("Segoe UI", 10, "bold"), fill=MUTED, tags="text",
        )
        content_top = _PAD_Y + 18

        if self._mode == "status":
            canvas.create_text(
                _PAD_X, content_top, text=self._status_text or "",
                anchor="nw", font=("Segoe UI", self._font_size), fill=TEXT,
                width=wrap, justify="left", tags="text",
            )
        else:
            main_item = canvas.create_text(
                _PAD_X, content_top, text=self._translation or "",
                anchor="nw", font=("Segoe UI", self._font_size), fill=TEXT,
                width=wrap, justify="left", tags="text",
            )
            self.root.update_idletasks()
            bbox = canvas.bbox(main_item)
            main_bottom = bbox[3] if bbox else content_top
            if self._show_source and self._source:
                source_font_size = max(11, self._font_size - 5)
                source_text = "EN: " + self._truncate_source(self._source, wrap)
                canvas.create_text(
                    _PAD_X, main_bottom + 8, text=source_text, anchor="nw",
                    font=("Segoe UI", source_font_size), fill=MUTED,
                    width=wrap, justify="left", tags="text",
                )

        self.root.update_idletasks()
        bbox = canvas.bbox("text")
        content_bottom = bbox[3] if bbox else content_top
        card_height = content_bottom + _PAD_Y

        self._rounded_poly(
            canvas, _SHADOW_OFFSET, _SHADOW_OFFSET, width + _SHADOW_OFFSET,
            card_height + _SHADOW_OFFSET, _CARD_RADIUS,
            fill="#000000", outline="", tags="shadow",
        )
        self._rounded_poly(
            canvas, 0, 0, width, card_height, _CARD_RADIUS,
            fill=CARD, outline=accent, width=2, tags="card",
        )
        canvas.tag_lower("card")
        canvas.tag_lower("shadow")

        canvas.config(width=width + _SHADOW_OFFSET, height=card_height + _SHADOW_OFFSET)
        self._card_height = card_height
        self._last_font_size = self._font_size
        self._apply_geometry()

    @staticmethod
    def _rounded_poly(canvas, x1, y1, x2, y2, radius, **kwargs):
        points = [
            x1 + radius, y1,
            x2 - radius, y1,
            x2, y1 + radius,
            x2, y2 - radius,
            x2 - radius, y2,
            x1 + radius, y2,
            x1, y2 - radius,
            x1, y1 + radius,
        ]
        return canvas.create_polygon(points, smooth=True, splinesteps=28, **kwargs)

    def _region_tk_rect(self):
        """Область перевода в координатах Tk (учитывает DPI-масштаб)."""
        if self.root is None or not self._region:
            return None
        try:
            tk_width = int(self.root.winfo_screenwidth())
            tk_height = int(self.root.winfo_screenheight())
        except Exception:
            return None
        scale = _screen_scale_factors(tk_width, tk_height)
        return _physical_region_to_tk(self._region, scale)

    def _draw_region(self, rect):
        """Рисует перевод «поверх текста новеллы» в области пользователя.

        Окно занимает ровно выбранную область (x, y, w, h), а текст
        автоматически подбирает размер шрифта, чтобы поместиться в неё.
        Это не карточка в углу, а слой перевода на месте оригинального текста.
        """
        if self.canvas is None or self.root is None:
            return
        canvas = self.canvas
        x, y, win_w, win_h = (int(value) for value in rect)
        win_w = max(64, win_w)
        win_h = max(48, win_h)
        card_w = max(48, win_w - _SHADOW_OFFSET)
        card_h = max(32, win_h - _SHADOW_OFFSET)
        wrap = max(40, card_w - 2 * _PAD_X)
        accent = self._accent_color()
        header = "ГАДЖЕТ БУДУЩЕГО · v" + __version__
        content_top = _PAD_Y + 18
        bottom_limit = card_h - _PAD_Y

        # Размер текста задаёт пользователь («Оформление» → «Размер текста»,
        # 11..40 px). В режиме «поверх текста» он не подменяется авторазмером:
        # иначе ползунок не влиял бы на перевод, пока не превысит auto-значение.
        # Если текст не помещается в область, ниже сработает автоуменьшение.
        font_size = max(11, min(40, self._font_size))
        min_font = 11
        show_source = bool(
            self._mode == "translation" and self._show_source and self._source
        )
        translation = self._translation or ""
        status_text = self._status_text or ""

        def _draw_content(with_source):
            canvas.delete("all")
            canvas.create_text(
                _PAD_X, _PAD_Y + 4, text=header, anchor="nw",
                font=("Segoe UI", 10, "bold"), fill=MUTED, tags="text",
            )
            if self._mode == "status":
                canvas.create_text(
                    _PAD_X, content_top, text=status_text, anchor="nw",
                    font=("Segoe UI", font_size), fill=TEXT,
                    width=wrap, justify="left", tags=("text", "content"),
                )
            else:
                main_item = canvas.create_text(
                    _PAD_X, content_top, text=translation, anchor="nw",
                    font=("Segoe UI", font_size), fill=TEXT,
                    width=wrap, justify="left", tags=("text", "content"),
                )
                if with_source:
                    self.root.update_idletasks()
                    bbox = canvas.bbox(main_item)
                    main_bottom = bbox[3] if bbox else content_top
                    source_font_size = max(11, font_size - 5)
                    source_text = "EN: " + self._truncate_source(
                        self._source, wrap, source_font_size
                    )
                    canvas.create_text(
                        _PAD_X, main_bottom + 8, text=source_text, anchor="nw",
                        font=("Segoe UI", source_font_size), fill=MUTED,
                        width=wrap, justify="left", tags=("text", "content"),
                    )
            self.root.update_idletasks()
            bbox = canvas.bbox("content")
            return (bbox[3] if bbox else content_top), bbox

        # Автоподбор: сначала пробуем с оригиналом, затем без него, затем
        # уменьшаем шрифт до 11 px. Так длинный перевод не вылезает за область.
        while True:
            bottom, bbox = _draw_content(show_source)
            if bottom <= bottom_limit:
                break
            if show_source:
                show_source = False
                continue
            if font_size > min_font:
                font_size = max(min_font, font_size - 2)
                continue
            break

        # Вертикально центрируем текст под заголовком, если осталось место.
        bbox = canvas.bbox("content")
        if bbox:
            available = bottom_limit - content_top
            content_h = bbox[3] - bbox[1]
            shift = max(0, (available - content_h) // 2)
            if shift:
                canvas.move("content", 0, shift)

        self._rounded_poly(
            canvas, _SHADOW_OFFSET, _SHADOW_OFFSET,
            card_w + _SHADOW_OFFSET, card_h + _SHADOW_OFFSET,
            _CARD_RADIUS, fill="#000000", outline="", tags="shadow",
        )
        self._rounded_poly(
            canvas, 0, 0, card_w, card_h, _CARD_RADIUS,
            fill=CARD, outline=accent, width=2, tags="card",
        )
        canvas.tag_lower("card")
        canvas.tag_lower("shadow")
        canvas.config(width=win_w, height=win_h)
        self._card_width = card_w
        self._card_height = card_h
        self._last_font_size = font_size
        self._region_window = (x, y, win_w, win_h)
        self._apply_geometry()

    def _apply_geometry(self):
        if self.root is None:
            return
        if self._region_window is not None:
            x, y, width, height = self._region_window
            self.root.geometry(f"{width}x{height}+{x}+{y}")
            self._bounds = (int(x), int(y), int(width), int(height))
            return
        width = self._card_width + _SHADOW_OFFSET
        height = self._card_height + _SHADOW_OFFSET
        x, y = self._compute_position(width, height)
        self.root.geometry(f"{width}x{height}+{x}+{y}")
        self._bounds = (int(x), int(y), int(width), int(height))

    def _compute_position(self, width, height):
        screen_w = self.root.winfo_screenwidth()
        screen_h = self.root.winfo_screenheight()
        margin = 32
        position = self._position
        if position == "top-center":
            x, y = (screen_w - width) // 2, margin
        elif position == "center":
            x, y = (screen_w - width) // 2, (screen_h - height) // 2
        elif position == "top-left":
            x, y = margin, margin
        elif position == "top-right":
            x, y = screen_w - width - margin, margin
        elif position == "bottom-left":
            x, y = margin, screen_h - height - margin
        elif position == "bottom-right":
            x, y = screen_w - width - margin, screen_h - height - margin
        else:
            x, y = (screen_w - width) // 2, screen_h - height - margin
        x = max(0, min(int(x), max(0, screen_w - width)))
        y = max(0, min(int(y), max(0, screen_h - height)))
        return int(x), int(y)


if __name__ == "__main__":
    import json
    import sys
    import time

    overlay = Overlay()
    if not overlay.start():
        print("Оверлей не запустился (нет GUI/Windows).")
        sys.exit(1)
    overlay.show_translation(
        "Hello world! This is a long sample English sentence used to demonstrate the "
        "translation overlay card with an always-on-top, click-through window.",
        "Привет, мир! Это длинный пример русского перевода для демонстрации карточки "
        "оверлея: окно всегда поверх всех окон, не перехватывает фокус и пропускает "
        "клики мышью, а скруглённые углы карточки по-настоящему прозрачны.",
    )
    time.sleep(1.0)
    print(json.dumps(overlay.debug_hwnd_info(), ensure_ascii=False))
    time.sleep(5.0)
    overlay.stop()
    sys.exit(0)
