"""Мастерская голосов без сети: ai_router.voices и TTS подменены, ffmpeg настоящий."""
import os as _os
import tempfile as _tempfile

# Общие ключи и счётчики пользователя тесты не трогают.
_STATE_ROOT = _tempfile.mkdtemp(prefix='teeka_tests_')
for _name in ('AI_ROUTER_DIR', 'GEMINI_BUDGET_DIR', 'OPENAI_BUDGET_DIR'):
    _os.environ.setdefault(_name, _os.path.join(_STATE_ROOT, _name.lower()))

import io
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np

import ai_router
import main
from ai_router.tts import wav
import voice_messages
import voice_workshop
import web_routes

LIBRARY = [
    {'id': 'en-us-zeno', 'display_name': 'Zeno', 'gender': 'male', 'pitch': 'low', 'language_code': 'en-US',
     'accent': 'General American', 'persona': 'Character & Theatrical (Comedian)', 'description': 'Dry, witty.'},
    {'id': 'pl-pl-ola', 'display_name': 'Ola', 'gender': 'female', 'pitch': 'high', 'language_code': 'pl-PL',
     'accent': 'Polish', 'persona': 'Storyteller & Narrator', 'description': 'Warm narrator.'},
]


def _pcm(seconds=0.5):
    return (np.sin(np.arange(int(24000 * seconds)) * 2 * np.pi * 300 / 24000) * 8000).astype('<i2').tobytes()


def _wav():
    return wav(_pcm(), 24000)


class WorkshopTests(unittest.TestCase):
    def setUp(self):
        self.folder = _tempfile.TemporaryDirectory()
        self.samples = patch.object(voice_workshop, 'SAMPLES_DIR', self.folder.name)
        self.samples.start()

    def tearDown(self):
        self.samples.stop()
        self.folder.cleanup()

    def test_library_filters_and_languages(self):
        with patch.object(voice_workshop.ai_router.voices, 'library', return_value=LIBRARY):
            data = voice_workshop.library(search='comedian')
            self.assertEqual([row['id'] for row in data['voices']], ['en-us-zeno'])
            self.assertEqual(data['languages'], ['en-US', 'pl-PL'])
            self.assertEqual(voice_workshop.library(gender='female', pitch='high')['total'], 1)
            self.assertEqual(voice_workshop.library(language='en-US', gender='female')['total'], 0)

    def test_sample_uses_google_preview_then_tts_and_caches(self):
        with patch.object(voice_workshop.ai_router.voices, 'get', return_value={'sample_audio': b'RIFFgoogle'}) as get, \
             patch.object(voice_workshop.ai_router, 'speak') as speak:
            path = voice_workshop.sample('voice_abc')
            voice_workshop.sample('voice_abc')
        get.assert_called_once_with('voice_abc')
        speak.assert_not_called()
        with open(path, 'rb') as stream:
            self.assertEqual(stream.read(), b'RIFFgoogle')
        with patch.object(voice_workshop.ai_router, 'speak', return_value=SimpleNamespace(audio=b'RIFFtts')) as speak:
            path = voice_workshop.sample('en-us-zeno')
        self.assertEqual(speak.call_args.kwargs['voice'], 'en-us-zeno')
        self.assertEqual(speak.call_args.kwargs['chain'], voice_workshop.SAMPLE_CHAIN)
        with self.assertRaises(ValueError):
            voice_workshop.sample('../etc/passwd')

    def test_design_keeps_sample_and_returns_row(self):
        created = {'id': 'voice_new', 'name': 'Дед', 'type': 'prompted', 'gender': 'male', 'language_code': 'ru-RU',
                   'key_label': 'Gemini #2', 'sample_audio': b'RIFFsample', 'prompt': 'Хрипловатый дед'}
        with patch.object(voice_workshop.ai_router.voices, 'design', return_value=created) as design:
            row = voice_workshop.design('Хрипловатый дед лет семидесяти', 'Дед', 'male', 'ru-RU')
            with self.assertRaises(ValueError):
                voice_workshop.design('коротко')
        design.assert_called_once_with('Хрипловатый дед лет семидесяти', name='Дед', gender='male', language='ru-RU')
        self.assertEqual((row['id'], row['type'], row['key_label']), ('voice_new', 'prompted', 'Gemini #2'))
        self.assertTrue(_os.path.exists(_os.path.join(self.folder.name, 'voice_new.wav')))

    def test_clone_converts_any_audio_to_wav(self):
        converted = voice_workshop.to_wav(voice_messages.to_ogg_opus(_pcm(), 24000))
        self.assertEqual(converted[:4], b'RIFF')
        with patch.object(voice_workshop.ai_router.voices, 'replicate',
                          return_value={'id': 'voice_clone', 'type': 'replicated', 'name': 'Я'}) as replicate:
            row = voice_workshop.clone(_wav(), _wav(), 'Я')
        source, consent = replicate.call_args.args
        self.assertEqual((source[:4], consent[:4]), (b'RIFF', b'RIFF'))
        self.assertEqual(row['type'], 'replicated')
        with self.assertRaises(ValueError):
            voice_workshop.clone(b'', _wav())
        with self.assertRaises(ValueError):
            voice_workshop.to_wav(b'not audio at all')

    def test_draft_from_personality(self):
        reply = SimpleNamespace(data={'description': 'Звонкая девушка лет двадцати.', 'gender': 'female'},
                                model='gpt-5.4')
        with patch.object(voice_workshop.ai_router, 'generate', return_value=reply) as generate, \
             patch.object(voice_workshop.voice_messages, 'enhance_chain', return_value=['gpt-5.4']):
            draft = voice_workshop.draft_description({'name': 'Соня', 'personality_prompt': 'Весёлая студентка.'}, {})
        self.assertEqual(draft, {'description': 'Звонкая девушка лет двадцати.', 'gender': 'female',
                                 'name': 'Соня', 'model': 'gpt-5.4'})
        self.assertIn('Весёлая студентка.', generate.call_args.args[0])
        self.assertEqual(generate.call_args.kwargs['chain'], ['gpt-5.4'])
        with self.assertRaises(ValueError):
            voice_workshop.draft_description({'personality_prompt': ''}, {})

    def test_labels(self):
        with patch.object(voice_workshop.ai_router.voices, 'describe',
                          side_effect=[{'name': 'Дед', 'type': 'prompted'}, {'display_name': 'Zeno', 'type': 'prebuilt'}]):
            self.assertEqual(voice_workshop.label('voice_x'), 'Дед · по описанию')
            self.assertEqual(voice_workshop.label('en-us-zeno'), 'Zeno · библиотека Google')


