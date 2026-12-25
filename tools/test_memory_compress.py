"""Сжатие памяти персонажа раз в N пополнений. Без Telegram и API."""
import os as _os
import tempfile as _tempfile

_STATE_ROOT = _tempfile.mkdtemp(prefix='teeka_tests_')
for _name in ('AI_ROUTER_DIR', 'GEMINI_BUDGET_DIR', 'OPENAI_BUDGET_DIR'):
    _os.environ.setdefault(_name, _os.path.join(_STATE_ROOT, _name.lower()))

from copy import deepcopy
from pathlib import Path
import unittest
from unittest.mock import MagicMock, patch

import character_utils
import decision_gate
import memory_compress

# Журнал решений тестов - во временной папке, не в logs/ проекта.
decision_gate.JOURNAL = Path(_STATE_ROOT) / 'decision.log'

LONG_MEMORY = '# Начало памяти персонажа\n' + '\n'.join(
    f'- 2026-12-0{day % 9 + 1}, переписка с Машей: мы опять болтали про учёбу и сериалы.' for day in range(12))


class Store:
    """Персонажи в памяти теста вместо базы."""

    def __init__(self, **characters):
        self.characters = characters

    def get(self, character_id):
        record = self.characters.get(character_id)
        return deepcopy(record) if record is not None else None

    def update(self, character_id, mutator):
        record = self.characters.get(character_id)
        if record is None:
            return None
        mutator(record)
        return record

    def patches(self):
        return (patch.object(character_utils, 'get_character', side_effect=self.get),
                patch.object(character_utils, 'update_character', side_effect=self.update),
                patch.object(character_utils, 'publish_memory'))


def _character(**extra):
    return dict({'name': 'Тика', 'personality_prompt': 'весёлая', 'memory_prompt': LONG_MEMORY,
                 'memory_additions': 5, 'memory_compress_every': 5,
                 'memory_model_chain': ['gemini-3.5-flash-lite']}, **extra)


class TriggerTests(unittest.TestCase):
    def test_counts_additions_and_starts_only_at_threshold(self):
        record = {}
        character_utils.count_memory_addition(record)
        character_utils.count_memory_addition(record)
        self.assertEqual(record['memory_additions'], 2)

        with patch.object(memory_compress.threading, 'Thread') as thread:
            self.assertFalse(memory_compress.after_addition('c', _character(memory_additions=4)))
            self.assertFalse(memory_compress.after_addition('c', _character(memory_compress_every=0)))
            self.assertTrue(memory_compress.after_addition('c', _character()))
            # Пока первое сжатие идёт, второе не запускается.
            self.assertFalse(memory_compress.after_addition('c', _character()))
        thread.return_value.start.assert_called_once()
        memory_compress._running.discard('c')

    def test_update_character_memory_counts_new_entries_but_not_replacements(self):
        characters = {'one': {'memory_prompt': 'старое', 'personality_prompt': 'роль',
                              'memory_model_chain': ['gemini-3.5-flash-lite']}}
        with patch.object(character_utils, 'get_character', side_effect=lambda cid: characters.get(cid)), \
             patch.object(character_utils, 'load_characters', return_value=characters), \
             patch.object(character_utils, 'save_characters', return_value=True), \
             patch.object(character_utils, 'publish_memory'), \
             patch.object(character_utils, 'generate_chat_reply_original',
                          return_value=('Я узнала важное событие.', None)), \
             patch.object(memory_compress, 'after_addition') as after:
            entry = []
            character_utils.update_character_memory('one', 'Чат', False,
                                                    [{'role': 'user', 'parts': [{'text': 'привет'}]}],
                                                    saved_entry=entry)
            character_utils.update_character_memory('one', 'Чат', False,
                                                    [{'role': 'user', 'parts': [{'text': 'ещё'}]}],
                                                    replace_entry=entry[0])
        self.assertEqual(characters['one']['memory_additions'], 1)
        after.assert_called_once()


