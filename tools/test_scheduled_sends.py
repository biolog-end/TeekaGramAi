"""Отложенные отправки и разовые ходы авто-режима. Без Telegram/API."""
import os as _os
import tempfile as _tempfile

_STATE_ROOT = _tempfile.mkdtemp(prefix='teeka_tests_')
for _name in ('AI_ROUTER_DIR', 'GEMINI_BUDGET_DIR', 'OPENAI_BUDGET_DIR'):
    _os.environ.setdefault(_name, _os.path.join(_STATE_ROOT, _name.lower()))

import threading
import time
import unittest
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import patch

import app_state
import auto_activity
import auto_chat_cycle
import auto_control
import bot_logic
import character_utils
import events
import scattered_chatting
import scheduled_sends
import settings_manager


CHAT = -900


def _history():
    return [{'role': 'model', 'message_id': 1,
             'parts': [{'text': '(ID: 1)\n[2026-11-04 12:00:00]\nпривет всем'}]}]


class SpecialTurnTests(unittest.TestCase):
    """Разовый ход выполняется общим циклом авто-режима между обычными ходами."""

    def setUp(self):
        auto_activity.reset(CHAT)
        self.histories = []
        self.sent = []
        self.workers = {}
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)

        def bridge(coro, timeout=60):
            name = coro.__name__
            coro.close()
            if name == 'wait_for_chat_send_slot':
                return {'ready': True, 'waited': False}, None
            if name == 'get_chat_info':
                return {'name': 'Чат'}, None
            return _history(), None

        def generate(settings, model, prompt, history, *args, **kwargs):
            self.histories.append(history)
            return 'сообщение', None, 'm'

        def send(chat_id, text, **kwargs):
            self.sent.append(text)
            return True, None

        enter = self.stack.enter_context
        enter(patch.object(app_state, 'auto_mode_workers', self.workers))
        enter(patch.object(bot_logic, 'get_chat_settings', return_value={
            'active_character_id': 'c', 'model_name': 'm', 'auto_mode_initial_wait': 0,
            'auto_mode_check_interval': 3600, 'auto_mode_no_reply_timeout': 600,
            'enable_auto_memory': False}))
        enter(patch.object(bot_logic.character_utils, 'get_character', return_value={'name': 'Тест'}))
        enter(patch.object(bot_logic.character_utils, 'get_full_prompt_for_character',
                           return_value='роль'))
        enter(patch.object(bot_logic, 'run_in_telegram_loop', side_effect=bridge))
        enter(patch.object(bot_logic.model_fallbacks, 'generate', side_effect=generate))
        enter(patch.object(bot_logic, 'send_generated_reply', side_effect=send))
        enter(patch.object(bot_logic.key_pool, 'get_status', return_value={}))
        enter(patch.object(events, 'publish'))

    def _start_worker(self):
        stop = threading.Event()
        thread = threading.Thread(target=bot_logic.auto_mode_worker, args=(CHAT, stop), daemon=True)
        self.workers[CHAT] = {'thread': thread, 'stop_event': stop, 'status': 'active',
                              'cluster': False, 'memory_window_anchor': None}
        thread.start()
        deadline = time.time() + 5
        while 'wake' not in self.workers[CHAT] and time.time() < deadline:
            time.sleep(0.01)
        self.assertIn('wake', self.workers[CHAT])
        return stop, thread

    def _queue(self, kind, instruction):
        done = threading.Event()
        result = {}

        def on_done(outcome):
            result['outcome'] = outcome
            done.set()

        self.assertTrue(bot_logic.queue_special_turn(CHAT, kind, instruction, on_done))
        self.assertTrue(done.wait(5))
        return result['outcome']

    def test_scheduled_turn_sends_and_auto_mode_keeps_working(self):
        stop, thread = self._start_worker()
        self.assertEqual(self._queue('scheduled', 'скинь ссылку на мем'), 'sent')
        self.assertEqual(self.sent, ['сообщение'])
        last = self.histories[-1][-1]
        self.assertEqual(last['role'], 'user')
        self.assertIn('скинь ссылку на мем', last['parts'][0]['text'])
        self.assertTrue(thread.is_alive())
        self.assertEqual(self.workers[CHAT]['status'], 'active')
        stop.set()
        auto_chat_cycle.notify_chat(CHAT)
        thread.join(5)
        self.assertFalse(thread.is_alive())

    def test_leave_turn_says_goodbye_and_stops_auto_mode(self):
        stop, thread = self._start_worker()
        self.assertEqual(self._queue('leave', 'попрощайся, ты хочешь спать'), 'sent')
        thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertFalse(stop.is_set())
        self.assertEqual(self.sent, ['сообщение'])
        self.assertIn('попрощайся', self.histories[-1][-1]['parts'][0]['text'])
        self.assertEqual(self.workers[CHAT]['status'], 'inactive')
        self.assertNotIn('wake', self.workers[CHAT])
        self.assertIn('после прощания', auto_activity.snapshot(CHAT)['current']['message'])

    def test_queue_is_refused_without_running_worker(self):
        self.assertFalse(bot_logic.queue_special_turn(CHAT, 'scheduled', 'x'))
        self.workers[CHAT] = {'thread': None, 'status': 'active'}
        self.assertFalse(bot_logic.queue_special_turn(CHAT, 'scheduled', 'x'))

    def test_turns_left_in_queue_are_reported_when_worker_ends(self):
        outcomes = []
        self.workers[CHAT] = {'status': 'active', 'special_turns': [
            {'kind': 'leave', 'instruction': 'x', 'on_done': outcomes.append}]}
        controller = SimpleNamespace(
            worker_name='test', stopped_message='стоп', start=lambda stop: False,
            close=lambda: None, progress=lambda *args, **kwargs: None,
            root_state=SimpleNamespace(force_check=lambda: None))
        bot_logic.auto_mode_worker(CHAT, threading.Event(), controller)
        self.assertEqual(outcomes, ['not_run'])

    def test_standalone_turn_works_with_empty_history(self):
        def empty_bridge(coro, timeout=60):
            name = coro.__name__
            coro.close()
            if name == 'wait_for_chat_send_slot':
                return {'ready': True, 'waited': False}, None
            if name == 'get_chat_info':
                return {'name': 'Чат'}, None
            return [], None

        with patch.object(bot_logic, 'run_in_telegram_loop', side_effect=empty_bridge):
            outcome = bot_logic.run_special_turn(CHAT, 'scheduled', 'напиши первым')
        self.assertEqual(outcome, 'sent')
        self.assertEqual(len(self.histories[-1]), 1)
        self.assertIn('напиши первым', self.histories[-1][0]['parts'][0]['text'])


