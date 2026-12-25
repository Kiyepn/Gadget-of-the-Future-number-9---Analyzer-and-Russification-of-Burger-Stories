# brain/launcher_ollama.py
"""Ollama для лаунчера «Гаджет Будущего»: каталог моделей, проверка, загрузка.

Здесь нет Tk: только константы, чистые форматтеры, агрегатор прогресса
DownloadTracker, проверка CLI/сервиса, список и наличие моделей, а также
потоковая загрузка через ``POST /api/pull`` и запасной путь ``ollama pull``.
UI-колбэки передаются параметрами (on_log/on_progress/on_finish), поэтому
модуль тестируется без окна, а gui_launcher остаётся тонким слоем.
"""

import json
import shutil
import subprocess
import threading
import time
from collections import deque

import requests

OLLAMA_HOST = "http://127.0.0.1:11434"
OLLAMA_DOWNLOAD_URL = "https://ollama.com/download/windows"
OLLAMA_PING_TIMEOUT = 1.5
OLLAMA_MODEL_TIMEOUT = 2.5
OLLAMA_PULL_TIMEOUT = (5, 60)
OLLAMA_PULL_EMIT_INTERVAL = 0.2
OLLAMA_CLI_PULL_POLL_INTERVAL = 3.0
OLLAMA_CLI_PULL_TERMINATE_TIMEOUT = 5.0
OLLAMA_CLI_LIST_TIMEOUT = 20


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


def ollama_model_label(item):
    """Подпись пункта меню: «translategemma:4b (Баланс / 6–8 ГБ)»."""
    return f"{item['model']} ({item['tier']} / {item['size']})"


# Совместимость с прежним приватным именем в gui_launcher.
_ollama_model_label = ollama_model_label

# Имя модели -> подпись для выпадающего списка (порядок каталога сохраняется).
OLLAMA_MODELS = {
    item["model"]: ollama_model_label(item) for item in OLLAMA_MODEL_CATALOG
}
OLLAMA_MODEL_LABELS = [OLLAMA_MODELS[item["model"]] for item in OLLAMA_MODEL_CATALOG]
MODEL_BY_LABEL = {label: model for model, label in OLLAMA_MODELS.items()}
#: Тип модели («переводчик» / «универсальная») — для подсказки в интерфейсе.
OLLAMA_MODEL_KINDS = {
    item["model"]: item["kind"] for item in OLLAMA_MODEL_CATALOG
}


def _call(callback, *args):
    """Вызывает необязательный колбэк, если он задан."""
    if callable(callback):
        callback(*args)


def check_status(host=OLLAMA_HOST, ping_timeout=OLLAMA_PING_TIMEOUT):
    """CLI + сервис Ollama. Блокирующая проверка — вызывать из потока."""
    cli_path = shutil.which("ollama")
    api_ok = False
    version = ""
    try:
        response = requests.get(
            f"{host}/api/version", timeout=ping_timeout
        )
        if response.status_code == 200:
            api_ok = True
            version = str((response.json() or {}).get("version") or "")
    except Exception:
        api_ok = False
    return {"cli": cli_path, "api": api_ok, "version": version}


def list_models(host=OLLAMA_HOST, timeout=OLLAMA_MODEL_TIMEOUT):
    """Имена локальных моделей из ``GET /api/tags``; при ошибке — пустой список."""
    try:
        response = requests.get(f"{host}/api/tags", timeout=timeout)
        if response.status_code != 200:
            return []
        payload = response.json() or {}
        return [
            str(item.get("name") or item.get("model") or "")
            for item in (payload.get("models") or [])
        ]
    except Exception:
        return []


def is_model_installed(model, state=None, models=None):
    """True, если модель уже скачана. API — основной путь, CLI — запасной.

    ``models`` — уже полученный список из ``list_models()`` (нужен gui_launcher,
    чтобы подмена self._ollama_models продолжала работать); ``state`` — результат
    ``check_status()``: если API жив, а модели в списке нет, CLI не опрашиваем.
    """
    names = list_models() if models is None else models
    for name in names:
        if model_names_match(name, model):
            return True
    if state and state.get("api"):
        return False
    try:
        result = subprocess.run(
            ["ollama", "list"], capture_output=True, text=True,
            timeout=OLLAMA_CLI_LIST_TIMEOUT,
        )
        return model in (result.stdout or "")
    except Exception:
        return False


