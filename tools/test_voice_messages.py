"""Голосовые сообщения без Telegram и сети: разбор voice(), улучшение, Opus, псевдо-запись, якорь."""
import os as _os
import tempfile as _tempfile

# Общие ключи и счётчики пользователя тесты не трогают.
_STATE_ROOT = _tempfile.mkdtemp(prefix='teeka_tests_')
for _name in ('AI_ROUTER_DIR', 'GEMINI_BUDGET_DIR', 'OPENAI_BUDGET_DIR'):
    _os.environ.setdefault(_name, _os.path.join(_STATE_ROOT, _name.lower()))

import asyncio
import json
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import numpy as np
from telethon.tl.types import InputPeerUser

import ai_router
import bot_logic
import character_utils
import main
import settings_manager
import telegram_utils
import voice_history
import voice_messages


class FakeAction:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


def _bridge(coro, timeout=60):
    return asyncio.run(coro)


class ParseTests(unittest.TestCase):
    def test_split_voice(self):
        split = voice_messages.split_voice
        self.assertEqual(split('привет'), [('text', 'привет')])
        self.assertEqual(split('voice(как дела? ну)))'), [('voice', 'как дела? ну))')])
        self.assertEqual(split('до voice(а) потом voice(б)'),
                         [('text', 'до'), ('voice', 'а'), ('text', 'потом'), ('voice', 'б')])
        self.assertEqual(split('voice(без скобки'), [('voice', 'без скобки')])
        self.assertEqual(split('invoice(12)'), [('text', 'invoice(12)')])

    def test_split_voice_without_split_separator(self):
        split = voice_messages.split_voice
        self.assertEqual(split('Привет!\nvoice(как дела)\nПока)'),
                         [('text', 'Привет!'), ('voice', 'как дела'), ('text', 'Пока)')])
        self.assertEqual(split('voice(привет) а это (пояснение)'),
                         [('voice', 'привет'), ('text', 'а это (пояснение)')])
        self.assertEqual(split('voice(привет)) как ты) скучаю)'), [('voice', 'привет)) как ты) скучаю')])
        self.assertEqual(split('voice(смотри (это важно) да)'), [('voice', 'смотри (это важно) да')])
        self.assertEqual(split('voice(грустно(( ну ладно :( ок)'), [('voice', 'грустно(( ну ладно :( ок')])
        self.assertEqual(split('voice(Привет!\nСлушай, как ты?)\nПока'),
                         [('voice', 'Привет!\nСлушай, как ты?'), ('text', 'Пока')])
        self.assertEqual(split('`voice(привет)`'), [('voice', 'привет')])
        self.assertEqual(split('voice("ну привет")'), [('voice', 'ну привет')])
        self.assertEqual(split('voice(«ну» и «привет»)'), [('voice', '«ну» и «привет»')])
        self.assertEqual(split('voice(привет (как дела)'), [('voice', 'привет (как дела')])

    def test_reply_splits_voice_into_tasks(self):
        sent = []

        async def voice_send(_chat, text, settings=None, progress=None):
            sent.append(('voice', text))
            return True, None

        async def text_send(_chat, text, settings=None, progress=None):
            sent.append(('text', text))
            return True, None

        with patch.object(bot_logic, 'replace_standalone_sticker_names', side_effect=lambda text: text), \
             patch.object(bot_logic, 'send_voice_message', side_effect=voice_send), \
             patch.object(bot_logic, 'send_telegram_message', side_effect=text_send), \
             patch.object(bot_logic, 'run_in_telegram_loop', side_effect=_bridge), \
             patch.object(bot_logic.time, 'sleep'):
            result = bot_logic.send_generated_reply(
                -900, 'привет{split}answer(5)\nvoice([sad] ну как ты))){split}текст voice(б) хвост',
                settings={'base_thinking_delay_s_min': 0, 'base_thinking_delay_s_max': 0})
        self.assertEqual(result, (True, None))
        self.assertEqual(sent, [('text', 'привет'), ('voice', 'answer(5)\n[sad] ну как ты))'),
                                ('text', 'текст'), ('voice', 'б'), ('text', 'хвост')])


