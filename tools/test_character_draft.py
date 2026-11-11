"""Черновик персонажа из чата: парсинг и валидация ответа модели. Без сети."""

import json
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import character_from_chat as cfc


GOOD = {
    'name': 'Тест',
    'personality_prompt': 'Личность. ' * 30,
    'chat_context_prompt': 'Контекст чата.',
    'memory_prompt': '- 2026-01-01, что-то вспомнил.',
    'advanced_settings': {
        'typing_delay_ms_min': 50,
        'typing_delay_ms_max': 120,
        'base_thinking_delay_s_min': 1.0,
        'base_thinking_delay_s_max': 2.5,
        'max_typing_duration_s': 30,
        'substitution_chance': 0.01,
        'lower_chance': 0.2,
        'word_loss_chance': 0.1,
        'max_lost_words': 1,
    },
    'lexicon_rules': [
        {'find': 'очень', 'replace': 'оч', 'chance': 0.8},
        {'find': 'сейчас', 'replace': 'щас', 'chance': 0.6},
    ],
    'enabled_sticker_packs': ['anime', 'cats', 'ghost'],
}

ALLOWED = ['anime', 'cats']


class ParseResponseTests(unittest.TestCase):
    def test_happy_path(self):
        parsed = cfc.parse_response(dict(GOOD), ALLOWED)
        self.assertEqual(parsed['name'], 'Тест')
        self.assertTrue(parsed['personality_prompt'].startswith('Личность.'))
        self.assertEqual(parsed['enabled_sticker_packs'], ['anime', 'cats'])
        self.assertEqual(len(parsed['lexicon_rules']), 2)
        self.assertEqual(parsed['advanced_settings']['typing_delay_ms_min'], 50)

    def test_memory_without_header_gets_one(self):
        payload = dict(GOOD, memory_prompt='- 2026-02-01, записал.')
        parsed = cfc.parse_response(payload, ALLOWED)
        self.assertTrue(parsed['memory_prompt'].startswith('# Начало памяти'))

    def test_empty_memory_default(self):
        payload = dict(GOOD, memory_prompt='')
        parsed = cfc.parse_response(payload, ALLOWED)
        self.assertIn('Начало памяти', parsed['memory_prompt'])

    def test_missing_name_rejected(self):
        payload = dict(GOOD, name='')
        with self.assertRaises(ValueError):
            cfc.parse_response(payload, ALLOWED)

    def test_short_personality_rejected(self):
        payload = dict(GOOD, personality_prompt='Коротко.')
        with self.assertRaises(ValueError):
            cfc.parse_response(payload, ALLOWED)

    def test_not_object_rejected(self):
        with self.assertRaises(ValueError):
            cfc.parse_response(['список'], ALLOWED)

    def test_string_payload_parsed(self):
        parsed = cfc.parse_response(json.dumps(GOOD), ALLOWED)
        self.assertEqual(parsed['name'], 'Тест')

    def test_advanced_coerced_from_strings(self):
        payload = dict(GOOD, advanced_settings={
            'typing_delay_ms_min': '40',
            'typing_delay_ms_max': '80',
            'lower_chance': '0.5',
        })
        parsed = cfc.parse_response(payload, ALLOWED)
        self.assertEqual(parsed['advanced_settings']['typing_delay_ms_min'], 40.0)
        self.assertEqual(parsed['advanced_settings']['lower_chance'], 0.5)

    def test_advanced_out_of_range_clipped(self):
        payload = dict(GOOD, advanced_settings={
            'substitution_chance': 5,
            'word_loss_chance': -1,
            'max_lost_words': 100,
        })
        parsed = cfc.parse_response(payload, ALLOWED)
        self.assertEqual(parsed['advanced_settings']['substitution_chance'], 1.0)
        self.assertEqual(parsed['advanced_settings']['word_loss_chance'], 0.0)
        self.assertEqual(parsed['advanced_settings']['max_lost_words'], 5)

    def test_advanced_swaps_min_and_max(self):
        payload = dict(GOOD, advanced_settings={
            'typing_delay_ms_min': 200,
            'typing_delay_ms_max': 50,
        })
        parsed = cfc.parse_response(payload, ALLOWED)
        self.assertLessEqual(parsed['advanced_settings']['typing_delay_ms_min'],
                             parsed['advanced_settings']['typing_delay_ms_max'])

    def test_lexicon_filters_broken_rules(self):
        payload = dict(GOOD, lexicon_rules=[
            {'find': 'ok', 'replace': 'окей', 'chance': 0.5},
            {'find': '', 'replace': 'x'},
            {'find': 'nope', 'replace': 123},
            'строка-не-словарь',
            {'find': 'zzz', 'replace': 'щщщ'},
        ])
        parsed = cfc.parse_response(payload, ALLOWED)
        finds = [r['find'] for r in parsed['lexicon_rules']]
        self.assertEqual(finds, ['ok', 'zzz'])
        self.assertEqual(parsed['lexicon_rules'][1]['chance'], 1.0)

    def test_sticker_packs_filtered_to_allowed(self):
        parsed = cfc.parse_response(dict(GOOD), ['cats'])
        self.assertEqual(parsed['enabled_sticker_packs'], ['cats'])

    def test_sticker_packs_non_list(self):
        payload = dict(GOOD, enabled_sticker_packs='anime')
        parsed = cfc.parse_response(payload, ALLOWED)
        self.assertEqual(parsed['enabled_sticker_packs'], [])

    def test_sticker_set_name_expands_to_codenames(self):
        """В реальности `enabled_sticker_packs` хранит codename отдельных стикеров,
        а не имена наборов. Если модель вернула set_name - разворачиваем во все
        codename этого набора."""
        index = ({'anime': ['anime_wave', 'anime_bow'], 'cats': ['cat_1']},
                 {'anime_wave', 'anime_bow', 'cat_1'})
        payload = dict(GOOD, enabled_sticker_packs=['anime'])
        parsed = cfc.parse_response(payload, index)
        self.assertEqual(parsed['enabled_sticker_packs'], ['anime_wave', 'anime_bow'])

    def test_sticker_mixed_set_and_codename(self):
        index = ({'anime': ['anime_wave', 'anime_bow'], 'cats': ['cat_1']},
                 {'anime_wave', 'anime_bow', 'cat_1'})
        payload = dict(GOOD, enabled_sticker_packs=['cat_1', 'anime', 'anime_wave'])
        parsed = cfc.parse_response(payload, index)
        # cat_1 - отдельный codename, anime разворачивается, дубликат anime_wave убран
        self.assertEqual(parsed['enabled_sticker_packs'],
                         ['cat_1', 'anime_wave', 'anime_bow'])


class ScaffoldingTests(unittest.TestCase):
    def test_defaults_shape(self):
        defaults = cfc.draft_defaults(123)
        for key in ('prompt', 'context_messages', 'include_audio', 'include_photo',
                    'include_video', 'stickers_mode', 'model'):
            self.assertIn(key, defaults)
        self.assertTrue(defaults['prompt'])
        # Аудио на по умолчанию, фото/видео выключены - это согласованный профиль.
        self.assertTrue(defaults['include_audio'])
        self.assertFalse(defaults['include_photo'])
        self.assertFalse(defaults['include_video'])

    def test_schema_valid_json_schema(self):
        schema = cfc._schema()
        self.assertEqual(schema['type'], 'object')
        self.assertIn('name', schema['properties'])
        self.assertIn('advanced_settings', schema['properties'])


if __name__ == '__main__':
    unittest.main()
