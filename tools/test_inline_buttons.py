"""Инлайн-кнопки: блок в истории, press(), журнал, нажатие и ход после правки. Без Telegram/API."""
import os as _os
import tempfile as _tempfile

_STATE_ROOT = _tempfile.mkdtemp(prefix='teeka_tests_')
for _name in ('AI_ROUTER_DIR', 'GEMINI_BUDGET_DIR', 'OPENAI_BUDGET_DIR'):
    _os.environ.setdefault(_name, _os.path.join(_STATE_ROOT, _name.lower()))

import asyncio
import threading
import unittest
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import patch

from telethon import errors
from telethon.tl import types

import auto_chat_cycle
import bot_logic
import character_utils
import events
import inline_buttons


def callback(text, data=b'x', password=False):
    return types.KeyboardInlineButton(
        text=text, type=types.InlineButtonTypeCallback(data=data, requires_password=password or None))


def url(text):
    return types.KeyboardInlineButton(text=text, type=types.InlineButtonTypeUrl(url='https://e.x'))


def markup(*rows):
    return types.ReplyInlineMarkup(rows=[types.KeyboardInlineButtonRow(buttons=list(r)) for r in rows])


PROPOSAL = markup([callback('Согласиться', b'yes'), callback('Отказаться', b'no')],
                  [url('Правила')])


class TempLogMixin:
    def setUp(self):
        self._dir = _tempfile.TemporaryDirectory()
        self._file = patch.object(inline_buttons, 'FILE', _os.path.join(self._dir.name, 'b.json'))
        self._file.start()
        inline_buttons._changed.clear()

    def tearDown(self):
        self._file.stop()
        self._dir.cleanup()


class HistoryBlockTests(TempLogMixin, unittest.TestCase):
    def test_rows_numbers_and_labels(self):
        block = inline_buttons.history_block(512, PROPOSAL)
        self.assertEqual(block, 'кнопки(512):\n[1] Согласиться | [2] Отказаться\n[3] Правила (ссылка)')

    def test_links_only_gives_no_block(self):
        self.assertEqual(inline_buttons.history_block(5, markup([url('Канал')])), '')
        self.assertEqual(inline_buttons.history_block(5, None), '')

    def test_password_button_is_not_pressable(self):
        block = inline_buttons.history_block(5, markup([callback('Ок'), callback('Передать', password=True)]))
        self.assertIn('[2] Передать (нельзя нажать)', block)

    def test_press_log_lines(self):
        inline_buttons.remember_press(-1, 512, 1, 'Согласиться', 'Поздравляем!')
        presses = inline_buttons.presses_for_chat(-1)
        block = inline_buttons.history_block(512, PROPOSAL, presses.get('512'))
        self.assertTrue(block.endswith('ты нажал(а) [1] «Согласиться», бот ответил: «Поздравляем!»'))

    def test_log_keeps_last_presses(self):
        for n in range(inline_buttons.PRESSES_PER_MESSAGE + 3):
            inline_buttons.remember_press(1, 2, n, 'x')
        self.assertEqual(len(inline_buttons.presses_for_chat(1)['2']), inline_buttons.PRESSES_PER_MESSAGE)


class ModelOutputTests(unittest.TestCase):
    def test_extract_number_and_text(self):
        text, presses = inline_buttons.extract_presses('ура!\npress(512)[1]\npress( 7 )[ «Отказаться» ]')
        self.assertEqual(text.strip(), 'ура!')
        self.assertEqual(presses, [(512, '1'), (7, 'Отказаться')])

    def test_bare_press_is_removed(self):
        text, presses = inline_buttons.extract_presses('ок press(512)')
        self.assertEqual(text.strip(), 'ок')
        self.assertEqual(presses, [])

    def test_copied_block_removed_discussion_kept(self):
        reply = ('нажму согласиться, ты чего\n'
                 'кнопки(512):\n[1] Согласиться | [2] Отказаться\n'
                 'ты нажал(а) [1] «Согласиться»\n'
                 'а кнопки там странные')
        self.assertEqual(inline_buttons.strip_copied_blocks(reply),
                         'нажму согласиться, ты чего\nа кнопки там странные')

    def test_inline_mention_of_buttons_kept(self):
        reply = 'кнопки(1) это шутка такая'
        self.assertEqual(inline_buttons.strip_copied_blocks(reply), reply)


