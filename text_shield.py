"""Защита ссылок, @юзернеймов и почты от опечаток и других искажений текста.

Ссылки люди копируют, а не перепечатывают, поэтому опечатка в них выглядит
неестественно и ломает переход. Защищается всё слово до пробелов целиком:
иначе соседний знак (например, точка, заменённая на «ю») прилипнет к ссылке.
"""

import re

_PATTERNS = (
    # Ссылка со схемой (https://, tg://, ftp://) или с www.
    r'(?i:\b[a-z][a-z0-9+.-]*://\S+|\bwww\.\S+)',
    # Почта.
    r'[\w.+-]+@[\w-]+(?:\.[\w-]+)+',
    # @юзернейм Telegram.
    r'(?<![\w@])@[A-Za-z][A-Za-z0-9_]{3,31}',
    # Домен без схемы: t.me/name, example.com. Зона только строчными буквами,
    # чтобы «done.Then» без пробела после точки не считалось ссылкой.
    r'(?<![\w@.])(?:[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?\.)+[a-z]{2,24}(?!\w)',
    # Кириллический домен: сайт.рф. Зоны перечислены явно, чтобы не ловить «т.е.».
    r'(?i:(?<![\w@.])(?:[а-яё0-9](?:[а-яё0-9-]*[а-яё0-9])?\.)+'
    r'(?:рф|рус|бел|укр|срб|орг|ком|онлайн|сайт|москва)(?!\w))',
)
_PROTECTED = re.compile('|'.join(f'(?:{pattern})' for pattern in _PATTERNS))


def protected_spans(text):
    """Отрезки (начало, конец) слов, которые нельзя искажать, по порядку."""
    spans = []
    for match in _PROTECTED.finditer(text or ''):
        start, end = match.span()
        while start > 0 and not text[start - 1].isspace():
            start -= 1
        while end < len(text) and not text[end].isspace():
            end += 1
        if spans and start <= spans[-1][1]:
            spans[-1] = (spans[-1][0], max(spans[-1][1], end))
        else:
            spans.append((start, end))
    return spans


def is_protected_word(word):
    """Слово без пробелов содержит ссылку, почту или @юзернейм."""
    return bool(_PROTECTED.search(word or ''))


def map_unprotected(text, transform):
    """Применяет transform только к тексту между защищёнными словами."""
    if not text:
        return text
    spans = protected_spans(text)
    if not spans:
        return transform(text)
    parts, position = [], 0
    for start, end in spans:
        if start > position:
            parts.append(transform(text[position:start]))
        parts.append(text[start:end])
        position = end
    if position < len(text):
        parts.append(transform(text[position:]))
    return ''.join(parts)
