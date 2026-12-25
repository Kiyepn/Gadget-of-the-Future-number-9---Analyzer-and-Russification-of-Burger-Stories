# brain/hooks/textractor.py
"""Источник текста TextractorCLI для нативных Win32-движков (v1.7.0).

TextractorCLI.exe — консольная часть Textractor: подключается к процессу игры
через ``attach -P<pid>``, читает команды из stdin и печатает строки в stdout
в UTF-16-LE. Формат строки вывода::

    [handle:pid:addr:ctx:ctx2:name:hookcode:dll:function] text

где ``pid`` — шестнадцатеричный, ``hookcode`` — код хука (``fields[6]``),
``name`` — имя процесса, ``dll`` — модуль, ``function`` — функция. Строки без
метаданных (например, служебные сообщения CLI) не теряются: они отдаются как
есть с пустыми полями.

Источник:
  * при ``start()`` проверяет exe, определяет PID (явный ``pid`` или
    ``find_pid_by_exe(process_name)``), запускает CLI с UTF-16-LE pipes,
    отправляет ``attach -P<pid>`` и поднимает daemon-поток чтения;
  * фильтрует строки по PID из метаданных и по ``hook`` (fnmatchcase: ``*``,
    ``?``); пустой ``hook`` — все хуки;
  * складывает ``TextEvent`` в ограниченную очередь (старые вытесняются);
  * при любой ошибке старта пишет warning и возвращает ``False``, не бросая
    исключений; ``stop()`` безопасен при любых ошибках и повторных вызовах.

Только stdlib. Живой TextractorCLI для работы модуля не нужен: он лишь
запускается как внешний процесс, а протокол покрыт тестами на фейках.
"""

from __future__ import annotations

import codecs
import csv
import fnmatch
import logging
import ntpath
import os
import subprocess
import threading
import time
from collections import deque

from .base import (
    ENGINE_TEXTTRACTOR,
    KIND_DIALOGUE,
    SOURCE_TEXTTRACTOR,
    TextEvent,
    TextSource,
)

__all__ = [
    "DEFAULT_ENCODING",
    "MAX_QUEUE_SIZE",
    "MAX_TEXT_CHARS",
    "TextractorSource",
    "find_pid_by_exe",
    "parse_tasklist_csv",
    "parse_textractor_line",
]

#: Кодировка stdin/stdout TextractorCLI.
DEFAULT_ENCODING = "utf-16-le"
#: Разумный предел длины одной реплики (защита от гигантских строк).
MAX_TEXT_CHARS = 16000
#: Сколько реплик держим в очереди до poll(); старые вытесняются.
MAX_QUEUE_SIZE = 64

#: Таймаут tasklist и ожидания потоков при остановке.
_TASKLIST_TIMEOUT = 5.0
_JOIN_TIMEOUT = 2.0
_READ_CHUNK = 4096
_CREATE_NO_WINDOW = 0x08000000


# ============ разбор строки TextractorCLI ============