def download_via_api(
    model,
    *,
    cancel=None,
    on_log=None,
    on_progress=None,
    on_finish=None,
    host=OLLAMA_HOST,
    timeout=OLLAMA_PULL_TIMEOUT,
    emit_interval=OLLAMA_PULL_EMIT_INTERVAL,
    post=None,
    clock=None,
):
    """Потоковая загрузка через Ollama API: прогресс, объём, скорость, ETA.

    События NDJSON из ``POST /api/pull`` разбираются DownloadTracker'ом;
    on_log(строка), on_progress(словарь прогресса), on_finish(ok, сообщение).
    Возвращает True при успехе и False при отмене. HTTP-ошибки и событие
    ``error`` пробрасываются: gui_launcher ловит их и уходит в CLI fallback.
    """
    cancel = threading.Event() if cancel is None else cancel
    post = requests.post if post is None else post
    clock = time.monotonic if clock is None else clock

    payload = {"model": model, "name": model, "stream": True}
    tracker = DownloadTracker()
    last_status = None
    last_emit = None
    with post(
        f"{host}/api/pull", json=payload, stream=True, timeout=timeout
    ) as response:
        if response.status_code != 200:
            body = (response.text or "")[:200]
            raise RuntimeError(f"HTTP {response.status_code}: {body}")
        for raw in response.iter_lines():
            if cancel.is_set():
                _call(on_log, "Отменено пользователем.")
                _call(on_finish, False, "Загрузка отменена.")
                return False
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
                _call(on_log, status)

            # Обновляем полоску не чаще 5 раз в секунду, иначе очередь
            # UI-колбэков забивается тысячами событий Ollama.
            now = clock()
            if last_emit is None or now - last_emit >= emit_interval:
                last_emit = now
                _call(on_progress, info)

    _call(on_log, "Загрузка завершена.")
    _call(on_finish, True, "")
    return True


def download_via_cli(
    model,
    *,
    cancel=None,
    installed=None,
    on_log=None,
    on_progress=None,
    on_finish=None,
    on_process=None,
    which=None,
    popen=None,
    sleep=None,
    poll_interval=OLLAMA_CLI_PULL_POLL_INTERVAL,
    terminate_timeout=OLLAMA_CLI_PULL_TERMINATE_TIMEOUT,
):
    """Запасной путь: ``ollama pull`` без API (прогресс — по списку моделей).

    on_log(строка), on_progress(статус, completed, total), on_finish(ok, текст);
    on_process(proc) получает запущенный процесс и None после завершения (его
    сохраняет gui_launcher в self.ollama_pull_proc для отмены). Возвращает True
    при успехе, иначе False (включая отмену и ошибки).
    """
    cancel = threading.Event() if cancel is None else cancel
    if installed is None:
        installed = is_model_installed
    which = shutil.which if which is None else which
    popen = subprocess.Popen if popen is None else popen
    sleep = time.sleep if sleep is None else sleep

    executable = which("ollama")
    if not executable:
        _call(on_finish, False, "Ollama не найдена — установите её.")
        return False
    _call(on_log, "Пробую запасной путь: ollama pull (CLI)...")
    _call(on_progress, "Загрузка через CLI...", None, None)
    try:
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        proc = popen(
            [executable, "pull", model],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=flags,
        )
        _call(on_process, proc)
        while proc.poll() is None:
            if cancel.is_set():
                proc.terminate()
                break
            sleep(poll_interval)
            if installed(model):
                break
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=terminate_timeout)
            except Exception:
                proc.kill()

        if cancel.is_set():
            _call(on_finish, False, "Загрузка отменена.")
            return False
        if installed(model):
            _call(on_log, "Модель появилась в списке Ollama.")
            _call(on_finish, True, "")
            return True
        _call(
            on_finish, False,
            "Не удалось скачать модель через CLI — проверь журнал.",
        )
        return False
    except Exception as exc:
        _call(on_finish, False, f"Ошибка CLI-загрузки: {exc}")
        return False
    finally:
        _call(on_process, None)