class RouteTests(unittest.TestCase):
    def test_routes(self):
        client = main.app.test_client()
        with patch.object(voice_workshop, 'custom_voices', return_value=[{'id': 'voice_x', 'name': 'Дед'}]), \
             patch.object(voice_workshop, 'label', return_value='Zeno · библиотека Google'):
            data = client.get('/api/voices/custom?current=en-us-zeno').get_json()
        self.assertEqual(data['current_label'], 'Zeno · библиотека Google')
        with patch.object(voice_workshop, 'design', side_effect=ai_router.KeysBusyError('квота TTS кончилась')):
            response = client.post('/api/voices/design', data={'description': 'Голос'})
        self.assertEqual(response.status_code, 400)
        self.assertIn('квота TTS', response.get_json()['message'])
        with patch.object(voice_workshop, 'clone', return_value={'id': 'voice_c', 'name': 'Я'}) as clone:
            response = client.post('/api/voices/clone', data={
                'name': 'Я', 'source': (io.BytesIO(b'a'), 's.m4a'), 'consent': (io.BytesIO(b'b'), 'c.m4a')},
                content_type='multipart/form-data')
        self.assertEqual(response.status_code, 200, response.get_json())
        self.assertEqual(clone.call_args.args, (b'a', b'b', 'Я'))
        with _tempfile.TemporaryDirectory() as folder:
            path = _os.path.join(folder, 'voice_x.wav')
            with open(path, 'wb') as stream:
                stream.write(b'RIFFdata')
            with patch.object(voice_workshop, 'sample', return_value=path):
                response = client.get('/api/voices/voice_x/sample')
                self.assertEqual((response.status_code, response.mimetype, response.data), (200, 'audio/wav', b'RIFFdata'))
                response.close()
        with patch.object(web_routes, 'get_chat_settings', return_value={'active_character_id': None}):
            response = client.post('/api/voices/draft/1000')
        self.assertEqual(response.status_code, 400)

    def test_voice_messages_use_their_own_voice(self):
        speech = SimpleNamespace(pcm=b'\x00\x00' * 2400, sample_rate=24000, duration_s=0.1, model='gemini-3.8-flash-tts',
                                 voices={'': 'voice_x'}, notes=[])
        with patch.object(voice_messages.ai_router, 'speak', return_value=speech) as speak, \
             patch.object(voice_messages, 'to_ogg_opus', return_value=b'OggS'):
            voice_messages.prepare('привет', '', {'voice_name': 'Puck', 'voice_message_voice': 'voice_x'})
            self.assertEqual(speak.call_args.kwargs['voice'], 'voice_x')
            voice_messages.prepare('привет', '', {'voice_name': 'Kore', 'voice_message_voice': ''})
            self.assertEqual(speak.call_args.kwargs['voice'], 'Kore')


if __name__ == '__main__':
    unittest.main()
