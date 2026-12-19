# tests/test_hook_manager.py
"""Тесты HookManager: объединение источников, сбои, таймауты и сброс."""

import os
import sys
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from brain.hooks.base import SOURCE_CLIPBOARD, SOURCE_RENPY, TextEvent, TextSource  # noqa: E402
from brain.hooks.cleaning import CleaningConfig, CleaningPipeline  # noqa: E402
from brain.hooks.manager import HookManager  # noqa: E402


class FakeSource(TextSource):
    def __init__(self, name="fake", source=SOURCE_RENPY, events=None, fail_start=False, fail_poll=False):
        self.name = name
        self.source = source
        self.events = list(events or [])
        self.fail_start = fail_start
        self.fail_poll = fail_poll
        self.started = 0
        self.stopped = 0
        self.resets = 0
        self._running = False

    def start(self):
        self.started += 1
        if self.fail_start:
            raise RuntimeError("start failed")
        self._running = True
        return True

    def stop(self):
        self.stopped += 1
        self._running = False

    def poll(self, timeout=0.0):
        if self.fail_poll:
            raise RuntimeError("poll failed")
        if not self.events:
            return []
        return [self.events.pop(0)]

    def reset(self):
        self.resets += 1

    @property
    def running(self):
        return self._running


def _manager(sources, **config):
    cfg = dict(merge_delay=0.0, screen_stable_seconds=0.0, dedupe_window=10.0)
    cfg.update(config)
    pipeline = CleaningPipeline(CleaningConfig(**cfg))
    return HookManager(sources, pipeline=pipeline, poll_interval=0.01)


class ManagerLifecycleTests(unittest.TestCase):
    def test_start_stop_calls_sources(self):
        a = FakeSource(name="a")
        b = FakeSource(name="b")
        manager = _manager([a, b])
        self.assertEqual(manager.start(), [])
        self.assertTrue(manager.running)
        self.assertEqual((a.started, b.started), (1, 1))
        manager.stop()
        self.assertFalse(manager.running)
        self.assertEqual((a.stopped, b.stopped), (1, 1))

    def test_failed_start_is_reported_not_raised(self):
        good = FakeSource(name="good")
        bad = FakeSource(name="bad", fail_start=True)
        manager = _manager([good, bad])
        failed = manager.start()
        self.assertEqual(failed, [bad])
        self.assertEqual(manager.failed_sources, [bad])
        self.assertTrue(manager.running)
        manager.stop()

    def test_source_failing_poll_does_not_break_others(self):
        bad = FakeSource(name="bad", fail_poll=True)
        good = FakeSource(
            name="good",
            events=[TextEvent(text="Hello there", source=SOURCE_RENPY)],
        )
        manager = _manager([bad, good])
        manager.start()
        event = manager.poll(timeout=0)
        self.assertIsNotNone(event)
        self.assertEqual(event.text, "Hello there")
        manager.stop()

    def test_reset_resets_sources_and_pending(self):
        source = FakeSource(name="src", events=[TextEvent(text="Hello", source=SOURCE_RENPY)])
        manager = _manager([source], merge_delay=5.0)
        manager.start()
        self.assertIsNone(manager.poll(timeout=0))
        self.assertEqual(manager.pipeline.pending_text, "Hello")
        manager.reset()
        self.assertEqual(source.resets, 1)
        self.assertEqual(manager.pipeline.pending_text, "")
        manager.stop()


class ManagerEventTests(unittest.TestCase):
    def test_returns_cleaned_event_after_delay(self):
        source = FakeSource(
            name="renpy",
            events=[TextEvent(text="Hello {w}there", speaker="Bree", source=SOURCE_RENPY)],
        )
        manager = _manager([source], merge_delay=0.2)
        manager.start()
        # Первый poll только принимает событие, но не отдаёт его.
        self.assertIsNone(manager.poll(timeout=0))
        # Второй — ждёт оставшуюся задержку и отдаёт очищенный текст.
        event = manager.poll(timeout=0.5)
        self.assertIsNotNone(event)
        self.assertEqual(event.text, "Hello there")
        self.assertEqual(event.speaker, "Bree")
        manager.stop()

    def test_noise_is_filtered(self):
        source = FakeSource(
            name="clip",
            source=SOURCE_CLIPBOARD,
            events=[
                TextEvent(text="Back", source=SOURCE_CLIPBOARD),
                TextEvent(text="Real dialogue line.", source=SOURCE_CLIPBOARD),
            ],
        )
        manager = _manager([source])
        manager.start()
        # FakeSource отдаёт по одному событию за poll: сначала «Back» (отфильтрован).
        self.assertIsNone(manager.poll(timeout=0))
        event = manager.poll(timeout=0)
        self.assertIsNotNone(event)
        self.assertEqual(event.text, "Real dialogue line.")
        manager.stop()

    def test_duplicates_are_suppressed(self):
        source = FakeSource(name="src", events=[TextEvent(text="Same line.", source=SOURCE_RENPY)])
        manager = _manager([source])
        manager.start()
        self.assertIsNotNone(manager.poll(timeout=0))
        # Та же реплика пришла ещё раз (например, из буфера и из мода).
        source.events.append(TextEvent(text="Same line.", source=SOURCE_RENPY))
        self.assertIsNone(manager.poll(timeout=0))
        manager.stop()

    def test_later_source_wins_when_both_emit(self):
        # Порядок источников = приоритет: последний обработанный кандидат
        # побеждает в пределах задержки склейки.
        first = FakeSource(
            name="clip", source=SOURCE_CLIPBOARD,
            events=[TextEvent(text="First line.", source=SOURCE_CLIPBOARD)],
        )
        second = FakeSource(
            name="renpy", source=SOURCE_RENPY,
            events=[TextEvent(text="Second line.", speaker="Bree", source=SOURCE_RENPY)],
        )
        manager = _manager([first, second], merge_delay=0.2)
        manager.start()
        self.assertIsNone(manager.poll(timeout=0))
        event = manager.poll(timeout=0.5)
        self.assertIsNotNone(event)
        self.assertEqual(event.text, "Second line.")
        self.assertEqual(event.speaker, "Bree")
        manager.stop()

    def test_poll_without_events_waits_timeout(self):
        manager = _manager([])
        manager.start()
        started = time.monotonic()
        self.assertIsNone(manager.poll(timeout=0.05))
        elapsed = time.monotonic() - started
        self.assertGreaterEqual(elapsed, 0.035)
        self.assertLess(elapsed, 0.6)
        manager.stop()

    def test_flush_returns_pending(self):
        source = FakeSource(name="src", events=[TextEvent(text="Pending line.", source=SOURCE_RENPY)])
        manager = _manager([source], merge_delay=5.0)
        manager.start()
        self.assertIsNone(manager.poll(timeout=0))
        event = manager.flush()
        self.assertIsNotNone(event)
        self.assertEqual(event.text, "Pending line.")
        manager.stop()

    def test_non_text_events_are_ignored(self):
        class BadSource(FakeSource):
            def poll(self, timeout=0.0):
                return ["not an event", None, 42]

        manager = _manager([BadSource(name="bad")])
        manager.start()
        self.assertIsNone(manager.poll(timeout=0))
        manager.stop()


if __name__ == "__main__":
    unittest.main()
