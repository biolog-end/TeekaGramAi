"""Клавиатура бота под полем ввода и меню команд. Без Telegram/API."""
import os as _os
import tempfile as _tempfile

_STATE_ROOT = _tempfile.mkdtemp(prefix='teeka_tests_')
for _name in ('AI_ROUTER_DIR', 'GEMINI_BUDGET_DIR', 'OPENAI_BUDGET_DIR'):
    _os.environ.setdefault(_name, _os.path.join(_STATE_ROOT, _name.lower()))

import asyncio
import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from telethon.tl import types

import bot_logic
import bot_menu
import character_utils
import telegram_utils

BOT_ID, ME = 777, 1


def keyboard(*rows, single_use=False):
    return types.ReplyKeyboardMarkup(
        rows=[types.KeyboardButtonRow(buttons=list(row)) for row in rows], single_use=single_use or None)


def text_button(text):
    return types.KeyboardButton(text=text, type=types.ButtonTypeDefault())


def phone_button(text):
    return types.KeyboardButton(text=text, type=types.ButtonTypeRequestPhone())


def message(msg_id, sender=BOT_ID, text='', markup=None, bot=True):
    chat = SimpleNamespace(bot=bot)
    return SimpleNamespace(id=msg_id, sender_id=sender, out=sender == ME, message=text,
                           reply_markup=markup, chat=chat)


MENU = keyboard([text_button('🍕 Выбрать пиццу'), text_button('🌍 Сменить язык')],
                [text_button('Помощь (FAQ)'), phone_button('Мой номер')])


def set_keyboard(chat_id, markup):
    bot_menu._keyboards[chat_id] = {**bot_menu.keyboard_state(markup), 'newest': 0}


class TempFileCase(unittest.TestCase):
    def setUp(self):
        self.dir = _tempfile.mkdtemp(prefix='teeka_menu_')
        patcher = patch.object(bot_menu, 'FILE', os.path.join(self.dir, 'keyboard_presses.json'))
        patcher.start()
        self.addCleanup(patcher.stop)
        bot_menu._keyboards.clear()
        bot_menu._commands.clear()


class KeyboardTests(TempFileCase):
    def test_buttons_text_marks_unpressable(self):
        set_keyboard(5, MENU)
        self.assertEqual(bot_menu.buttons_text(5),
                         '[1] 🍕 Выбрать пиццу\n[2] 🌍 Сменить язык\n[3] Помощь (FAQ)\n'
                         '[4] Мой номер (нельзя нажать)')

    def test_no_pressable_buttons_no_text(self):
        set_keyboard(5, keyboard([phone_button('Номер')]))
        self.assertEqual(bot_menu.buttons_text(5), '')

    def test_latest_markup_wins_and_hide_removes(self):
        messages = [message(3, markup=types.ReplyKeyboardHide()), message(2, markup=MENU)]
        self.assertEqual(bot_menu._scan(messages, ME), (True, {}))
        found, state = bot_menu._scan(messages[1:], ME)
        self.assertTrue(found)
        self.assertEqual(len(state['buttons']), 4)

    def test_inline_markup_is_not_keyboard(self):
        inline = types.ReplyInlineMarkup(rows=[])
        self.assertEqual(bot_menu._scan([message(2, markup=inline)], ME), (False, {}))

    def test_single_use_hidden_after_press(self):
        single = keyboard([text_button('Да'), text_button('Нет')], single_use=True)
        self.assertEqual(bot_menu._scan([message(3, ME, 'Да'), message(2, markup=single)], ME), (True, {}))
        found, state = bot_menu._scan([message(3, ME, 'привет'), message(2, markup=single)], ME)
        self.assertTrue(state['buttons'])


