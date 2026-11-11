"""Ссылки, почта и @юзернеймы не получают опечаток и не теряются. Без Telegram/API."""
import os as _os
import tempfile as _tempfile

_STATE_ROOT = _tempfile.mkdtemp(prefix='teeka_tests_')
for _name in ('AI_ROUTER_DIR', 'GEMINI_BUDGET_DIR', 'OPENAI_BUDGET_DIR'):
    _os.environ.setdefault(_name, _os.path.join(_STATE_ROOT, _name.lower()))

import random
import unittest

import telegram_utils
import text_shield


PROTECTED = [
    'https://example.com/Path?q=1&b=two',
    'http://сайт.рф/страница',
    'tg://resolve?domain=chan',
    'www.google.com',
    't.me/chan_name',
    'example.org/docs/page.html',
    'github.com',
    'сайт.рф',
    'mail.box+tag@gmail.com',
    '@user_name',
    '(https://ex.com/a_(b)),',
    '«t.me/joinchat/AbCdEf»!',
]
PLAIN = ['привет', 'т.е.', 'e.g.', 'v1.2', 'done.Then', 'и т.д.', '@', 'a@', 'ок.', 'Ну...']

ALL_TYPOS = dict(substitution_chance=1.0, transposition_chance=1.0, skip_chance=1.0,
                 lower_chance=1.0, duplication_chance=1.0)


def _sentence():
    return 'Смотри ' + ' и потом '.join(PROTECTED) + ' Короче, пиши мне.'


class TextShieldTests(unittest.TestCase):
    def test_links_and_names_are_detected_as_whole_words(self):
        for token in PROTECTED:
            with self.subTest(token=token):
                text = f'вот {token} тут'
                self.assertEqual(text_shield.protected_spans(text),
                                 [(4, 4 + len(token))])
                self.assertTrue(text_shield.is_protected_word(token))

    def test_ordinary_words_are_not_protected(self):
        for token in PLAIN:
            with self.subTest(token=token):
                self.assertEqual(text_shield.protected_spans(f'вот {token} тут'), [])

    def test_map_unprotected_changes_only_plain_parts(self):
        text = 'Глянь https://a.com/X тут, и @some_user тоже'
        self.assertEqual(text_shield.map_unprotected(text, str.upper),
                         'ГЛЯНЬ https://a.com/X ТУТ, И @some_user ТОЖЕ')
        self.assertEqual(text_shield.map_unprotected('', str.upper), '')
        self.assertEqual(text_shield.map_unprotected('просто текст', str.upper), 'ПРОСТО ТЕКСТ')

    def test_typos_never_touch_protected_words(self):
        for seed in range(30):
            random.seed(seed)
            for chances in (ALL_TYPOS, {'substitution_chance': 1.0},
                            {'transposition_chance': 1.0}, {'duplication_chance': 1.0}):
                result = telegram_utils.make_human_like_typos(_sentence(), **chances)
                for token in PROTECTED:
                    self.assertIn(f' {token} ', result, (seed, chances))
        # Сами опечатки в остальном тексте никуда не делись.
        self.assertNotIn('Короче', telegram_utils.make_human_like_typos(_sentence(), **ALL_TYPOS))

    def test_word_loss_keeps_protected_words(self):
        text = 'один два https://ex.com/a три четыре @user_name пять шесть t.me/x семь'
        for seed in range(50):
            random.seed(seed)
            lost, full = telegram_utils.simulate_word_loss(text, 1.0, 10)
            self.assertEqual(full, text)
            self.assertNotEqual(lost, text)
            for token in ('https://ex.com/a', '@user_name', 't.me/x'):
                self.assertIn(token, lost.split())

    def test_word_loss_skips_message_made_of_links(self):
        text = 'https://a.com https://b.com https://c.com https://d.com https://e.com'
        self.assertEqual(telegram_utils.simulate_word_loss(text, 1.0, 5), (text, text))

    def test_full_humanize_keeps_links_and_applies_lexicon_elsewhere(self):
        settings = {'lexicon_rules': [{'find': 'o', 'replace': '0'}],
                    'substitution_chance': 1.0, 'transposition_chance': 0,
                    'skip_chance': 0, 'duplication_chance': 0, 'lower_chance': 0,
                    'word_loss_chance': 1.0, 'max_lost_words': 3}
        text = 'look at https://google.com/foo or t.me/foo_bot, ok? write @foo_user now please'
        for seed in range(20):
            random.seed(seed)
            initial, full = telegram_utils.humanize_outgoing_text(text, settings)
            for result in (initial, full):
                for token in ('https://google.com/foo', 't.me/foo_bot,', '@foo_user'):
                    self.assertIn(token, result.split())
            self.assertNotIn('look', full)
        random.seed(0)
        settings.update(substitution_chance=0, word_loss_chance=0)
        self.assertEqual(telegram_utils.humanize_outgoing_text(text, settings)[1],
                         'l00k at https://google.com/foo 0r t.me/foo_bot, 0k? '
                         'write @foo_user n0w please')


if __name__ == '__main__':
    unittest.main()
