"""Локальные проверки выбора моделей и памяти; Telegram и внешние API не вызываются."""

import asyncio
import os
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

# Общие ключи и счётчики пользователя тесты не трогают.
STATE_ROOT = tempfile.mkdtemp(prefix='teeka_tests_')
STATE_DIRS = ('AI_ROUTER_DIR', 'GEMINI_BUDGET_DIR', 'OPENAI_BUDGET_DIR')
for _name in STATE_DIRS:
    os.environ[_name] = os.path.join(STATE_ROOT, _name.lower())

import ai_router
import ai_router.router
import character_utils
import main
import openai_models
import providers
import instance_paths
import settings_manager
import web_routes
import gemini_models
import gemini_budget
import model_fallbacks
import events
import gemini_utils
import key_pool
import sticker_ai
import sticker_store
from google.genai import errors as genai_errors, types as genai_types


def fresh_state():
    """Пустые хранилище ключей и счётчики для одного теста."""
    import shutil
    import openai_budget.core
    for name in STATE_DIRS:
        shutil.rmtree(os.environ[name], ignore_errors=True)
        os.makedirs(os.environ[name], exist_ok=True)
    openai_budget.core._config_cache = None


def gemini_api_error(code=429, details=None, message='Check your plan and billing details.'):
    return genai_errors.APIError(code, {'error': {
        'code': code, 'message': message, 'status': 'RESOURCE_EXHAUSTED', 'details': details or []}})


def quota_violation(quota_id, **extra):
    return {'@type': 'type.googleapis.com/google.rpc.QuotaFailure', 'violations': [{
        'quotaId': quota_id, 'quotaDimensions': {'model': 'gemini-backend-alias'}, **extra}]}


def gemini_reply(text='ответ', prompt_tokens=12):
    return genai_types.GenerateContentResponse(
        candidates=[genai_types.Candidate(content=genai_types.Content(role='model', parts=[genai_types.Part(text=text)]),
                                          finish_reason='STOP')],
        usage_metadata=genai_types.GenerateContentResponseUsageMetadata(
            prompt_token_count=prompt_tokens, total_token_count=prompt_tokens + 5))


def openai_reply(text='Привет'):
    return SimpleNamespace(id='resp', output_text=text, output=[], status='completed', incomplete_details=None,
                           usage=SimpleNamespace(input_tokens=10, output_tokens=5, total_tokens=15,
                                                 input_tokens_details=SimpleNamespace(cached_tokens=0),
                                                 output_tokens_details=SimpleNamespace(reasoning_tokens=0)))


def fake_clients(**by_secret):
    """Заменяет клиентов SDK в ai_router: клиент выбирается по секрету ключа."""
    return patch.object(ai_router.router, 'client_for', lambda _provider, secret, *_a, **_k: by_secret[secret])


