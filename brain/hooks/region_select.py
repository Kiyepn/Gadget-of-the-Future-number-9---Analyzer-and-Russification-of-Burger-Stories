# brain/hooks/region_select.py
"""Выбор области экрана для авто-OCR (v1.7.0).

Модуль состоит из двух частей:

* чистые функции без Tk — :func:`region_from_drag`, :func:`parse_result`,
  :func:`virtual_screen_rect`; их легко тестировать без графической сессии;
* интерактивный выбор :func:`select_region` — полноэкранное полупрозрачное
  окно поверх всех мониторов, в котором пользователь мышью выделяет область
  с текстом диалога. Результат пишется в JSON-файл, чтобы его можно было
  прочитать из другого процесса.

Запуск из командной строки (рекомендуемый способ — отдельным процессом):

    python -m brain.hooks.region_select --out <путь_к_файлу.json>

Формат результата:

* ``{"region": [x, y, w, h]}`` — пользователь выбрал область (код возврата 0);
* ``{"cancelled": true}`` — нажал Esc (код возврата 1);
* ``{"error": "текст"}`` — tkinter недоступен или окно не создалось (код 1).

Координаты — физические пиксели виртуального рабочего стола (могут быть
отрицательными, если монитор расположен левее/выше основного). Перед
созданием окна процесс делает себя DPI-осведомлённым, чтобы координаты Tk
совпадали с координатами ``ImageGrab``.

Модуль не импортирует tkinter на верхнем уровне: без графической сессии его
можно импортировать и тестировать.
"""

from __future__ import annotations

import argparse
import ctypes
import json
import math
import os
import sys
import time

from .screen import REGION_MIN_SIZE, normalize_region

# ============ константы Win32 (виртуальный рабочий стол) ============

SM_XVIRTUALSCREEN = 76
SM_YVIRTUALSCREEN = 77
SM_CXVIRTUALSCREEN = 78
SM_CYVIRTUALSCREEN = 79

#: Оформление окна выбора (тёмный фон + фиолетовый акцент темы violet).
DARK_BG = "#111318"
ACCENT = "#7c3aed"
ACCENT_BRIGHT = "#c4b5fd"  # светлее акцента: окно полупрозрачное (alpha 0.35)
TEXT_COLOR = "#f5f3ff"
WINDOW_ALPHA = 0.35

HINT_TEXT = (
    "Выдели ТОЛЬКО область с текстом диалога в окне игры "
    "(не лаунчер и не рабочий стол). Esc — отмена."
)
SMALL_HINT_TEXT = "Область слишком маленькая. Выдели ещё раз. Esc — отмена."


# ============ чистые функции (без Tk) ============


def region_from_drag(x1, y1, x2, y2, origin=(0, 0)):
    """Превращает протяжку мышью в физическую область ``(x, y, w, h)``.

    ``x1, y1, x2, y2`` — координаты внутри полноэкранного окна (от его левого
    верхнего угла). ``origin`` — положение этого окна на виртуальном рабочем
    столе, например ``(-1920, 0)`` для монитора слева от основного. Протяжка
    может идти в любую сторону — прямоугольник нормализуется.

    Если ширина или высота меньше :data:`REGION_MIN_SIZE` (или область вышла
    за разумные границы), возвращается ``(0, 0, 0, 0)``: вызывающий код
    трактует это как «область слишком маленькая / некорректная» и не пишет
    результат. Исключений функция не бросает.
    """
    try:
        x1 = float(x1)
        y1 = float(y1)
        x2 = float(x2)
        y2 = float(y2)
    except (TypeError, ValueError):
        return (0, 0, 0, 0)
    if not all(math.isfinite(value) for value in (x1, y1, x2, y2)):
        return (0, 0, 0, 0)

    # Начало виртуального экрана: если origin некорректен, считаем (0, 0).
    try:
        origin_x = int(round(float(origin[0])))
        origin_y = int(round(float(origin[1])))
    except (TypeError, ValueError, IndexError, OverflowError):
        origin_x, origin_y = 0, 0

    left = int(round(min(x1, x2))) + origin_x
    top = int(round(min(y1, y2))) + origin_y
    width = int(round(abs(x2 - x1)))
    height = int(round(abs(y2 - y1)))
    if width < REGION_MIN_SIZE or height < REGION_MIN_SIZE:
        return (0, 0, 0, 0)

    region = normalize_region((left, top, width, height))
    return region if region is not None else (0, 0, 0, 0)


