"""ban_him() и write_person(): парсинг, исполнение и память. Без Telegram."""

import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import bot_commands
import character_utils


class ExtractActionsTests(unittest.TestCase):
    def test_ban_him_in_dm_captured(self):
        text, actions = bot_commands.extract_actions('ну всё, пока!\nban_him()', 123)
        self.assertEqual(text.strip(), 'ну всё, пока!')
        self.assertTrue(actions['ban'])
        self.assertEqual(actions['writes'], [])

    def test_ban_him_in_group_ignored(self):
        text, actions = bot_commands.extract_actions('текст\nban_him()', -123)
        self.assertEqual(text.strip(), 'текст')
        self.assertFalse(actions['ban'])

    def test_write_person_username(self):
        text, actions = bot_commands.extract_actions('напишу кадзу\nwrite_person(@kadzu)', -1)
        self.assertNotIn('write_person', text)
        self.assertEqual(actions['writes'], ['@kadzu'])

    def test_write_person_by_name(self):
        text, actions = bot_commands.extract_actions('write_person(Соня)', -1)
        self.assertEqual(actions['writes'], ['Соня'])

    def test_multiple_commands_accumulate(self):
        text, actions = bot_commands.extract_actions(
            'что-то\nwrite_person(@a)\nwrite_person(@b)\nban_him()', 42)
        self.assertEqual(actions['writes'], ['@a', '@b'])
        self.assertTrue(actions['ban'])

    def test_quoted_name_unwrapped(self):
        _, actions = bot_commands.extract_actions('write_person("Антон")', -1)
        self.assertEqual(actions['writes'], ['Антон'])

    def test_empty_write_person_ignored(self):
        _, actions = bot_commands.extract_actions('write_person()', -1)
        self.assertEqual(actions['writes'], [])

    def test_commands_inside_words_left_alone(self):
        text, actions = bot_commands.extract_actions('my_ban_him() ok', 99)
        self.assertEqual(text, 'my_ban_him() ok')
        self.assertFalse(actions['ban'])

    def test_no_commands_passes_through(self):
        text, actions = bot_commands.extract_actions('просто текст', 1)
        self.assertEqual(text, 'просто текст')
        self.assertFalse(actions['ban'])
        self.assertEqual(actions['writes'], [])


class BlockPeerTests(unittest.TestCase):
    def test_block_sends_request(self):
        peer = object()
        sent = []

        class FakeClient:
            is_connected = staticmethod(lambda: True)
            get_input_entity = AsyncMock(return_value=peer)

            async def __call__(self, request):
                sent.append(request)
                return 'ok'

        client = FakeClient()
        with patch('telegram_utils.client', client):
            ok, err = asyncio.run(bot_commands.block_peer(555))
        self.assertTrue(ok, err)
        self.assertIsNone(err)
        client.get_input_entity.assert_awaited_once_with(555)
        from telethon.tl.functions.contacts import BlockRequest
        self.assertEqual(len(sent), 1)
        self.assertIsInstance(sent[0], BlockRequest)

    def test_block_failure_returns_error(self):
        client_mock = MagicMock()
        client_mock.is_connected.return_value = True
        client_mock.get_input_entity = AsyncMock(side_effect=RuntimeError('нет доступа'))
        with patch('telegram_utils.client', client_mock):
            ok, err = asyncio.run(bot_commands.block_peer(555))
        self.assertFalse(ok)
        self.assertIn('нет доступа', err)

    def test_client_missing_returns_error(self):
        with patch('telegram_utils.client', None):
            ok, err = asyncio.run(bot_commands.block_peer(1))
        self.assertFalse(ok)
        self.assertIn('не подключен', err)