class ModelAndMemoryTests(unittest.TestCase):
    """Общий setUp/tearDown: каждому тесту - свежая изолированная БД."""

    def setUp(self):
        import db as _db, tempfile as _tf
        self._db_dir = _tf.mkdtemp(prefix='teeka_mm_')
        _db._reset_for_tests(os.path.join(self._db_dir, 'shared.db'),
                             os.path.join(self._db_dir, 'private.db'))
        _db.ensure_schema()

    def tearDown(self):
        import db as _db, shutil as _sh
        _db._reset_for_tests(os.path.join(self._db_dir, 'shared.db'),
                             os.path.join(self._db_dir, 'private.db'))
        _sh.rmtree(self._db_dir, ignore_errors=True)

    def test_sticker_describer_prompt_catalog_and_variant_storage(self):
        fixture = {
            'menhera_chan': {'enabled': True, 'description': 'героиня Menhera', 'stickers': []},
            'menhera_chan_happy': {'enabled': True, 'description': 'радуется', 'stickers': [
                {'id': 1, 'access_hash': 11, 'set_id': 101},
                {'id': 2, 'access_hash': 22, 'set_id': 101}]},
        }
        for index in range(12):
            fixture[f'other_{index}'] = {'enabled': True, 'description': f'пример {index}', 'stickers': [
                {'id': 100 + index, 'access_hash': 200 + index, 'set_id': 300 + index}]}

        catalog = sticker_ai._catalog_text(fixture)
        self.assertIn('Пак программы **menhera_chan** - героиня Menhera', catalog)
        self.assertIn('Пак программы **остальные**', catalog)
        self.assertIn('sticker_ids=1,2', catalog)
        self.assertIn('telegram_set_ids=101', catalog)
        with patch.object(sticker_ai.random, 'sample', side_effect=lambda items, count: items[:count]):
            references = sticker_ai._reference_entries(fixture)
        self.assertEqual([item['id'] for item in references[:2]], [1, 2])
        self.assertEqual(len(references), 11)
        selected = sticker_ai._reference_entries(fixture, selected_ids=['105', '110'])
        self.assertEqual([item['id'] for item in selected], [1, 2, 105, 110])
        preview = sticker_ai.reference_preview(fixture)
        self.assertEqual(len(preview), 11)
        self.assertEqual(set(preview[0]), {'id', 'codename', 'description', 'pack_name', 'set_id',
                                           'set_title', 'set_short_name', 'emoji'})

        set_ref = SimpleNamespace(id=777, access_hash=888)
        document = SimpleNamespace(attributes=[SimpleNamespace(stickerset=set_ref, alt='🙂')])
        self.assertEqual(sticker_store.telegram_set_meta(document), (777, 888))
        self.assertEqual(sticker_store.telegram_sticker_meta(document)['emoji'], '🙂')

        with tempfile.TemporaryDirectory() as temp_dir, \
             patch.object(sticker_store, 'STICKER_JSON_FILE', str(Path(temp_dir) / 'stickers.json')):
            sticker_store.save({
                'raw_501': {'enabled': True, 'description': '', 'stickers': [{'id': 501, 'access_hash': 1}]},
                'raw_502': {'enabled': True, 'description': '', 'stickers': [{'id': 502, 'access_hash': 2}]},
            })
            applied = sticker_ai._apply_descriptions({
                501: {'codename': 'wave', 'description': 'машет', 'pack_name': 'anime',
                      'pack_description': 'персонажи аниме'},
                502: {'codename': 'wave', 'description': 'машет', 'pack_name': 'anime',
                      'pack_description': 'персонажи аниме'},
            }, {501: {'set_id': 99, 'set_title': 'Anime Telegram',
                      'set_short_name': 'anime_pack', 'emoji': '👋'}})
            saved = sticker_store.load()
        self.assertEqual(applied['applied'], 2)
        self.assertTrue(applied['packs'][0]['created'])
        self.assertEqual(applied['stickers'][0]['codename'], 'anime_wave')
        self.assertEqual(applied['stickers'][0]['telegram_pack_title'], 'Anime Telegram')
        self.assertEqual(applied['stickers'][0]['emoji'], '👋')
        self.assertEqual({item['id'] for item in saved['anime_wave']['stickers']}, {501, 502})
        self.assertEqual(saved['anime']['description'], 'персонажи аниме')

    def test_sticker_describer_prompt_route_saves_and_resets_shared_text(self):
        with tempfile.TemporaryDirectory() as temp_dir, \
             patch.object(sticker_ai, 'STICKER_AI_SETTINGS_FILE', str(Path(temp_dir) / 'settings.json')), \
             main.app.test_client() as client:
            response = client.post('/api/stickers/describer_prompt', json={
                'system_prompt': 'Контекст аниме',
                'model_name': 'gpt-5.4-mini',
                'batch_size': 6,
            })
            self.assertEqual(response.status_code, 200, response.get_json())
            self.assertEqual(sticker_ai.get_system_prompt(), 'Контекст аниме')
            self.assertEqual(sticker_ai.get_settings()['model_name'], 'gpt-5.4-mini')
            self.assertEqual(sticker_ai.get_settings()['batch_size'], 6)

            bad = client.post('/api/stickers/describer_prompt', json={'batch_size': 999})
            self.assertEqual(bad.status_code, 400)

            response = client.post('/api/stickers/describer_prompt', json={'reset': True})
            self.assertEqual(response.status_code, 200, response.get_json())
            self.assertEqual(response.get_json()['system_prompt'], sticker_ai.DEFAULT_DESCRIBER_SYSTEM_PROMPT)
            # Сброс текста не затирает выбранную модель и размер пачки.
            self.assertEqual(sticker_ai.get_settings()['model_name'], 'gpt-5.4-mini')
            self.assertEqual(sticker_ai.get_settings()['batch_size'], 6)

    def test_sticker_describer_custom_model_batch_size_and_live_progress(self):
        entries = {
            500 + idx: {'id': 500 + idx, 'access_hash': idx, 'message': object(), 'set_id': 77,
                        'set_title': f'Pack {idx % 2}', 'set_short_name': f'p{idx % 2}', 'emoji': '😀'}
            for idx in range(1, 6)
        }
        sticker_ai._discovery_cache[45] = {
            'created_at': sticker_ai.time.monotonic(), 'limit': 100, 'entries': entries,
        }
        seen_batches = []
        progress_events = []

        async def fake_batch(batch, model_name, _tg, _prompt, _catalog, _refs, progress=None):
            seen_batches.append((model_name, [item['id'] for item in batch]))
            if progress:
                progress('request', f'Попытка {model_name} (ключ #1)', model=model_name)
            return ({item['id']: {'codename': f's_{item["id"]}', 'description': 'ок',
                                  'pack_name': '', 'pack_description': ''} for item in batch},
                    False, {'submitted': len(batch), 'requested': True, 'requests': 1, 'attempts': 1})

        def fake_apply(described, _sources=None):
            return {'applied': len(described),
                    'stickers': [{'sticker_id': str(k)} for k in described],
                    'packs': []}

        def on_progress(phase, message, **details):
            progress_events.append((phase, message, details))

        try:
            with patch.object(sticker_ai, '_refresh_reference_metadata',
                              new=AsyncMock(return_value=({}, [], {}))), \
                 patch.object(sticker_ai, '_reference_history', new=AsyncMock(return_value=[])), \
                 patch.object(sticker_ai, '_describe_batch', side_effect=fake_batch), \
                 patch.object(sticker_ai, '_apply_descriptions', side_effect=fake_apply), \
                 patch('telegram_utils.load_sticker_db'):
                result, error = asyncio.run(sticker_ai.describe_from_chat(
                    45, 'gemini-3.5-flash-lite',
                    candidate_ids=[str(k) for k in sorted(entries)],
                    batch_size=2, explicit_model='gpt-5.4-mini', progress=on_progress))
        finally:
            sticker_ai._discovery_cache.pop(45, None)

        self.assertIsNone(error)
        self.assertEqual(result['model'], 'gpt-5.4-mini')
        self.assertEqual(result['batch_size'], 2)
        self.assertEqual(result['described'], 5)
        self.assertEqual(seen_batches, [
            ('gpt-5.4-mini', [501, 502]),
            ('gpt-5.4-mini', [503, 504]),
            ('gpt-5.4-mini', [505]),
        ])
        waiting = [ev for ev in progress_events if ev[0] == 'waiting']
        self.assertTrue(any(ev[2].get('batch_index') == 2 and ev[2].get('batch_total') == 3
                            and ev[2].get('model') == 'gpt-5.4-mini'
                            and len(ev[2].get('items', [])) == 2 for ev in waiting))
        self.assertTrue(any('ключ #1' in ev[2].get('detail', '') for ev in waiting))

    def test_temperature_reaches_provider_configs_without_breaking_reasoning(self):
        for value in (0, 2):
            settings = {'temperature': value}
            for model in ('gemini-3.8-flash', 'gemini-3.6-flash', 'gemini-3.5-flash-lite', 'gemma-4-31b-it',
                          'gpt-4.1', 'gpt-5.4', 'gpt-5-mini'):
                self.assertEqual(gemini_utils.build_generation_config(settings, model)['temperature'], value)
            reasoning = gemini_utils.build_generation_config(dict(settings, enable_thinking=True), 'gpt-5.4')
            self.assertEqual(reasoning['thinking'], 'high')
            low = gemini_utils.build_generation_config({'enable_thinking': True, 'reasoning_effort': 'low'}, 'gpt-5.4')
            self.assertEqual(low['thinking'], 'low')
            self.assertNotIn('thinking', gemini_utils.build_generation_config({'enable_thinking': True}, 'gpt-4.1'))
        self.assertNotIn('temperature', gemini_utils.build_generation_config({}, 'gemini-3.8-flash'))
        self.assertNotIn('temperature', gemini_utils.build_generation_config({}, 'gpt-5.4'))
        self.assertEqual(gemini_utils.build_generation_config({'enable_google_search': True}, 'gemini-3.8-flash')['search'],
                         True)
        self.assertNotIn('search', gemini_utils.build_generation_config({'enable_google_search': True}, 'gpt-5.4'))
        for value in (None, '', '  '):
            self.assertIsNone(gemini_utils.parse_temperature(value))
        for value in (-.1, 2.1, 'NaN', 'inf', True, 'text'):
            with self.subTest(value=value), self.assertRaises(ValueError):
                gemini_utils.parse_temperature(value)
    def test_each_sticker_is_media_then_real_ids_in_model_history(self):
        reference = {'role': 'user', 'parts': [
            {'mime_type': 'image/jpeg', 'image_base64': 'cmVm'},
            {'text': 'ЭТАЛОН: sticker_id=8; telegram_sticker_set_id=80'}]}
        batch = [
            {'id': 501, 'access_hash': 1, 'set_id': 9001, 'set_title': 'Anime Reactions',
             'set_short_name': 'anime_reacts', 'emoji': '👋', 'index': 1},
            {'id': 502, 'access_hash': 2, 'set_id': 9001, 'set_title': 'Anime Reactions',
             'set_short_name': 'anime_reacts', 'emoji': '😴', 'index': 2},
        ]
        captured = {}

        async def media(entry, _module):
            return {'mime_type': 'image/jpeg', 'image_base64': str(entry['id']),
                    'sticker_id': entry['id']}

        def generate(**kwargs):
            captured.update(kwargs)
            return ('{"items":[{"index":1,"codename":"wave","description":"машет",'
                    '"pack_name":"anime","pack_description":"герои"},'
                    '{"index":2,"codename":"wave","description":"машет",'
                    '"pack_name":"anime","pack_description":"герои"}]}', None)

        with patch.object(sticker_ai, '_media_part', side_effect=media), \
             patch.object(sticker_ai.gemini_utils, 'generate_chat_reply_original', side_effect=generate):
            described, refused, meta = asyncio.run(sticker_ai._describe_batch(
                batch, 'gemini-3.8-flash', object(), 'особый контекст', 'КАТАЛОГ', [reference]))

        self.assertFalse(refused)
        self.assertEqual(meta, {'submitted': 2, 'requested': True, 'requests': 1, 'attempts': 1})
        self.assertEqual(set(described), {501, 502})
        self.assertEqual(captured['system_prompt'], 'особый контекст\n\nКАТАЛОГ')
        history = captured['chat_history']
        self.assertIs(history[0], reference)
        self.assertIn('sticker_id=501', history[1]['parts'][1]['text'])
        self.assertIn('telegram_sticker_set_id=9001', history[1]['parts'][1]['text'])
        self.assertIn('telegram_pack_title=Anime Reactions', history[1]['parts'][1]['text'])
        self.assertIn('telegram_pack_short_name=anime_reacts', history[1]['parts'][1]['text'])
        self.assertIn('emoji=👋', history[1]['parts'][1]['text'])
        self.assertEqual(history[1]['parts'][0]['sticker_id'], 501)

        preview = AsyncMock(return_value=None)
        with tempfile.TemporaryDirectory() as temp_dir:
            gif_path = Path(temp_dir) / '700.gif'
            gif_path.write_bytes(b'GIF89a-animation')
            model_media = AsyncMock(return_value=(str(gif_path), 'image/gif'))
            module = SimpleNamespace(get_sticker_preview=preview,
                                     get_sticker_model_media=model_media)
            message = SimpleNamespace(document=SimpleNamespace(mime_type='video/webm'))
            media_part = asyncio.run(sticker_ai._media_part(
                {'id': 700, 'access_hash': 7, 'message': message}, module))
        self.assertEqual(media_part['mime_type'], 'image/gif')
        self.assertIn('image_base64', media_part)
        self.assertNotIn('video_base64', media_part)
        preview.assert_awaited_once_with(700, 7, message=message)
        model_media.assert_awaited_once_with(700, 7, message=message)

    def test_sticker_describer_sends_animated_gif_in_one_request(self):
        calls = []

        async def media(entry, _module):
            return {'mime_type': 'image/gif', 'image_base64': 'R0lGODlh',
                    'sticker_id': entry['id']}

        def generate(**kwargs):
            calls.append(kwargs['chat_history'])
            return ('{"items":[{"index":1,"codename":"wave","description":"машет",'
                    '"pack_name":"","pack_description":""}]}', None)

        with patch.object(sticker_ai, '_media_part', side_effect=media), \
             patch.object(sticker_ai.gemini_utils, 'generate_chat_reply_original', side_effect=generate):
            described, refused, meta = asyncio.run(sticker_ai._describe_batch(
                [{'id': 501, 'access_hash': 1, 'index': 1}], 'gemini-3.5-flash',
                object(), 'prompt', 'catalog', []))

        self.assertFalse(refused)
        self.assertIn(501, described)
        self.assertEqual(meta['requests'], 1)
        self.assertEqual(meta['attempts'], 1)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0]['parts'][0]['mime_type'], 'image/gif')
        self.assertIn('image_base64', calls[0][0]['parts'][0])
        self.assertNotIn('video_base64', calls[0][0]['parts'][0])

    def test_sticker_finder_preloads_media_without_calling_model(self):
        entry = {'id': 9007199254740993, 'access_hash': 1, 'set_id': 77,
                 'set_title': 'Котики', 'set_short_name': 'cats', 'emoji': '🐈'}
        with patch.object(sticker_ai, '_collect_unknown_from_chat',
                          new=AsyncMock(return_value=([entry], {}, {}, None))), \
             patch.object(sticker_ai, '_media_part',
                          new=AsyncMock(return_value={'mime_type': 'image/jpeg'})), \
             patch.object(sticker_ai.gemini_utils, 'generate_chat_reply_original') as generate:
            result, error = asyncio.run(sticker_ai.find_stickers_in_chat(10, limit=50))
        self.assertIsNone(error)
        self.assertEqual(result['media_ready'], 1)
        self.assertEqual(result['candidates'][0]['id'], '9007199254740993')
        self.assertEqual(result['candidates'][0]['set_title'], 'Котики')
        generate.assert_not_called()
        sticker_ai._discovery_cache.pop(10, None)

    def test_sticker_description_uses_discovery_snapshot_without_losing_candidates(self):
        entry = {'id': 501, 'access_hash': 1, 'message': object(), 'set_id': 77,
                 'set_title': 'Котики', 'set_short_name': 'cats', 'emoji': '🐈'}
        sticker_ai._discovery_cache[44] = {
            'created_at': sticker_ai.time.monotonic(), 'limit': 100, 'entries': {501: entry}}
        applied = {'applied': 1, 'stickers': [{'sticker_id': '501'}], 'packs': []}
        with patch.object(sticker_ai, '_collect_unknown_from_chat',
                          new=AsyncMock(side_effect=AssertionError('повторный поиск не нужен'))), \
             patch.object(sticker_ai, '_refresh_reference_metadata',
                          new=AsyncMock(return_value=({}, [], {}))), \
             patch.object(sticker_ai, '_reference_history', new=AsyncMock(return_value=[])), \
             patch.object(sticker_ai, '_describe_batch', new=AsyncMock(return_value=(
                 {501: {'codename': 'cat', 'description': 'кот', 'pack_name': '',
                        'pack_description': ''}}, False,
                 {'submitted': 1, 'requested': True}))), \
             patch.object(sticker_ai, '_apply_descriptions', return_value=applied), \
             patch('telegram_utils.load_sticker_db'):
            result, error = asyncio.run(sticker_ai.describe_from_chat(
                44, 'gemini-3.8-flash', candidate_ids=['501']))
        sticker_ai._discovery_cache.pop(44, None)
        self.assertIsNone(error)
        self.assertEqual(result['found'], 1)
        self.assertEqual(result['described'], 1)
        self.assertEqual(result['model'], 'gemini-3.8-flash')

    def test_sticker_pack_lookup_fills_title_short_name_and_emoji(self):
        reference = SimpleNamespace(id=77, access_hash=88)
        entries = [{'id': 501, 'set_id': 77, 'set_access_hash': 88,
                    'set_reference': reference, 'emoji': ''}]

        class FakeClient:
            async def __call__(self, request):
                self.request = request
                document = SimpleNamespace(id=501, mime_type='video/webm', attributes=[])
                self.document = document
                return SimpleNamespace(
                    set=SimpleNamespace(id=77, access_hash=88, title='Коты на каждый день',
                                        short_name='daily_cats'),
                    packs=[SimpleNamespace(emoticon='😼', documents=[501])],
                    documents=[document])

        client = FakeClient()
        asyncio.run(sticker_ai._enrich_pack_metadata(
            entries, SimpleNamespace(client=client)))
        self.assertEqual(entries[0]['set_title'], 'Коты на каждый день')
        self.assertEqual(entries[0]['set_short_name'], 'daily_cats')
        self.assertEqual(entries[0]['emoji'], '😼')
        self.assertIs(entries[0]['media_source'], client.document)

    def test_sticker_preview_uses_live_message_file_reference(self):
        import io
        import telegram_utils
        from PIL import Image

        raw = io.BytesIO()
        Image.new('RGB', (8, 8), (255, 100, 20)).save(raw, 'PNG')
        message = object()
        client = SimpleNamespace(
            is_connected=lambda: True,
            download_media=AsyncMock(return_value=raw.getvalue()))
        with tempfile.TemporaryDirectory() as temp_dir, \
             patch.object(telegram_utils, 'STICKERS_CACHE_DIR', temp_dir), \
             patch.object(telegram_utils, 'client', client):
            path = asyncio.run(telegram_utils.get_sticker_preview(
                501, access_hash=77, message=message))
            self.assertTrue(Path(path).is_file())
        client.download_media.assert_awaited_once_with(message, file=bytes, thumb=-1)

    def test_sticker_gif_uses_live_message_converts_once_and_reuses_cache(self):
        import telegram_utils

        message = object()
        client = SimpleNamespace(
            is_connected=lambda: True,
            download_media=AsyncMock(return_value=b'webm-animation'))
        with tempfile.TemporaryDirectory() as temp_dir, \
             patch.object(telegram_utils, 'STICKERS_CACHE_DIR', temp_dir), \
             patch.object(telegram_utils, 'client', client), \
             patch.object(telegram_utils.sticker_media, 'webm_to_gif',
                          return_value=b'GIF89a-animation') as convert:
            first = asyncio.run(telegram_utils.get_sticker_gif(
                501, access_hash=77, message=message))
            second = asyncio.run(telegram_utils.get_sticker_gif(
                501, access_hash=77, message=message))
            self.assertEqual(first, second)
            self.assertEqual(Path(first).read_bytes(), b'GIF89a-animation')
        client.download_media.assert_awaited_once_with(message, file=bytes)
        convert.assert_called_once_with(b'webm-animation')

    def test_webm_sticker_does_not_block_history_or_use_old_static_preview(self):
        import telegram_utils

        started = asyncio.Event()
        release = asyncio.Event()
        message = SimpleNamespace(document=SimpleNamespace(mime_type='video/webm'))

        async def make_gif(_id, _hash, message=None):
            started.set()
            await release.wait()
            return gif_path

        async def exercise():
            result = await telegram_utils.get_sticker_model_media(
                123, 456, message=message, wait_for_download=False)
            self.assertEqual(result, (None, None))
            await asyncio.wait_for(started.wait(), 1)
            release.set()
            await asyncio.gather(*telegram_utils._sticker_media_tasks.values())
            Path(gif_path).write_bytes(b'GIF89a')
            return await telegram_utils.get_sticker_model_media(
                123, 456, message=message, wait_for_download=False)

        with tempfile.TemporaryDirectory() as temp_dir, \
             patch.object(telegram_utils, 'STICKERS_CACHE_DIR', temp_dir), \
             patch.object(telegram_utils, 'get_sticker_gif', side_effect=make_gif):
            gif_path = str(Path(temp_dir) / '123.gif')
            (Path(temp_dir) / '123.jpg').write_bytes(b'static-preview')
            telegram_utils._sticker_media_tasks.clear()
            telegram_utils._sticker_gif_fallback.discard(123)
            result = asyncio.run(exercise())
        telegram_utils._sticker_media_tasks.clear()
        self.assertEqual(result, (gif_path, 'image/gif'))

    def test_media_downloads_are_deduplicated_and_saved_in_visible_cache(self):
        import telegram_utils
        from telethon.tl.types import MessageMediaPhoto

        download = AsyncMock(return_value=b'jpeg-data')
        message = SimpleNamespace(
            id=701, media=MessageMediaPhoto(photo=None), sticker=None,
            download_media=download)
        fake_client = SimpleNamespace(is_connected=lambda: True)

        async def load_twice():
            return await asyncio.gather(
                telegram_utils.get_media_for_message(55, 701, message=message),
                telegram_utils.get_media_for_message(55, 701, message=message))

        with tempfile.TemporaryDirectory() as temp_dir, \
             patch.object(telegram_utils, 'MEDIA_CACHE_DIR', temp_dir), \
             patch.object(telegram_utils, 'LEGACY_MEDIA_CACHE_DIR', None), \
             patch.object(telegram_utils, 'client', fake_client):
            telegram_utils._media_download_tasks.clear()
            results = asyncio.run(load_twice())
            cached = Path(temp_dir) / '55_701.jpg'
            self.assertEqual(cached.read_bytes(), b'jpeg-data')
        telegram_utils._media_download_tasks.clear()

        self.assertEqual(download.await_count, 1)
        self.assertEqual(results[0], results[1])
        self.assertIsNone(results[0][1])

    def test_slow_media_continues_in_background_without_blocking_generation(self):
        import telegram_utils
        from telethon.tl.types import MessageMediaPhoto

        release = asyncio.Event()
        started = asyncio.Event()
        calls = []

        async def delayed_download(**_kwargs):
            calls.append(1)
            started.set()
            await release.wait()
            return b'eventually-loaded'

        message = SimpleNamespace(
            id=702, media=MessageMediaPhoto(photo=None), sticker=None,
            download_media=delayed_download)
        fake_client = SimpleNamespace(is_connected=lambda: True)

        async def load_and_continue():
            first, second = await asyncio.gather(*[
                telegram_utils.get_media_for_message(
                    55, 702, message=message, wait_for_download=False) for _ in range(2)])
            await asyncio.wait_for(started.wait(), 1)
            self.assertEqual(first, (None, telegram_utils.MEDIA_LOADING_MESSAGE))
            self.assertEqual(second, first)
            self.assertEqual(len(calls), 1)
            release.set()
            await asyncio.gather(*telegram_utils._media_download_tasks.values())
            return await telegram_utils.get_media_for_message(
                55, 702, message=message, wait_for_download=False)

        with tempfile.TemporaryDirectory() as temp_dir, \
             patch.object(telegram_utils, 'MEDIA_CACHE_DIR', temp_dir), \
             patch.object(telegram_utils, 'LEGACY_MEDIA_CACHE_DIR', None), \
             patch.object(telegram_utils, 'client', fake_client):
            telegram_utils._media_download_tasks.clear()
            parts, error = asyncio.run(load_and_continue())
            self.assertEqual((Path(temp_dir) / '55_702.jpg').read_bytes(), b'eventually-loaded')
        telegram_utils._media_download_tasks.clear()

        self.assertIsNone(error)
        self.assertEqual(parts[0]['image_base64'], 'ZXZlbnR1YWxseS1sb2FkZWQ=')

    def test_history_uses_available_media_and_placeholder_for_pending_file(self):
        import telegram_utils
        from datetime import datetime
        from telethon.tl.types import MessageMediaPhoto

        release = asyncio.Event()
        started = asyncio.Event()

        async def delayed_download(**_kwargs):
            started.set()
            await release.wait()
            return b'photo-bytes'

        message = SimpleNamespace(
            id=705, date=datetime(2026, 9, 20, 12), sender_id=2,
            sender=SimpleNamespace(first_name='Анна', last_name=''),
            message='', text='', reply_to_msg_id=None, reactions=None,
            media=MessageMediaPhoto(photo=None), sticker=None, grouped_id=None,
            download_media=delayed_download)
        fake_client = SimpleNamespace(
            is_connected=lambda: True, is_user_authorized=AsyncMock(return_value=True),
            get_messages=AsyncMock(return_value=[message]),
            send_read_acknowledge=AsyncMock())

        async def read_before_and_after():
            pending, error = await telegram_utils.get_formatted_history(55, limit=1,
                settings={'can_see_photos': True}, download_media=True)
            self.assertIsNone(error)
            self.assertIn('[Изображение] - не удалось загрузить.', pending[0]['parts'][0]['text'])
            route_parts, route_error = await telegram_utils.get_media_for_message(
                55, 705, wait_for_download=False)
            self.assertIsNone(route_parts)
            self.assertEqual(route_error, telegram_utils.MEDIA_LOADING_MESSAGE)
            self.assertEqual(fake_client.get_messages.await_count, 1)
            await asyncio.wait_for(started.wait(), 1)
            release.set()
            await asyncio.gather(*telegram_utils._media_download_tasks.values())
            ready, error = await telegram_utils.get_formatted_history(55, limit=1,
                settings={'can_see_photos': True}, download_media=True)
            self.assertIsNone(error)
            return ready

        with tempfile.TemporaryDirectory() as temp_dir, \
             patch.object(telegram_utils, 'MEDIA_CACHE_DIR', temp_dir), \
             patch.object(telegram_utils, 'LEGACY_MEDIA_CACHE_DIR', None), \
             patch.object(telegram_utils, 'client', fake_client), \
             patch.object(telegram_utils, 'my_id', 1), \
             patch.object(telegram_utils, 'refresh_shared_stickers'), \
             patch.object(telegram_utils.image_history, 'for_chat', return_value={}):
            telegram_utils._media_download_tasks.clear()
            ready = asyncio.run(read_before_and_after())
            self.assertEqual((Path(temp_dir) / '55_705.jpg').read_bytes(), b'photo-bytes')
        telegram_utils._media_download_tasks.clear()
        self.assertEqual(ready[0]['parts'][1]['image_base64'], 'cGhvdG8tYnl0ZXM=')

    def test_media_route_reports_background_loading_instead_of_waiting(self):
        import telegram_utils

        def bridge(coro, timeout=60):
            coro.close()
            return None, telegram_utils.MEDIA_LOADING_MESSAGE

        with patch.object(web_routes, 'run_in_telegram_loop', side_effect=bridge), \
             main.app.test_client() as client:
            response = client.get('/media/55/705')
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.get_json()['loading'])

    def test_sticker_find_route_is_separate_and_description_requires_candidates(self):
        def bridge(coro, timeout=60):
            coro.close()
            return ({'found': 1, 'media_ready': 1, 'candidates': [{
                'id': '9007199254740993', 'set_id': '77', 'set_title': 'Коты',
                'set_short_name': 'cats', 'emoji': '🐈', 'media_available': True}]}, None)

        with patch.object(web_routes, 'run_in_telegram_loop', side_effect=bridge), \
             main.app.test_client() as client:
            response = client.post('/api/stickers/find_in_chat/1000', json={'limit': 50})
            self.assertEqual(response.status_code, 200, response.get_json())
            self.assertEqual(response.get_json()['candidates'][0]['id'], '9007199254740993')
            response = client.post('/api/stickers/describe_from_chat/1000', json={'limit': 50})
            self.assertEqual(response.status_code, 400, response.get_json())
            self.assertIn('Сначала найдите', response.get_json()['message'])

            bad_batch = client.post('/api/stickers/describe_from_chat/1000', json={
                'limit': 50, 'candidate_ids': ['501'], 'batch_size': 0,
            })
            self.assertEqual(bad_batch.status_code, 400)

        captured_describe = {}
        def describe_bridge(coro, timeout=60):
            captured_describe['coro_name'] = getattr(coro, '__name__', '')
            coro.close()
            return ({'found': 1, 'described': 1, 'quarantined': 0, 'model': 'gemini-3.5-flash-lite',
                     'batch_size': 5, 'requests': 1, 'attempts': 1, 'media_sent': 1,
                     'reference_examples': 0, 'errors': [], 'added_stickers': [], 'added_packs': []}, None)

        with patch.object(web_routes, 'run_in_telegram_loop', side_effect=describe_bridge), \
             main.app.test_client() as client:
            ok_resp = client.post('/api/stickers/describe_from_chat/1000', json={
                'limit': 50, 'candidate_ids': ['501'],
                'model_name': 'gemini-3.5-flash-lite', 'batch_size': 5,
                'batch_index': 2, 'batch_total': 4,
            })
            self.assertEqual(ok_resp.status_code, 200, ok_resp.get_json())
            self.assertEqual(sticker_ai.get_settings()['model_name'], 'gemini-3.5-flash-lite')
            self.assertEqual(sticker_ai.get_settings()['batch_size'], 5)
            self.assertIn('пачка 5', ok_resp.get_json()['message'])

    def test_temperature_is_sent_to_responses_api_including_zero(self):
        fresh_state()
        ai_router.keys.add('openai', 'sk-proj-test')
        calls = []
        def create(**kwargs):
            calls.append(kwargs)
            return openai_reply()
        fake = SimpleNamespace(responses=SimpleNamespace(create=create))
        with tempfile.TemporaryDirectory() as temp_dir, \
             patch.object(gemini_utils, 'GENERATION_LOG_FILE', str(Path(temp_dir) / 'generation.txt')), \
             fake_clients(**{'sk-proj-test': fake}):
            for model, settings, expected in (
                ('gpt-4.1', {'temperature': 0}, 0),
                ('gpt-5.4', {'temperature': 2}, 2),
                ('gpt-5.4', {'temperature': 2, 'enable_thinking': True}, None),
                ('gpt-5-mini', {'temperature': 2}, None)):
                config = gemini_utils.build_generation_config(settings, model)
                self.assertEqual(gemini_utils.generate_chat_reply_original(model, 'test',
                    [{'role': 'user', 'parts': [{'text': 'Привет'}]}], config), ('Привет', None))
                self.assertEqual(calls[-1].get('temperature'), expected)
                if model == 'gpt-5.4' and expected is not None:
                    self.assertEqual(calls[-1]['reasoning'], {'effort': 'none'})

    def test_lexicon_round_trip_defaults_presets_and_invalid_save(self):
        default_rules = [{'find': 'Привет', 'replace': 'Привета', 'chance': 1}]
        chat_rules = [{'find': '[x]\n', 'replace': '\\1', 'chance': .5},
                      {'find': '\\1', 'replace': 'готово', 'chance': 1}]
        with tempfile.TemporaryDirectory() as temp_dir, \
             patch.object(character_utils, 'CHARACTERS_FILE', str(Path(temp_dir) / 'characters.json')), \
             patch.object(settings_manager, 'CHAT_SETTINGS_FILE', str(Path(temp_dir) / 'chat_settings.json')), \
             patch.object(settings_manager, 'LEGACY_CHAT_SETTINGS_FILE', str(Path(temp_dir) / 'legacy.json')), \
             patch.object(instance_paths, 'IS_MANAGED', False), main.app.test_client() as client:
            character_utils.save_characters({'anna': {'name': 'Анна', 'advanced_settings': {
                'lexicon_rules': default_rules}}})
            settings_manager.save_chat_settings({-1000: {'active_character_id': 'anna'},
                                                 -1001: {'active_character_id': 'anna'}})
            current = settings_manager.get_chat_settings(-1000)
            self.assertEqual(current['lexicon_rules'], default_rules)
            current['lexicon_rules'][0]['find'] = 'changed'
            self.assertEqual(settings_manager.get_chat_settings(-1000)['lexicon_rules'], default_rules)
            self.assertEqual(settings_manager.DEFAULT_CHAT_SETTINGS['lexicon_rules'], [])
            form = {key: ('true' if value else 'false') if isinstance(value, bool) else ('' if value is None else str(value))
                    for key, value in settings_manager.DEFAULT_CHAT_SETTINGS.items()
                    if not isinstance(value, list)}
            form.update(save_action='save_for_chat', lexicon_rules=json.dumps(chat_rules),
                        temperature='2',
                        auto_fallback_models='\n'.join(model_fallbacks.DEFAULT_CHAIN))
            response = client.post('/save_chat_settings/-1000', data=form)
            self.assertEqual(response.status_code, 200, response.get_json())
            self.assertEqual(settings_manager.get_chat_settings(-1000)['lexicon_rules'], chat_rules)
            self.assertEqual(settings_manager.get_chat_settings(-1000)['temperature'], 2)
            self.assertIsNone(settings_manager.get_chat_settings(-1001)['temperature'])
            self.assertEqual(settings_manager.get_chat_settings(-1001)['lexicon_rules'], default_rules)
            dm_form = dict(form, cluster_dm_overrides_present='1',
                           cluster_dm_auto_mode_check_interval='1.25',
                           cluster_dm_auto_mode_initial_wait='12',
                           cluster_dm_typing_delay_ms_min='80',
                           cluster_dm_substitution_chance='0')
            response = client.post('/save_chat_settings/-1000', data=dm_form)
            self.assertEqual(response.status_code, 200, response.get_json())
            overrides = settings_manager.get_chat_settings(-1000)['cluster_dm_settings_overrides']
            self.assertEqual(overrides, {'auto_mode_check_interval': 1.25,
                                         'auto_mode_initial_wait': 12.0,
                                         'typing_delay_ms_min': 80.0,
                                         'substitution_chance': 0.0})
            # Поля веток другого типа чата в форме нет - сохранённое значение остаётся.
            branch_form = dict(dm_form, dm_branch_prompt='СВОЙ ПРОМПТ', dm_branch_return_after_messages='5')
            self.assertEqual(client.post('/save_chat_settings/-1000', data=branch_form).status_code, 200)
            without_branch = {key: value for key, value in dm_form.items()
                              if not key.startswith('dm_branch_')}
            self.assertEqual(client.post('/save_chat_settings/-1000', data=without_branch).status_code, 200)
            self.assertEqual(settings_manager.get_chat_settings(-1000)['dm_branch_prompt'], 'СВОЙ ПРОМПТ')
            self.assertEqual(settings_manager.get_chat_settings(-1000)['dm_branch_return_after_messages'], 5)
            invalid_dm = dict(dm_form, cluster_dm_auto_mode_check_interval='0.1')
            self.assertEqual(client.post('/save_chat_settings/-1000', data=invalid_dm).status_code, 400)
            self.assertEqual(settings_manager.get_chat_settings(-1000)['cluster_dm_settings_overrides'],
                             overrides)
            saved = {str(k): v for k, v in settings_manager.load_chat_settings().items()}
            self.assertEqual(saved['-1000']['character_specifics']['anna']['advanced_settings']['lexicon_rules'], chat_rules)
            invalid = dict(form, lexicon_rules='[{"find":"x","chance":2}]')
            response = client.post('/save_chat_settings/-1000', data=invalid)
            self.assertEqual(response.status_code, 400)
            invalid = dict(form, temperature='NaN')
            self.assertEqual(client.post('/save_chat_settings/-1000', data=invalid).status_code, 400)
            self.assertEqual(settings_manager.get_chat_settings(-1000)['temperature'], 2)
            self.assertEqual(settings_manager.get_chat_settings(-1000)['lexicon_rules'], chat_rules)
            old_form = dict(form)
            old_form.pop('lexicon_rules')
            old_form.pop('temperature')
            self.assertEqual(client.post('/save_chat_settings/-1000', data=old_form).status_code, 200)
            self.assertEqual(settings_manager.get_chat_settings(-1000)['temperature'], 2)
            self.assertEqual(settings_manager.get_chat_settings(-1000)['lexicon_rules'], chat_rules)
            response = client.post('/apply_preset/-1000', data={'preset_id': 'human'})
            self.assertEqual(response.status_code, 200, response.get_json())
            self.assertEqual(settings_manager.get_chat_settings(-1000)['lexicon_rules'], chat_rules)
            self.assertEqual(settings_manager.get_chat_settings(-1000)['temperature'], 2)
            form['save_action'] = 'save_for_chat_and_default'
            self.assertEqual(client.post('/save_chat_settings/-1000', data=form).status_code, 200)
            self.assertEqual(settings_manager.get_chat_settings(-1001)['lexicon_rules'], chat_rules)
            self.assertEqual(settings_manager.get_chat_settings(-1001)['temperature'], 2)

    def test_new_chat_models_exclude_audio_and_preserve_configurable_timeout(self):
        options = {row['id']: row for row in web_routes._model_options(include_live=False)}
        for model in ('gemini-3.6-flash', 'gemma-4-26b-a4b-it', 'gemma-4-31b-it'):
            self.assertTrue(options[model]['free_tier'])
        self.assertEqual(options['gemma-4-31b-it']['tier'], 'light')
        self.assertEqual(options['gemini-4-carbon']['tier'], 'paid')
        for model in ('gemini-3.1-flash-tts-preview', 'gemini-3.5-transcribe',
                      'gemini-robotics-er-2-preview', 'gemini-3.8-live'):
            self.assertFalse(gemini_models.is_text_model(model))
            self.assertNotIn(model, options)
        def provider_config(model, settings):
            params = gemini_utils.build_generation_config(settings, model)
            options = ai_router.request.Options(**{k: v for k, v in params.items()
                                                   if k in ai_router.request.Options.__dataclass_fields__})
            return ai_router.request.gemini_config(model, options, [])
        for enabled, level in ((True, 'HIGH'), (False, 'MINIMAL')):
            config = provider_config('gemma-4-31b-it', {'enable_thinking': enabled})
            self.assertEqual(config.thinking_config.thinking_level, level)
            self.assertIsNone(config.thinking_config.thinking_budget)
        self.assertIsNone(provider_config('gemma-4-31b-it', {'enable_google_search': True}).tools)
        config = provider_config('gemini-3.8-flash', {'enable_thinking': True})
        self.assertEqual(config.thinking_config.thinking_level, 'HIGH')
        self.assertIsNone(config.thinking_config.thinking_budget)
        self.assertEqual(config.http_options.timeout, 300000)
        self.assertEqual(config.http_options.retry_options.attempts, 1)
        old = {'auto_fallback_request_timeout_s': 120}
        self.assertEqual(settings_manager._with_current_timeout(old)['auto_fallback_request_timeout_s'], 300)
        self.assertEqual(old['auto_fallback_request_timeout_s'], 120)
        explicit = dict(old, auto_fallback_timeout_version=2)
        self.assertEqual(settings_manager._with_current_timeout(explicit)['auto_fallback_request_timeout_s'], 120)

    def test_instances_keep_character_and_chat_settings_separate(self):
        """Два инстанса - две приватные БД; переключение через db._reset_for_tests."""
        import db as _db
        anna_rules = [{'find': 'привет', 'replace': 'привета', 'chance': 1}]
        oleg_rules = [{'find': 'привет', 'replace': 'здравствуйте', 'chance': .5}]
        characters = {'anna': {'name': 'Анна', 'advanced_settings': {'lexicon_rules': anna_rules}},
                      'oleg': {'name': 'Олег', 'advanced_settings': {'lexicon_rules': oleg_rules}}}
        temp_dir = tempfile.mkdtemp()
        try:
            shared_db = os.path.join(temp_dir, 'shared.db')
            anna_db = os.path.join(temp_dir, 'anna.db')
            oleg_db = os.path.join(temp_dir, 'oleg.db')

            def switch(private):
                _db._reset_for_tests(shared_db, private)
                _db.ensure_schema()

            with patch.object(character_utils, 'get_character', side_effect=characters.get):
                switch(anna_db)
                settings_manager.save_chat_settings({-1000: {'active_character_id': 'anna'}})
                self.assertEqual(settings_manager.get_chat_settings(-1000)['active_character_id'], 'anna')
                web_routes._store_advanced_settings(-1000, 'anna', {'duplication_chance': .01}, False)

                switch(oleg_db)
                with main.app.test_client() as client:
                    response = client.post('/chat/-1000/set_active_character', data={'character_id': 'oleg'})
                    self.assertEqual(response.status_code, 200)
                    response = client.post('/chat/-1000/set_model', data={'model_name': 'gpt-4.1-nano'})
                    self.assertEqual(response.status_code, 200)
                settings = settings_manager.get_chat_settings(-1000)
                self.assertEqual(settings['active_character_id'], 'oleg')
                self.assertEqual(settings['model_name'], 'gpt-4.1-nano')
                self.assertEqual(settings['duplication_chance'], .002)
                self.assertEqual(settings['lexicon_rules'], oleg_rules)

                switch(anna_db)
                settings = settings_manager.get_chat_settings(-1000)
                self.assertEqual(settings['active_character_id'], 'anna')
                self.assertEqual(settings['duplication_chance'], .01)
                self.assertEqual(settings['model_name'], '')
                self.assertEqual(settings['lexicon_rules'], anna_rules)

                # Прямой запрос в oleg_db, чтобы проверить, что модель записалась именно туда.
                switch(oleg_db)
                self.assertEqual(settings_manager.get_chat_settings(-1000)['active_character_id'], 'oleg')
        finally:
            _db._reset_for_tests(shared_db, anna_db)
            import shutil
            shutil.rmtree(temp_dir, ignore_errors=True)

    def test_selector_groups_and_paid_models_last(self):
        options = web_routes._model_options(include_live=False)
        for provider in ('gemini', 'openai'):
            tiers = [item['tier'] for item in options if item['provider'] == provider]
            self.assertEqual(tiers, sorted(tiers, key={'strong': 0, 'light': 1, 'unknown': 2, 'paid': 3}.get))
        by_id = {item['id']: item for item in options}
        self.assertEqual({item['id'] for item in options if item['provider'] == 'gemini' and item['free_tier']},
                         {row['id'] for row in gemini_budget.free_models()})
        for model in ('gpt-5.5', 'gpt-5.6-sol', 'gpt-5.6-terra', 'gpt-5.6-luna', 'gpt-6.3-astra'):
            self.assertEqual(by_id[model]['tier'], 'paid')
            self.assertFalse(by_id[model]['free_tier'])
        self.assertEqual(by_id['gpt-5.4-nano']['tier'], 'light')
        self.assertEqual(by_id['gemini-3.8-flash']['tier'], 'strong')
        self.assertEqual(by_id['gemini-3.5-flash-lite']['tier'], 'light')
        self.assertEqual(by_id['gemini-3-flash-preview']['tier'], 'strong')
        self.assertTrue(by_id['gemini-3-flash-preview']['free_tier'])
        self.assertEqual(gemini_models.get_model_info('gemini-3-flash-preview')['input_price'], .50)
        self.assertEqual(gemini_models.get_model_info('gemini-3-flash-preview')['output_price'], 3.00)
        shared_budget = providers.budget()
        if shared_budget:
            self.assertEqual(shared_budget.group_for('o3-mini'), 'small')
            limits = shared_budget.status()['groups']
            self.assertEqual(limits['large']['limit'], 250_000)
            self.assertEqual(limits['small']['limit'], 2_500_000)
            for option in options:
                if option['provider'] == 'openai':
                    self.assertEqual(shared_budget.group_for(option['id']), openai_models.free_tier_group(option['id']))

    def test_free_models_match_account_offer_exactly(self):
        expected = {
            'large': {'gpt-5.4', 'gpt-5.2', 'gpt-5.1', 'gpt-5', 'gpt-4.1', 'gpt-4o', 'o1', 'o3'},
            'small': {'gpt-5.4-mini', 'gpt-5.4-nano', 'gpt-5-mini', 'gpt-5-nano', 'gpt-4.1-mini',
                      'gpt-4.1-nano', 'gpt-4o-mini', 'o3-mini', 'o4-mini'},
        }
        for group, model_ids in expected.items():
            self.assertEqual(openai_models.FREE_TIER_GROUPS[group]['models'], model_ids)
        self.assertEqual(openai_models.free_tier_group('o3-mini-2025-01-31'), 'small')
        self.assertIsNone(openai_models.free_tier_group('gpt-5.5-2026-04-23'))
        live = openai_models.build_selector_options(['gpt-new-paid-model'])[-1]
        self.assertEqual(live['tier'], 'paid')
        self.assertFalse(live['free_tier'])
        self.assertFalse(openai_models.is_text_model('gpt-new-paid-model-2026-09-01'))

    def test_catalog_prices_are_present(self):
        for option in openai_models.build_selector_options():
            self.assertNotIn('цена неизвестна', option['price'], option['id'])
            self.assertIn('$', option['price'])
        info = openai_models.get_model_info('gpt-5.4-mini')
        self.assertEqual((info['input_price'], info['output_price']), (.75, 4.50))
        info = openai_models.get_model_info('gpt-5.4-nano')
        self.assertEqual((info['input_price'], info['output_price']), (.20, 1.25))

    def test_memory_model_override_and_legacy_fallback(self):
        generated_with = []

        def fake_generate(**kwargs):
            generated_with.append(kwargs['chain'])
            return 'важное событие', None

        characters = {'one': {'memory_prompt': '', 'personality_prompt': 'роль',
                              'memory_model_name': 'gpt-5.6-terra'}}
        with patch.object(character_utils, 'get_character', side_effect=lambda _id: characters['one']), \
             patch.object(character_utils, 'load_characters', return_value=characters), \
             patch.object(character_utils, 'save_characters', return_value=True), \
             patch.object(character_utils, 'generate_chat_reply_original', side_effect=fake_generate):
            text, error = character_utils.update_character_memory('one', 'Чат', False,
                                                                   [{'role': 'user', 'parts': [{'text': 'Привет'}]}],
                                                                   model_name='gemini-2.5-flash')
            self.assertIsNone(error)
            self.assertIn('важное событие', text)
            characters['one'].pop('memory_model_name')
            character_utils.update_character_memory('one', 'Чат', False,
                                                    [{'role': 'user', 'parts': [{'text': 'Ещё'}]}],
                                                    model_name='gpt-5.4-mini')
        default = providers.DEFAULT_MEMORY_CHAIN
        self.assertEqual(generated_with, [['gpt-5.6-terra'] + default, default])

    def test_memory_receives_one_text_transcript_and_old_lite_gets_successor(self):
        calls = []
        characters = {'one': {'memory_prompt': '', 'personality_prompt': 'роль',
                              'memory_model_chain': ['gemini-2.5-flash-lite']}}

        def generate(**kwargs):
            calls.append(kwargs)
            return 'Я запомнил важное событие.', None

        history = [{'role': 'user', 'parts': [{'text': '(ID: 1) привет'}]},
                   {'role': 'model', 'parts': [{'text': 'ответ'},
                                             {'mime_type': 'image/jpeg', 'image_base64': 'secret'}]}]
        with patch.object(character_utils, 'get_character', return_value=characters['one']), \
             patch.object(character_utils, 'load_characters', return_value=characters), \
             patch.object(character_utils, 'save_characters', return_value=True), \
             patch.object(character_utils, 'generate_chat_reply_original', side_effect=generate):
            memory, error = character_utils.update_character_memory('one', 'Чат', False, history,
                                                                     model_name='gemini-3.8-flash')
        self.assertIsNone(error)
        self.assertIn('важное событие', memory)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]['chain'], ['gemini-2.5-flash-lite', 'gemini-3.5-flash-lite'])
        self.assertEqual(calls[0]['chat_history'][0]['role'], 'user')
        self.assertEqual(len(calls[0]['chat_history']), 1)
        transcript = calls[0]['chat_history'][0]['parts'][0]['text']
        self.assertIn('Сообщение 1 (собеседник)', transcript)
        self.assertIn('Сообщение 2 (персонаж)', transcript)
        self.assertIn('[Изображение]', transcript)
        self.assertNotIn('secret', transcript)

    def test_memory_rejects_chat_line_instead_of_saving_it(self):
        characters = {'one': {'memory_prompt': '', 'personality_prompt': 'роль'}}
        generated = ['(ID: 15)\n[2026-09-20 12:00:00]\nпривет',
                     'Я узнал, что собеседник любит игры.']
        with patch.object(character_utils, 'get_character', return_value=characters['one']), \
             patch.object(character_utils, 'load_characters', return_value=characters), \
             patch.object(character_utils, 'save_characters', return_value=True), \
             patch.object(character_utils, 'generate_chat_reply_original',
                          side_effect=lambda **_kwargs: (generated.pop(0), None)) as generate:
            memory, error = character_utils.update_character_memory('one', 'Чат', False,
                [{'role': 'user', 'parts': [{'text': 'люблю игры'}]}],
                model_name='gemini-3.8-flash')
        self.assertIsNone(error)
        self.assertEqual(generate.call_count, 2)
        self.assertIn('Я узнал', memory)
        self.assertNotIn('(ID: 15)', memory)

    def test_memory_ladder_goes_to_ai_router_in_one_call(self):
        calls = []
        characters = {'one': {'memory_prompt': '', 'personality_prompt': 'роль',
                              'memory_model_chain': ['gpt-5.4-mini', 'gemini-3.5-flash-lite']}}

        def generate(**kwargs):
            calls.append(kwargs)
            return 'Я запомнил, что все обсуждали игры.', None

        with patch.object(character_utils, 'get_character', return_value=characters['one']), \
             patch.object(character_utils, 'load_characters', return_value=characters), \
             patch.object(character_utils, 'save_characters', return_value=True), \
             patch.object(character_utils, 'generate_chat_reply_original', side_effect=generate):
            memory, error = character_utils.update_character_memory(
                'one', 'Чат', True, [{'role': 'user', 'parts': [{'text': 'игры'}]}],
                model_name='gemini-3.8-flash', allow_paid_overage=True)
        self.assertIsNone(error)
        self.assertIn('обсуждали игры', memory)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]['chain'], ['gpt-5.4-mini', 'gemini-3.5-flash-lite'])
        # В лесенке бесплатная GPT не уходит в платные токены даже при разрешённом превышении:
        # кончился пул - ai_router берёт следующую модель.
        self.assertEqual(calls[0]['config'], {'allow_paid_overage': False, 'strict_free_budget': True})
        single = character_utils.memory_generation_config(['gpt-5.4-mini'], True)
        self.assertEqual(single, {'allow_paid_overage': True})

    def test_memory_ladder_failure_is_reported_and_not_saved(self):
        characters = {'one': {'memory_prompt': 'старое', 'personality_prompt': 'роль',
                              'memory_model_chain': ['gpt-5-mini', 'gemini-3.1-flash-lite']}}
        failure = 'Все модели цепочки не сработали. gpt-5-mini: quota; gemini-3.1-flash-lite: пустой ответ'
        with patch.object(character_utils, 'get_character', return_value=characters['one']), \
             patch.object(character_utils, 'load_characters', return_value=characters), \
             patch.object(character_utils, 'save_characters', return_value=True) as save, \
             patch.object(character_utils, 'generate_chat_reply_original', return_value=(None, failure)):
            memory, error = character_utils.update_character_memory(
                'one', 'Чат', False, [{'role': 'user', 'parts': [{'text': 'x'}]}], model_name='gpt-5.4')
        self.assertIsNone(memory)
        self.assertIn(failure, error)
        save.assert_not_called()

    def test_reply_adapter_hands_ladder_to_ai_router(self):
        import gemini_utils
        with patch.object(gemini_utils.ai_router, 'generate',
                          side_effect=ai_router.AllFailedError('Все модели цепочки не сработали.')) as generate, \
             patch.object(gemini_utils, '_write_request_log'), patch.object(gemini_utils, '_log_response'):
            text, error = gemini_utils.generate_chat_reply_original(
                None, 'промпт', [{'role': 'user', 'parts': [{'text': 'x'}]}],
                chain=['gpt-5.4', 'gpt-5.4-mini'], config={'allow_paid_overage': False, 'strict_free_budget': True})
            self.assertIsNone(text)
            self.assertIn('цепочки', error)
            kwargs = generate.call_args.kwargs
            self.assertEqual(kwargs['chain'], ['gpt-5.4', 'gpt-5.4-mini'])
            self.assertNotIn('model', kwargs)
            self.assertEqual((kwargs['allow_paid'], kwargs['strict_budget']), (False, True))
            gemini_utils.generate_chat_reply_original('gpt-5.4', 'промпт',
                                                      [{'role': 'user', 'parts': [{'text': 'x'}]}])
            self.assertEqual(generate.call_args.kwargs['model'], 'gpt-5.4')
            self.assertNotIn('chain', generate.call_args.kwargs)

    def test_memory_chain_default_is_smart_gpt_then_mini_then_gemini(self):
        default = ['gpt-5.4', 'gpt-5.4-mini', 'gemini-3.5-flash-lite', 'gemini-3.1-flash-lite']
        self.assertEqual(character_utils.memory_model_chain({}), default)
        self.assertEqual(character_utils.memory_model_chain({'memory_model_name': 'gpt-5-nano'}),
                         ['gpt-5-nano'] + default)
        self.assertEqual(character_utils.memory_model_chain({'memory_model_name': 'gpt-5.4-mini'}),
                         ['gpt-5.4-mini', 'gpt-5.4', 'gemini-3.5-flash-lite', 'gemini-3.1-flash-lite'])
        self.assertEqual(character_utils.memory_model_chain(
            {'memory_model_name': 'gpt-5-nano', 'memory_model_chain': ['gpt-5-mini', 'gpt-5-mini', ' ']}),
            ['gpt-5-mini'])

    def test_auto_memory_waits_after_failure_and_moves_anchor_to_newest(self):
        import bot_logic
        from auto_chat_cycle import AutoChatState

        def window(ids):
            return [{'role': 'user', 'message_id': i, 'parts': [{'text': f'Сообщение {i}'}]} for i in ids]

        state = AutoChatState()
        progress = lambda *args, **kwargs: None

        def step(history):
            bot_logic._auto_memory_step(
                state, history, 'one', {}, 'Чат', -100, 'gemini-3.8-flash', {}, progress)
            if state.memory_job:
                self.assertTrue(state.memory_job['done'].wait(5))

        with patch.object(bot_logic.character_utils, 'update_character_memory',
                          side_effect=[(None, 'quota'), ('память', None)]) as update:
            step(window([1, 2, 3]))
            self.assertEqual(state.memory_anchor, 1)
            step(window([2, 3, 4]))  # якорь ушёл - ошибка цепочки
            self.assertEqual(update.call_count, 1)
            step(window([3, 4, 5]))  # пауза: на каждом ходу не повторяем
            self.assertEqual(update.call_count, 1)
            state.memory_retry_at = 0.0
            step(window([3, 4, 5]))
            self.assertEqual(update.call_count, 2)
            # Сжато окно 1-3; следующий раз - когда уйдёт 3, а не через одно сообщение.
            self.assertEqual([m['message_id'] for m in update.call_args.kwargs['chat_history']], [1, 2, 3])
            step(window([3, 4, 5, 6]))
            self.assertEqual(state.memory_anchor, 3)
            self.assertEqual(update.call_count, 2)

    def test_reply_context_fetches_at_most_three_ancestors(self):
        import telegram_utils
        from datetime import datetime, timedelta

        base = datetime(2026, 9, 20, 12)
        messages = {}
        for index, message_id in enumerate((10, 20, 30, 40, 50)):
            messages[message_id] = SimpleNamespace(
                id=message_id, date=base + timedelta(minutes=index),
                sender_id=2, sender=SimpleNamespace(first_name='Анна', last_name=''),
                message=f'текст {message_id}', text=f'текст {message_id}',
                reply_to_msg_id=message_id - 10 if message_id > 10 else None,
                reactions=None, media=None, sticker=None, grouped_id=None)
        batches = []

        async def get_messages(_chat_id, *, limit=None, ids=None):
            if ids is None:
                return [messages[50]]
            batches.append(ids)
            return [messages[item] for item in ids]

        fake_client = SimpleNamespace(
            is_connected=lambda: True, is_user_authorized=AsyncMock(return_value=True),
            get_messages=get_messages, send_read_acknowledge=AsyncMock())
        with patch.object(telegram_utils, 'client', fake_client), \
             patch.object(telegram_utils, 'my_id', 1), \
             patch.object(telegram_utils, 'refresh_shared_stickers'), \
             patch.object(telegram_utils.image_history, 'for_chat', return_value={}):
            history, error = asyncio.run(telegram_utils.get_formatted_history(
                55, limit=1, settings={'reply_load_outside_context': True,
                                       'reply_context_depth': 3}, download_media=False))
        self.assertIsNone(error)
        self.assertEqual(batches, [[40], [30], [20]])
        self.assertEqual(len(history), 4)
        self.assertEqual([entry['outside_context'] for entry in history],
                         [True, True, True, False])

    def test_save_character_persists_memory_model(self):
        characters = {'one': {'name': 'Персонаж', 'memory_prompt': ''}}
        with patch.object(web_routes.character_utils, 'load_characters', return_value=characters), \
             patch.object(web_routes.character_utils, 'save_characters', return_value=True), \
             patch.object(web_routes, 'load_chat_settings', return_value={}), \
             patch.object(web_routes, 'save_chat_settings', return_value=True):
            with main.app.test_client() as client:
                response = client.post('/character/save/one/1000', data={'memory_model_name': 'gpt-5-mini'})
                self.assertEqual(response.status_code, 200)
                self.assertEqual(characters['one']['memory_model_name'], 'gpt-5-mini')
                invalid = client.post('/character/save/one/1000', data={'memory_model_name': 'gpt-5-audio'})
                self.assertEqual(invalid.status_code, 400)
                self.assertEqual(characters['one']['memory_model_name'], 'gpt-5-mini')

    def test_save_character_persists_memory_chain(self):
        characters = {'one': {'name': 'Персонаж', 'memory_prompt': ''}}
        with patch.object(web_routes.character_utils, 'load_characters', return_value=characters), \
             patch.object(web_routes.character_utils, 'save_characters', return_value=True), \
             patch.object(web_routes, 'load_chat_settings', return_value={}), \
             patch.object(web_routes, 'save_chat_settings', return_value=True):
            with main.app.test_client() as client:
                response = client.post('/character/save/one/1000',
                                       data={'memory_model_chain': 'gpt-5-mini\ngemini-3.5-flash-lite\ngpt-5-mini'})
                self.assertEqual(response.status_code, 200)
                self.assertEqual(characters['one']['memory_model_chain'], ['gpt-5-mini', 'gemini-3.5-flash-lite'])
                self.assertEqual(characters['one']['memory_model_name'], 'gpt-5-mini')
                invalid = client.post('/character/save/one/1000',
                                      data={'memory_model_chain': 'gpt-5-mini\ngpt-5-audio'})
                self.assertEqual(invalid.status_code, 400)
                self.assertEqual(characters['one']['memory_model_chain'], ['gpt-5-mini', 'gemini-3.5-flash-lite'])
                cleared = client.post('/character/save/one/1000', data={'memory_model_chain': ''})
                self.assertEqual(cleared.status_code, 200)
                self.assertEqual(characters['one']['memory_model_chain'], [])
                self.assertEqual(characters['one']['memory_model_name'], '')

    def test_save_character_keeps_memory_added_while_form_was_open(self):
        opened = '# Память\n- 2026-11-04, переписка в группе Чат: старое'
        characters = {'one': {'name': 'Персонаж',
                              'memory_prompt': opened + '\n- 2026-11-04, переписка в группе Чат: новое от бота'}}
        with patch.object(web_routes.character_utils, 'load_characters', return_value=characters), \
             patch.object(web_routes.character_utils, 'save_characters', return_value=True), \
             patch.object(web_routes, 'load_chat_settings', return_value={}), \
             patch.object(web_routes, 'save_chat_settings', return_value=True):
            with main.app.test_client() as client:
                # Форма не трогала память - остаётся версия из файла.
                data = client.post('/character/save/one/1000', data={
                    'memory_prompt': opened.replace('\n', '\r\n'), 'memory_prompt_base': opened}).get_json()
                self.assertIn('новое от бота', characters['one']['memory_prompt'])
                self.assertEqual(data['memory_prompt'], characters['one']['memory_prompt'])
                # Ручная правка сохраняется, а запись бота дописывается.
                client.post('/character/save/one/1000', data={
                    'memory_prompt': opened + '\n- мой факт', 'memory_prompt_base': opened})
                memory = characters['one']['memory_prompt']
                self.assertIn('- мой факт', memory)
                self.assertIn('новое от бота', memory)
                # Удалённая руками строка не возвращается.
                client.post('/character/save/one/1000', data={
                    'memory_prompt': memory.replace('\n- мой факт', ''), 'memory_prompt_base': memory})
                self.assertNotIn('мой факт', characters['one']['memory_prompt'])
                self.assertIn('новое от бота', characters['one']['memory_prompt'])

    def test_budget_endpoint_reports_shared_balance(self):
        fake = SimpleNamespace(status=lambda: {'groups': {'large': {'left': 120000},
                                                           'small': {'left': 2400000}}, 'source': 'local'})
        with patch.object(web_routes.providers, 'budget', return_value=fake):
            with main.app.test_client() as client:
                data = client.get('/api/openai/budget').get_json()
        self.assertTrue(data['available'])
        self.assertEqual(data['groups']['large']['left'], 120000)

    def test_cached_input_is_counted_once_in_free_token_budget(self):
        import openai_budget

        response = SimpleNamespace(usage=SimpleNamespace(
            input_tokens=100, output_tokens=30,
            input_tokens_details=SimpleNamespace(cached_tokens=80)))
        with tempfile.TemporaryDirectory() as temp_dir, \
             patch.dict(os.environ, {'OPENAI_BUDGET_DIR': temp_dir}):
            openai_budget.record_response('gpt-5-mini', response)
            status = openai_budget.status()
        self.assertEqual(status['groups']['small']['used'], 130)
        self.assertEqual(status['models'][0]['cached_tokens'], 80)

    def test_launcher_selects_remembered_account(self):
        accounts = {'Первый': 'accounts/first', 'Второй': 'accounts/second'}
        with patch.object(main, 'load_accounts', return_value=accounts), \
             patch.object(main, 'read_last_account', return_value='accounts/second'):
            self.assertEqual(main.choose_account(use_last=True), 'accounts/second')


