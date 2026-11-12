"""Оффлайн-проверки разрозненного режима: очередь потоков, фильтры, один ход, настройки."""

import os as _os
import tempfile as _tempfile

# Общие ключи и счётчики пользователя тесты не трогают.
_STATE_ROOT = _tempfile.mkdtemp(prefix='teeka_tests_')
for _name in ('AI_ROUTER_DIR', 'GEMINI_BUDGET_DIR', 'OPENAI_BUDGET_DIR'):
    _os.environ.setdefault(_name, _os.path.join(_STATE_ROOT, _name.lower()))

import asyncio
from datetime import datetime, timedelta, timezone
import os
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import bot_logic
import character_utils
import scattered_chatting as scattered
import settings_manager
import telegram_utils


def peer(user_id, username=None, **flags):
    return {'id': user_id, 'name': f'user{user_id}', 'usernames': [username] if username else [],
            'bot': flags.get('bot', False), 'is_self': flags.get('is_self', False),
            'deleted': flags.get('deleted', False)}


class BlacklistTests(unittest.TestCase):
    def test_parse_normalises_usernames_and_keeps_ids(self):
        self.assertEqual(scattered.parse_blacklist('@Boss, ivan\n12345  @boss;;'),
                         ['@boss', '@ivan', '12345'])

    def test_match_by_any_username_or_id(self):
        blacklist = ['@boss', '777']
        self.assertTrue(scattered.is_blacklisted(blacklist, peer(1, 'BOSS')))
        self.assertTrue(scattered.is_blacklisted(blacklist, peer(777)))
        self.assertFalse(scattered.is_blacklisted(blacklist, peer(2, 'friend')))


class DispatcherTests(unittest.TestCase):
    """Сессии подменены воротами: проверяем только очередь и число потоков."""

    def setUp(self):
        self.config = {'character_id': 'c', 'max_threads': 1, 'default_context': '', 'blacklist': []}
        for name, replacement in (('_adopt_chat', lambda *args: None),
                                  ('publish_status', lambda: None)):
            patcher = patch.object(scattered, name, replacement)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.run_ = scattered.ScatteredRun('c')
        self.started = []
        self.gates = {}
        def session(chat_id, chat):
            self.started.append(chat_id)
            gate = self.gates.setdefault(chat_id, threading.Event())
            gate.wait(5)
            gate.clear()
            return None
        self.run_._session = session

    def step(self):
        self.run_._drain(self.config)
        self.run_._drop_blacklisted(self.config)
        self.run_._wake_due()
        self.run_._fill(self.config)

    def finish(self, chat_id):
        thread = self.run_.active[chat_id]
        self.gates.setdefault(chat_id, threading.Event()).set()
        thread.join(5)
        self.assertFalse(thread.is_alive())

    def test_one_thread_takes_turns_and_requeues_new_messages_at_the_end(self):
        self.run_.offer(11, peer(11))
        self.run_.offer(22, peer(22))
        self.step()
        self.assertEqual(list(self.run_.active), [11])
        self.assertEqual(list(self.run_.waiting), [22])

        self.run_.offer(11, peer(11))  # написал ещё раз, пока ему отвечают
        self.step()
        self.finish(11)
        self.assertEqual(list(self.run_.waiting), [22, 11])

        self.step()
        self.assertEqual(list(self.run_.active), [22])
        self.finish(22)
        self.step()
        self.assertEqual(list(self.run_.active), [11])
        self.finish(11)
        self.assertEqual(self.started, [11, 22, 11])
        self.assertEqual(list(self.run_.waiting), [])

    def test_threads_setting_limits_parallel_chats(self):
        self.config['max_threads'] = 2
        for chat_id in (11, 22, 33):
            self.run_.offer(chat_id, peer(chat_id))
        self.step()
        self.assertEqual(sorted(self.run_.active), [11, 22])
        self.assertEqual(list(self.run_.waiting), [33])
        for chat_id in (11, 22):
            self.finish(chat_id)

    def test_service_accounts_bots_and_blacklist_are_ignored(self):
        self.config['blacklist'] = ['@boss']
        self.run_.offer(1, peer(1, bot=True))
        self.run_.offer(2, peer(2, is_self=True))
        self.run_.offer(3, peer(3, deleted=True))
        self.run_.offer(scattered.TELEGRAM_SERVICE_ID, peer(scattered.TELEGRAM_SERVICE_ID))
        self.run_.offer(4, peer(4, 'Boss'))
        self.step()
        self.assertEqual(self.run_.chats, {})

    def test_blacklisting_an_active_chat_drops_it_after_the_turn(self):
        self.run_.offer(11, peer(11, 'ivan'))
        self.step()
        chat = self.run_.chats[11]
        self.config['blacklist'] = ['@ivan']
        self.step()
        self.assertTrue(chat['stop'].is_set())
        self.finish(11)
        self.assertNotIn(11, self.run_.chats)
        self.run_.offer(11, peer(11, 'ivan'))
        self.step()
        self.assertNotIn(11, self.run_.chats)

    def test_excluded_chat_is_not_taken_again(self):
        self.run_.offer(11, peer(11))
        self.run_.offer(22, peer(22))
        self.step()
        self.assertFalse(self.run_.drop(22, 'test', exclude=True))
        self.run_.offer(22, peer(22))
        self.step()
        self.assertNotIn(22, self.run_.chats)
        self.finish(11)

    def test_chat_with_own_auto_mode_is_skipped(self):
        import app_state
        alive = SimpleNamespace(is_alive=lambda: True)
        with patch.dict(app_state.auto_mode_workers, {11: {'thread': alive}}):
            self.run_.offer(11, peer(11))
            self.step()
        self.assertNotIn(11, self.run_.chats)


