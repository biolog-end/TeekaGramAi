"""Копирование и удаление персонажей, живое обновление памяти. Без Telegram и API."""

import json
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import app_state
import character_utils
import db
import events
import main
import scattered_chatting
import settings_manager


def _bootstrap_instance_db(path: Path, chat_settings: dict) -> None:
    """Готовит `teeka.db` стороннего инстанса (другой приватный DB)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=5, isolation_level=None)
    try:
        conn.execute('PRAGMA journal_mode = WAL')
        conn.execute('''CREATE TABLE IF NOT EXISTS chat_settings (
            chat_id INTEGER PRIMARY KEY, data TEXT NOT NULL, updated_at REAL NOT NULL)''')
        conn.execute('DELETE FROM chat_settings')
        for chat_id, record in chat_settings.items():
            conn.execute(
                'INSERT INTO chat_settings (chat_id, data, updated_at) VALUES (?, ?, 0)',
                (int(chat_id), json.dumps(record, ensure_ascii=False)),
            )
    finally:
        conn.close()


def _instance_chats(path: Path) -> dict:
    conn = sqlite3.connect(str(path), timeout=5, isolation_level=None)
    try:
        return {str(row[0]): json.loads(row[1])
                for row in conn.execute('SELECT chat_id, data FROM chat_settings')}
    finally:
        conn.close()


class CharacterCopyDeleteTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        (root / 'data').mkdir(parents=True)
        (root / 'data' / 'instances' / 'abc').mkdir(parents=True)
        self.main_db = root / 'data' / 'teeka.db'
        self.shared_db = root / 'data' / 'teeka_shared.db'
        self.instance_db = root / 'data' / 'instances' / 'abc' / 'teeka.db'
        db._reset_for_tests(str(self.shared_db), str(self.main_db))
        db.ensure_schema()
        self.patches = [
            patch.object(settings_manager, 'ROOT', root),
            patch.object(app_state, 'auto_mode_workers', {}),
            patch.object(scattered_chatting, 'is_running', return_value=False),
        ]
        for item in self.patches:
            item.start()
        character_utils.save_characters({
            'src': {'name': 'Махир', 'personality_prompt': 'личность', 'memory_prompt': '- было',
                    'enabled_sticker_packs': ['cat_1'], 'advanced_settings': {'temperature': 1.5}},
            'other': {'name': 'Другой', 'memory_prompt': ''},
        })
        settings_manager.save_chat_settings({
            100: {'active_character_id': 'src', 'character_specifics': {
                'src': {'chat_context_prompt': 'контекст 100', 'advanced_settings': {'typo_chance': .3}}}},
            -200: {'active_character_id': 'other', 'character_specifics': {
                'other': {'chat_context_prompt': 'чужой'}}},
        })
        _bootstrap_instance_db(self.instance_db, {
            300: {'active_character_id': 'src', 'character_specifics': {
                'src': {'chat_context_prompt': 'контекст 300'}}},
        })
        self.client = main.app.test_client()

    def tearDown(self):
        for item in reversed(self.patches):
            item.stop()
        db._reset_for_tests(str(self.shared_db), str(self.main_db))
        self.temp.cleanup()

    def test_copy_takes_everything_including_memory_and_per_chat_settings(self):
        response = self.client.post('/character/copy/src', data={'name': 'Махир 2'})
        self.assertEqual(response.status_code, 200, response.get_json())
        new_id = response.get_json()['character_id']

        characters = character_utils.load_characters()
        copy, source = characters[new_id], characters['src']
        self.assertEqual(copy['name'], 'Махир 2')
        self.assertEqual(source['name'], 'Махир')
        for key in ('personality_prompt', 'memory_prompt', 'enabled_sticker_packs', 'advanced_settings'):
            self.assertEqual(copy[key], source[key])

        main_chats = settings_manager.load_chat_settings()
        self.assertEqual(main_chats[100]['character_specifics'][new_id],
                         main_chats[100]['character_specifics']['src'])
        self.assertEqual(main_chats[100]['active_character_id'], 'src')
        self.assertNotIn(new_id, main_chats[-200]['character_specifics'])
        instance_chats = _instance_chats(self.instance_db)
        self.assertEqual(instance_chats['300']['character_specifics'][new_id]['chat_context_prompt'],
                         'контекст 300')

    def test_copy_without_name_gets_default_name(self):
        new_id = self.client.post('/character/copy/src', data={}).get_json()['character_id']
        self.assertEqual(character_utils.get_character(new_id)['name'], 'Махир (копия)')

    def test_copy_unknown_character_fails(self):
        self.assertEqual(self.client.post('/character/copy/nope').status_code, 404)

    def test_delete_removes_character_and_clears_chats_everywhere(self):
        response = self.client.post('/character/delete/src')
        self.assertEqual(response.status_code, 200, response.get_json())
        self.assertNotIn('src', character_utils.load_characters())
        self.assertIn('other', character_utils.load_characters())

        main_chats = settings_manager.load_chat_settings()
        self.assertNotIn('active_character_id', main_chats[100])
        self.assertNotIn('src', main_chats[100].get('character_specifics', {}))
        self.assertEqual(main_chats[-200]['active_character_id'], 'other')
        instance_chats = _instance_chats(self.instance_db)
        self.assertNotIn('active_character_id', instance_chats['300'])
        self.assertIsNone(settings_manager.get_chat_settings(100)['active_character_id'])

    def test_delete_refused_while_auto_mode_runs_with_character(self):
        stop = threading.Event()
        thread = threading.Thread(target=stop.wait, daemon=True)
        thread.start()
        try:
            app_state.auto_mode_workers[100] = {'thread': thread}
            response = self.client.post('/character/delete/src')
        finally:
            stop.set()
        self.assertEqual(response.status_code, 400)
        self.assertIn('авто-режим', response.get_json()['message'])
        self.assertIn('src', character_utils.load_characters())

    def test_delete_refused_while_scattered_runs_with_character(self):
        with patch.object(scattered_chatting, 'is_running', return_value=True), \
             patch.object(scattered_chatting, 'load_config', return_value={'character_id': 'src'}):
            response = self.client.post('/character/delete/src')
        self.assertEqual(response.status_code, 400)
        self.assertIn('src', character_utils.load_characters())


class MemoryEventTests(unittest.TestCase):
    def test_memory_update_publishes_fresh_memory(self):
        temp_dir = tempfile.mkdtemp()
        try:
            db._reset_for_tests(
                str(Path(temp_dir) / 'shared.db'),
                str(Path(temp_dir) / 'private.db'),
            )
            db.ensure_schema()
            with patch.object(character_utils, '_summarize', return_value=('Запомнил главное.', None)), \
                 patch.object(events, 'publish') as publish:
                character_utils.save_characters({'one': {'name': 'Один', 'memory_prompt': '- старое'}})
                memory, error = character_utils.update_character_memory(
                    'one', 'Чат', False, [{'role': 'user', 'parts': [{'text': 'привет'}]}])
            self.assertIsNone(error)
            publish.assert_called_once_with('character_memory', {'character_id': 'one', 'memory_prompt': memory})
            self.assertIn('Запомнил главное.', memory)
            self.assertTrue(memory.startswith('- старое'))
        finally:
            db._reset_for_tests(
                str(Path(temp_dir) / 'shared.db'),
                str(Path(temp_dir) / 'private.db'),
            )
            import shutil
            shutil.rmtree(temp_dir, ignore_errors=True)


if __name__ == '__main__':
    unittest.main()