class ExtractTests(TempFileCase):
    def test_untouched_without_keyboard(self):
        self.assertEqual(bot_menu.extract_presses(5, 'игра keyboard_p(4) топ'),
                         ('игра keyboard_p(4) топ', []))

    def test_number_text_and_parens(self):
        set_keyboard(5, MENU)
        text, choices = bot_menu.extract_presses(
            5, 'keyboard_p(1)\nkeyboard_p( Помощь (FAQ) )\nkeyboard_p("🌍 Сменить язык") ок')
        self.assertEqual(choices, ['1', 'Помощь (FAQ)', '"🌍 Сменить язык"'])
        self.assertEqual(text.split(), ['ок'])

    def test_resolve(self):
        buttons = bot_menu.keyboard_state(MENU)['buttons']
        self.assertEqual(bot_menu.resolve(buttons, '2')[:2], (2, '🌍 Сменить язык'))
        self.assertEqual(bot_menu.resolve(buttons, '«пиццу»')[:2], (1, '🍕 Выбрать пиццу'))
        self.assertIn('нельзя', bot_menu.resolve(buttons, '4')[2])
        self.assertIn('нет', bot_menu.resolve(buttons, '9')[2])
        self.assertIn('не найдена', bot_menu.resolve(buttons, 'суши')[2])


class PressTests(TempFileCase):
    def _client(self, sent_id=50):
        sent = []

        async def send_message(chat_id, text):
            sent.append((chat_id, text))
            return SimpleNamespace(id=sent_id)

        client = SimpleNamespace(is_connected=lambda: True, send_message=send_message)
        return client, sent

    def test_press_sends_label_and_logs(self):
        set_keyboard(5, MENU)
        client, sent = self._client()
        with patch.object(telegram_utils, 'client', client):
            self.assertEqual(asyncio.run(bot_menu.press(5, '1')), (True, None))
        self.assertEqual(sent, [(5, '🍕 Выбрать пиццу')])
        presses = bot_menu.presses_for_chat(5)
        self.assertEqual(bot_menu.history_text(50, presses), 'keyboard_p(🍕 Выбрать пиццу)')
        self.assertIsNone(bot_menu.history_text(51, presses))

    def test_press_refused_for_phone(self):
        set_keyboard(5, MENU)
        client, sent = self._client()
        with patch.object(telegram_utils, 'client', client):
            ok, error = asyncio.run(bot_menu.press(5, 'Мой номер'))
        self.assertFalse(ok)
        self.assertEqual(sent, [])

    def test_single_use_cleared_after_press(self):
        set_keyboard(5, keyboard([text_button('Да')], single_use=True))
        client, _ = self._client()
        with patch.object(telegram_utils, 'client', client):
            asyncio.run(bot_menu.press(5, 'Да'))
        self.assertEqual(bot_menu.buttons_text(5), '')


class RefreshTests(TempFileCase):
    def _client(self, older=(), commands=()):
        calls = {'history': 0, 'full': 0}

        async def get_messages(chat_id, limit=None, offset_id=None):
            calls['history'] += 1
            return list(older)

        async def get_input_entity(chat_id):
            return chat_id

        async def call(request):
            calls['full'] += 1
            info = types.BotInfo(commands=[types.BotCommand(c, d) for c, d in commands])
            return SimpleNamespace(full_user=SimpleNamespace(bot_info=info))

        client = SimpleNamespace(get_messages=get_messages, get_input_entity=get_input_entity)
        return _Callable(client, call), calls

    def test_not_a_bot(self):
        bot_menu._keyboards[5] = {'buttons': [{'text': 'x', 'pressable': True}]}
        client, calls = self._client()
        asyncio.run(bot_menu.refresh(client, 5, [message(2, markup=MENU, bot=False)], ME))
        self.assertEqual(bot_menu.buttons_text(5), '')
        self.assertEqual(calls, {'history': 0, 'full': 0})

    def test_deep_scan_and_commands_cached(self):
        client, calls = self._client(older=[message(1, markup=MENU)],
                                     commands=[('start', 'запустить бота'), ('help', '')])
        asyncio.run(bot_menu.refresh(client, 5, [message(2, text='привет')], ME))
        self.assertIn('[1] 🍕 Выбрать пиццу', bot_menu.buttons_text(5))
        self.assertEqual(bot_menu.commands_text(5), '/start - запустить бота\n/help')
        asyncio.run(bot_menu.refresh(client, 5, [message(2, text='привет')], ME))
        self.assertEqual(calls, {'history': 1, 'full': 1})