class GenerationErrorTests(unittest.TestCase):
    """Ошибки API доходят до интерфейса и generation_log.txt; разбор 429 проверяет ai_router."""

    def setUp(self):
        fresh_state()
        ai_router.keys.add('gemini', 'fake-gemini-key', label='Тест')

    def failing_client(self, error):
        def generate_content(**_kwargs):
            raise error
        return SimpleNamespace(models=SimpleNamespace(generate_content=generate_content))

    def test_quota_error_keeps_api_report_in_generation_log_with_media(self):
        error = gemini_api_error(details=[quota_violation('RequestsPerMinute', quotaValue='0',
                                                          subject='full-report-subject')])
        history = [{'role': 'user', 'parts': [{'text': 'Что на картинке?'},
                                            {'mime_type': 'image/jpeg', 'image_base64': 'aW1hZ2U='}]}]
        with tempfile.TemporaryDirectory() as temp_dir, \
             patch.object(gemini_utils, 'GENERATION_LOG_FILE', str(Path(temp_dir) / 'generation.log')), \
             fake_clients(**{'fake-gemini-key': self.failing_client(error)}):
            result, returned_error = gemini_utils.generate_chat_reply_original('gemini-3.5-flash-lite', 'Персонаж', history)
            log = Path(gemini_utils.GENERATION_LOG_FILE).read_text(encoding='utf-8')
        self.assertIsNone(result)
        self.assertIn('равна 0', returned_error)
        for expected in ('CONTENTS', 'Что на картинке?', '[MEDIA DATA PRESENT]', 'RESPONSE', 'quotaValue',
                         'равна 0', 'full-report-subject', 'status=RESOURCE_EXHAUSTED'):
            self.assertIn(expected, log)
        self.assertNotIn('fake-gemini-key', log)
        self.assertTrue(gemini_models.is_retired('models/gemini-3-pro-preview'))
        self.assertFalse(gemini_models.is_retired('gemini-3.1-flash-lite-preview'))
        self.assertFalse(gemini_models.is_retired('gemini-3-flash-preview'))
        self.assertTrue(gemini_models.get_model_info('gemini-3.5-flash-lite')['free_tier'])
        self.assertFalse(gemini_models.get_model_info('gemini-3.1-pro-preview')['free_tier'])

    def test_search_429_explains_free_tier_and_preserves_original_error(self):
        error = gemini_api_error(details=[{'@type': 'type.googleapis.com/google.rpc.Help',
                                           'links': [{'url': 'https://ai.google.dev/gemini-api/docs/rate-limits'}]}])
        history = [{'role': 'user', 'parts': [{'text': 'Привет'}]}]
        with tempfile.TemporaryDirectory() as temp_dir, \
             patch.object(gemini_utils, 'GENERATION_LOG_FILE', str(Path(temp_dir) / 'generation.log')), \
             fake_clients(**{'fake-gemini-key': self.failing_client(error)}):
            config = gemini_utils.build_generation_config({'enable_google_search': True}, 'gemini-3.5-flash-lite')
            result, returned_error = gemini_utils.generate_chat_reply_original('gemini-3.5-flash-lite', 'Персонаж',
                                                                               history, config)
            log = Path(gemini_utils.GENERATION_LOG_FILE).read_text(encoding='utf-8')
        self.assertIsNone(result)
        self.assertIn('429', returned_error)
        self.assertIn('выключите', returned_error)
        self.assertIn('Google Search', returned_error)
        self.assertNotIn('RPM', returned_error)
        self.assertIn(returned_error, log)