class ResolveTests(unittest.TestCase):
    def test_by_number(self):
        number, button, error = inline_buttons.resolve_button(PROPOSAL, '2')
        self.assertEqual((number, button.text, error), (2, 'Отказаться', None))

    def test_by_text_case_insensitive(self):
        number, _, error = inline_buttons.resolve_button(PROPOSAL, 'согласиться')
        self.assertEqual((number, error), (1, None))

    def test_url_refused(self):
        _, _, error = inline_buttons.resolve_button(PROPOSAL, '3')
        self.assertIn('нельзя', error)

    def test_out_of_range_and_missing(self):
        self.assertIn('нет', inline_buttons.resolve_button(PROPOSAL, '9')[2])
        self.assertIn('не найдена', inline_buttons.resolve_button(PROPOSAL, 'Купить')[2])
        self.assertIn('нет инлайн-кнопок', inline_buttons.resolve_button(None, '1')[2])


def _message(mid, text, buttons, edit_date=None, sender=10):
    return SimpleNamespace(id=mid, message=text, reply_markup=buttons, edit_date=edit_date,
                           sender_id=sender)


class FakeClient:
    """await client(request) + get_messages/get_me/get_input_entity, как у Telethon."""

    def __init__(self, after, answer=None, raise_exc=None, newest=None):
        self.before = _message(512, 'Никита предложил вам выйти замуж', PROPOSAL)
        self.after, self.answer, self.raise_exc, self.newest = after, answer, raise_exc, newest
        self.request = None

    def is_connected(self):
        return True

    async def get_me(self):
        return SimpleNamespace(id=1)

    async def get_input_entity(self, chat_id):
        return 'peer'

    async def get_messages(self, chat_id, ids=None, limit=None):
        pressed = self.request is not None
        if limit == 1:
            return [self.newest if pressed and self.newest else self.before]
        return self.after if pressed else self.before

    async def __call__(self, request):
        self.request = request
        if self.raise_exc:
            raise self.raise_exc
        return self.answer


class PressTests(TempLogMixin, unittest.TestCase):
    def _press(self, client, choice='1'):
        async def run():
            with patch('telegram_utils.client', new=client), \
                 patch.object(inline_buttons, 'CHANGE_POLL_S', (0, 0)):
                return await inline_buttons.press_button(-5, 512, choice)
        return asyncio.run(run())

    def test_press_records_answer_and_change(self):
        client = FakeClient(_message(512, 'Вы теперь женаты!', None, edit_date=1),
                            answer=SimpleNamespace(message='Готово'))
        self.assertEqual(self._press(client), (True, None))
        self.assertEqual(client.request.data, b'yes')
        self.assertEqual(inline_buttons.presses_for_chat(-5)['512'][0]['answer'], 'Готово')
        self.assertEqual(inline_buttons.take_changed(-5), [512])
        self.assertEqual(inline_buttons.take_changed(-5), [])

    def test_timeout_still_counts_and_unchanged_message(self):
        client = FakeClient(_message(512, 'Никита предложил вам выйти замуж', PROPOSAL),
                            raise_exc=errors.BotResponseTimeoutError(request=None))
        ok, _ = self._press(client, 'Отказаться')
        self.assertTrue(ok)
        self.assertEqual(inline_buttons.presses_for_chat(-5)['512'][0]['n'], 2)
        self.assertEqual(inline_buttons.take_changed(-5), [])

    def test_new_bot_message_is_not_an_edit(self):
        client = FakeClient(_message(512, 'изменено', None, edit_date=1),
                            newest=_message(600, 'новое', None, sender=10))
        self.assertTrue(self._press(client)[0])
        self.assertEqual(inline_buttons.take_changed(-5), [])

    def test_link_is_not_pressed(self):
        client = FakeClient(None)
        ok, error = self._press(client, '3')
        self.assertFalse(ok)
        self.assertIn('нельзя', error)
        self.assertIsNone(client.request)


