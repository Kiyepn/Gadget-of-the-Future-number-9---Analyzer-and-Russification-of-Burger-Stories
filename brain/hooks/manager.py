# brain/hooks/manager.py
"""HookManager: опрос источников текста и выдача готовых реплик.

Цикл захвата в main.py не знает, откуда пришёл текст. Он вызывает
``HookManager.poll()`` и получает уже очищенное, склеенное и проверенное на
дубли событие. Источники могут падать (нет OCR, занят порт) — менеджер
логирует и продолжает работать с остальными.
"""

from __future__ import annotations

import logging
import time

from .base import SOURCE_LABELS, TextEvent
from .cleaning import REASON_DUPLICATE, REASON_LABELS, CleaningPipeline

log = logging.getLogger(__name__)


class HookManager:
    """Объединяет несколько TextSource в один поток готовых событий."""

    def __init__(self, sources=None, pipeline=None, clock=None, poll_interval=0.05, logger=None):
        self._sources = [source for source in (sources or []) if source is not None]
        self._clock = clock or time.monotonic
        self._pipeline = pipeline or CleaningPipeline(clock=self._clock)
        try:
            self._poll_interval = max(0.005, min(0.5, float(poll_interval)))
        except (TypeError, ValueError):
            self._poll_interval = 0.05
        self._log = logger or log
        self._running = False
        self._failed = []
        self._last_reason_log = {}

    @property
    def sources(self):
        return list(self._sources)

    @property
    def pipeline(self):
        return self._pipeline

    @property
    def running(self):
        return self._running

    @property
    def failed_sources(self):
        return list(self._failed)

    def start(self):
        """Запускает все источники. Возвращает список не запустившихся."""
        self._failed = []
        for source in self._sources:
            name = self._source_name(source)
            try:
                result = source.start()
            except Exception:
                self._log.exception("Не удалось запустить источник текста «%s»", name)
                self._failed.append(source)
                continue
            if result is False:
                self._log.warning("Источник текста «%s» не запустился", name)
                self._failed.append(source)
        self._running = True
        return list(self._failed)

    def stop(self):
        """Останавливает источники в обратном порядке."""
        for source in reversed(self._sources):
            try:
                source.stop()
            except Exception:
                self._log.exception(
                    "Ошибка остановки источника текста «%s»", self._source_name(source)
                )
        self._running = False

    def poll(self, timeout=0.2):
        """Ждёт до ``timeout`` секунд и возвращает одно готовое событие или None."""
        try:
            timeout = max(0.0, float(timeout))
        except (TypeError, ValueError):
            timeout = 0.0
        deadline = self._clock() + timeout

        while True:
            now = self._clock()
            for source in self._sources:
                try:
                    events = source.poll(0.0)
                except Exception:
                    self._log.exception(
                        "Ошибка опроса источника текста «%s»", self._source_name(source)
                    )
                    continue
                for event in events or []:
                    if not isinstance(event, TextEvent):
                        continue
                    reason = self._pipeline.ingest(event, now=now)
                    if reason:
                        self._log_rejected(reason, event, now)

            ready = self._pipeline.poll(now=now)
            if ready is not None:
                self._log.info(
                    "[Hook] [%s] %s",
                    SOURCE_LABELS.get(ready.source, ready.source or "?"),
                    ready.display_text()[:240],
                )
                return ready

            remaining = deadline - self._clock()
            if remaining <= 0:
                return None
            time.sleep(min(self._poll_interval, remaining))

    def reset(self):
        """Сбрасывает накопленные события (пауза/продолжение)."""
        try:
            self._pipeline.reset(clear_dedupe=False)
        except Exception:
            self._log.exception("Не удалось сбросить слой очистки")
        for source in self._sources:
            try:
                source.reset()
            except Exception:
                self._log.exception(
                    "Не удалось сбросить источник текста «%s»", self._source_name(source)
                )

    def flush(self):
        """Выдаёт отложенный кандидат немедленно (например, при остановке)."""
        try:
            return self._pipeline.flush()
        except Exception:
            self._log.exception("Не удалось выдать отложенный текст")
            return None

    def _source_name(self, source):
        try:
            return source.describe() or source.name or source.source
        except Exception:
            return source.__class__.__name__

    def _log_rejected(self, reason, event, now):
        """Отказы пишем в DEBUG; про повторы/русский/чужие данные — изредка в INFO."""
        name = self._source_label(event)
        self._log.debug(
            "[Hook] пропуск (%s, %s): %s — %r",
            name, SOURCE_LABELS.get(event.source, event.source or "?"),
            REASON_LABELS.get(reason, reason), (event.raw or event.text or "")[:120],
        )
        # Не спамим в INFO одинаковыми причинами: не чаще раза в 30 с на причину.
        key = (event.source, reason)
        last = self._last_reason_log.get(key, -1e9)
        if reason != REASON_DUPLICATE and (now - last) >= 30.0:
            self._last_reason_log[key] = now
            self._log.info(
                "[Hook] пропущено (%s): %s",
                REASON_LABELS.get(reason, reason), (event.text or "")[:80],
            )

    @staticmethod
    def _source_label(event):
        return SOURCE_LABELS.get(event.source, event.source or "?")
