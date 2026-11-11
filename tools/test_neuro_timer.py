"""Нейро-таймер: парсинг времени и двухфазное ожидание. Без Telegram и API."""

import threading
import unittest
from datetime import datetime, timedelta

import neuro_timer
from auto_chat_cycle import AutoChatState


class ParseTargetTimeTests(unittest.TestCase):
    def test_full_timestamp_in_text(self):
        text = 'answer(2398)\n\n[2026-11-10 17:43:01]\no, во, отвисло наконец-то'
        self.assertEqual(neuro_timer.parse_target_time(text),
                         datetime(2026, 11, 10, 17, 43, 1))

    def test_short_timestamp_without_seconds(self):
        self.assertEqual(neuro_timer.parse_target_time('[2026-11-10 17:43] текст'),
                         datetime(2026, 11, 10, 17, 43))

    def test_iso_separator(self):
        self.assertEqual(neuro_timer.parse_target_time('[2026-11-10T17:43:01]'),
                         datetime(2026, 11, 10, 17, 43, 1))

    def test_first_timestamp_wins(self):
        text = '[2026-11-10 17:43:01]\nа [2027-01-01 00:00:00] потом'
        self.assertEqual(neuro_timer.parse_target_time(text),
                         datetime(2026, 11, 10, 17, 43, 1))

    def test_no_timestamp_returns_none(self):
        self.assertIsNone(neuro_timer.parse_target_time('привет мир'))
        self.assertIsNone(neuro_timer.parse_target_time(''))
        self.assertIsNone(neuro_timer.parse_target_time(None))

    def test_invalid_date_returns_none(self):
        self.assertIsNone(neuro_timer.parse_target_time('[2026-02-31 12:00:00]'))


class FakeClock:
    def __init__(self, start):
        self.now = start

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now = self.now + timedelta(seconds=seconds)


class WaitForTargetTests(unittest.TestCase):
    def setUp(self):
        self.state = AutoChatState()
        # В реальном коде generate_auto_turn вызывается уже внутри begin_turn:
        # пока turn_in_progress выключен, note_incoming не ставит pending-флаг.
        self.state.begin_turn()
        self.stop = threading.Event()
        self.progress_calls = []

    def progress(self, phase, message, **details):
        self.progress_calls.append((phase, message, details))

    def _run(self, target_offset_s, offline_limit_s,
             sleep_behaviour=None, wait_behaviour=None):
        """Прогон wait_for_target с управляемыми часами и задержками."""
        clock = FakeClock(datetime(2026, 11, 10, 12, 0, 0))
        target = clock.now + timedelta(seconds=target_offset_s)
        slept, waited = [], []

        def sleep_fn(seconds):
            slept.append(seconds)
            if sleep_behaviour:
                if sleep_behaviour(seconds, self.state, clock):
                    return True
            clock.advance(seconds)
            return self.stop.is_set()

        def wait_event_fn(state, stop_event, seconds):
            waited.append(seconds)
            if wait_behaviour:
                return wait_behaviour(seconds, state, clock)
            clock.advance(seconds)
            return False

        outcome = neuro_timer.wait_for_target(
            self.state, self.stop, target,
            {'neuro_timer_offline_limit_s': offline_limit_s},
            self.progress, now_fn=clock, sleep_fn=sleep_fn, wait_event_fn=wait_event_fn)
        return outcome, slept, waited, clock

    def test_target_in_past_sends_immediately(self):
        outcome, slept, waited, _ = self._run(-10, 900)
        self.assertEqual(outcome, 'send')
        self.assertEqual(slept, [])
        self.assertEqual(waited, [])

    def test_wait_fits_inside_offline_limit(self):
        outcome, slept, waited, _ = self._run(300, 900)
        self.assertEqual(outcome, 'send')
        self.assertEqual(slept, [300])
        self.assertEqual(waited, [])

    def test_offline_window_plus_listen_phase(self):
        outcome, slept, waited, _ = self._run(1800, 900)
        self.assertEqual(outcome, 'send')
        self.assertEqual(slept, [900])
        self.assertEqual(len(waited), 1)
        self.assertAlmostEqual(waited[0], 900.0, places=3)

    def test_incoming_during_offline_cancels_after_window(self):
        def during_offline(seconds, state, clock):
            clock.advance(seconds)
            state.note_incoming(message_id=42)
            return False

        outcome, slept, waited, _ = self._run(1800, 900, sleep_behaviour=during_offline)
        self.assertEqual(outcome, 'obsolete')
        self.assertEqual(slept, [900])
        self.assertEqual(waited, [])

    def test_incoming_during_listen_cancels_immediately(self):
        def during_listen(seconds, state, clock):
            state.note_incoming(message_id=99)
            clock.advance(seconds / 2)
            return True

        outcome, slept, waited, _ = self._run(1800, 900, wait_behaviour=during_listen)
        self.assertEqual(outcome, 'obsolete')
        self.assertEqual(slept, [900])
        self.assertEqual(len(waited), 1)

    def test_offline_limit_zero_goes_straight_to_listening(self):
        outcome, slept, waited, _ = self._run(600, 0)
        self.assertEqual(outcome, 'send')
        self.assertEqual(slept, [])
        self.assertEqual(len(waited), 1)
        self.assertAlmostEqual(waited[0], 600.0, places=3)

    def test_stop_during_offline_returns_stopped(self):
        def stop_mid_offline(seconds, state, clock):
            self.stop.set()
            clock.advance(seconds)
            return True

        outcome, _, waited, _ = self._run(1800, 900, sleep_behaviour=stop_mid_offline)
        self.assertEqual(outcome, 'stopped')
        self.assertEqual(waited, [])

    def test_stop_during_listen_returns_stopped(self):
        def stop_mid_listen(seconds, state, clock):
            self.stop.set()
            clock.advance(seconds / 3)
            return False

        outcome, _, waited, _ = self._run(1800, 900, wait_behaviour=stop_mid_listen)
        self.assertEqual(outcome, 'stopped')
        self.assertEqual(len(waited), 1)

    def test_no_incoming_during_offline_then_quiet_listen_sends(self):
        outcome, slept, waited, _ = self._run(1800, 900)
        self.assertFalse(self.state.pending_incoming())
        self.assertEqual(outcome, 'send')
        self.assertEqual(slept, [900])
        self.assertEqual(len(waited), 1)


if __name__ == '__main__':
    unittest.main()
