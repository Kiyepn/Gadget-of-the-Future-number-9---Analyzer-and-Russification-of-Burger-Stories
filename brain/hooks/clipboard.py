# brain/hooks/clipboard.py
"""Захват текста из буфера обмена с защитой от посторонних данных (v1.7.0).

Зачем: Ren'Py в режиме self-voicing (Shift+C, «clipboard voicing») и обычный
Ctrl+C в игре кладут текущую реплику в буфер обмена. Это самый простой способ
получить текст без мода, но буфер общий для всех приложений: пользователь
может скопировать что угодно — ссылку, код, письмо, текст из браузера.
Поэтому источник:

  * включается только явно (создаётся и запускается, когда в настройках
    включён ``hook_clipboard_enabled``; сам по себе ничего не читает);
  * при старте запоминает номер последовательности буфера и никогда не отдаёт
    то, что лежало в буфере до включения;
  * при заданном ``target_process`` отдаёт текст, если владелец буфера или
    активное окно — процесс игры, а также если текст положил процесс-хукер
    (Textractor/TextractorCLI — см. ``CAPTURE_HELPER_PROCESSES``), даже когда
    фокус не на игре; короткое
    «окно доверия» покрывает медленный опрос и неизвестного владельца;
  * если ``target_process`` сам является процессом-хукером (Textractor.exe /
    TextractorCLI.exe), текст принимается, когда владелец буфера — хукер или
    неизвестен (``""``), даже если активное окно — игра; чужой не-helper
    владелец отклоняется;
  * без ``target_process`` принимает текст от любых процессов, кроме наших
    собственных (лаунчер, переводчик, оверлей), — а ссылки/код/кириллицу
    дополнительно отсекает CleaningPipeline;
  * читает каждый номер последовательности не более одного раза (в том числе
    если в буфере картинка или текст не прошёл проверку процесса).

Текст отдаётся «сырым»: нормализацию, фильтры, склейку и дедупликацию делает
CleaningPipeline (brain/hooks/cleaning.py). Модуль использует только stdlib
(ctypes); на не-Windows Win32-ридер просто ничего не читает и не падает.
"""

from __future__ import annotations

import ctypes
import logging
import ntpath
import os
import sys
import time
from ctypes import wintypes

from .base import SOURCE_CLIPBOARD, TextEvent, TextSource

log = logging.getLogger(__name__)

CF_TEXT = 1
CF_UNICODETEXT = 13

#: Процессы-хукеры, которые кладут в буфер переведённый/захваченный текст игры.
#: Им доверяем при заданном target_process (игре), даже если фокус не на игре.
#: Сравнение идёт по ``process_key`` (регистр и .exe не важны).
CAPTURE_HELPER_PROCESSES = (
    "Textractor.exe",
    "TextractorCLI.exe",
    # 1.8.0: интеграция с LunaTranslator перенесена в 1.8.0 и отключена в
    # 1.7.0. Раскомментировать вместе с тестами и подсказками в 1.8.0.
    # "LunaTranslator.exe",
    # "LunaTranslator_admin.exe",
    # "LunaTranslator_debug.exe",
)

_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
#: Сколько раз пробуем открыть буфер, если его держит другой процесс.
_OPEN_CLIPBOARD_RETRIES = 5
_OPEN_CLIPBOARD_RETRY_DELAY = 0.01
#: Максимальная длина пути к exe (Windows допускает длинные пути до 32767).
_PROCESS_NAME_BUFFER = 32768
#: Не чаще раза в столько секунд пишем в журнал об отклонённом тексте.
_REJECT_LOG_INTERVAL = 5.0
#: Не чаще раза в столько секунд пишем в журнал об ошибке чтения буфера.
_ERROR_LOG_INTERVAL = 10.0


# ============ имена процессов ============

def clean_process_name(value):
    """Имя exe для журнала и сравнения: без кавычек, пробелов и пути.

    ``"C:\\Games\\AQUA\\AQUA.exe"`` → ``AQUA.exe``; ``"AQUA"`` → ``AQUA``.
    Не строка или пустое значение → ``""``.
    """
    if not isinstance(value, str):
        return ""
    text = value.strip().strip('"').strip("'").strip()
    if not text:
        return ""
    # Пути Windows могут прийти и с прямыми, и с обратными слешами.
    text = text.replace("/", "\\")
    name = ntpath.basename(text)
    return name.strip().strip('"').strip("'").strip()