class SendReplyTests(TempLogMixin, unittest.TestCase):
    def _send(self, text, press_result=(True, None)):
        sent, pressed = [], []

        async def press(chat_id, message_id, choice):
            pressed.append((message_id, choice))
            return press_result

        async def text_send(_chat, value, settings=None, progress=None):
            sent.append(value)
            return True, None

        with patch.object(bot_logic, 'replace_standalone_sticker_names', side_effect=lambda t: t), \
             patch.object(bot_logic.inline_buttons, 'press_button', side_effect=press), \
             patch.object(bot_logic, 'send_telegram_message', side_effect=text_send), \
             patch.object(bot_logic, 'run_in_telegram_loop', side_effect=lambda coro, timeout=60: asyncio.run(coro)), \
             patch.object(bot_logic.time, 'sleep'):
            success, _ = bot_logic.send_generated_reply(
                -5, text, settings={'base_thinking_delay_s_min': 0, 'base_thinking_delay_s_max': 0})
        return success, sent, pressed

    def test_press_and_text(self):
        success, sent, pressed = self._send('press(512)[1]\nсогласна!')
        self.assertTrue(success)
        self.assertEqual(pressed, [(512, '1')])
        self.assertEqual(sent, ['согласна!'])

    def test_press_only(self):
        success, sent, pressed = self._send('press(512)[Отказаться]')
        self.assertTrue(success)
        self.assertEqual((sent, pressed), ([], [(512, 'Отказаться')]))

    def test_failed_press_does_not_cancel_text(self):
        success, sent, _ = self._send('press(512)[9] ну ладно', press_result=(False, 'нет кнопки'))
        self.assertTrue(success)
        self.assertEqual(sent, ['ну ладно'])

    def test_copied_block_not_sent(self):
        _, sent, pressed = self._send('кнопки(512):\n[1] Да | [2] Нет\nок')
        self.assertEqual((sent, pressed), (['ок'], []))


class PromptTests(unittest.TestCase):
    def _prompt(self, character, buttons):
        with patch.object(character_utils, 'get_character', return_value=character):
            return character_utils.get_full_prompt_for_character('c', inline_buttons=buttons)

    def test_only_with_buttons(self):
        character = {'system_commands_prompt': 'КОМАНДЫ', 'buttons_prompt': 'СВОЙ press'}
        self.assertNotIn('press', self._prompt(character, False))
        prompt = self._prompt(character, True)
        self.assertIn('СВОЙ press', prompt)
        self.assertLess(prompt.index('КОМАНДЫ'), prompt.index('СВОЙ press'))

    def test_empty_field_means_no_prompt(self):
        prompt = self._prompt({'system_commands_prompt': 'КОМАНДЫ', 'buttons_prompt': ''}, True)
        self.assertNotIn('press(', prompt)


