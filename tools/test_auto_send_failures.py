"""Сбои отправки в авто-режиме: реакции, запрет на запись, повтор генерации. Без Telegram/API."""
import os as _os
import tempfile as _tempfile

_STATE_ROOT = _tempfile.mkdtemp(prefix='teeka_tests_')
for _name in ('AI_ROUTER_DIR', 'GEMINI_BUDGET_DIR', 'OPENAI_BUDGET_DIR'):
    _os.environ.setdefault(_name, _os.path.join(_STATE_ROOT, _name.lower()))

import asyncio
import threading
import unittest
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import patch

import app_state
import auto_activity
import auto_chat_cycle
import bot_logic
import character_utils
import cluster_chatting as cluster
import events
import settings_manager
import telegram_utils


FORBIDDEN = 'Message could not be sent: No permission to write in this chat.'


def _history(message_id=1):
    return [{'role': 'user', 'message_id': message_id,
             'parts': [{'text': f'(ID: {message_id})\n[2026-11-04 12:00:00]\nпривет'}]}]


class SendFailureTests(unittest.TestCase):
    def setUp(self):
        auto_activity.reset(-900)
        auto_activity.reset(-100)

    def test_failed_reaction_does_not_cancel_text(self):
        sent = []

        async def reaction(_chat, _message_id, _emoji):
            return False, 'An unexpected error occurred while sending reaction: forbidden'

        async def text_send(_chat, text, settings=None, progress=None):
            sent.append(text)
            return True, None

        with patch.object(bot_logic, 'replace_standalone_sticker_names', side_effect=lambda t, **kwargs: t), \
             patch.object(bot_logic, 'send_telegram_reaction', side_effect=reaction), \
             patch.object(bot_logic, 'send_telegram_message', side_effect=text_send), \
             patch.object(bot_logic, 'run_in_telegram_loop', side_effect=lambda coro, timeout=60: asyncio.run(coro)), \
             patch.object(bot_logic.time, 'sleep'):
            success, _ = bot_logic.send_generated_reply(
                -900, 'react(5)[👍] ответ',
                settings={'base_thinking_delay_s_min': 0, 'base_thinking_delay_s_max': 0})
        self.assertTrue(success)
        self.assertEqual(sent, ['ответ'])

    def _turn(self, send_result):
        async def get_info(chat_id): return None
        async def get_history(chat_id, limit, settings, acknowledge=True): return None
        def bridge(coro, timeout=60):
            name = coro.__name__
            coro.close()
            return ({'name': 'Группа'}, None) if name == 'get_info' else (_history(), None)
        with patch.object(bot_logic.character_utils, 'get_full_prompt_for_character', return_value='BASE'), \
             patch.object(bot_logic.model_fallbacks, 'generate', return_value=('ответ', None, 'm')), \
             patch.object(bot_logic.key_pool, 'get_status', return_value={}), \
             patch.object(events, 'publish'):
            outcome, _ = bot_logic.generate_auto_turn(
                -900, {'model_name': 'm', 'enable_auto_memory': False}, 'c', {},
                auto_chat_cycle.AutoChatState(), auto_chat_cycle.AutoChatDecision('incoming', 1),
                threading.Event(), lambda *args, **kwargs: None,
                bridge=bridge, get_history_fn=get_history, get_info_fn=get_info,
                send_fn=lambda *args, **kwargs: send_result)
        return outcome

    def test_send_errors_are_reported_as_failed_or_forbidden(self):
        self.assertEqual(self._turn((False, FORBIDDEN)), 'forbidden')
        self.assertEqual(self._turn((False, 'сбой сети')), 'failed')

    def test_failed_send_still_resolves_pending_incoming(self):
        settings = {'auto_mode_check_interval': 60}
        for outcome, pending_left in (('failed', False), ('forbidden', False), ('retry', True)):
            with self.subTest(outcome=outcome):
                state = auto_chat_cycle.AutoChatState()
                state.begin_turn()
                state.note_incoming(5)
                state.finish_turn()
                decision = auto_chat_cycle.AutoChatDecision('pending_incoming', 5, pending_serial=1)
                state.next_check_at = 0.0
                state.complete_turn(decision, outcome, settings, now_fn=lambda: 100)
                self.assertEqual(bool(state.pending_incoming()), pending_left)
                if not pending_left:
                    # Новой генерации до следующего интервала не будет.
                    self.assertEqual(state.next_check_at, 160)

    def test_normal_worker_stops_when_account_cannot_write(self):
        stop = threading.Event()
        generations = []

        def bridge(coro, timeout=60):
            name = coro.__name__
            coro.close()
            if name == 'wait_for_chat_send_slot':
                return {'ready': True, 'waited': False}, None
            return ({'name': 'Группа'} if name == 'get_chat_info' else _history()), None

        def generate(**kwargs):
            generations.append(True)
            if len(generations) > 3:
                stop.set()
            return 'ответ', None

        workers = {-900: {'status': 'active'}}
        with ExitStack() as stack:
            stack.enter_context(patch.object(app_state, 'auto_mode_workers', workers))
            stack.enter_context(patch.object(bot_logic, 'get_chat_settings', return_value={
                'active_character_id': 'c', 'model_name': 'gpt-5-mini',
                'auto_mode_initial_wait': 0, 'enable_auto_memory': False}))
            stack.enter_context(patch.object(bot_logic.character_utils, 'get_character', return_value={'name': 'Тест'}))
            stack.enter_context(patch.object(bot_logic.character_utils, 'get_full_prompt_for_character', return_value='роль'))
            stack.enter_context(patch.object(bot_logic, 'run_in_telegram_loop', side_effect=bridge))
            stack.enter_context(patch.object(bot_logic, 'generate_with_sticker_guard', side_effect=generate))
            stack.enter_context(patch.object(bot_logic.key_pool, 'get_status', return_value={}))
            stack.enter_context(patch.object(events, 'publish'))
            send = stack.enter_context(patch.object(bot_logic, 'send_generated_reply',
                                                    return_value=(False, FORBIDDEN)))
            bot_logic.auto_mode_worker(-900, stop)

        self.assertFalse(stop.is_set())
        self.assertEqual(len(generations), 1)
        self.assertEqual(send.call_count, 1)
        self.assertEqual(workers[-900]['status'], 'inactive')
        current = auto_activity.snapshot(-900)['current']
        self.assertEqual(current['phase'], 'stopped')
        self.assertIn('не может писать', current['message'])

    def test_cluster_is_the_common_worker_with_cluster_rules(self):
        stop = threading.Event()
        with patch.object(bot_logic, 'auto_mode_worker') as worker:
            cluster.cluster_mode_worker(-100, stop)
        args = worker.call_args.args
        self.assertEqual(args[:2], (-100, stop))
        self.assertIsInstance(args[2], cluster.ClusterController)

    def test_cluster_stops_when_account_cannot_write_to_group(self):
        stop = threading.Event()
        generations = []

        def bridge(coro, timeout=60):
            name = coro.__name__
            coro.close()
            if name == 'get_chat_info':
                return {'name': 'Группа'}, None
            if name == '_get_me':
                return SimpleNamespace(id=777, username='test', first_name='Тест'), None
            if name == 'scan_unread':
                return [], None
            if name == 'wait_for_chat_send_slot':
                return {'ready': True, 'waited': False}, None
            if name == 'get_formatted_history':
                return _history(), None
            self.fail(f'Неожиданная корутина {name}')

        def generate(*args, **kwargs):
            generations.append(True)
            if len(generations) > 3:
                stop.set()
            return 'react(1)[👍] ответ', None, 'gemini-test'

        settings = dict(settings_manager.DEFAULT_CHAT_SETTINGS)
        settings.update({'active_character_id': 'c', 'auto_mode_check_interval': 0.5,
                         'auto_mode_initial_wait': 0, 'auto_mode_no_reply_timeout': 100,
                         'model_name': 'gemini-test', 'enable_auto_memory': False})

        with patch.object(telegram_utils, 'run_in_telegram_loop', side_effect=bridge), \
             patch.object(bot_logic, 'send_generated_reply', return_value=(False, FORBIDDEN)), \
             patch.object(settings_manager, 'get_chat_settings', return_value=settings), \
             patch.object(character_utils, 'get_character', return_value={'name': 'Тест'}), \
             patch.object(character_utils, 'get_full_prompt_for_character', return_value='BASE'), \
             patch.object(cluster.model_fallbacks, 'generate', side_effect=generate), \
             patch.object(cluster.key_pool, 'get_status', return_value={}), \
             patch.object(events, 'publish'):
            cluster.cluster_mode_worker(-100, stop)

        self.assertFalse(stop.is_set())
        self.assertEqual(len(generations), 1)
        current = auto_activity.snapshot(-100)['current']
        self.assertIn('не может писать', current['message'])


if __name__ == '__main__':
    unittest.main()