def process_key(value):
    """Ключ сравнения процессов: «AQUA» и «aqua.exe» дают один и тот же ключ."""
    name = clean_process_name(value).casefold()
    # Расширение .exe у цели и у процесса может быть указано по-разному;
    # остальные расширения (pythonw, renpy и т.п.) не трогаем.
    if name.endswith(".exe"):
        name = name[:-4]
    return name


def _process_label(value):
    """Имя процесса для сообщения в журнале («AQUA.exe» или «неизвестен»)."""
    name = clean_process_name(value)
    return f"«{name}»" if name else "неизвестен"


def _default_own_processes():
    """Свои процессы по умолчанию: наш exe и собранный GadgetOfTheFuture.exe.

    В dev-режиме наш exe — это ``sys.executable`` (``python.exe`` или
    ``pythonw.exe``), в собранном виде — ``GadgetOfTheFuture.exe``. Оба
    варианта исключаем, чтобы не переводить текст, скопированный самим
    приложением.
    """
    names = {"GadgetOfTheFuture.exe"}
    try:
        exe = os.path.basename(sys.executable or "")
    except Exception:
        exe = ""
    if exe:
        names.add(exe)
    return sorted(names)


# ============ чтение буфера обмена ============

class ClipboardReader:
    """Интерфейс чтения буфера обмена (в тестах подменяется фейком)."""

    def sequence(self):
        """Номер последовательности буфера: меняется при каждом изменении."""
        raise NotImplementedError

    def read_text(self):
        """Текст из буфера (CF_UNICODETEXT/CF_TEXT) или None, если текста нет."""
        raise NotImplementedError

    def owner_process(self):
        """Имя exe процесса-владельца буфера или ``""``, если он неизвестен."""
        raise NotImplementedError

    def foreground_process(self):
        """Имя exe процесса активного окна или ``""``, если он неизвестен."""
        raise NotImplementedError