def parse_textractor_line(line, encoding=DEFAULT_ENCODING, max_chars=MAX_TEXT_CHARS):
    """Разбирает одну строку вывода TextractorCLI.

    Возвращает ``dict`` с ключами ``text``, ``pid`` (int, hex→dec), ``hook``
    (код хука), ``name``, ``dll``, ``function``, ``handle``, ``address``,
    ``context``, ``context2``, ``raw`` — или ``None`` для пустой строки.

    * ``bytes`` декодируются в ``encoding`` (по умолчанию UTF-16-LE);
    * BOM, ``\\x00``, ``\\r``/``\\n`` обрезаются;
    * строки без валидных метаданных не теряются: ``text`` = вся строка,
      остальные поля пустые (``pid=0``);
    * ``text`` ограничивается ``max_chars`` символами.
    """
    if line is None:
        return None
    try:
        if isinstance(line, (bytes, bytearray, memoryview)):
            raw = bytes(line)
            try:
                text = raw.decode(encoding or DEFAULT_ENCODING, errors="replace")
            except LookupError:
                text = raw.decode(DEFAULT_ENCODING, errors="replace")
        else:
            text = str(line)
    except Exception:
        return None

    text = text.replace("\ufeff", "").replace("\x00", "").strip("\r\n")
    if not text.strip():
        return None

    try:
        limit = int(max_chars)
    except (TypeError, ValueError):
        limit = MAX_TEXT_CHARS
    if limit <= 0:
        limit = MAX_TEXT_CHARS

    result = {
        "text": "",
        "pid": 0,
        "hook": "",
        "name": "",
        "dll": "",
        "function": "",
        "handle": "",
        "address": "",
        "context": "",
        "context2": "",
        "raw": text,
    }

    body = text
    if text.startswith("["):
        end = text.find("]")
        if end > 1:
            fields = text[1:end].split(":")
            # handle:pid:addr:ctx:ctx2:name:hookcode:dll:function
            if len(fields) >= 7:
                try:
                    pid = int(fields[1], 16)
                except (TypeError, ValueError):
                    pid = None
                if pid is not None:
                    result.update(
                        handle=fields[0],
                        pid=pid,
                        address=fields[2],
                        context=fields[3],
                        context2=fields[4],
                        name=fields[5],
                        hook=fields[6],
                        dll=fields[7] if len(fields) > 7 else "",
                        function=fields[8] if len(fields) > 8 else "",
                    )
                    body = text[end + 1:]
                    # После ']' Textractor ставит один пробел-разделитель.
                    if body.startswith(" "):
                        body = body[1:]

    if not body.strip():
        return None
    result["text"] = body[:limit]
    return result


# ============ поиск PID через tasklist ============

def _normalize_exe_name(value):
    """Имя exe без кавычек/пути; не строка или пусто → ``""``."""
    if not isinstance(value, str):
        return ""
    text = value.strip().strip('"').strip("'").strip()
    if not text:
        return ""
    text = text.replace("/", "\\")
    name = ntpath.basename(text)
    return name.strip().strip('"').strip("'").strip()


def _with_exe_suffix(name):
    if name and not name.lower().endswith(".exe"):
        return name + ".exe"
    return name


def _escape_tasklist_name(name):
    """Экранирует кавычки в значении фильтра IMAGENAME (argv, не shell)."""
    return name.replace('"', '\\"')


def _decode_tasklist_output(output):
    """bytes/str вывода tasklist → str (локальная кодировка консоли)."""
    if output is None:
        return ""
    if isinstance(output, (bytes, bytearray, memoryview)):
        raw = bytes(output)
        for enc in ("utf-8", "oem", "mbcs", "cp1251", "cp866"):
            try:
                return raw.decode(enc)
            except (LookupError, UnicodeDecodeError):
                continue
        return raw.decode("utf-8", errors="replace")
    return str(output)


def parse_tasklist_csv(output, exe_name=""):
    """PID из вывода ``tasklist /FO CSV /NH`` (первый подходящий) или 0.

    Строки-заголовки/сообщения вида «Информация: ...» и «INFO: No tasks ...»
    пропускаются; сравниваем имя процесса без учёта регистра и пути.
    """
    text = _decode_tasklist_output(output).replace("\ufeff", "")
    expected = _with_exe_suffix(_normalize_exe_name(exe_name))
    expected_key = expected.casefold() if expected else ""
    for row in csv.reader(text.splitlines()):
        if len(row) < 2:
            continue
        pid_text = row[1].strip()
        if not pid_text.isdigit():
            continue
        name = _normalize_exe_name(row[0])
        if not name:
            continue
        if expected_key and name.casefold() != expected_key:
            continue
        try:
            pid = int(pid_text)
        except (TypeError, ValueError):
            continue
        if pid > 0:
            return pid
    return 0


def _default_tasklist_runner(args):
    """Запускает tasklist без shell и возвращает stdout (bytes/str)."""
    kwargs = {"capture_output": True, "timeout": _TASKLIST_TIMEOUT}
    if os.name == "nt":
        kwargs["creationflags"] = _CREATE_NO_WINDOW
    completed = subprocess.run(args, **kwargs)
    return getattr(completed, "stdout", "") or ""