class ExtraTurnTests(unittest.TestCase):
    def setUp(self):
        inline_buttons._changed.clear()

    def _run(self, changes):
        """changes - сколько раз подряд отправка «изменяет» сообщение с кнопками."""
        events_seen, prompts_flags = [], []
        remaining = {'n': changes}

        def send(chat_id, text, **kwargs):
            if remaining['n'] > 0:
                remaining['n'] -= 1
                inline_buttons.mark_changed(chat_id, 512)
            return True, None

        def generate(settings, model, prompt, history, *args, **kwargs):
            events_seen.append(history[-1]['parts'][0]['text'])
            return 'press(512)[1]', None, 'm'

        def full_prompt(*args, **kwargs):
            prompts_flags.append(kwargs.get('inline_buttons'))
            return 'BASE'

        async def get_info(chat_id): return None
        async def get_history(chat_id, limit, settings, acknowledge=True): return None

        def bridge(coro, timeout=60):
            name = coro.__name__
            coro.close()
            if name == 'get_info':
                return {'name': 'Чат'}, None
            return [{'role': 'user', 'message_id': 512, 'has_buttons': True,
                     'parts': [{'text': '(ID: 512)\nкнопки(512):\n[1] Да'}]}], None

        with patch.object(bot_logic.character_utils, 'get_full_prompt_for_character', side_effect=full_prompt), \
             patch.object(bot_logic.model_fallbacks, 'generate', side_effect=generate), \
             patch.object(bot_logic.key_pool, 'get_status', return_value={}), \
             patch.object(events, 'publish'):
            outcome, _ = bot_logic.generate_auto_turn(
                -5, {'model_name': 'm', 'enable_auto_memory': False}, 'c', {},
                auto_chat_cycle.AutoChatState(), auto_chat_cycle.AutoChatDecision('incoming', 512),
                threading.Event(), lambda *args, **kwargs: None,
                bridge=bridge, get_history_fn=get_history, get_info_fn=get_info, send_fn=send)
        return outcome, events_seen, prompts_flags

    def test_no_change_single_turn(self):
        outcome, seen, flags = self._run(0)
        self.assertEqual((outcome, len(seen), flags), ('sent', 1, [True]))

    def test_change_gives_one_more_turn(self):
        outcome, seen, _ = self._run(1)
        self.assertEqual(outcome, 'sent')
        self.assertEqual(len(seen), 2)
        self.assertIn('изменилось после твоего нажатия', seen[1])

    def test_chain_is_limited(self):
        _, seen, _ = self._run(100)
        self.assertEqual(len(seen), inline_buttons.BUTTON_TURNS_MAX + 1)


class HistoryIntegrationTests(TempLogMixin, unittest.TestCase):
    """Настоящий get_formatted_history на фейковом клиенте (ЛС, без медиа)."""

    def _history(self, messages):
        import telegram_utils

        class Client:
            def is_connected(self): return True
            async def is_user_authorized(self): return True
            async def get_messages(self, chat_id, limit=None, ids=None):
                return list(reversed(messages))

        def msg(mid, text, sender, markup=None, minute=0):
            return SimpleNamespace(id=mid, message=text, text=text, sender_id=sender, media=None,
                                   sticker=None, reactions=None, reply_to_msg_id=None,
                                   grouped_id=None, reply_markup=markup,
                                   date=datetime(2026, 11, 10, 12, minute))
        built = [msg(*m) for m in messages]
        messages[:] = built

        async def run():
            with patch.object(telegram_utils, 'client', Client()), \
                 patch.object(telegram_utils, 'my_id', 1), \
                 patch.object(telegram_utils, 'refresh_shared_stickers'):
                return await telegram_utils.get_formatted_history(
                    77, limit=5, settings={}, download_media=False, acknowledge=False)
        history, error = asyncio.run(run())
        self.assertIsNone(error)
        return history

    def test_block_flag_and_grouping(self):
        inline_buttons.remember_press(77, 11, 2, 'Отказаться')
        history = self._history([
            (10, 'привет', 5, None, 0),
            (11, 'Никита предложил вам выйти замуж', 5, PROPOSAL, 1),
            (12, 'ок', 1, None, 2),
        ])
        first, mine = history
        text = first['parts'][0]['text']
        self.assertTrue(first.get('has_buttons'))
        self.assertIn('{split}', text)
        self.assertIn('кнопки(11):\n[1] Согласиться | [2] Отказаться\n[3] Правила (ссылка)', text)
        self.assertIn('ты нажал(а) [2] «Отказаться»', text)
        self.assertNotIn('has_buttons', mine)

    def test_own_buttons_hidden(self):
        history = self._history([(10, 'моё', 1, PROPOSAL, 0)])
        self.assertNotIn('кнопки(', history[0]['parts'][0]['text'])
        self.assertNotIn('has_buttons', history[0])


if __name__ == '__main__':
    unittest.main()