class Win32ClipboardReader(ClipboardReader):
    """Чтение буфера обмена через Win32 API (ctypes, без pywin32).

    Буфер только читается: OpenClipboard / GetClipboardData / CloseClipboard,
    без EmptyClipboard и SetClipboardData. Все методы безопасны: при любой
    ошибке (буфер занят другим процессом, нет доступа, не-Windows) возвращают
    0 / None / ``""`` и не бросают исключений.
    """

    def __init__(self):
        self._user32 = None
        self._kernel32 = None
        self._bind()

    # --- привязка Win32-функций ---

    def _bind(self):
        """Загружает user32/kernel32 и задаёт типы аргументов (важно для 64 бит)."""
        if os.name != "nt":
            return
        try:
            user32 = ctypes.WinDLL("user32", use_last_error=True)
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        except Exception:
            return
        try:
            user32.GetClipboardSequenceNumber.restype = wintypes.DWORD
            user32.GetClipboardSequenceNumber.argtypes = []
            user32.OpenClipboard.restype = wintypes.BOOL
            user32.OpenClipboard.argtypes = [wintypes.HWND]
            user32.CloseClipboard.restype = wintypes.BOOL
            user32.CloseClipboard.argtypes = []
            user32.GetClipboardData.restype = wintypes.HANDLE
            user32.GetClipboardData.argtypes = [wintypes.UINT]
            user32.GetClipboardOwner.restype = wintypes.HWND
            user32.GetClipboardOwner.argtypes = []
            user32.GetForegroundWindow.restype = wintypes.HWND
            user32.GetForegroundWindow.argtypes = []
            user32.GetWindowThreadProcessId.restype = wintypes.DWORD
            user32.GetWindowThreadProcessId.argtypes = [
                wintypes.HWND, ctypes.POINTER(wintypes.DWORD),
            ]

            kernel32.GlobalLock.restype = ctypes.c_void_p
            kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
            kernel32.GlobalUnlock.restype = wintypes.BOOL
            kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
            kernel32.OpenProcess.restype = wintypes.HANDLE
            kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
            kernel32.QueryFullProcessImageNameW.argtypes = [
                wintypes.HANDLE,
                wintypes.DWORD,
                wintypes.LPWSTR,
                ctypes.POINTER(wintypes.DWORD),
            ]
            kernel32.CloseHandle.restype = wintypes.BOOL
            kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        except Exception:
            return
        self._user32 = user32
        self._kernel32 = kernel32

    # --- номер последовательности ---

    def sequence(self):
        """Номер последовательности буфера; 0 — нет доступа/не-Windows/ошибка."""
        user32 = self._user32
        if user32 is None:
            return 0
        try:
            return int(user32.GetClipboardSequenceNumber())
        except Exception:
            return 0

    # --- текст ---

    def read_text(self):
        """Текст из буфера или None (картинка, пусто, буфер занят, ошибка)."""
        user32 = self._user32
        kernel32 = self._kernel32
        if user32 is None or kernel32 is None:
            return None
        opened = False
        try:
            # Буфер может быть занят другим процессом — коротко повторяем.
            for attempt in range(_OPEN_CLIPBOARD_RETRIES):
                if user32.OpenClipboard(None):
                    opened = True
                    break
                if attempt + 1 < _OPEN_CLIPBOARD_RETRIES:
                    time.sleep(_OPEN_CLIPBOARD_RETRY_DELAY)
            if not opened:
                return None
            text = self._read_unicode_text(user32, kernel32)
            if text:
                return text
            # Старые/консольные приложения кладут только CF_TEXT (ANSI).
            return self._read_ansi_text(user32, kernel32)
        except Exception:
            return None
        finally:
            if opened:
                try:
                    user32.CloseClipboard()
                except Exception:
                    pass

    @staticmethod
    def _read_unicode_text(user32, kernel32):
        """CF_UNICODETEXT → str (или None, если формата нет/не удалось)."""
        handle = user32.GetClipboardData(CF_UNICODETEXT)
        if not handle:
            return None
        pointer = kernel32.GlobalLock(handle)
        if not pointer:
            return None
        try:
            return ctypes.wstring_at(pointer)
        finally:
            try:
                kernel32.GlobalUnlock(handle)
            except Exception:
                pass

    @staticmethod
    def _read_ansi_text(user32, kernel32):
        """CF_TEXT → str через 'mbcs' (или None, если формата нет)."""
        handle = user32.GetClipboardData(CF_TEXT)
        if not handle:
            return None
        pointer = kernel32.GlobalLock(handle)
        if not pointer:
            return None
        try:
            raw = ctypes.string_at(pointer)
        finally:
            try:
                kernel32.GlobalUnlock(handle)
            except Exception:
                pass
        if not raw:
            return None
        try:
            return raw.decode("mbcs", errors="replace")
        except Exception:
            return raw.decode("cp1252", errors="replace")

    # --- процессы ---

    def owner_process(self):
        """Имя exe владельца буфера или ``""`` (буфер без владельца/ошибка)."""
        user32 = self._user32
        if user32 is None:
            return ""
        try:
            hwnd = user32.GetClipboardOwner()
        except Exception:
            return ""
        return self._process_name_for_window(hwnd)

    def foreground_process(self):
        """Имя exe активного окна или ``""`` (не удалось определить)."""
        user32 = self._user32
        if user32 is None:
            return ""
        try:
            hwnd = user32.GetForegroundWindow()
        except Exception:
            return ""
        return self._process_name_for_window(hwnd)

    def _process_name_for_window(self, hwnd):
        """HWND → имя exe процесса (только basename) или ``""``."""
        user32 = self._user32
        kernel32 = self._kernel32
        if not hwnd or user32 is None or kernel32 is None:
            return ""
        process_id = wintypes.DWORD(0)
        try:
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(process_id))
        except Exception:
            return ""
        if not process_id.value:
            return ""
        handle = None
        try:
            handle = kernel32.OpenProcess(
                _PROCESS_QUERY_LIMITED_INFORMATION, False, process_id.value
            )
            if not handle:
                # Процесс закрылся или запущен с большими правами, чем мы.
                return ""
            size = wintypes.DWORD(_PROCESS_NAME_BUFFER)
            buffer = ctypes.create_unicode_buffer(_PROCESS_NAME_BUFFER)
            if not kernel32.QueryFullProcessImageNameW(
                handle, 0, buffer, ctypes.byref(size)
            ):
                return ""
            return ntpath.basename(buffer.value)
        except Exception:
            return ""
        finally:
            if handle:
                try:
                    kernel32.CloseHandle(handle)
                except Exception:
                    pass


# ============ источник текста ============