class KeyRoutesTests(unittest.TestCase):
    """Маршруты ключей работают с общим хранилищем ai_router; все ключи вымышленные."""

    def setUp(self):
        fresh_state()
        self.key = 'test-quota-key-a'
        self.model = 'gemini-3.8-flash'
        self.key_id = ai_router.keys.add('gemini', self.key, label='Тест')['id']

    def values(self, **changes):
        result = dict(rpm=5, tpm=250000, rpd=20, requests_today=0, successful_today=0,
                      requests_last_minute=0, input_tokens_last_minute=0)
        result.update(changes)
        return result

    def test_key_copy_is_explicit_non_cached_and_rejects_unknown_ids(self):
        with patch.object(events, 'publish') as publish, main.app.test_client() as client:
            status = client.get('/api/keys').get_data(as_text=True)
            self.assertNotIn(self.key, status)
            response = client.post('/api/keys/copy', json={'key_ids': [self.key_id]})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json['values'], {self.key_id: self.key})
            self.assertEqual(response.headers['Cache-Control'], 'no-store')
            self.assertEqual(client.post('/api/keys/copy', json={'key_ids': ['another-instance']}).status_code, 400)
            self.assertEqual(client.get('/api/keys/copy').status_code, 405)
            self.assertEqual(client.post('/api/keys/copy', headers={'Origin': 'https://other.example'},
                                         json={'key_ids': [self.key_id]}).status_code, 403)
            publish.assert_not_called()

    def test_table_routes_apply_correction_without_telegram_or_secrets(self):
        with patch.object(events, 'publish'):
            client = main.app.test_client()
            result = client.post('/api/gemini/usage/correct', json={'key_id': self.key_id, 'model': self.model,
                'values': self.values(requests_today=20, successful_today=20)})
            self.assertEqual(result.status_code, 200)
            result = client.get('/api/gemini/usage')
            self.assertEqual(result.status_code, 200)
            self.assertNotIn(self.key, result.get_data(as_text=True))
            self.assertEqual(len(result.json['keys'][0]['gemini_usage']),
                             sum(map(gemini_budget.has_free_quota, gemini_budget.CHAT_MODEL_IDS)))
            self.assertIn(self.model, result.json['blocked_models'])
            result = client.post('/api/gemini/usage/correct', json={'key_id': self.key_id, 'model': self.model,
                'values': self.values(requests_today=3, successful_today=2)})
            self.assertEqual(result.status_code, 200)
            self.assertNotIn(self.model, client.get('/api/gemini/usage').json['blocked_models'])
            self.assertEqual(client.post('/api/gemini/usage/correct', json={'key_id': 'missing',
                'model': self.model, 'values': self.values()}).json['status'], 'error')

    def test_save_keys_keeps_masked_secrets_and_legacy_file_is_imported_once(self):
        legacy = Path(STATE_ROOT) / 'legacy_api_keys.json'
        legacy.write_text(json.dumps({'keys': [{'id': 'old', 'key': 'old-gemini-key', 'provider': 'gemini',
                                                'label': 'Старый'}]}), encoding='utf-8')
        with patch.object(key_pool, 'API_KEYS_FILE', str(legacy)), patch.object(events, 'publish'), \
             main.app.test_client() as client:
            ids = {k['label']: k['id'] for k in key_pool.load_keys()}
            self.assertEqual(set(ids), {'Тест', 'Старый'})
            masked = client.get('/api/keys').json['keys'][0]['masked']
            response = client.post('/api/keys/save', json={'keys': [
                {'id': ids['Тест'], 'key': masked, 'label': 'Переименован', 'enabled': True, 'provider': 'gemini'},
                {'key': 'sk-proj-new', 'label': 'OpenAI', 'provider': 'openai'}]})
            self.assertEqual(response.status_code, 200, response.json)
            self.assertEqual(ai_router.keys.secret(ids['Тест']), self.key)
            self.assertEqual(ai_router.keys.get(ids['Тест'])['label'], 'Переименован')
            self.assertEqual(ai_router.keys.secrets('openai'), ['sk-proj-new'])
            self.assertEqual({k['label'] for k in key_pool.load_keys()}, {'Переименован', 'OpenAI'})