class EnhanceTests(unittest.TestCase):
    def _enhance(self, reply=None, error=None, text='Ну ты даёшь. Ладно, приезжай.'):
        def generate(*args, **kwargs):
            if error:
                raise error
            return SimpleNamespace(text=reply, model='gpt-5.4')
        with patch.object(voice_messages, 'enhance_chain', return_value=['gpt-5.4']), \
             patch.object(voice_messages.ai_router, 'generate', side_effect=generate) as call:
            return voice_messages.enhance(
                text, 'собеседник: опоздал',
                {'voice_enhance_prompt': voice_messages.DEFAULT_ENHANCE_PROMPT}), call

    def test_tags_accepted_when_words_unchanged(self):
        (text, note), call = self._enhance('[sighs] Ну ты даёшь [short pause]. [warm] Ладно, приезжай.')
        self.assertEqual(text, '[sighs] Ну ты даёшь [short pause]. [warm] Ладно, приезжай.')
        self.assertIsNone(note)
        self.assertEqual(call.call_args.kwargs['chain'], ['gpt-5.4'])
        self.assertIn('собеседник: опоздал', call.call_args.args[0])
        self.assertIn('НЕ МЕНЯЙ ТЕКСТ', call.call_args.kwargs['system'])

    def test_changed_text_falls_back_to_original(self):
        (text, note), _ = self._enhance('[sad] Ну ты даёшь. Ладно, приходи.')
        self.assertEqual(text, 'Ну ты даёшь. Ладно, приезжай.')
        self.assertIn('изменила текст', note)

    def test_russian_tags_dropped_and_errors_fall_back(self):
        (text, note), _ = self._enhance('[грустно] Ну ты даёшь. [laughs] Ладно, приезжай.')
        self.assertEqual(text, 'Ну ты даёшь. [laughs] Ладно, приезжай.')
        self.assertIsNone(note)
        (text, note), _ = self._enhance(error=ai_router.KeysBusyError('все ключи на паузе'))
        self.assertEqual(text, 'Ну ты даёшь. Ладно, приезжай.')
        self.assertIn('все ключи на паузе', note)

    def test_custom_prompt_and_chains(self):
        with patch.object(voice_messages, 'enhance_chain', return_value=['gpt-5.4']), \
             patch.object(voice_messages.ai_router, 'generate',
                          return_value=SimpleNamespace(text='да', model='gpt-5.4')) as call:
            voice_messages.enhance('да', '', {'voice_enhance_prompt': 'мой гайд'})
            self.assertEqual(call.call_args.kwargs['system'], 'мой гайд')
            self.assertEqual(call.call_args.kwargs['chain'], ['gpt-5.4'])
            voice_messages.enhance('да', '', {'voice_enhance_model': ' gemini-3.8-flash '})
            self.assertEqual(call.call_args.kwargs['chain'], ['gemini-3.8-flash'])
        with patch.object(voice_messages.ai_router, 'default_tts_chain', return_value=['a', 'b', 'c']):
            self.assertEqual(voice_messages.tts_chain('b'), ['b', 'a', 'c'])
            self.assertEqual(voice_messages.tts_chain('x'), ['x', 'a', 'b', 'c'])
        budget = SimpleNamespace(models=lambda: [
            {'id': 'mini', 'free_group': 'small', 'rank': 1}, {'id': 'paid', 'free_group': None, 'rank': 0},
            {'id': 'big2', 'free_group': 'large', 'rank': 9}, {'id': 'big1', 'free_group': 'large', 'rank': 5}])
        with patch.object(voice_messages.providers, 'budget', return_value=budget):
            self.assertEqual(voice_messages.enhance_chain(), ['big1', 'big2', 'mini'])


