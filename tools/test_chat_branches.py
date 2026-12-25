"""Личные ветки write_person(): переход, возвраты, выход и защита от циклов. Без Telegram."""

import os as _os
import tempfile as _tempfile

_STATE_ROOT = _tempfile.mkdtemp(prefix='teeka_tests_')
for _name in ('AI_ROUTER_DIR', 'GEMINI_BUDGET_DIR', 'OPENAI_BUDGET_DIR'):
    _os.environ.setdefault(_name, _os.path.join(_STATE_ROOT, _name.lower()))

import threading
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

import app_state
import auto_control
import bot_commands
import bot_logic
import character_utils
import cluster_chatting as branches
import events
import settings_manager


ROOT, FRIEND = 500, 11


def _message(role, message_id, text):
    return {'role': role, 'message_id': message_id, 'parts': [{'text': text}]}


class BranchFlowTests(unittest.TestCase):
    def test_dm_root_goes_to_friend_exits_and_makes_bonus_turn(self):
        stop = threading.Event()
        sent, prompts, shown = [], [], []
        replies = iter(['щас напишу write_person(@friend)', 'привет! exit()', 'вернулся'])

        def bridge(coro, timeout=60):
            name = coro.__name__
            args = dict(coro.cr_frame.f_locals)
            coro.close()
            if name == 'wait_for_chat_send_slot':
                return {'ready': True, 'waited': False}, None
            if name == 'get_chat_info':
                return {'name': 'Друг' if args['chat_id'] == FRIEND else 'Вася'}, None
            if name == '_get_me':
                return SimpleNamespace(id=777, username='me', first_name='Я'), None
            if name == 'resolve_write_target':
                self.assertEqual(args['target'], '@friend')
                return {'id': FRIEND, 'name': 'Друг'}, None
            if name == 'get_formatted_history':
                if args['chat_id'] == ROOT:
                    return [_message('user', 1, 'напиши другу, как он там')], None
                if any(chat == FRIEND for chat, _ in sent):
                    return [_message('model', 5, 'привет!')], None
                return [], None
            self.fail(f'Неожиданная корутина {name}')

        def generate(settings, model, prompt, history, *args, **kwargs):
            prompts.append(prompt)
            return next(replies), None, model

        def send(chat_id, text, **kwargs):
            sent.append((chat_id, text))
            if len(sent) == 3:
                stop.set()
            return True, None

        settings = dict(settings_manager.DEFAULT_CHAT_SETTINGS)
        settings.update({'active_character_id': 'c', 'auto_mode_check_interval': 0.5,
                         'auto_mode_initial_wait': 0, 'auto_mode_no_reply_timeout': 100,
                         'cluster_no_commitment': True, 'enable_auto_memory': False,
                         'model_name': 'gemini-test'})

        with patch.object(app_state, 'auto_mode_workers', {ROOT: {'status': 'active'}}), \
             patch.object(bot_logic, 'run_in_telegram_loop', side_effect=bridge), \
             patch.object(bot_logic, 'send_generated_reply', side_effect=send), \
             patch.object(bot_logic, 'get_chat_settings', return_value=settings), \
             patch.object(character_utils, 'get_character', return_value={'name': 'Тест'}), \
             patch.object(character_utils, 'get_full_prompt_for_character', return_value='BASE'), \
             patch.object(bot_commands, 'ensure_character_in_dm'), \
             patch.object(branches, '_dm_context', return_value='Старый друг'), \
             patch.object(bot_logic.model_fallbacks, 'generate', side_effect=generate), \
             patch.object(bot_logic.key_pool, 'get_status', return_value={}), \
             patch.object(events, 'publish',
                          side_effect=lambda event_type, data=None, **kwargs:
                          shown.append(data['active_chat_id'])
                          if event_type == 'cluster_active_chat' else None):
            bot_logic.auto_mode_worker(ROOT, stop)

        self.assertEqual(sent, [(ROOT, 'щас напишу'), (FRIEND, 'привет!'), (ROOT, 'вернулся')])
        # В личке - контекст исходной лички одним блоком системного промпта.
        self.assertIn('Переписка с Вася:', prompts[1])
        self.assertIn('напиши другу, как он там', prompts[1])
        self.assertIn('Старый друг', prompts[1])
        self.assertIn('exit()', prompts[1])
        # Бонусный ход после лички - с её контекстом.
        self.assertIn('Ты закончил разговор с Друг', prompts[2])
        self.assertIn('привет!', prompts[2])
        self.assertEqual(shown, [FRIEND, ROOT])
        self.assertIsNone(branches.branch_owner(FRIEND))