class CompressTests(unittest.TestCase):
    def _compress(self, store, generate, decide=None, **kwargs):
        get, update, publish = store.patches()
        with get, update, publish as published, \
             patch.object(character_utils, 'generate_chat_reply_original', side_effect=generate) as gen, \
             patch.object(memory_compress.decision_gate.ai_router, 'decide',
                          side_effect=decide or AssertionError('Decision не нужна')):
            result = memory_compress.compress('c', **kwargs)
        return result, gen, published

    def test_compresses_keeps_entries_added_meanwhile_and_backup(self):
        store = Store(c=_character())

        def generate(**kwargs):
            # Пока модель сжимает, бот дописал ещё одно воспоминание.
            store.characters['c']['memory_prompt'] += '\n- новое воспоминание'
            store.characters['c']['memory_additions'] += 1
            return '- Мы с Машей часто болтаем про учёбу и сериалы.', None

        (memory, error), gen, published = self._compress(store, generate)
        self.assertIsNone(error)
        self.assertEqual(memory, '- Мы с Машей часто болтаем про учёбу и сериалы.\n- новое воспоминание')
        record = store.characters['c']
        self.assertEqual(record['memory_prompt'], memory)
        self.assertEqual(record['memory_prompt_before_compress'], LONG_MEMORY)
        self.assertEqual(record['memory_additions'], 1)
        call = gen.call_args.kwargs
        self.assertEqual(call['chat_history'][0]['parts'][0]['text'], LONG_MEMORY)
        self.assertEqual(call['chain'], ['gemini-3.5-flash-lite'])
        self.assertIn('персонажа Тика', call['system_prompt'])
        self.assertIn('Личность персонажа: весёлая', call['system_prompt'])
        published.assert_called_once_with('c', memory)

    def test_hand_edit_during_compression_discards_result(self):
        store = Store(c=_character())

        def generate(**kwargs):
            store.characters['c']['memory_prompt'] = 'переписано руками'
            return '- коротко', None

        (memory, error), _, _ = self._compress(store, generate)
        self.assertIsNone(memory)
        self.assertIn('изменили', error)
        self.assertEqual(store.characters['c']['memory_prompt'], 'переписано руками')

    def test_rejects_errors_and_results_not_shorter(self):
        for reply, reason in (((None, 'квота'), 'ошибка модели'), (('', None), 'пустой'),
                              ((LONG_MEMORY + ' ещё', None), 'не короче')):
            store = Store(c=_character())
            (memory, error), _, _ = self._compress(store, lambda **kwargs: reply)
            self.assertIsNone(memory)
            self.assertIn(reason, error)
            self.assertEqual(store.characters['c']['memory_prompt'], LONG_MEMORY)

    def test_decision_can_postpone_compression(self):
        store = Store(c=_character(memory_compress_decision=True))
        answer = MagicMock(data={'compress': {'type': 'noul', 'noul': 0.2}})
        (memory, error), gen, _ = self._compress(store, lambda **kwargs: ('- коротко', None),
                                                 decide=lambda *args, **kwargs: answer)
        self.assertIsNone(memory)
        self.assertIn('рано', error)
        gen.assert_not_called()
        self.assertEqual(store.characters['c']['memory_additions'], 5)

        answer.data = {'compress': {'type': 'noul', 'noul': 0.8}}
        (memory, error), gen, _ = self._compress(store, lambda **kwargs: ('- коротко', None),
                                                 decide=lambda *args, **kwargs: answer)
        self.assertEqual(memory, '- коротко')

    def test_decision_error_compresses_anyway(self):
        store = Store(c=_character(memory_compress_decision=True))

        def broken(*args, **kwargs):
            raise RuntimeError('429')
        (memory, _), _, _ = self._compress(store, lambda **kwargs: ('- коротко', None), decide=broken)
        self.assertEqual(memory, '- коротко')


if __name__ == '__main__':
    unittest.main()