def parse_result(path):
    """Читает JSON-результат окна выбора.

    Возвращает:

    * ``{"region": [x, y, w, h]}`` — корректная область (нормализованная);
    * ``{"cancelled": True}`` — пользователь отменил выбор;
    * ``None`` — файла нет, он повреждён, это не объект или данных нет
      (в том числе ``{"error": "..."}``).

    Функция никогда не бросает исключений: вызывающий код (лаунчер/рантайм)
    просто проверяет результат.
    """
    if not path:
        return None
    try:
        with open(os.fspath(path), "r", encoding="utf-8-sig") as handle:
            data = json.load(handle)
    except (OSError, ValueError, TypeError):
        return None
    if not isinstance(data, dict):
        return None

    if "region" in data:
        region = normalize_region(data.get("region"))
        if region is not None:
            return {"region": list(region)}
    if data.get("cancelled"):
        return {"cancelled": True}
    return None


def virtual_screen_rect():
    """Границы всего виртуального рабочего стола: ``(x, y, w, h)``.

    На Windows берётся из ``GetSystemMetrics(SM_*VIRTUALSCREEN)`` — это
    физические пиксели, если процесс DPI-осведомлён. ``x``/``y`` могут быть
    отрицательными (мониторы левее/выше основного). На других ОС или при
    сбое Win32 — запасной путь через Tk (без показа окна), затем 1920×1080.
    """
    if sys.platform == "win32":
        try:
            user32 = ctypes.windll.user32
            x = int(user32.GetSystemMetrics(SM_XVIRTUALSCREEN))
            y = int(user32.GetSystemMetrics(SM_YVIRTUALSCREEN))
            width = int(user32.GetSystemMetrics(SM_CXVIRTUALSCREEN))
            height = int(user32.GetSystemMetrics(SM_CYVIRTUALSCREEN))
            if width > 0 and height > 0:
                return (x, y, width, height)
        except Exception:
            pass

    # Запасной путь: размер экрана через Tk. Корень сразу скрываем и уничтожаем,
    # чтобы не показывать пользователю лишнее окно.
    try:
        import tkinter as tk

        root = tk.Tk()
        try:
            root.withdraw()
            width = int(root.winfo_screenwidth())
            height = int(root.winfo_screenheight())
        finally:
            root.destroy()
        if width > 0 and height > 0:
            return (0, 0, width, height)
    except Exception:
        pass

    return (0, 0, 1920, 1080)


# ============ служебные функции окна ============


def _enable_dpi_awareness():
    """Делает процесс DPI-осведомлённым до создания первого окна Tk.

    Без этого при масштабе Windows 125/150% Tk получает логические координаты,
    а ``ImageGrab`` — физические, и выделенная область не совпадёт с реальной.
    Повторяет логику ``main._enable_dpi_awareness`` (модуль не импортирует
    main.py целиком).
    """
    if sys.platform != "win32":
        return
    try:
        # 2 = PROCESS_PER_MONITOR_DPI_AWARE
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
        return
    except Exception:
        pass
    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass


def _stdout(text):
    """Пишет строку в stdout, не падая при ``sys.stdout is None`` (windowed exe)."""
    try:
        sys.stdout.write(text + "\n")
        sys.stdout.flush()
    except Exception:
        pass


def _stderr(text):
    """Пишет строку в stderr, не падая при ``sys.stderr is None``."""
    try:
        sys.stderr.write(text + "\n")
        sys.stderr.flush()
    except Exception:
        pass


def _remove_stale_result(path):
    """Удаляет старый файл результата, чтобы вызывающий не прочитал его по ошибке."""
    if not path:
        return
    try:
        os.remove(os.fspath(path))
    except (OSError, TypeError):
        pass


def _write_result(path, payload):
    """Атомарно пишет JSON-результат (UTF-8). True — если удалось."""
    try:
        target = os.fspath(path)
    except TypeError:
        return False
    directory = os.path.dirname(os.path.abspath(target))
    temporary = target + ".tmp"
    try:
        os.makedirs(directory, exist_ok=True)
        with open(temporary, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, target)
        return True
    except OSError:
        try:
            if os.path.exists(temporary):
                os.remove(temporary)
        except OSError:
            pass
        return False


def _write_error(result_path, message):
    """Пишет ошибку в файл результата (если задан) и в stderr; возвращает payload."""
    payload = {"error": str(message)}
    if result_path:
        _write_result(result_path, payload)
    _stderr(f"Выбор области: {message}")
    return payload


def detect_game_target(attempts=6, delay=0.05):
    """Ждёт появления игры в активном окне и возвращает её exe/title.

    Вызывается ДО создания полноэкранного окна выбора: лаунчер на это время
    скрыт, поэтому активным становится окно игры. Если игра так и не стала
    активной (на переднем плане DSH/браузер/рабочий стол) — ``None``.
    """
    try:
        from .screen import foreground_game_info
    except Exception:
        return None
    try:
        count = max(1, int(attempts))
    except (TypeError, ValueError):
        count = 1
    try:
        pause = max(0.0, float(delay))
    except (TypeError, ValueError):
        pause = 0.0
    for index in range(count):
        try:
            info = foreground_game_info()
        except Exception:
            info = None
        if info and info.get("exe"):
            return info
        if index + 1 < count and pause:
            time.sleep(pause)
    return None