class ResolveWriteTargetTests(unittest.TestCase):
    def test_username_resolved_via_entity(self):
        entity = SimpleNamespace(id=42, first_name='Кэз', last_name='')
        client_mock = MagicMock()
        client_mock.is_connected.return_value = True
        client_mock.get_entity = AsyncMock(return_value=entity)
        with patch('telegram_utils.client', client_mock):
            result, error = asyncio.run(bot_commands.resolve_write_target('@kadzu', -100))
        self.assertIsNone(error)
        self.assertEqual(result, {'id': 42, 'name': 'Кэз'})
        client_mock.get_entity.assert_awaited_once_with('@kadzu')

    def test_username_failure_returns_error(self):
        client_mock = MagicMock()
        client_mock.is_connected.return_value = True
        client_mock.get_entity = AsyncMock(side_effect=ValueError('No user'))
        with patch('telegram_utils.client', client_mock):
            result, error = asyncio.run(bot_commands.resolve_write_target('@nope', -100))
        self.assertIsNone(result)
        self.assertIn('@nope', error)

    def test_name_in_dm_source_rejected(self):
        client_mock = MagicMock()
        client_mock.is_connected.return_value = True
        with patch('telegram_utils.client', client_mock):
            result, error = asyncio.run(bot_commands.resolve_write_target('Соня', 999))
        self.assertIsNone(result)
        self.assertIn('@username', error)

    def test_name_in_group_uses_cluster_resolver(self):
        client_mock = MagicMock()
        client_mock.is_connected.return_value = True
        client_mock.get_me = AsyncMock(return_value=SimpleNamespace(id=1))

        async def fake_resolve(group_id, query, own_id):
            self.assertEqual(group_id, -100)
            self.assertEqual(query, 'Соня')
            self.assertEqual(own_id, 1)
            return {'id': 77, 'name': 'Соня'}, None

        with patch('telegram_utils.client', client_mock), \
             patch('cluster_chatting.resolve_group_member', side_effect=fake_resolve):
            result, error = asyncio.run(bot_commands.resolve_write_target('Соня', -100))
        self.assertIsNone(error)
        self.assertEqual(result, {'id': 77, 'name': 'Соня'})

    def test_empty_target(self):
        with patch('telegram_utils.client', MagicMock(is_connected=lambda: True)):
            result, error = asyncio.run(bot_commands.resolve_write_target('', -100))
        self.assertIsNone(result)
        self.assertIn('не указано', error)


class LogBanToMemoryTests(unittest.TestCase):
    def test_line_appended_and_published(self):
        with tempfile.TemporaryDirectory() as temp_dir, \
             patch.object(character_utils, 'CHARACTERS_FILE', str(Path(temp_dir) / 'characters.json')):
            character_utils.save_characters({'anna': {'name': 'Анна', 'memory_prompt': '- старое'}})
            with patch.object(character_utils, 'publish_memory') as publish:
                bot_commands.log_ban_to_memory('anna', 'Вася')
            publish.assert_called_once()
            memory = character_utils.get_character('anna')['memory_prompt']
        self.assertIn('заблокировал(а) Вася в личке.', memory)
        self.assertTrue(memory.startswith('- старое'))

    def test_missing_character_noop(self):
        with tempfile.TemporaryDirectory() as temp_dir, \
             patch.object(character_utils, 'CHARACTERS_FILE', str(Path(temp_dir) / 'characters.json')):
            character_utils.save_characters({})
            bot_commands.log_ban_to_memory('ghost', 'X')  # не должно падать
            self.assertEqual(character_utils.load_characters(), {})