class SchedulerTests(unittest.TestCase):
    def setUp(self):
        import db
        self._db_dir = _tempfile.mkdtemp(prefix='teeka_sched_')
        db._reset_for_tests(_os.path.join(self._db_dir, 'shared.db'),
                            _os.path.join(self._db_dir, 'private.db'))
        db.ensure_schema()
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.addCleanup(lambda: db._reset_for_tests(
            _os.path.join(self._db_dir, 'shared.db'),
            _os.path.join(self._db_dir, 'private.db')))
        enter = self.stack.enter_context
        enter(patch.object(events, 'publish'))
        enter(patch.object(settings_manager, 'get_chat_settings',
                           return_value={'active_character_id': 'c'}))
        enter(patch.object(character_utils, 'get_character', return_value={'name': 'Тест'}))
        enter(patch.object(scheduled_sends, '_launch', side_effect=lambda task, fn: fn(task)))
        self.scattered = enter(patch.object(scattered_chatting, 'is_running', return_value=False))
        self.active = enter(patch.object(auto_control, 'worker_active', return_value=False))
        self.start = enter(patch.object(auto_control, 'start', return_value=(None, {})))
        self.run = enter(patch.object(bot_logic, 'run_special_turn', return_value='sent'))
        self.queue = enter(patch.object(bot_logic, 'queue_special_turn', return_value=False))
        self.now = time.time()

    def _create(self, **data):
        data.setdefault('run_at', self.now + 60)
        error, task = scheduled_sends.create(CHAT, data, now=self.now)
        self.assertIsNone(error)
        return task

    def _task(self, task_id):
        return next(task for task in scheduled_sends.list_tasks(CHAT) if task['id'] == task_id)

    def _tick(self, at):
        scheduled_sends.tick(now=at, ready_fn=lambda: True)

    def test_validation(self):
        cases = [({'run_at': self.now - 3600}, 'прошло'),
                 ({'run_at': None}, 'Укажите время'),
                 ({'run_at': self.now + 60, 'start_auto': True, 'leave_enabled': True,
                   'leave_at': self.now + 30}, 'позже'),
                 ({'run_at': self.now + 60, 'start_auto': 'true', 'leave_enabled': 'true'},
                  'время ухода')]
        for data, text in cases:
            with self.subTest(data=data):
                error, _ = scheduled_sends.create(CHAT, data, now=self.now)
                self.assertIn(text, error)
        with patch.object(character_utils, 'get_character', return_value=None):
            error, _ = scheduled_sends.create(CHAT, {'run_at': self.now + 60}, now=self.now)
        self.assertIn('персонажа', error)
        # Уход без авто-режима просто игнорируется.
        task = self._create(leave_enabled=True, leave_at=self.now + 120)
        self.assertFalse(task['leave_enabled'])

    def test_send_without_auto_mode(self):
        task = self._create(prompt='скинь мем')
        self._tick(self.now + 30)
        self.run.assert_not_called()
        self._tick(self.now + 61)
        self.run.assert_called_once()
        self.assertEqual(self.run.call_args.args[:2], (CHAT, 'scheduled'))
        self.assertIn('скинь мем', self.run.call_args.args[2])
        self.assertEqual(self._task(task['id'])['status'], 'done')
        self.start.assert_not_called()

    def test_send_goes_through_running_worker(self):
        self.active.return_value = True

        def queue(chat_id, kind, instruction, on_done):
            on_done('sent')
            return True

        self.queue.side_effect = queue
        task = self._create()
        self._tick(self.now + 61)
        self.queue.assert_called_once()
        self.run.assert_not_called()
        self.assertEqual(self._task(task['id'])['status'], 'done')

    def test_failed_send_does_not_start_auto_mode(self):
        self.run.return_value = 'failed'
        task = self._create(start_auto=True)
        self._tick(self.now + 61)
        stored = self._task(task['id'])
        self.assertEqual(stored['status'], 'failed')
        self.assertIn('не включался', stored['note'])
        self.start.assert_not_called()

    def test_auto_mode_then_leave_with_goodbye(self):
        task = self._create(start_auto=True, leave_enabled=True, leave_at=self.now + 600,
                            leave_prompt='иди спать')
        self._tick(self.now + 61)
        self.queue.reset_mock()
        self.start.assert_called_once_with(CHAT)
        self.assertEqual(self._task(task['id'])['status'], 'auto')

        self.active.return_value = True
        self._tick(self.now + 300)
        self.queue.assert_not_called()

        def queue(chat_id, kind, instruction, on_done):
            self.assertEqual(kind, 'leave')
            self.assertIn('иди спать', instruction)
            on_done('sent')
            return True

        self.queue.side_effect = queue
        self._tick(self.now + 601)
        stored = self._task(task['id'])
        self.assertEqual(stored['status'], 'done')
        self.assertIn('попрощался', stored['note'])

    def test_auto_task_finishes_when_auto_mode_was_stopped(self):
        task = self._create(start_auto=True, leave_enabled=True, leave_at=self.now + 600)
        self._tick(self.now + 61)
        self.queue.reset_mock()
        self.assertEqual(self._task(task['id'])['status'], 'auto')
        self.active.return_value = False
        self._tick(self.now + 100)
        stored = self._task(task['id'])
        self.assertEqual(stored['status'], 'done')
        self.queue.assert_not_called()

    def test_scattered_mode_leave_says_goodbye_then_stops(self):
        self.scattered.return_value = True
        task = self._create(start_auto=True, leave_enabled=True, leave_at=self.now + 600)
        self._tick(self.now + 61)
        self.assertIn('уже работал', self._task(task['id'])['note'])
        with patch.object(auto_control, 'stop') as stop:
            self._tick(self.now + 601)
        stop.assert_called_once_with(CHAT)
        self.assertEqual(self.run.call_args_list[-1].args[1], 'leave')
        self.assertEqual(self._task(task['id'])['status'], 'done')

    def test_overdue_task_is_missed(self):
        task = self._create()
        self._tick(self.now + 60 + scheduled_sends.MISSED_AFTER_S + 5)
        self.assertEqual(self._task(task['id'])['status'], 'missed')
        self.run.assert_not_called()

    def test_waits_for_telegram(self):
        task = self._create()
        scheduled_sends.tick(now=self.now + 61, ready_fn=lambda: False)
        self.assertEqual(self._task(task['id'])['status'], 'pending')
        self.run.assert_not_called()

    def test_cancel_delete_and_recover(self):
        first = self._create()
        error, cancelled = scheduled_sends.cancel(CHAT, first['id'])
        self.assertIsNone(error)
        self.assertEqual(cancelled['status'], 'cancelled')
        self._tick(self.now + 61)
        self.run.assert_not_called()
        self.assertIsNotNone(scheduled_sends.cancel(CHAT, first['id'])[0])
        self.assertIsNotNone(scheduled_sends.cancel(-1, first['id'])[0])

        second = self._create(start_auto=True, leave_enabled=True, leave_at=self.now + 600)
        self.active.return_value = True
        self._tick(self.now + 61)
        error, kept = scheduled_sends.cancel(CHAT, second['id'])
        self.assertEqual(kept['status'], 'done')
        self.assertIn('Уход отменён', kept['note'])

        third = self._create()
        scheduled_sends._update(third['id'], status='sending')
        self.assertIsNotNone(scheduled_sends.delete(CHAT, third['id'])[0])
        scheduled_sends.recover()
        self.assertEqual(self._task(third['id'])['status'], 'failed')
        self.assertIsNone(scheduled_sends.delete(CHAT, third['id'])[0])
        self.assertNotIn(third['id'], [task['id'] for task in scheduled_sends.list_tasks(CHAT)])

    def _leave(self, **data):
        return scheduled_sends.create(CHAT, dict(data, kind='leave'), now=self.now)

    def test_leave_only_needs_running_auto_mode(self):
        error, task = self._leave(leave_at=self.now)
        self.assertIsNone(task)
        self.assertIn('не включён', error)
        self.active.return_value = True
        self.assertIn('прошло', self._leave(leave_at=self.now - 3600)[0])
        self.assertIn('Укажите', self._leave(leave_at=None)[0])

    def test_leave_only_now_says_goodbye(self):
        self.active.return_value = True
        calls = []

        def queue(chat_id, kind, instruction, on_done):
            calls.append((kind, instruction))
            on_done('sent')
            return True

        self.queue.side_effect = queue
        error, task = self._leave(leave_at=self.now - 20)
        self.assertIsNone(error)
        self.assertEqual(task['status'], 'auto')
        self.assertEqual(task['leave_at'], self.now)
        self._tick(self.now)
        self.assertEqual([kind for kind, _ in calls], ['leave'])
        # Пустой промпт ухода - без причины, дефолт не подставляется.
        self.assertIn('Тебе пора уйти из переписки. Напиши', calls[0][1])
        self.assertNotIn('хочешь спать', calls[0][1])
        self.run.assert_not_called()
        self.start.assert_not_called()
        stored = self._task(task['id'])
        self.assertEqual(stored['status'], 'done')
        self.assertIn('попрощался', stored['note'])

    def test_leave_only_later_can_be_cancelled(self):
        self.active.return_value = True
        error, task = self._leave(leave_at=self.now + 600, leave_prompt='пора на работу')
        self.assertIsNone(error)
        self._tick(self.now + 10)
        self.queue.assert_not_called()
        error, kept = scheduled_sends.cancel(CHAT, task['id'])
        self.assertIsNone(error)
        self.assertEqual(kept['status'], 'done')
        self._tick(self.now + 601)
        self.queue.assert_not_called()


if __name__ == '__main__':
    unittest.main()