class TextAfterWriteTests(unittest.TestCase):
    HISTORY = [_message('user', 812, '(ID: 810) \n[2026-12-21 10:00:00]\n<ник:Вова> привет'
                                     '{split}тика, ты где?')]

    def test_text_after_command_is_dm_opening_without_group_commands(self):
        reply = 'ахах ладно write_person(@masha) react(810)[👍] маш, ты как?{split}давай ban_him() поговорим'
        self.assertEqual(branches.parse_root_reply(reply, self.HISTORY),
                         ('ахах ладно', ('write', ['@masha'], ['маш, ты как?{split}давай  поговорим'])))

    def test_answer_to_group_message_goes_to_group_and_drops_the_rest(self):
        reply = 'ок write_person(@masha) маш, привет{split}answer(810) вова, отстань{split}всё, ушла'
        self.assertEqual(branches.parse_root_reply(reply, self.HISTORY),
                         ('ок{split}answer(810) вова, отстань', ('write', ['@masha'], [''])))
        # id из скрытого при группировке префикса тоже настоящий.
        self.assertEqual(branches.parse_root_reply('write_person(@masha) answer(812) да', self.HISTORY),
                         ('answer(812) да', ('write', ['@masha'], [''])))

    def test_answer_to_unknown_message_drops_everything_after_command(self):
        reply = 'ок write_person(@masha) answer(999) маш, ну что ты{split}я тут'
        self.assertEqual(branches.parse_root_reply(reply, self.HISTORY),
                         ('ок', ('write', ['@masha'], [''])))

    def test_text_between_commands_belongs_to_the_previous_one(self):
        reply = 'write_person(@a) привет, а write_person(@b) привет, б'
        self.assertEqual(branches.parse_root_reply(reply, self.HISTORY),
                         ('', ('write', ['@a', '@b'], ['привет, а', 'привет, б'])))

    def test_opening_is_kept_only_for_an_empty_dm(self):
        controller = branches.BranchController(ROOT, bridge=None)
        controller.progress = MagicMock()
        for empty, expected in ((True, 'маш, ты как?'), (False, ''), (None, '')):
            controller.bridge = lambda coro, timeout=60, empty=empty: (coro.close(), (empty, None))[1]
            self.assertEqual(controller._opening_for(FRIEND, 'Маша', 'маш, ты как?'), expected)

    def test_opening_is_sent_to_empty_dm_without_generation(self):
        stop = threading.Event()
        sent, prompts = [], []
        replies = iter(['ну ладно write_person(@friend) привет! давно не общались'])

        def bridge(coro, timeout=60):
            name = coro.__name__
            args = dict(coro.cr_frame.f_locals)
            coro.close()
            if name == 'wait_for_chat_send_slot':
                return {'ready': True, 'waited': False}, None
            if name == 'get_chat_info':
                return {'name': 'Друг' if args['chat_id'] == FRIEND else 'Вася'}, None
            if name == '_get_me':
                return SimpleNamespace(id=777, username='me', first_name='Я'), None
            if name == 'resolve_write_target':
                return {'id': FRIEND, 'name': 'Друг'}, None
            if name == 'dm_is_empty':
                return True, None
            if name == 'get_formatted_history':
                if args['chat_id'] == ROOT:
                    return [_message('user', 1, 'напиши другу')], None
                return [], None
            self.fail(f'Неожиданная корутина {name}')

        def generate(settings, model, prompt, history, *args, **kwargs):
            prompts.append(prompt)
            return next(replies), None, model

        def send(chat_id, text, **kwargs):
            sent.append((chat_id, text))
            if len(sent) == 2:
                stop.set()
            return True, None

        settings = dict(settings_manager.DEFAULT_CHAT_SETTINGS)
        settings.update({'active_character_id': 'c', 'auto_mode_check_interval': 0.5,
                         'auto_mode_initial_wait': 0, 'auto_mode_no_reply_timeout': 100,
                         'cluster_no_commitment': True, 'enable_auto_memory': False,
                         'model_name': 'gemini-test'})

        with patch.object(app_state, 'auto_mode_workers', {ROOT: {'status': 'active'}}), \
             patch.object(bot_logic, 'run_in_telegram_loop', side_effect=bridge), \
             patch.object(bot_logic, 'send_generated_reply', side_effect=send), \
             patch.object(bot_logic, 'get_chat_settings', return_value=settings), \
             patch.object(character_utils, 'get_character', return_value={'name': 'Тест'}), \
             patch.object(character_utils, 'get_full_prompt_for_character', return_value='BASE'), \
             patch.object(bot_commands, 'ensure_character_in_dm'), \
             patch.object(branches, '_dm_context', return_value='Старый друг'), \
             patch.object(bot_logic.model_fallbacks, 'generate', side_effect=generate), \
             patch.object(bot_logic.key_pool, 'get_status', return_value={}), \
             patch.object(events, 'publish'):
            bot_logic.auto_mode_worker(ROOT, stop)

        self.assertEqual(sent, [(ROOT, 'ну ладно'), (FRIEND, 'привет! давно не общались')])
        self.assertEqual(len(prompts), 1)