class AudioTests(unittest.TestCase):
    def test_opus_and_waveform(self):
        pcm = (np.sin(np.arange(24000) * 2 * np.pi * 220 / 24000) * np.linspace(0, 12000, 24000)).astype('<i2').tobytes()
        ogg = voice_messages.to_ogg_opus(pcm, 24000)
        self.assertTrue(ogg.startswith(b'OggS'))
        self.assertIn(b'OpusHead', ogg[:200])
        from telethon.utils import decode_waveform
        levels = decode_waveform(voice_messages.waveform(pcm))
        self.assertEqual(len(levels), 100)
        self.assertEqual(max(levels), 31)
        self.assertLess(levels[0], levels[-1])
        self.assertEqual(voice_messages.waveform(b''), b'')

    def test_record_schedule(self):
        rng = SimpleNamespace(random=lambda: 0.5, uniform=lambda low, high: (low, high))
        self.assertEqual(voice_messages.record_break_s({'voice_record_break_chance': 0.4}, rng), 0.0)
        self.assertEqual(voice_messages.record_break_s({'voice_record_break_chance': 0.6,
                                                        'voice_record_break_s_min': 3, 'voice_record_break_s_max': 1}, rng),
                         (3.0, 3.0))
        self.assertEqual(voice_messages.record_attempt_s({'voice_record_attempt_s_min': 0}, rng), (0.5, 6.0))


class SendVoiceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.seen = []
        self.progress = lambda phase, message, **kw: self.seen.append({'phase': phase, **kw})
        self.client = SimpleNamespace(
            is_connected=lambda: True, get_input_entity=AsyncMock(return_value=InputPeerUser(1, 2)),
            get_messages=AsyncMock(return_value=SimpleNamespace(id=9, chat_id=-900)),
            action=lambda *args: FakeAction(), send_file=AsyncMock(return_value=SimpleNamespace(id=77)))
        self.settings = {'voice_record_break_chance': 1}

    def _prepared(self, *args):
        time.sleep(0.3)
        return {'text': '[sad] ну как ты', 'enhanced': True, 'ogg': b'OggS-fake', 'duration_s': 2.4,
                'waveform': b'\x01\x02', 'model': 'gemini-3.8-flash-tts', 'voice': 'Puck', 'notes': []}

    async def test_pseudo_recording_then_exact_take_and_anchor(self):
        real_sleep = asyncio.sleep
        sleeps = []

        async def sleep(seconds, *args):
            sleeps.append(seconds)
            await real_sleep(0)

        with patch.object(telegram_utils, 'client', self.client), \
             patch.object(voice_messages, 'prepare', side_effect=self._prepared), \
             patch.object(voice_messages, 'record_attempt_s', return_value=0.05), \
             patch.object(voice_messages, 'record_break_s', return_value=0.01), \
             patch.object(telegram_utils.asyncio, 'sleep', side_effect=sleep), \
             patch.object(voice_history, 'remember') as remember:
            result = await telegram_utils.send_voice_message(-900, 'answer(9)\nну как ты', self.settings, self.progress)
        self.assertEqual(result, (True, None))
        phases = [item['phase'] for item in self.seen]
        self.assertIn('voice_break', phases)
        self.assertGreater(phases.count('recording_voice'), 2)
        final = [item for item in self.seen if item['phase'] == 'recording_voice'][-1]
        self.assertEqual(final['duration_s'], 2.4)
        self.assertEqual(sleeps[-1], 2.4)
        kwargs = self.client.send_file.await_args.kwargs
        self.assertTrue(kwargs['voice_note'])
        self.assertEqual(kwargs['reply_to'], 9)
        self.assertEqual(kwargs['attributes'][0].duration, 2)
        self.assertTrue(kwargs['attributes'][0].voice)
        self.assertEqual(kwargs['file'].read(), b'OggS-fake')
        remember.assert_called_once()
        self.assertEqual(remember.call_args.args, (-900, 77, '[sad] ну как ты'))
        self.assertEqual(remember.call_args.kwargs['original'], 'ну как ты')

    async def test_failed_synthesis_sends_text(self):
        with patch.object(telegram_utils, 'client', self.client), \
             patch.object(voice_messages, 'prepare', side_effect=ai_router.KeysBusyError('квота')), \
             patch.object(voice_messages, 'record_attempt_s', return_value=0.05), \
             patch.object(telegram_utils, 'send_telegram_message', new_callable=AsyncMock,
                          return_value=(True, None)) as text_send:
            result = await telegram_utils.send_voice_message(-900, 'answer(9)\n[sighs] ну как ты', {}, self.progress)
        self.assertEqual(result, (True, None))
        text_send.assert_awaited_once_with(-900, 'answer(9)\nну как ты', {}, self.progress)
        self.client.send_file.assert_not_awaited()
        self.assertIn('voice_failed', [item['phase'] for item in self.seen])

    async def test_stop_event_cancels(self):
        stop = threading.Event()
        stop.set()
        with patch.object(telegram_utils, 'client', self.client), \
             patch.object(voice_messages, 'prepare', side_effect=self._prepared):
            ok, message = await telegram_utils.send_voice_message(-900, 'да', {'_send_stop_event': stop})
        self.assertFalse(ok)
        self.assertIn('отменена', message)
        self.client.send_file.assert_not_awaited()


