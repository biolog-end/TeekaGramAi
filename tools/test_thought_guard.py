"""Офлайн-проверки защиты от утечки внутренних рассуждений (thought_guard)."""

import os
import sys
import threading
import unittest
from unittest.mock import patch

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import bot_logic
import gemini_utils
import model_fallbacks
import sticker_guard
import thought_guard
from auto_chat_cycle import AutoChatDecision, AutoChatState


SCREENSHOT_LEAK = """[Видео] - не удалось...
- Реакции, команды и `{split}`.
- Бекграунд контекст и стиль (ктотакопс, overchess, worm).

let's check the rules and constraints:
- No intro words like "на самом деле", "по сути", "дело в том", "в общем". Never start with "Слушай".
- No colons :, semicolons ;. Rarely dashes - or –. Quotes only «».
- Emojis only 🤓, 🤑, 🥳, 🥶, 💀, 👁️, 🍕.
- Use `{split}` to separate short messages.
- Use `answer(ID)` to reply.
- Use `react(ID)[emoji]` for reactions.
- Use `sticker(...)` when it makes sense.

Let's look at the latest messages:
- PIGEON ГОЛУБЬ (121395): "Я ЕСЛИ ЗАХОЧУ ПРЕВЗОЙТИ ИХ ВСЕХ"
- Sae_no4 (121396): "Ураа я счастлив абсолютно брат"

We already reacted to 121396 with 🎉 and 121395 with 😎.
Now we need to reply to PIGEON ГОЛУБЬ.
Let's make sure we don't repeat "смерть в нищете", since the prompt says: "хватит в конце каждого сообщения писать и повторять одно и тоже раз за разом".

Let's draft:

ого, птица решила весь прямоугольник в щепки разнести... видеодискетта от такой мощи в осадок выпадет 💀
"""


class DetectThoughtLeakTests(unittest.TestCase):
    def test_catches_real_screenshot_leak(self):
        reason = thought_guard.detect_thought_leak(SCREENSHOT_LEAK)
        self.assertIsNotNone(reason)

    def test_catches_leak_without_protocol_commands(self):
        text = (
            "let's check the rules and constraints:\n"
            "- No intro words like \"на самом деле\".\n"
            "- Avoid repeating phrases too often.\n\n"
            "Let's look at the latest messages:\n"
            "- PIGEON ГОЛУБЬ (121395): \"Я ЕСЛИ ЗАХОЧУ\"\n\n"
            "Let's draft:\n"
            "ого, круто!"
        )
        self.assertIsNotNone(thought_guard.detect_thought_leak(text))

    def test_catches_xml_thought_tags_and_orphan_closing_tag(self):
        self.assertIsNotNone(thought_guard.detect_thought_leak("<thought>plan</thought>\nпривет"))
        self.assertIsNotNone(thought_guard.detect_thought_leak("plan text\n</thought>\nпривет"))
        self.assertIsNotNone(thought_guard.detect_thought_leak("<thinking>\n1. check\n</thinking>"))

    def test_catches_explicit_thinking_process_header(self):
        text = "Thinking Process:\n1. Greet the user.\n\nПривет!"
        self.assertIsNotNone(thought_guard.detect_thought_leak(text))
        self.assertIsNotNone(thought_guard.detect_thought_leak("**Thought Process:**\nOkay.\nПривет"))

    def test_catches_protocol_template_placeholders(self):
        self.assertIsNotNone(thought_guard.detect_thought_leak("Используй `{split}` между сообщениями"))
        self.assertIsNotNone(thought_guard.detect_thought_leak("Use react(ID)[emoji] for reactions"))
        self.assertIsNotNone(thought_guard.detect_thought_leak("Use answer(ID) to reply"))
        self.assertIsNotNone(thought_guard.detect_thought_leak("Use sticker(...) when it makes sense"))

    def test_catches_prompt_echo_combined_with_meta_planning(self):
        system_prompt = (
            "### Правила:\n"
            "хватит в конце каждого сообщения писать одну и ту же фразу про слона\n"
            "### Сейчас:\n"
            "Сообщение 1: Привет давай дружить ты очень крутой"
        )
        leaked = (
            "Let's draft:\n"
            "Не буду повторять \"хватит в конце каждого сообщения писать одну и ту же фразу про слона\".\n"
            "привет!"
        )
        self.assertIsNotNone(thought_guard.detect_thought_leak(leaked, system_prompt))

    def test_allows_normal_russian_reply_and_valid_bot_commands(self):
        normal = (
            "react(121395)[🔥]\n"
            "answer[привет друг как дела]<Вася>(121395)\n"
            "ого, птица решила весь прямоугольник в щепки разнести 💀\n"
            "{split}\n"
            "видеодискетта от такой мощи в осадок выпадет\n"
            "sticker(happy_cat)"
        )
        self.assertIsNone(thought_guard.detect_thought_leak(normal))

    def test_allows_normal_english_chat_and_single_meta_word(self):
        self.assertIsNone(thought_guard.detect_thought_leak(
            "Let's check out this new demo tomorrow! No worries about the bug."
        ))
        self.assertIsNone(thought_guard.detect_thought_leak(
            "я вчера спросил у нейроводов про системный промпт, смешно вышло"
        ))

    def test_ignores_quotes_from_current_chat_section_of_system_prompt(self):
        system_prompt = (
            "### Правила:\nБудь дружелюбным.\n"
            "### Сейчас:\n"
            "Сообщение 1: Привет давай дружить ты очень крутой я восхищаюсь"
        )
        reply = (
            "Let's draft: шутка!\n"
            "ты сам писал \"Привет давай дружить ты очень крутой я восхищаюсь\" 😂"
        )
        # Only meta_planning matches once; quoting from ### Сейчас: does not count as prompt_echo.
        self.assertIsNone(thought_guard.detect_thought_leak(reply, system_prompt))