class EnsurePeerCommandsTests(unittest.TestCase):
    def test_appends_block_once(self):
        with tempfile.TemporaryDirectory() as temp_dir, \
             patch.object(character_utils, 'CHARACTERS_FILE', str(Path(temp_dir) / 'characters.json')):
            character_utils.save_characters({
                'legacy': {'name': 'L', 'system_commands_prompt': 'Прежние команды.'},
                'new': {'name': 'N', 'system_commands_prompt': 'уже', 'peer_commands_added': True},
            })
            character_utils.ensure_peer_commands()
            legacy = character_utils.get_character('legacy')
            new = character_utils.get_character('new')
        self.assertNotIn('ban_him()', legacy['system_commands_prompt'])
        self.assertIn('write_person', legacy['system_commands_prompt'])
        self.assertTrue(legacy['peer_commands_added'])
        self.assertEqual(new['system_commands_prompt'], 'уже')

    def test_second_call_is_noop(self):
        with tempfile.TemporaryDirectory() as temp_dir, \
             patch.object(character_utils, 'CHARACTERS_FILE', str(Path(temp_dir) / 'characters.json')):
            character_utils.save_characters({'c': {'name': 'C', 'system_commands_prompt': 'base'}})
            character_utils.ensure_peer_commands()
            first = character_utils.get_character('c')['system_commands_prompt']
            character_utils.ensure_peer_commands()
            second = character_utils.get_character('c')['system_commands_prompt']
        self.assertEqual(first, second)


class DmCommandsTests(unittest.TestCase):
    def test_legacy_ban_line_moved_once(self):
        prompt = 'Команды.\r\n' + character_utils._LEGACY_BAN_LINE + 'write_person(@x)\n'
        with tempfile.TemporaryDirectory() as temp_dir, \
             patch.object(character_utils, 'CHARACTERS_FILE', str(Path(temp_dir) / 'characters.json')):
            character_utils.save_characters({
                'old': {'name': 'O', 'system_commands_prompt': prompt},
                'edited': {'name': 'E', 'system_commands_prompt': 'мой ban_him() текст'},
            })
            character_utils.ensure_command_prompts()
            old = character_utils.get_character('old')
            edited = character_utils.get_character('edited')
            cleared = dict(old, system_commands_prompt='вернул ' + character_utils._LEGACY_BAN_LINE,
                           dm_commands_prompt='', buttons_prompt='')
            character_utils.save_characters({'old': cleared})
            character_utils.ensure_command_prompts()
            again = character_utils.get_character('old')
        self.assertNotIn('ban_him', old['system_commands_prompt'])
        self.assertEqual(old['dm_commands_prompt'], character_utils.DEFAULT_DM_COMMANDS_PROMPT)
        self.assertEqual(old['buttons_prompt'], character_utils.DEFAULT_BUTTONS_PROMPT)
        self.assertEqual(edited['system_commands_prompt'], 'мой ban_him() текст')
        # Повторный запуск не возвращает ни строку, ни очищенные пользователем поля.
        self.assertIn(character_utils._LEGACY_BAN_LINE, again['system_commands_prompt'])
        self.assertEqual((again['dm_commands_prompt'], again['buttons_prompt']), ('', ''))

    def test_prompt_only_in_dm(self):
        character = {'system_commands_prompt': 'КОМАНДЫ', 'dm_commands_prompt': 'СВОЙ ban_him()'}
        with patch.object(character_utils, 'get_character', return_value=character):
            dm = character_utils.get_full_prompt_for_character('c', is_group=False)
            group = character_utils.get_full_prompt_for_character('c', is_group=True)
            character['dm_commands_prompt'] = ''
            empty = character_utils.get_full_prompt_for_character('c', is_group=False)
        self.assertIn('СВОЙ ban_him()', dm)
        self.assertNotIn('ban_him', group)
        self.assertNotIn('ban_him', empty)

    def test_new_character_gets_defaults(self):
        with tempfile.TemporaryDirectory() as temp_dir, \
             patch.object(character_utils, 'CHARACTERS_FILE', str(Path(temp_dir) / 'characters.json')):
            character = character_utils.get_character(character_utils.create_new_character('N'))
        self.assertEqual(character['dm_commands_prompt'], character_utils.DEFAULT_DM_COMMANDS_PROMPT)
        self.assertEqual(character['buttons_prompt'], character_utils.DEFAULT_BUTTONS_PROMPT)
        self.assertNotIn('ban_him', character['system_commands_prompt'])


if __name__ == '__main__':
    unittest.main()
