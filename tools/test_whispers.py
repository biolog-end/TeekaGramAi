"""Офлайн-проверки функции «Прошептать» (whispers.py, промпт, авто-режим, маршруты)."""

import asyncio
import os
import sys
import threading
import unittest
from unittest.mock import patch

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import bot_logic
import character_utils
import main
import whispers
from auto_chat_cycle import AutoChatDecision, AutoChatState


class WhisperTests(unittest.TestCase):
    def setUp(self):
        whispers.clear_whisper(-100500)
        whispers.clear_whisper(12345)

    def tearDown(self):
        whispers.clear_whisper(-100500)
        whispers.clear_whisper(12345)

    def test_store_lifecycle_and_expected_id_guard(self):
        with patch.object(whispers.events, 'publish'):
            first = whispers.set_whisper(-100500, '  спроси про кота  ')
            self.assertEqual(first['text'], 'спроси про кота')
            self.assertEqual(whispers.get_whisper(-100500)['id'], first['id'])

            second = whispers.set_whisper(-100500, 'лучше спроси про собаку')
            self.assertNotEqual(first['id'], second['id'])
            # Сброс со старым id не затирает более свежий шёпот.
            self.assertFalse(whispers.clear_whisper(-100500, expected_id=first['id']))
            self.assertEqual(whispers.get_whisper(-100500)['text'], 'лучше спроси про собаку')

            self.assertTrue(whispers.clear_whisper(-100500, expected_id=second['id']))
            self.assertIsNone(whispers.get_whisper(-100500))

    def test_prompt_places_whisper_block_right_after_memory(self):
        char = {
            'name': 'Тест',
            'personality_prompt': 'Личность.',
            'system_commands_prompt': 'Команды.',
            'memory_prompt': 'Помню встречу вчера.',
        }
        with patch.object(character_utils, 'get_character', return_value=char):
            plain = character_utils.get_full_prompt_for_character('c1', chat_name='Чат', is_group=True)
            with_w = character_utils.get_full_prompt_for_character(
                'c1', chat_name='Чат', is_group=True, whisper='попроси скинуть мем')

        self.assertNotIn('Что я хочу сейчас сделать:', plain)
        mem_idx = with_w.index('### Твоя память (давние и недавние события):')
        whisp_idx = with_w.index('### Что я хочу сейчас сделать:\nпопроси скинуть мем')
        now_idx = with_w.index('### Сейчас:')
        self.assertLess(mem_idx, whisp_idx)
        self.assertLess(whisp_idx, now_idx)

    def test_auto_turn_uses_whisper_and_clears_only_after_send(self):
        captured_prompts = []

        async def fake_history(*_a, **_k):
            return [{'role': 'user', 'message_id': 10, 'parts': [{'text': 'привет'}]}], None

        async def fake_info(*_a, **_k):
            return {'name': 'Группа'}, None

        def fake_bridge(coro):
            return asyncio.run(coro)

        char = {
            'name': 'Тест',
            'personality_prompt': 'Личность.',
            'system_commands_prompt': 'Команды.',
            'memory_prompt': 'Память.',
        }

        with patch.object(whispers.events, 'publish'), \
                patch.object(bot_logic.events, 'publish'), \
                patch.object(bot_logic.key_pool, 'get_status', return_value={}), \
                patch.object(character_utils, 'get_character', return_value=char):
            whispers.set_whisper(-100500, 'смени тему на шахматы')

            # 1) Если генерация упала с ошибкой, шёпот НЕ теряется.
            class _FastStop:
                def is_set(self): return False
                def wait(self, _s=None): return False

            with patch.object(bot_logic.model_fallbacks, 'generate', return_value=(None, '503', 'm')):
                outcome, _ = bot_logic.generate_auto_turn(
                    -100500, {'model_name': 'm', 'enable_auto_memory': False},
                    'c1', char, AutoChatState(), AutoChatDecision('incoming', marker=10),
                    _FastStop(), lambda *a, **k: None,
                    bridge=fake_bridge, get_history_fn=fake_history, get_info_fn=fake_info,
                    send_fn=lambda *a, **k: (True, None),
                )
            self.assertEqual(outcome, 'retry')
            self.assertIsNotNone(whispers.get_whisper(-100500))

            # 2) При успешной генерации и отправке шёпот попал в промпт и сбросился.
            def fake_gen(settings, model, prompt, *a, **k):
                captured_prompts.append(prompt)
                return 'кстати, как там шахматы?', None, model

            with patch.object(bot_logic.model_fallbacks, 'generate', side_effect=fake_gen):
                outcome, _ = bot_logic.generate_auto_turn(
                    -100500, {'model_name': 'm', 'enable_auto_memory': False},
                    'c1', char, AutoChatState(), AutoChatDecision('incoming', marker=10),
                    threading.Event(), lambda *a, **k: None,
                    bridge=fake_bridge, get_history_fn=fake_history, get_info_fn=fake_info,
                    send_fn=lambda *a, **k: (True, None),
                )
            self.assertEqual(outcome, 'sent')
            self.assertEqual(len(captured_prompts), 1)
            self.assertIn('### Что я хочу сейчас сделать:\nсмени тему на шахматы', captured_prompts[0])
            self.assertIsNone(whispers.get_whisper(-100500))

    def test_http_routes_set_get_clear(self):
        with patch.object(whispers.events, 'publish'), main.app.test_client() as client:
            r = client.post('/api/whisper/12345', json={'text': 'пожелай спокойной ночи'})
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.get_json()['whisper']['text'], 'пожелай спокойной ночи')

            r = client.get('/api/whisper/12345')
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.get_json()['whisper']['text'], 'пожелай спокойной ночи')

            r = client.post('/api/whisper/12345/clear')
            self.assertEqual(r.status_code, 200)
            self.assertIsNone(r.get_json()['whisper'])


if __name__ == '__main__':
    unittest.main()