class _Callable:
    """Клиент Telethon вызывается как функция: client(request)."""

    def __init__(self, inner, call):
        self._inner, self._call = inner, call

    def __getattr__(self, name):
        return getattr(self._inner, name)

    def __call__(self, request):
        return self._call(request)


class PromptTests(unittest.TestCase):
    CHARACTER = {'system_commands_prompt': 'КОМАНДЫ',
                 'keyboard_prompt': 'Кнопки:\n{buttons}\nжми keyboard_p(N)',
                 'bot_commands_prompt': 'Команды бота:\n{commands}'}

    def _prompt(self, character=None, **kwargs):
        with patch.object(character_utils, 'get_character', return_value=character or self.CHARACTER):
            return character_utils.get_full_prompt_for_character('c', **kwargs)

    def test_sections_only_when_present(self):
        prompt = self._prompt()
        self.assertNotIn('keyboard_p', prompt)
        self.assertNotIn('Команды бота', prompt)

    def test_placeholders_filled_after_system_commands(self):
        prompt = self._prompt(bot_keyboard='[1] Да', bot_commands='/start - старт')
        self.assertIn('Кнопки:\n[1] Да\nжми keyboard_p(N)', prompt)
        self.assertIn('Команды бота:\n/start - старт', prompt)
        self.assertLess(prompt.index('КОМАНДЫ'), prompt.index('Команды бота'))

    def test_empty_field_means_no_prompt(self):
        prompt = self._prompt({'system_commands_prompt': 'КОМАНДЫ', 'keyboard_prompt': ''},
                              bot_keyboard='[1] Да')
        self.assertNotIn('[1] Да', prompt)

    def test_new_character_gets_defaults(self):
        self.assertIn('{buttons}', character_utils.DEFAULT_KEYBOARD_PROMPT)
        self.assertIn('{commands}', character_utils.DEFAULT_BOT_COMMANDS_PROMPT)


class SendTests(TempFileCase):
    def _send(self, text):
        sent, pressed = [], []

        async def press(chat_id, choice):
            pressed.append(choice)
            return True, None

        async def text_send(_chat, value, settings=None, progress=None):
            sent.append(value)
            return True, None

        with patch.object(bot_logic, 'replace_standalone_sticker_names', side_effect=lambda t: t), \
             patch.object(bot_logic.bot_menu, 'press', side_effect=press), \
             patch.object(bot_logic, 'send_telegram_message', side_effect=text_send), \
             patch.object(bot_logic, 'run_in_telegram_loop', side_effect=lambda coro, timeout=60: asyncio.run(coro)), \
             patch.object(bot_logic.time, 'sleep'):
            success, _ = bot_logic.send_generated_reply(
                5, text, settings={'base_thinking_delay_s_min': 0, 'base_thinking_delay_s_max': 0})
        return success, sent, pressed

    def test_press_only(self):
        set_keyboard(5, MENU)
        self.assertEqual(self._send('keyboard_p(2)'), (True, [], ['2']))

    def test_press_and_text(self):
        set_keyboard(5, MENU)
        self.assertEqual(self._send('keyboard_p(1)\nхочу пиццу'), (True, ['хочу пиццу'], ['1']))

    def test_literal_without_keyboard(self):
        self.assertEqual(self._send('играл в keyboard_p(4)?'), (True, ['играл в keyboard_p(4)?'], []))


if __name__ == '__main__':
    unittest.main()