# ============ интерактивное окно выбора ============


def select_region(result_path=None):
    """Показывает полноэкранное окно выбора области.

    Возвращает ``0``, если область выбрана и результат записан, и ``1`` при
    отмене (Esc) или ошибке. Если ``result_path`` задан, результат пишется в
    этот файл (см. формат в шапке модуля); если ``None`` — JSON печатается в
    stdout. Ошибки не приводят к зависанию: окно закрывается, в файл пишется
    ``{"error": ...}``.
    """
    _remove_stale_result(result_path)
    # DPI-осведомлённость — строго до создания Tk.
    _enable_dpi_awareness()

    # Границы виртуального экрана определяем до создания окна: на Windows это
    # чистый Win32-вызов, а на других ОС запасной путь через Tk успеет создать
    # и уничтожить свой корень до основного окна выбора.
    try:
        vx, vy, vw, vh = virtual_screen_rect()
        if vw <= 0 or vh <= 0:
            raise RuntimeError("нулевой размер экрана")
    except Exception as exc:
        _write_error(result_path, f"не удалось определить границы экрана: {exc}")
        return 1

    # Пока лаунчер скрыт, активным обычно становится окно игры. Запоминаем его
    # exe, чтобы авто-OCR потом ограничивался этой игрой и не читал лаунчер,
    # DSH/браузер или рабочий стол.
    target_info = detect_game_target()

    try:
        import tkinter as tk
    except Exception as exc:
        _write_error(result_path, f"tkinter недоступен: {exc}")
        return 1

    try:
        root = tk.Tk()
    except Exception as exc:
        _write_error(result_path, f"не удалось создать окно выбора: {exc}")
        return 1

    state = {"done": False, "code": 1, "start": None}

    def finish(payload, code):
        """Записывает результат и закрывает окно ровно один раз."""
        if state["done"]:
            return
        state["done"] = True
        state["code"] = int(code)
        written = True
        if result_path:
            written = _write_result(result_path, payload)
            if not written:
                state["code"] = 1
                _stderr("Выбор области: не удалось записать файл результата.")
        if not result_path or not written:
            # Запасной канал: если файл не запрошен/не записался, печатаем JSON.
            _stdout(json.dumps(payload, ensure_ascii=False))
        try:
            root.quit()
        except Exception:
            pass
        try:
            root.destroy()
        except Exception:
            pass

    try:
        root.title("Выбор области")
        root.overrideredirect(True)
        root.configure(bg=DARK_BG, cursor="crosshair")
        try:
            root.attributes("-topmost", True)
        except Exception:
            pass
        try:
            root.attributes("-alpha", WINDOW_ALPHA)
        except Exception:
            pass
        # Окно на весь виртуальный экран. Знак «+» перед отрицательной
        # координатой обязателен: Tk передаёт значение как абсолютное
        # («+-1920+0»), иначе отрицательное x трактуется как отступ справа.
        root.geometry(f"{vw}x{vh}+{vx}+{vy}")

        canvas = tk.Canvas(
            root,
            bg=DARK_BG,
            highlightthickness=0,
            bd=0,
            cursor="crosshair",
            width=vw,
            height=vh,
        )
        canvas.pack(fill="both", expand=True)

        # Подсказка рисуется прямо на canvas, а не отдельным Label: у дочернего
        # Label event.x/event.y считаются от него самого, поэтому старт
        # протяжки на плашке дал бы неверную область. На canvas (и на root,
        # если сработал grab_set) координаты всегда отсчитываются от угла окна,
        # а начало окна — это origin виртуального экрана.
        hint_bg = canvas.create_rectangle(
            0, 0, 0, 0, fill="#1e1730", outline=ACCENT, width=2
        )
        hint_text = canvas.create_text(
            vw // 2, 56, text=HINT_TEXT, fill=TEXT_COLOR,
            font=("Segoe UI", 16, "bold"), anchor="center",
        )

        def update_hint(text):
            """Меняет текст подсказки и подгоняет под него тёмную плашку."""
            try:
                canvas.itemconfigure(hint_text, text=text)
                bbox = canvas.bbox(hint_text)
                if bbox:
                    left = max(8, bbox[0] - 18)
                    top = max(8, bbox[1] - 10)
                    right = min(vw - 8, bbox[2] + 18)
                    bottom = min(vh - 8, bbox[3] + 10)
                    canvas.coords(hint_bg, left, top, right, bottom)
                    canvas.tag_lower(hint_bg, hint_text)
            except Exception:
                pass

        update_hint(HINT_TEXT)

        rect_ids = []

        def clamp(value, high):
            """Ограничивает координату окна диапазоном [0, high]."""
            try:
                number = int(value)
            except (TypeError, ValueError):
                return 0
            return max(0, min(number, high))

        def reset_selection():
            state["start"] = None
            while rect_ids:
                item = rect_ids.pop()
                try:
                    canvas.delete(item)
                except Exception:
                    pass

        def on_press(event):
            reset_selection()
            state["start"] = (clamp(event.x, vw), clamp(event.y, vh))
            update_hint(HINT_TEXT)

        def on_drag(event):
            if state["start"] is None:
                return
            start_x, start_y = state["start"]
            end_x = clamp(event.x, vw)
            end_y = clamp(event.y, vh)
            left, top = min(start_x, end_x), min(start_y, end_y)
            right, bottom = max(start_x, end_x), max(start_y, end_y)
            try:
                if not rect_ids:
                    # Двойная обводка: акцентная снаружи и светлая внутри, чтобы
                    # рамка была хорошо видна сквозь полупрозрачное окно.
                    rect_ids.append(canvas.create_rectangle(
                        left, top, right, bottom,
                        outline=ACCENT, width=5,
                    ))
                    rect_ids.append(canvas.create_rectangle(
                        left, top, right, bottom,
                        outline=ACCENT_BRIGHT, width=2,
                    ))
                else:
                    for item in rect_ids:
                        canvas.coords(item, left, top, right, bottom)
            except Exception:
                pass

        def on_release(event):
            if state["start"] is None:
                return
            start_x, start_y = state["start"]
            end_x = clamp(event.x, vw)
            end_y = clamp(event.y, vh)
            region = region_from_drag(
                start_x, start_y, end_x, end_y, origin=(vx, vy)
            )
            reset_selection()
            # region_from_drag возвращает (0, 0, 0, 0) для слишком маленькой
            # области; кортеж истинен в Python, поэтому проверяем any(region).
            if not any(region):
                # Слишком маленькая область: не пишем мусор, ждём новую протяжку.
                update_hint(SMALL_HINT_TEXT)
                return
            payload = {"region": list(region)}
            if target_info and target_info.get("exe"):
                payload["target_exe"] = str(target_info["exe"])
                title = str(target_info.get("title") or "").strip()
                if title:
                    payload["target_title"] = title[:120]
            finish(payload, 0)

        def on_cancel(event=None):
            finish({"cancelled": True}, 1)

        def on_tk_error(exc_type, exc_value, exc_tb):
            # Любая неожиданная ошибка в обработчике не должна оставлять окно
            # висеть: пишем ошибку и закрываем выбор.
            finish({"error": f"ошибка окна выбора: {exc_value}"}, 1)

        root.report_callback_exception = on_tk_error
        root.bind("<Escape>", on_cancel)
        root.bind("<ButtonPress-1>", on_press)
        root.bind("<B1-Motion>", on_drag)
        root.bind("<ButtonRelease-1>", on_release)
        root.protocol("WM_DELETE_WINDOW", on_cancel)

        def focus_window():
            """Забирает фокус и ввод: с overrideredirect окно не всегда в фокусе."""
            try:
                root.lift()
                root.focus_force()
                root.grab_set()
            except Exception:
                pass

        try:
            root.update_idletasks()
        except Exception:
            pass
        # После отрисовки пересчитываем плашку подсказки: bbox текста уже точный.
        update_hint(HINT_TEXT)
        focus_window()
        # Повторная попытка после того, как окно реально отобразится.
        root.after(120, focus_window)

        root.mainloop()
    except Exception as exc:
        finish({"error": f"ошибка окна выбора: {exc}"}, 1)
    finally:
        if not state["done"]:
            # mainloop завершился без результата (например, окно закрыли извне).
            state["done"] = True
            state["code"] = 1
            if result_path:
                _write_result(result_path, {"error": "окно выбора закрыто без результата"})
            try:
                root.destroy()
            except Exception:
                pass
    return state["code"]


# ============ командная строка ============


def main(argv=None):
    """Точка входа CLI: ``--out PATH`` — куда записать JSON-результат."""
    parser = argparse.ArgumentParser(
        description="Выбор области экрана для авто-OCR (v1.7.0).",
    )
    parser.add_argument(
        "--out",
        metavar="PATH",
        default=None,
        help="файл, в который записать результат выбора (JSON, UTF-8); "
             "если не указан — результат печатается в stdout",
    )
    args = parser.parse_args(argv)
    return select_region(args.out)


if __name__ == "__main__":
    sys.exit(main())