def find_pid_by_exe(exe_name, runner=None, log=None):
    """PID первого процесса с именем ``exe_name`` (без admin) или 0.

    ``runner(args) -> stdout | CompletedProcess`` подменяется в тестах;
    ``args`` — список для ``tasklist /FI "IMAGENAME eq <exe>" /FO CSV /NH``.
    Любая ошибка (нет exe, tasklist недоступен, таймаут) → 0.
    """
    name = _with_exe_suffix(_normalize_exe_name(exe_name))
    if not name:
        return 0
    args = [
        "tasklist",
        "/FI",
        "IMAGENAME eq " + _escape_tasklist_name(name),
        "/FO",
        "CSV",
        "/NH",
    ]
    run = runner if runner is not None else _default_tasklist_runner
    try:
        output = run(args)
        if output is not None and hasattr(output, "stdout"):
            output = output.stdout
    except Exception as exc:
        if log is not None:
            try:
                log.warning("Textractor: tasklist не сработал для «%s»: %s", name, exc)
            except Exception:
                pass
        return 0
    return parse_tasklist_csv(output, name)


# ============ источник текста ============

class TextractorSource(TextSource):
    """TextSource поверх TextractorCLI.

    Параметры:
      * ``exe_path`` — путь к ``TextractorCLI.exe``;
      * ``pid`` — явный PID игры (0 — определить по ``process_name``);
      * ``process_name`` — имя exe игры (например, ``Game.exe``) для поиска
        PID через ``tasklist``; также возвращается в ``target_process``;
      * ``hook`` — маска кода хука (``fnmatchcase``: ``*``, ``?``); пусто — все;
      * ``encoding`` — кодировка pipes (по умолчанию ``utf-16-le``);
      * ``finder`` — подменяемый ``finder(process_name) -> pid`` (вместо
        ``find_pid_by_exe``);
      * ``popen`` — подменяемая фабрика ``subprocess.Popen``;
      * ``runner`` — подменяемый runner для ``find_pid_by_exe``;
      * ``clock`` — функция времени (совместимость с другими источниками);
      * ``log`` — логгер (по умолчанию ``brain.hooks.textractor``);
      * ``extra_args`` — доп. аргументы командной строки CLI;
      * ``queue_size`` — размер очереди (старые события вытесняются);
      * ``max_chars`` — предел длины текста одной реплики.

    Подключение в runtime::

        source = TextractorSource(exe_path, process_name="Game.exe",
                                  hook="HSN-*")
        source.start()            # False + warning, если exe/PID/запуск не удались
        for event in source.poll(0.0): ...
        source.reset()            # пауза/продолжение
        source.stop()             # detach, закрытие pipes, terminate/kill, join
    """

    name = "Textractor"
    source = SOURCE_TEXTTRACTOR
    engine = ENGINE_TEXTTRACTOR

    def __init__(
        self,
        exe_path,
        pid=0,
        process_name="",
        hook="",
        encoding=DEFAULT_ENCODING,
        finder=None,
        popen=None,
        clock=None,
        log=None,
        *,
        runner=None,
        extra_args=(),
        queue_size=MAX_QUEUE_SIZE,
        max_chars=MAX_TEXT_CHARS,
        join_timeout=_JOIN_TIMEOUT,
    ):
        self._exe_path = str(exe_path or "").strip().strip('"').strip()
        try:
            self._configured_pid = max(0, int(pid or 0))
        except (TypeError, ValueError):
            self._configured_pid = 0
        self._process_name = _normalize_exe_name(process_name)
        self._hook = str(hook or "").strip()
        self._finder = finder
        self._popen = popen if popen is not None else subprocess.Popen
        self._runner = runner
        self._clock = clock if clock is not None else time.monotonic
        self._log = log if log is not None else logging.getLogger(__name__)

        try:
            codecs.lookup(encoding)
            self._encoding = encoding
        except (LookupError, TypeError):
            self._encoding = DEFAULT_ENCODING

        try:
            extra = tuple(extra_args or ())
        except TypeError:
            extra = ()
        self._extra_args = extra

        try:
            qsize = int(queue_size)
        except (TypeError, ValueError):
            qsize = MAX_QUEUE_SIZE
        self._queue_size = qsize if qsize > 0 else MAX_QUEUE_SIZE

        try:
            limit = int(max_chars)
        except (TypeError, ValueError):
            limit = MAX_TEXT_CHARS
        self._max_chars = limit if limit > 0 else MAX_TEXT_CHARS

        try:
            self._join_timeout = max(0.0, float(join_timeout))
        except (TypeError, ValueError):
            self._join_timeout = _JOIN_TIMEOUT

        self._lifecycle_lock = threading.RLock()
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._queue = deque()
        self._proc = None
        self._thread = None
        self._stop_event = None
        self._running = False
        self._eof = False
        self._pid = self._configured_pid
        self._attached = False
        self._attached_pid = 0

    # --- свойства ---

    @property
    def running(self):
        """True, пока CLI запущен и его вывод ещё не закончился (EOF)."""
        return self._running and not self._eof

    @property
    def pid(self):
        """Активный/настроенный PID игры (0, если ещё не определён)."""
        return self._pid

    @property
    def target_process(self):
        """Имя exe игры, если задано (для защиты буфера обмена)."""
        return self._process_name

    @property
    def exe_path(self):
        return self._exe_path

    @property
    def hook(self):
        return self._hook

    @property
    def encoding(self):
        return self._encoding

    @property
    def process_name(self):
        return self._process_name

    @property
    def eof(self):
        """True, если CLI закрыл stdout (процесс завершился/упал)."""
        return self._eof

    # --- жизненный цикл ---

    def start(self):
        """Запускает TextractorCLI и подключается к игре. True при успехе."""
        with self._lifecycle_lock:
            if self._running:
                if not self._eof:
                    return True
                # Прошлый процесс завершился сам — прибираем и стартуем заново.
                self.stop()

            if not self._exe_path or not os.path.isfile(self._exe_path):
                self._warn(
                    "Textractor: не найден TextractorCLI.exe (%r) — источник не запущен.",
                    self._exe_path,
                )
                return False

            pid = self._resolve_pid()
            if not pid:
                self._warn(
                    "Textractor: не удалось определить PID процесса «%s» — "
                    "источник не запущен.",
                    self._process_name or "?",
                )
                return False

            with self._cond:
                self._queue.clear()
                self._eof = False
            self._attached = False
            self._attached_pid = 0
            self._stop_event = threading.Event()

            try:
                proc = self._popen(self._build_command(), **self._popen_kwargs())
            except Exception as exc:
                self._warn(
                    "Textractor: не удалось запустить TextractorCLI — %s", exc
                )
                return False

            if proc is None:
                self._warn("Textractor: Popen вернул None — источник не запущен.")
                return False

            stdin = getattr(proc, "stdin", None)
            stdout = getattr(proc, "stdout", None)
            if stdin is None or stdout is None:
                self._warn(
                    "Textractor: у процесса нет stdin/stdout — источник не запущен."
                )
                self._shutdown_process(proc)
                return False

            try:
                self._send_command(proc, "attach -P%d" % pid)
            except Exception as exc:
                self._warn(
                    "Textractor: не удалось отправить attach -P%s — %s", pid, exc
                )
                self._shutdown_process(proc)
                return False

            self._proc = proc
            self._pid = pid
            self._attached = True
            self._attached_pid = pid
            self._running = True
            thread = threading.Thread(
                target=self._reader_loop,
                args=(stdout, self._stop_event),
                name="TextractorSource-reader",
                daemon=True,
            )
            self._thread = thread
            try:
                thread.start()
            except Exception as exc:
                self._warn("Textractor: не удалось запустить поток чтения — %s", exc)
                self._running = False
                self._proc = None
                self._thread = None
                self._shutdown_process(proc, pid=pid, attached=True)
                self._attached = False
                self._attached_pid = 0
                return False

            self._info(
                "Textractor: подключён к PID %s (%s), хук: %s.",
                pid,
                self._process_name or self._exe_path,
                self._hook or "любой",
            )
            return True

    def stop(self):
        """Отключается от игры и останавливает CLI. Безопасен при повторах."""
        with self._lifecycle_lock:
            proc = self._proc
            thread = self._thread
            stop_event = self._stop_event
            pid = self._attached_pid
            attached = self._attached

            self._running = False
            self._proc = None
            self._thread = None
            self._stop_event = None
            self._attached = False
            self._attached_pid = 0
            self._eof = False
            if stop_event is not None:
                stop_event.set()

            with self._cond:
                self._queue.clear()
                self._cond.notify_all()

            if proc is not None:
                if attached and pid and getattr(proc, "stdin", None) is not None:
                    try:
                        self._send_command(proc, "detach -P%d" % pid)
                    except Exception:
                        pass
                self._shutdown_process(proc)
                # Закрываем stdout, чтобы reader гарантированно проснулся.
                try:
                    proc.stdout.close()
                except Exception:
                    pass

        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=self._join_timeout)
            if thread.is_alive() and proc is not None:
                try:
                    proc.kill()
                except Exception:
                    pass
                try:
                    proc.stdout.close()
                except Exception:
                    pass
                thread.join(timeout=self._join_timeout)

    def reset(self):
        """Забывает накопленные, но ещё не забранные события."""
        with self._cond:
            self._queue.clear()

    # --- опрос ---

    def poll(self, timeout=0.0):
        """Возвращает новые TextEvent; при пустой очереди ждёт до ``timeout``."""
        try:
            wait = float(timeout)
        except (TypeError, ValueError):
            wait = 0.0
        if wait < 0.0:
            wait = 0.0

        events = []
        with self._cond:
            if wait > 0.0 and not self._queue and self._running and not self._eof:
                deadline = time.monotonic() + wait
                while (
                    not self._queue
                    and self._running
                    and not self._eof
                ):
                    remaining = deadline - time.monotonic()
                    if remaining <= 0.0:
                        break
                    self._cond.wait(remaining)
            while self._queue:
                events.append(self._queue.popleft())
        return events

    # --- внутреннее: запуск/остановка ---

    def _build_command(self):
        return [self._exe_path, *self._extra_args]

    def _popen_kwargs(self):
        kwargs = {
            "stdin": subprocess.PIPE,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.DEVNULL,
            "bufsize": 0,
        }
        if os.name == "nt":
            kwargs["creationflags"] = _CREATE_NO_WINDOW
        return kwargs

    def _resolve_pid(self):
        """Явный pid или поиск по имени процесса; 0 при неудаче."""
        if self._configured_pid > 0:
            return self._configured_pid
        if not self._process_name:
            return 0
        try:
            if self._finder is not None:
                pid = int(self._finder(self._process_name) or 0)
            else:
                pid = find_pid_by_exe(
                    self._process_name, runner=self._runner, log=self._log
                )
        except Exception as exc:
            self._warn(
                "Textractor: ошибка поиска PID процесса «%s»: %s",
                self._process_name,
                exc,
            )
            return 0
        try:
            pid = int(pid)
        except (TypeError, ValueError):
            return 0
        return pid if pid > 0 else 0

    def _send_command(self, proc, command):
        """Пишет одну команду CLI в UTF-16-LE + ``\\n`` и сбрасывает буфер."""
        stdin = proc.stdin
        data = (command + "\n").encode(self._encoding)
        try:
            stdin.write(data)
        except TypeError:
            # Текстовый фейк/поток: отдаём строку как есть.
            stdin.write(command + "\n")
        flush = getattr(stdin, "flush", None)
        if callable(flush):
            flush()

    def _shutdown_process(self, proc, pid=0, attached=False):
        """Мягко завершает процесс: (detach) → закрыть stdin → terminate."""
        if proc is None:
            return
        if attached and pid and getattr(proc, "stdin", None) is not None:
            try:
                self._send_command(proc, "detach -P%d" % pid)
            except Exception:
                pass
        stdin = getattr(proc, "stdin", None)
        if stdin is not None:
            try:
                stdin.close()
            except Exception:
                pass
        try:
            proc.terminate()
        except Exception:
            pass

    # --- внутреннее: чтение вывода ---

    def _reader_loop(self, stdout, stop_event):
        try:
            for raw_line in self._iter_lines(stdout, stop_event):
                if stop_event.is_set():
                    break
                self._handle_raw_line(raw_line)
        except Exception as exc:
            if not stop_event.is_set():
                self._warn("Textractor: ошибка чтения вывода — %s", exc)
        finally:
            if not stop_event.is_set():
                self._eof = True
                self._info("Textractor: CLI закрыл вывод (EOF) — чтение остановлено.")
            with self._cond:
                self._cond.notify_all()

    def _iter_lines(self, stream, stop_event):
        """Отдаёт строки вывода: чанковое декодирование или итератор-фейк."""
        read = getattr(stream, "read1", None) or getattr(stream, "read", None)
        if callable(read):
            decoder = codecs.getincrementaldecoder(self._encoding)(errors="replace")
            buffer = ""
            while not stop_event.is_set():
                chunk = read(_READ_CHUNK)
                if not chunk:
                    break
                if isinstance(chunk, (bytes, bytearray, memoryview)):
                    buffer += decoder.decode(bytes(chunk))
                else:
                    buffer += str(chunk)
                while True:
                    index = buffer.find("\n")
                    if index < 0:
                        break
                    line, buffer = buffer[:index], buffer[index + 1:]
                    yield line
            if not stop_event.is_set():
                buffer += decoder.decode(b"", final=True)
                if buffer:
                    yield buffer
            return

        for raw_line in stream:
            if stop_event.is_set():
                break
            if isinstance(raw_line, (bytes, bytearray, memoryview)):
                yield bytes(raw_line).decode(self._encoding, errors="replace")
            else:
                yield str(raw_line)

    def _handle_raw_line(self, raw_line):
        parsed = parse_textractor_line(
            raw_line, encoding=self._encoding, max_chars=self._max_chars
        )
        if parsed is None:
            return
        if not self._accepts(parsed):
            return
        event = TextEvent(
            text=parsed["text"],
            speaker="",
            source=SOURCE_TEXTTRACTOR,
            raw=parsed["raw"],
            kind=KIND_DIALOGUE,
            engine=self.engine,
            meta={
                "hook": parsed["hook"],
                "name": parsed["name"],
                "dll": parsed["dll"],
                "function": parsed["function"],
                "pid": parsed["pid"],
            },
        )
        with self._cond:
            # stop() выставляет _running=False до очистки очереди под этим же
            # lock — событие, пришедшее уже после остановки, не попадёт в poll().
            if (
                not self._running
                or self._stop_event is None
                or self._stop_event.is_set()
            ):
                return
            if len(self._queue) >= self._queue_size:
                self._queue.popleft()
            self._queue.append(event)
            self._cond.notify()

    def _accepts(self, parsed):
        """Проверяет PID (если он известен в метаданных) и маску хука."""
        pid = parsed.get("pid") or 0
        if pid and self._pid and pid != self._pid:
            return False
        pattern = self._hook
        if not pattern:
            return True
        hook = parsed.get("hook") or ""
        if not hook:
            return False
        try:
            return fnmatch.fnmatchcase(hook, pattern)
        except Exception:
            return False

    # --- журнал/описание ---

    def _warn(self, message, *args):
        try:
            self._log.warning(message, *args)
        except Exception:
            pass

    def _info(self, message, *args):
        try:
            self._log.info(message, *args)
        except Exception:
            pass

    def describe(self):
        target = self._process_name or (f"PID {self._pid}" if self._pid else "игра не выбрана")
        hook = self._hook or "любой"
        return f"{self.name}: {target}, хук {hook}"