class ClassifyTests(unittest.TestCase):
    def test_only_incoming_messages_after_start_are_offered(self):
        run = scattered.ScatteredRun('c')
        user = SimpleNamespace(id=11, username='friend', usernames=None, first_name='Друг',
                               last_name='', bot=False, is_self=False, deleted=False)
        async def get_chat():
            return user
        def event(out, delta):
            date = run.started_at + timedelta(seconds=delta)
            return SimpleNamespace(chat_id=11, is_private=True, get_chat=get_chat,
                                   message=SimpleNamespace(out=out, date=date))
        for item in (event(True, 5), event(False, -60), event(False, 5)):
            asyncio.run(scattered._classify(item, run))
        chat_id, offered = run.inbox.get_nowait()
        self.assertEqual((chat_id, offered['name'], offered['usernames']), (11, 'Друг', ['friend']))
        self.assertTrue(run.inbox.empty())


class SessionTests(unittest.TestCase):
    """Настоящие check_auto_chat и generate_auto_turn на фейковом мосте."""

    SETTINGS = {'auto_mode_check_interval': 0.5, 'auto_mode_initial_wait': 0,
                'auto_mode_no_reply_timeout': 4, 'auto_mode_no_reply_suffix': 'МОЛЧАТ',
                'num_messages_to_fetch': 5, 'active_character_id': 'c',
                'model_name': 'gemini-test', 'enable_auto_memory': False}

    def setUp(self):
        self.history = [{'role': 'user', 'message_id': 1, 'parts': [{'text': 'Привет'}]}]
        self.sent, self.prompts = [], []

        def bridge(coro, timeout=60):
            name = coro.__name__
            coro.close()
            if name == 'wait_for_chat_send_slot':
                return {'ready': True, 'waited': False}, None
            if name == 'get_chat_info':
                return {'name': 'Друг'}, None
            if name == 'get_formatted_history':
                return list(self.history), None
            self.fail(name)

        def send(chat_id, text, **kwargs):
            self.sent.append((chat_id, text))
            self.history.append({'role': 'model', 'message_id': 99, 'parts': [{'text': text}]})
            return True, None

        def generate(settings, model, prompt, history, *args, **kwargs):
            self.prompts.append(prompt)
            return 'Ответ', None, model

        replacements = [
            (telegram_utils, 'run_in_telegram_loop', bridge),
            (bot_logic, 'run_in_telegram_loop', bridge),
            (bot_logic, 'send_generated_reply', send),
            (bot_logic.model_fallbacks, 'generate', generate),
            (bot_logic.key_pool, 'get_status', lambda: {}),
            (settings_manager, 'get_chat_settings', lambda chat_id: dict(self.SETTINGS)),
            (character_utils, 'get_character', lambda character_id: {'name': 'Персонаж'}),
            (character_utils, 'get_full_prompt_for_character', lambda *args, **kwargs: 'BASE'),
        ]
        for target, name, value in replacements:
            patcher = patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.run_ = scattered.ScatteredRun('c')

    def chat(self, **state):
        return {'state': scattered.AutoChatState(**state), 'stop': threading.Event()}

    def test_incoming_message_gets_one_reply_then_thread_is_released(self):
        wake_at = self.run_._session(11, self.chat(last_own_sent_at=time.monotonic()))
        self.assertEqual(self.sent, [(11, 'Ответ')])
        self.assertGreater(wake_at, time.monotonic() + 200)

    def test_nothing_to_answer_releases_without_model_request(self):
        self.history = [{'role': 'model', 'message_id': 5, 'parts': [{'text': 'Пока'}]}]
        self.run_._session(11, self.chat(last_own_sent_at=time.monotonic()))
        self.assertEqual((self.sent, self.prompts), ([], []))

    def test_interval_wait_does_not_release_the_thread_early(self):
        chat = self.chat(last_own_sent_at=time.monotonic())
        chat['state'].next_check_at = time.monotonic() + 0.3
        self.run_._session(11, chat)
        self.assertEqual(self.sent, [(11, 'Ответ')])

    def test_silence_timeout_sends_the_usual_nudge(self):
        self.history = [{'role': 'model', 'message_id': 5, 'parts': [{'text': 'Ты тут?'}]}]
        self.run_._session(11, self.chat(last_own_sent_at=time.monotonic() - 300))
        self.assertEqual(len(self.sent), 1)
        self.assertIn('МОЛЧАТ', self.prompts[0])

    def test_empty_chat_opens_conversation_once(self):
        """Пустой чат: модель разово пишет первое сообщение, повтор не должен спамить."""
        self.history = []
        chat = self.chat(last_own_sent_at=time.monotonic())
        self.run_._session(11, chat)
        self.assertEqual(len(self.sent), 1)
        self.history = []
        self.sent.clear()
        chat['stop'].clear()
        self.run_._session(11, chat)
        self.assertEqual(self.sent, [])