class BranchRulesTests(unittest.TestCase):
    def controller(self, root_id=ROOT, settings=None, bridge=None):
        controller = branches.BranchController(root_id, bridge=bridge or MagicMock())
        controller.settings = settings or {}
        controller.progress = lambda *args, **kwargs: None
        return controller

    def test_dm_root_returns_after_configured_number_of_messages(self):
        controller = self.controller(settings={'dm_branch_return_after_messages': 2})
        controller.sessions.active = FRIEND
        controller.inbox.put(('root', ROOT, 1, False, 0))
        controller._drain_inbox(block=False)
        self.assertFalse(controller.root_requested)
        controller.inbox.put(('root', ROOT, 2, False, 0))
        controller._drain_inbox(block=False)
        self.assertTrue(controller.root_requested)

    def test_zero_means_no_return_and_group_waits_for_mention(self):
        controller = self.controller(settings={'dm_branch_return_after_messages': 0})
        controller.sessions.active = FRIEND
        for message_id in range(1, 6):
            controller.inbox.put(('root', ROOT, message_id, False, 0))
        controller._drain_inbox(block=False)
        self.assertFalse(controller.root_requested)

        group = self.controller(root_id=-100, settings={'dm_branch_return_after_messages': 1})
        group.sessions.active = FRIEND
        group.inbox.put(('root', -100, 1, False, 0))
        group._drain_inbox(block=False)
        self.assertFalse(group.root_requested)
        group.inbox.put(('root', -100, 2, True, 0))
        group._drain_inbox(block=False)
        self.assertTrue(group.root_requested)

    def test_write_person_back_to_origin_is_exit_and_others_are_ignored(self):
        def bridge(coro, timeout=60):
            coro.close()
            return {'id': ROOT, 'name': 'Вася'}, None
        controller = self.controller(bridge=bridge)
        controller.root_name = 'Вася'
        controller._write_from_branch(FRIEND, ['вася'])
        self.assertEqual(controller.sessions.exit_action[FRIEND], ('exit', None))

        controller.sessions.exit_action.clear()
        controller._write_from_branch(FRIEND, ['@vasya'])
        self.assertEqual(controller.sessions.exit_action[FRIEND], ('exit', None))

        controller.sessions.exit_action.clear()
        controller._write_from_branch(FRIEND, ['Петя'])
        self.assertNotIn(FRIEND, controller.sessions.exit_action)

    def test_bonus_turn_does_not_reopen_the_dm_it_just_left(self):
        def bridge(coro, timeout=60):
            coro.close()
            return {'id': FRIEND, 'name': 'Друг'}, None
        controller = self.controller(bridge=bridge)
        controller.identity_loaded = True
        controller.own_id = 777
        controller._open_branch(['@friend'], skip=FRIEND)
        self.assertIsNone(controller.sessions.next())

        with patch.object(bot_commands, 'ensure_character_in_dm'):
            controller._open_branch(['@friend'])
        try:
            self.assertEqual(controller.sessions.next(), FRIEND)
            self.assertIn(FRIEND, controller.start_requests)
            self.assertEqual(branches.branch_owner(FRIEND), ROOT)
            error, _ = auto_control.start(FRIEND)
            self.assertIn('ветка', error)
        finally:
            branches.unregister(ROOT)

    def test_after_prompt_empty_skips_bonus_turn(self):
        controller = self.controller(settings={'cluster_no_commitment': True,
                                               'dm_branch_after_prompt': ''})
        controller.bridge = lambda coro, timeout=60: (coro.close(), ({'name': 'Друг'}, None))[1]
        controller.sessions.active = FRIEND
        self.assertTrue(controller._leave(FRIEND))
        self.assertIsNone(controller.after_branch)

        controller.settings['dm_branch_after_prompt'] = 'после {dm_name}'
        controller.sessions.active = FRIEND
        self.assertTrue(controller._leave(FRIEND))
        self.assertEqual(controller.after_branch, {'id': FRIEND, 'name': 'Друг'})


class RequestWriteTests(unittest.TestCase):
    def test_running_worker_gets_the_request_and_is_woken(self):
        wake = MagicMock()
        thread = SimpleNamespace(is_alive=lambda: True)
        workers = {ROOT: {'status': 'active', 'thread': thread, 'wake': wake}}
        with patch.object(app_state, 'auto_mode_workers', workers):
            self.assertIsNone(branches.request_write(ROOT, '@friend'))
        self.assertEqual(workers[ROOT]['write_requests'], ['@friend'])
        wake.assert_called_once()

    def test_without_worker_auto_mode_starts_with_the_request(self):
        with patch.object(app_state, 'auto_mode_workers', {}), \
             patch.object(auto_control, 'start', return_value=(None, {})) as start:
            self.assertIsNone(branches.request_write(ROOT, '@friend'))
        start.assert_called_once_with(ROOT, write_requests=['@friend'])

    def test_branch_dm_cannot_open_its_own_branch(self):
        branches.claim(FRIEND, ROOT)
        try:
            self.assertIn('ветка', branches.request_write(FRIEND, '@other'))
        finally:
            branches.unregister(ROOT)


if __name__ == '__main__':
    unittest.main()