class AnchorTests(unittest.TestCase):
    def test_history_shows_own_voice_as_command(self):
        from datetime import datetime
        message = SimpleNamespace(id=50, date=datetime(2026, 10, 28, 12), sender_id=1, sender=None, out=True,
                                  message='', text='', reply_to_msg_id=None, reactions=None,
                                  media=SimpleNamespace(), sticker=None, grouped_id=None)
        fake_client = SimpleNamespace(is_connected=lambda: True, is_user_authorized=AsyncMock(return_value=True),
                                      get_messages=AsyncMock(return_value=[message]),
                                      send_read_acknowledge=AsyncMock())
        with patch.object(telegram_utils, 'client', fake_client), \
             patch.object(telegram_utils, 'my_id', 1), \
             patch.object(telegram_utils, 'refresh_shared_stickers'), \
             patch.object(telegram_utils.image_history, 'for_chat', return_value={}), \
             patch.object(voice_history, 'for_chat', return_value={'50': {'text': '[laughs] ну привет'}}):
            history, error = asyncio.run(telegram_utils.get_formatted_history(55, limit=1, settings={},
                                                                              download_media=False))
        self.assertIsNone(error)
        self.assertEqual(history[0]['role'], 'model')
        self.assertTrue(history[0]['parts'][0]['text'].endswith('voice([laughs] ну привет)'))

    def test_store_and_transcript(self):
        with _tempfile.TemporaryDirectory() as folder, \
             patch.object(voice_history, 'FILE', _os.path.join(folder, 'voice.json')):
            voice_history.remember(-5, 12, 'привет', model='m', original=None)
            self.assertEqual(voice_history.spoken_text(-5, 12), 'привет')
            self.assertIsNone(voice_history.spoken_text(-5, 13))
            with open(voice_history.FILE, encoding='utf-8') as stream:
                self.assertNotIn('original', json.load(stream)['-5']['12'])

            async def iter_messages(_chat, limit):
                for msg in (SimpleNamespace(id=13, out=False, message='а ты?', sender=SimpleNamespace(first_name='Аня')),
                            SimpleNamespace(id=12, out=True, message='', sender=None),
                            SimpleNamespace(id=11, out=False, message='', sender=None)):
                    yield msg
            transcript = asyncio.run(voice_messages.plain_transcript(
                SimpleNamespace(iter_messages=iter_messages), -5, 10))
        self.assertEqual(transcript, 'ты (голосовое): привет\nАня: а ты?')