class ConfigTests(unittest.TestCase):
    def setUp(self):
        import db
        folder = tempfile.mkdtemp()
        db._reset_for_tests(os.path.join(folder, 'shared.db'),
                            os.path.join(folder, 'private.db'))
        db.ensure_schema()
        self.addCleanup(lambda: db._reset_for_tests(os.path.join(folder, 'shared.db'),
                                                    os.path.join(folder, 'private.db')))
        for target, name, value in (
                (character_utils, 'get_character', lambda character_id: {'name': 'X'} if character_id == 'c' else None),):
            patcher = patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_default_context_fills_only_an_empty_chat_context(self):
        scattered._adopt_chat(11, 'c', 'Знакомый по учёбе')
        settings_manager.save_chat_settings({
            **settings_manager.load_chat_settings(),
            22: {'active_character_id': 'other',
                 'character_specifics': {'c': {'chat_context_prompt': 'Свой контекст'}}}})
        scattered._adopt_chat(22, 'c', 'Знакомый по учёбе')
        saved = settings_manager.load_chat_settings()
        self.assertEqual(saved[11]['active_character_id'], 'c')
        self.assertEqual(saved[11]['character_specifics']['c']['chat_context_prompt'], 'Знакомый по учёбе')
        self.assertEqual(saved[22]['active_character_id'], 'c')
        self.assertEqual(saved[22]['character_specifics']['c']['chat_context_prompt'], 'Свой контекст')

    def test_save_validates_threads_and_character(self):
        self.assertIsNotNone(scattered.save_config('c', '0', '', '')[1])
        self.assertIsNotNone(scattered.save_config('c', 'два', '', '')[1])
        self.assertIsNotNone(scattered.save_config('missing', '1', '', '')[1])
        config, error = scattered.save_config('c', ' 3 ', ' ctx ', '@Boss 42')
        self.assertIsNone(error)
        self.assertEqual(scattered.load_config(), config)
        self.assertEqual(config['blacklist'], ['@boss', '42'])
        self.assertEqual((config['max_threads'], config['default_context']), (3, 'ctx'))


if __name__ == '__main__':
    unittest.main()