class AutoFallbackTests(unittest.TestCase):
    def test_transport_deadline_is_forwarded_to_both_providers(self):
        fresh_state()
        ai_router.keys.add('gemini', 'fake-gemini')
        ai_router.keys.add('openai', 'sk-proj-fake')
        history = [{'role': 'user', 'parts': [{'text': 'привет'}]}]
        captured = []
        gemini = SimpleNamespace(models=SimpleNamespace(
            generate_content=lambda **kw: captured.append(kw['config'].http_options) or gemini_reply()))
        openai_client = SimpleNamespace(responses=SimpleNamespace(
            create=lambda **kw: captured.append(kw['timeout']) or openai_reply()))
        with tempfile.TemporaryDirectory() as temp_dir, \
             patch.object(gemini_utils, 'GENERATION_LOG_FILE', str(Path(temp_dir) / 'generation.log')), \
             fake_clients(**{'fake-gemini': gemini, 'sk-proj-fake': openai_client}):
            for model in ('gemini-3.8-flash', 'gpt-5.4-mini'):
                gemini_utils.generate_chat_reply_original(model, 'роль', history, request_timeout_s=17)
        self.assertEqual(captured[0].timeout, 17000)
        self.assertEqual(captured[0].retry_options.attempts, 1)
        self.assertEqual(captured[1], 17)

    def test_custom_order_restarts_at_first_model_and_falls_back_after_all_keys(self):
        import threading
        fresh_state()
        ai_router.keys.add('gemini', 'fake-a', label='a')
        ai_router.keys.add('gemini', 'fake-b', label='b')
        calls = []

        def client(label):
            def generate_content(**kw):
                calls.append((kw['model'], label))
                if kw['model'] == 'gemini-first':
                    raise gemini_api_error(503, message='High capacity')
                return gemini_reply()
            return SimpleNamespace(models=SimpleNamespace(generate_content=generate_content))

        history = [{'role': 'user', 'parts': [{'text': 'Привет'}]}]
        with tempfile.TemporaryDirectory() as temp_dir, \
             patch.object(gemini_utils, 'GENERATION_LOG_FILE', str(Path(temp_dir) / 'generation.log')), \
             fake_clients(**{'fake-a': client('a'), 'fake-b': client('b')}), patch.object(events, 'publish'):
            for _ in range(2):
                result = model_fallbacks.generate({'auto_fallback_enabled': True,
                    'auto_fallback_models': ['gemini-first', 'gemini-second']}, 'ignored', 'роль', history,
                    100, lambda *a, **kw: None, threading.Event(), gemini_utils.generate_chat_reply_original,
                    gemini_utils.build_generation_config)
                self.assertEqual(result, ('ответ', None, 'gemini-second'))
        self.assertEqual(calls, [('gemini-first', 'a'), ('gemini-first', 'b'), ('gemini-second', 'a'),
                                 ('gemini-first', 'b'), ('gemini-first', 'a'), ('gemini-second', 'b')])

    def test_free_openai_budget_skips_large_and_uses_mini_even_when_paid_overage_on(self):
        import threading
        import openai_budget
        fresh_state()
        ai_router.keys.add('openai', 'sk-proj-fake')
        openai_budget.record('gpt-5.4', 250_000, 0)
        attempted = []
        fake = SimpleNamespace(responses=SimpleNamespace(
            create=lambda **kw: attempted.append(kw['model']) or openai_reply('готово')))
        with tempfile.TemporaryDirectory() as temp_dir, \
             patch.object(gemini_utils, 'GENERATION_LOG_FILE', str(Path(temp_dir) / 'generation.log')), \
             fake_clients(**{'sk-proj-fake': fake}), patch.object(events, 'publish'):
            result = model_fallbacks.generate({'auto_fallback_enabled': True,
                'auto_fallback_models': ['gpt-5.4', 'gpt-5.4-mini'], 'allow_paid_overage': True}, 'ignored',
                'роль', [{'role': 'user', 'parts': [{'text': 'привет'}]}], 100, lambda *a, **kw: None,
                threading.Event(), gemini_utils.generate_chat_reply_original, gemini_utils.build_generation_config)
        self.assertEqual(result, ('готово', None, 'gpt-5.4-mini'))
        self.assertEqual(attempted, ['gpt-5.4-mini'])

    def test_all_errors_empty_replies_and_stop_never_stall_inside_chain(self):
        import threading
        stop = threading.Event()
        calls = []
        def generate_fn(**kw):
            calls.append(kw['model_name'])
            if len(calls) == 1: raise RuntimeError('ошибка')
            return '', None
        settings = {'auto_fallback_enabled': True, 'auto_fallback_models': ['gemini-a', 'gemini-b']}
        with patch.object(events, 'publish'):
            result = model_fallbacks.generate(settings, 'ignored', 'роль', [], 100,
                lambda *a, **kw: None, stop, generate_fn, gemini_utils.build_generation_config)
            self.assertIn('Все модели цепочки', result[1])
            stop.set()
            model_fallbacks.generate(settings, 'ignored', 'роль', [], 100,
                lambda *a, **kw: None, stop, generate_fn, gemini_utils.build_generation_config)
        self.assertEqual(calls, ['gemini-a', 'gemini-b'])
        self.assertEqual(model_fallbacks.parse_chain('gpt-5.4-mini\ngemini-3.8-flash\ngpt-5.4-mini'),
                         ['gpt-5.4-mini', 'gemini-3.8-flash', 'gpt-5.4-mini'])


if __name__ == '__main__':
    unittest.main()