class RetryAndSendGuardTests(unittest.TestCase):
    def test_build_generation_config_preserves_user_temperature_with_thinking(self):
        cfg = gemini_utils.build_generation_config(
            {'temperature': 2.0, 'enable_thinking': True}, 'gemini-3.5-flash-lite'
        )
        self.assertTrue(cfg['thinking'])
        self.assertEqual(cfg['temperature'], 2.0)

    def test_sticker_guard_retries_with_same_config_and_succeeds(self):
        configs = []

        def fake_gen(model_name, system_prompt, chat_history, config=None, **kwargs):
            configs.append(dict(config or {}))
            if len(configs) == 1:
                return SCREENSHOT_LEAK, None
            return "ого, вот это мощь 💀", None

        with patch.object(sticker_guard.gemini_utils, 'generate_chat_reply_original', side_effect=fake_gen):
            text, err = sticker_guard.generate_with_sticker_guard(
                'gemini-3.5-flash-lite', 'sys', [{'role': 'user', 'parts': [{'text': 'hi'}]}],
                config={'temperature': 2.0, 'thinking': True}, chat_id=-100
            )

        self.assertIsNone(err)
        self.assertEqual(text, "ого, вот это мощь 💀")
        self.assertEqual(len(configs), 2)
        self.assertEqual(configs[0]['temperature'], 2.0)
        self.assertEqual(configs[1]['temperature'], 2.0)

    def test_sticker_guard_blocks_repeated_leak_and_triggers_model_fallback(self):
        calls = []

        def fake_gen(model_name, system_prompt, chat_history, config=None, **kwargs):
            calls.append(model_name)
            if model_name == 'gemini-3.5-flash-lite':
                return SCREENSHOT_LEAK, None
            return "нормальный ответ от запасной модели", None

        settings = {
            'auto_fallback_enabled': True,
            'auto_fallback_models': ['gemini-3.5-flash-lite', 'gemini-3.8-flash'],
            'enable_thinking': True,
            'temperature': 2.0,
        }
        with patch.object(sticker_guard.gemini_utils, 'generate_chat_reply_original', side_effect=fake_gen), \
             patch.object(model_fallbacks.events, 'publish'):
            text, err, used = model_fallbacks.generate(
                settings, 'gemini-3.5-flash-lite', 'sys',
                [{'role': 'user', 'parts': [{'text': 'hi'}]}],
                -100, None, threading.Event(),
                generate_fn=sticker_guard.generate_with_sticker_guard,
                config_fn=gemini_utils.build_generation_config,
            )

        self.assertIsNone(err)
        self.assertEqual(used, 'gemini-3.8-flash')
        self.assertEqual(text, "нормальный ответ от запасной модели")
        # 2 tries on first model (initial + safe retry), then fallback to second model.
        self.assertEqual(calls, ['gemini-3.5-flash-lite', 'gemini-3.5-flash-lite', 'gemini-3.8-flash'])

    def test_auto_turn_blocks_leaked_reply_before_sending(self):
        sent = []
        events_log = []

        async def fake_history(*_a, **_k):
            return [{'role': 'user', 'message_id': 121395, 'parts': [{'text': 'привет'}]}], None

        async def fake_info(*_a, **_k):
            return {'name': 'Тест'}, None

        def fake_bridge(coro):
            import asyncio
            return asyncio.run(coro)

        with patch.object(bot_logic.model_fallbacks, 'generate', return_value=(SCREENSHOT_LEAK, None, 'gemini-3.5-flash-lite')), \
             patch.object(bot_logic.character_utils, 'get_full_prompt_for_character', return_value='sys prompt'), \
             patch.object(bot_logic.events, 'publish'), \
             patch.object(bot_logic.key_pool, 'get_status', return_value={}):
            outcome, action = bot_logic.generate_auto_turn(
                -100,
                {'model_name': 'gemini-3.5-flash-lite', 'enable_auto_memory': False},
                'char-1',
                {'name': 'Перс'},
                AutoChatState(),
                AutoChatDecision('incoming', marker=121395),
                threading.Event(),
                lambda phase, msg, **kw: events_log.append((phase, msg)),
                bridge=fake_bridge,
                get_history_fn=fake_history,
                get_info_fn=fake_info,
                send_fn=lambda *a, **k: (sent.append((a, k)) or (True, None)),
            )

        self.assertEqual(outcome, 'retry')
        self.assertIsNone(action)
        self.assertEqual(sent, [])
        self.assertTrue(any(phase == 'error' and 'рассужден' in msg for phase, msg in events_log))


if __name__ == '__main__':
    unittest.main()