class ClipboardSource(TextSource):
    """Источник текста из буфера обмена (Ren'Py Shift+C / Ctrl+C в игре).

    Включается только явным ``start()``: запоминает текущий номер
    последовательности буфера, поэтому старое содержимое не переводится.
    Каждый новый номер последовательности читается ровно один раз; событие
    ``TextEvent`` отдаётся без нормализации — её делает CleaningPipeline.

    Защита от посторонних данных:

      * ``target_process`` задан — принимаем, только если владелец буфера или
        активное окно совпадает с целью (с учётом ``grace_seconds``), либо
        владелец/активное окно — процесс-хукер из
        ``CAPTURE_HELPER_PROCESSES`` (Textractor); свои
        процессы отклоняются всегда;
      * ``target_process`` сам является процессом-хукером — принимаем, если
        владелец буфера — хукер или неизвестен (``""``), даже когда активное
        окно — игра; чужой не-helper владелец отклоняется;
      * ``target_process`` пуст — принимаем всё, кроме процессов из
        ``own_processes`` (по умолчанию наш exe и GadgetOfTheFuture.exe).

    ``poll()`` и ``reset()`` рассчитаны на вызов из одного потока цикла
    захвата (менеджер вызывает их последовательно).
    """

    name = "Буфер обмена"
    source = SOURCE_CLIPBOARD

    def __init__(
        self,
        reader=None,
        target_process="",
        own_processes=None,
        clock=None,
        grace_seconds=2.0,
        log=None,
    ):
        self._reader = reader if reader is not None else Win32ClipboardReader()
        self._clock = clock if clock is not None else time.monotonic
        self._log = log if log is not None else logging.getLogger(__name__)

        self._target_process = clean_process_name(target_process)
        self._target_key = process_key(self._target_process)
        self._helper_keys = frozenset(
            process_key(name) for name in CAPTURE_HELPER_PROCESSES
        )

        # --- свои процессы (только для режима без цели) ---
        if own_processes is None:
            raw_own = _default_own_processes()
        elif isinstance(own_processes, str):
            raw_own = [own_processes]
        else:
            try:
                raw_own = list(own_processes)
            except TypeError:
                raw_own = []
        # Цель никогда не считаем «своим» процессом: если игра и переводчик
        # запущены одним exe (например, python.exe в dev-режиме), защита не
        # должна отсекать саму игру. Одинаковые по ключу имена не дублируем.
        own_names = []
        own_keys = set()
        for item in raw_own:
            name = clean_process_name(item)
            key = process_key(name)
            if name and key and key != self._target_key and key not in own_keys:
                own_names.append(name)
                own_keys.add(key)
        self._own_processes = tuple(own_names)
        self._own_keys = frozenset(own_keys)

        try:
            self._grace_seconds = max(0.0, float(grace_seconds))
        except (TypeError, ValueError):
            self._grace_seconds = 2.0

        self._running = False
        self._last_sequence = None
        self._target_seen_at = None
        self._last_reject_log_at = None
        self._last_error_log_at = None

    # --- свойства ---

    @property
    def running(self):
        return self._running

    @property
    def target_process(self):
        """Настроенная цель защиты (имя exe) или ``""``; только чтение."""
        return self._target_process

    @property
    def own_processes(self):
        """Свои процессы, которые игнорируются в режиме без цели."""
        return self._own_processes

    @property
    def grace_seconds(self):
        """Окно доверия после того, как целевой процесс был активен."""
        return self._grace_seconds

    # --- жизненный цикл ---

    def start(self):
        """Включает захват и запоминает текущий номер последовательности.

        Текст, лежавший в буфере до запуска, не отдаётся: первое событие
        появится только после изменения номера последовательности.
        Возвращает True при успехе; False — если номер прочитать не удалось
        (источник остаётся выключенным).
        """
        if self._running:
            return True
        try:
            sequence = int(self._reader.sequence())
        except Exception as exc:
            self._log.warning("Буфер обмена: не удалось запустить захват — %s", exc)
            self._running = False
            return False
        self._last_sequence = sequence
        self._target_seen_at = None
        self._last_reject_log_at = None
        self._last_error_log_at = None
        self._running = True
        self._log.info("Буфер обмена: захват включён — %s.", self._mode_description())
        if self._target_process:
            self._log.info(
                "Буфер обмена: в Ren'Py нажми Shift+C в игре один раз "
                "(Clipboard voicing enabled) — иначе игра не копирует реплики. "
                "Ren'Py-хук работает и без буфера."
            )
        if sequence == 0:
            self._log.warning(
                "Буфер обмена: номер последовательности равен 0 — возможно, "
                "нет доступа к буферу; захват может не получать текст."
            )
        # Если игра уже в фокусе на момент включения, запоминаем это для окна
        # доверия: вдруг первое копирование случится чуть позже, а фокус уже
        # успеет смениться.
        if self._target_key:
            self._remember_target_foreground()
        return True

    def stop(self):
        """Выключает захват; после stop() poll() ничего не читает."""
        if self._running:
            self._log.info("Буфер обмена: захват остановлен.")
        self._running = False
        self._last_sequence = None
        self._target_seen_at = None

    def reset(self):
        """Забывает состояние и запоминает текущий номер последовательности.

        Вызывается на паузе и при продолжении: текст, скопированный, пока
        захват был на паузе, не должен переводиться после возврата. Если
        номер последовательности сейчас недоступен, следующий poll() только
        запомнит его, ничего не отдавая.
        """
        self._target_seen_at = None
        sequence = self._read_sequence()
        # 0 у Win32-ридера означает «номер недоступен»: не используем его как
        # затравку, иначе текст, скопированный на паузе, мог бы уйти в перевод.
        self._last_sequence = sequence if sequence else None

    # --- опрос ---

    def poll(self, timeout=0.0):
        """Возвращает список из одного нового TextEvent или пустой список.

        ``timeout`` не используется: чтение буфера неблокирующее (только
        короткие повторы OpenClipboard). Исключения ридера ловятся и пишутся
        в журнал с ограничением частоты — наружу не выходят.

        Текст из одних пробелов/переводов строк считается отсутствием текста;
        сам текст не нормализуется и отдаётся как есть.
        """
        if not self._running:
            return []
        sequence = self._read_sequence()
        if sequence is None:
            return []
        # У Win32-ридера 0 означает «номер недоступен». Если до этого номер
        # был известен, не принимаем 0 за новое состояние буфера.
        if sequence == 0 and self._last_sequence not in (None, 0):
            self._log_error(
                "номер последовательности буфера недоступен",
                "GetClipboardSequenceNumber вернул 0",
            )
            return []
        if self._last_sequence is None:
            # После сбоя reset()/старта первое успешное чтение только
            # запоминаем: старое содержимое буфера не переводим.
            self._last_sequence = sequence
            return []
        if sequence == self._last_sequence:
            # Пока номер не менялся, лишь следим, что игра была активна:
            # это нужно для окна доверия при медленном опросе.
            if self._target_key:
                self._remember_target_foreground()
            return []

        # Запоминаем номер до чтения: один номер — максимум одно чтение,
        # даже если в буфере картинка или процесс не прошёл проверку.
        self._last_sequence = sequence

        raw = self._read_text()
        if raw is None or not raw.strip():
            return []

        now = float(self._clock())
        owner = self._process_name("owner_process", "владелец буфера")
        foreground = self._process_name("foreground_process", "активное окно")
        if not self._accept_processes(owner, foreground, now):
            return []

        self._log.debug(
            "Буфер обмена: принят текст (%d симв.) — владелец %s, активное окно %s.",
            len(raw),
            _process_label(owner),
            _process_label(foreground),
        )
        return [
            TextEvent(
                text=raw,
                speaker="",
                source=SOURCE_CLIPBOARD,
                raw=raw,
            )
        ]

    # --- проверка процессов ---

    def _accept_processes(self, owner, foreground, now):
        """True, если текст можно переводить (владелец/активное окно подходят)."""
        owner_key = process_key(owner)
        foreground_key = process_key(foreground)
        target = self._target_key
        helper = self._helper_keys
        own = self._own_keys
        target_is_helper = target in helper

        if target:
            if target_is_helper:
                # Цель — сам хукер (Textractor.exe/TextractorCLI.exe): решает
                # владелец буфера. Свой процесс не принимаем никогда.
                if owner_key in own or foreground_key in own:
                    self._log_own_rejected(owner, foreground, now)
                    return False
                if owner_key in helper or not owner_key:
                    return True
                self._log_foreign_rejected(owner, foreground, now)
                return False

            # Активное окно — цель: запоминаем момент для окна доверия.
            if foreground_key == target:
                self._target_seen_at = now
            if owner_key == target or foreground_key == target:
                return True
            # Свои процессы не принимаем даже в окне доверия: иначе Ctrl+C в
            # лаунчере/переводчике сразу после игры ушёл бы в перевод.
            if owner_key in own or foreground_key in own:
                self._log_own_rejected(owner, foreground, now)
                return False
            # Textractor/TextractorCLI — штатные хукеры: они
            # кладут в буфер текст игры, даже если фокус остался на них.
            if owner_key in helper or foreground_key in helper:
                return True
            # Владелец неизвестен или опрос опоздал: игра была активна
            # совсем недавно — доверяем в пределах grace_seconds.
            seen_at = self._target_seen_at
            if seen_at is not None and 0.0 <= (now - seen_at) <= self._grace_seconds:
                return True
            self._log_foreign_rejected(owner, foreground, now)
            return False

        # Цель не задана: пропускаем только свои процессы, остальное отсеют
        # фильтры CleaningPipeline (ссылки, код, кириллица, подписи UI).
        if owner_key in own or foreground_key in own:
            self._log_own_rejected(owner, foreground, now)
            return False
        return True

    def _remember_target_foreground(self):
        """Запоминает, что целевой процесс был активен (для окна доверия)."""
        foreground = self._process_name("foreground_process", "активное окно")
        if process_key(foreground) == self._target_key:
            self._target_seen_at = float(self._clock())

    # --- чтение с защитой от сбоев ---

    def _read_sequence(self):
        try:
            return int(self._reader.sequence())
        except Exception as exc:
            self._log_error("не удалось получить номер последовательности буфера", exc)
            return None

    def _read_text(self):
        try:
            value = self._reader.read_text()
        except Exception as exc:
            self._log_error("не удалось прочитать текст из буфера", exc)
            return None
        if value is None:
            return None
        if isinstance(value, str):
            return value
        try:
            return str(value)
        except Exception:
            return None

    def _process_name(self, attribute, what):
        """Безопасно читает имя процесса у ридера; при сбое — ``""``.

        ``attribute`` — имя метода ридера (``owner_process`` /
        ``foreground_process``); и обращение к нему, и вызов обёрнуты в try,
        чтобы сбойный ридер не мог уронить poll().
        """
        try:
            value = getattr(self._reader, attribute)()
        except Exception as exc:
            self._log_error(f"не удалось определить процесс ({what})", exc)
            return ""
        return clean_process_name(value)

    # --- журнал ---

    def _log_error(self, message, detail):
        """Пишем ошибку ридера не чаще раза в _ERROR_LOG_INTERVAL секунд."""
        now = float(self._clock())
        last = self._last_error_log_at
        if last is not None and 0.0 <= (now - last) < _ERROR_LOG_INTERVAL:
            return
        self._last_error_log_at = now
        self._log.warning("Буфер обмена: %s: %s", message, detail)

    def _reject_log_allowed(self, now):
        """True, если об отклонении можно написать (не чаще раза в 5 секунд)."""
        last = self._last_reject_log_at
        if last is not None and (now - last) < _REJECT_LOG_INTERVAL:
            return False
        self._last_reject_log_at = now
        return True

    def _log_own_rejected(self, owner, foreground, now):
        if not self._reject_log_allowed(now):
            return
        hit = owner if process_key(owner) in self._own_keys else foreground
        self._log.info(
            "Буфер обмена: посторонний процесс — наш %s "
            "(владелец %s, активное окно %s) — пропускаю.",
            _process_label(hit),
            _process_label(owner),
            _process_label(foreground),
        )

    def _log_foreign_rejected(self, owner, foreground, now):
        if not self._reject_log_allowed(now):
            return
        self._log.info(
            "Буфер обмена: посторонний процесс (владелец %s, активное окно %s) — "
            "пропускаю; жду %s.",
            _process_label(owner),
            _process_label(foreground),
            _process_label(self._target_process),
        )

    # --- описание ---

    def _mode_description(self):
        if self._target_process:
            if self._target_key in self._helper_keys:
                return (
                    f"из «{self._target_process}» (владелец — хукер или неизвестен; "
                    f"окно доверия {self._grace_seconds:g} с)"
                )
            return (
                f"только из «{self._target_process}» (владелец буфера или активное "
                f"окно, а также Textractor; "
                f"окно доверия {self._grace_seconds:g} с)"
            )
        own = ", ".join(self._own_processes) if self._own_processes else "список пуст"
        return f"любое приложение, кроме своих процессов ({own})"

    def describe(self):
        if self._target_process:
            if self._target_key in self._helper_keys:
                return (
                    f"{self.name}: из «{self._target_process}» "
                    f"(владелец — хукер или неизвестен)"
                )
            return (
                f"{self.name}: только из «{self._target_process}» "
                f"(или Textractor; окно доверия {self._grace_seconds:g} с)"
            )
        own = ", ".join(self._own_processes) if self._own_processes else "—"
        return f"{self.name}: все приложения, кроме своих ({own})"