class ListenedTests(unittest.TestCase):
    """Чужое голосовое или кружок становится прослушанным, когда прогрузилось."""

    def setUp(self):
        telegram_utils._listen_pending.clear()
        telegram_utils._media_download_tasks.clear()

    def _message(self, message_id, *, round_video=False, channel=False, out=False, unread=True):
        from datetime import datetime
        from telethon.tl.types import (DocumentAttributeAudio, DocumentAttributeVideo,
                                       MessageMediaDocument, PeerChannel, PeerUser)
        if round_video:
            document = SimpleNamespace(mime_type='video/mp4', attributes=[
                DocumentAttributeVideo(duration=3, w=240, h=240, round_message=True)])
        else:
            document = SimpleNamespace(mime_type='audio/ogg', attributes=[
                DocumentAttributeAudio(duration=3, voice=True)])
        return SimpleNamespace(
            id=message_id, date=datetime(2026, 10, 28, 12), sender_id=1 if out else 2,
            sender=SimpleNamespace(first_name='Аня', last_name=''), out=out, media_unread=unread,
            voice=None if round_video else document, video_note=document if round_video else None,
            peer_id=PeerChannel(1234) if channel else PeerUser(2),
            message='', text='', reply_to_msg_id=None, reactions=None,
            media=MessageMediaDocument(document=document), sticker=None, grouped_id=None,
            download_media=AsyncMock(return_value=b'media-bytes'))

    def _requests(self, chat_id, message, acknowledge=True, cached=False):
        fake_client = AsyncMock()
        fake_client.is_connected = lambda: True
        fake_client.is_user_authorized = AsyncMock(return_value=True)
        fake_client.get_messages = AsyncMock(return_value=[message])
        fake_client.send_read_acknowledge = AsyncMock()

        async def run():
            await telegram_utils.get_formatted_history(chat_id, limit=1, settings={},
                                                       download_media=True, acknowledge=acknowledge)
            await asyncio.gather(*telegram_utils._media_download_tasks.values())
            for _ in range(3):
                await asyncio.sleep(0)

        with _tempfile.TemporaryDirectory() as folder, \
             patch.object(telegram_utils, 'client', fake_client), \
             patch.object(telegram_utils, 'my_id', 1), \
             patch.object(telegram_utils, 'MEDIA_CACHE_DIR', folder), \
             patch.object(telegram_utils, 'LEGACY_MEDIA_CACHE_DIR', None), \
             patch.object(telegram_utils, 'refresh_shared_stickers'), \
             patch.object(telegram_utils.image_history, 'for_chat', return_value={}), \
             patch.object(voice_history, 'for_chat', return_value={}):
            if cached:
                with open(_os.path.join(folder, f'{chat_id}_{message.id}.ogg'), 'wb') as stream:
                    stream.write(b'cached')
            asyncio.run(run())
        if cached:
            message.download_media.assert_not_awaited()
        return [call.args[0] for call in fake_client.await_args_list]

    def test_voice_becomes_listened_after_download(self):
        from telethon import functions
        requests = self._requests(55, self._message(60))
        self.assertEqual(len(requests), 1)
        self.assertIsInstance(requests[0], functions.messages.ReadMessageContentsRequest)
        self.assertEqual(requests[0].id, [60])

    def test_cached_voice_becomes_listened(self):
        requests = self._requests(55, self._message(65), cached=True)
        self.assertEqual([request.id for request in requests], [[65]])

    def test_round_video_in_supergroup_uses_channel_request(self):
        from telethon import functions
        requests = self._requests(-1001234, self._message(61, round_video=True, channel=True))
        self.assertEqual(len(requests), 1)
        self.assertIsInstance(requests[0], functions.channels.ReadMessageContentsRequest)
        self.assertEqual((requests[0].channel, requests[0].id), (-1001234, [61]))

    def test_unread_history_keeps_voice_unlistened(self):
        self.assertEqual(self._requests(55, self._message(62), acknowledge=False), [])

    def test_own_or_already_listened_voice_is_left_alone(self):
        self.assertEqual(self._requests(55, self._message(63, out=True)), [])
        self.assertEqual(self._requests(55, self._message(64, unread=False)), [])


class SettingsTests(unittest.TestCase):
    def test_legacy_calls_voice_becomes_shared_voice(self):
        self.assertEqual(settings_manager._with_shared_voice({'calls_voice': 'Kore'}), {'voice_name': 'Kore'})
        self.assertEqual(settings_manager._with_shared_voice({'calls_voice': 'Kore', 'voice_name': 'Puck'}),
                         {'voice_name': 'Puck'})
        self.assertIn('voice_name', settings_manager.DEFAULT_CHAT_SETTINGS)
        self.assertNotIn('calls_voice', settings_manager.DEFAULT_CHAT_SETTINGS)

    def test_system_commands_get_voice_line_once(self):
        self.assertIn('voice(', character_utils.DEFAULT_SYSTEM_COMMANDS_PROMPT)
        with _tempfile.TemporaryDirectory() as folder:
            path = _os.path.join(folder, 'characters.json')
            with open(path, 'w', encoding='utf-8') as stream:
                json.dump({'old': {'system_commands_prompt': 'Команды.\n'},
                           'removed': {'system_commands_prompt': 'Без голоса', 'voice_command_added': True},
                           'edited': {'system_commands_prompt': 'voice(текст) - голосовое', 'voice_command_added': True}},
                          stream)
            with patch.object(character_utils, 'CHARACTERS_FILE', path):
                character_utils.ensure_voice_command()
                character_utils.ensure_voice_command()
                characters = character_utils.load_characters()
        self.assertEqual(characters['old']['system_commands_prompt'],
                         'Команды.\n' + character_utils.VOICE_COMMAND_PROMPT)
        self.assertEqual(characters['removed']['system_commands_prompt'], 'Без голоса')
        self.assertEqual(characters['edited']['system_commands_prompt'], 'voice(текст) - голосовое')

    def test_settings_form_saves_voice_fields(self):
        import web_routes
        defaults = settings_manager.DEFAULT_CHAT_SETTINGS
        form = {key: str(value) for key, value in defaults.items()
                if isinstance(value, (int, float, str)) and not isinstance(value, bool)}
        form.update(save_action='save_for_chat', voice_name='Kore', voice_tts_model='gemini-3.8-flash-lite-tts',
                    voice_enhance_enabled='on', voice_enhance_prompt=voice_messages.DEFAULT_ENHANCE_PROMPT,
                    voice_record_break_chance='1.5', voice_enhance_context_messages='',
                    voice_enhance_model='gpt-5-mini')
        stored = {}

        def store(chat_id, character_id, data, also_as_default):
            stored.update(data)
            return True, 'ok'
        with patch.object(web_routes, 'load_chat_settings', return_value={1000: {'active_character_id': 'c1'}}), \
             patch.object(web_routes, 'get_chat_settings', return_value=dict(defaults)), \
             patch.object(web_routes, '_store_advanced_settings', side_effect=store):
            response = main.app.test_client().post('/save_chat_settings/1000', data=form)
        self.assertEqual(response.status_code, 200, response.get_json())
        self.assertEqual((stored['voice_name'], stored['voice_tts_model']), ('Kore', 'gemini-3.8-flash-lite-tts'))
        self.assertTrue(stored['voice_enhance_enabled'])
        self.assertEqual(stored['voice_enhance_prompt'], voice_messages.DEFAULT_ENHANCE_PROMPT.strip())
        self.assertEqual(stored['voice_record_break_chance'], 1.0)
        self.assertEqual(stored['voice_enhance_context_messages'], 0)
        self.assertEqual(stored['voice_enhance_model'], 'gpt-5-mini')
        self.assertNotIn('calls_voice', stored)

    def test_models_route_reports_limits_across_keys(self):
        quota = [{'model': 'gemini-3.8-flash-tts', 'remaining_day': 7, 'limits': {'rpd': 10}}]
        status = {'keys': [{'available': True, 'quota': quota}, {'available': True, 'quota': quota},
                           {'available': False, 'quota': quota}]}
        models = [{'id': 'gemini-3.8-flash-tts', 'label': 'Gemini 3.8 Flash TTS', 'status': 'stable',
                   'limits': {'rpm': 3, 'rpd': 10}, 'free_tier': True, 'note': ''}]
        with patch.object(voice_messages.ai_router, 'status', return_value=status), \
             patch.object(voice_messages.ai_router, 'models', return_value=models), \
             patch.object(telegram_utils, 'run_in_telegram_loop', side_effect=AssertionError('Telegram запрещён')):
            data = main.app.test_client().get('/api/voice/models').get_json()
        row = data['models'][0]
        self.assertEqual((row['rpm'], row['rpd'], row['remaining_today'], row['limit_today'], row['keys']),
                         (3, 10, 14, 20, 2))

if __name__ == '__main__':
    unittest.main()
