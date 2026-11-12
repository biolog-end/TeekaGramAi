"""Инлайн-кнопки под сообщениями: как модель их видит и как нажимает.

В истории под входящим сообщением с хотя бы одной callback-кнопкой появляется блок

    кнопки(512):
    [1] Согласиться | [2] Отказаться
    [3] Правила (ссылка)
    ты нажал(а) [1] «Согласиться», бот ответил: «Готово»

Одна строка - один ряд кнопок; ID в заголовке нужен, потому что склеенные через
{split} сообщения теряют свой префикс `(ID: n)`. Последняя строка - из журнала
нажатий (`data/button_presses.json`): Telegram не хранит, кто что нажал.

Модель нажимает командой `press(ID)[номер]` (или `press(ID)[текст кнопки]`).
Нажимаются только callback-кнопки и только через GetBotCallbackAnswerRequest:
`Message.click()` из Telethon по кнопке «телефон» отправил бы номер аккаунта.
"""
import asyncio
import json
import logging
import re
import threading
import time

import db
from reply_protocol import normalize_hint

PRESSES_PER_MESSAGE = 5
# Сколько ждать правки сообщения ботом после нажатия: опрос через 1.5, 3 и 5 с.
CHANGE_POLL_S = (1.5, 1.5, 2.0)
# Цепочка ходов «нажал → сообщение изменилось → снова ход» на одно входящее.
BUTTON_TURNS_MAX = 5

PRESS_RE = re.compile(r'(?<![\w])press\s*\(\s*(\d+)\s*\)\s*\[([^\]\r\n]+)\]', re.I)
_PRESS_BARE_RE = re.compile(r'(?<![\w])press\s*\(\s*\d+\s*\)', re.I)
# Скопированный моделью блок: заголовок `кнопки(N):` в начале строки и строки
# кнопок/журнала под ним. Обычное обсуждение кнопок под это не подходит.
_BLOCK_RE = re.compile(
    r'(?mi)^[ \t]*кнопки[ \t]*\([ \t]*\d+[ \t]*\)[ \t]*:[^\n]*'
    r'(?:\n[ \t]*(?:\[\d+\]|ты нажал\(а\))[^\n]*)*\n?')
_LOG_LINE_RE = re.compile(r'(?mi)^[ \t]*ты нажал\(а\) \[\d+\] «[^\n]*\n?')

_lock = threading.RLock()
_changed = {}
_changed_lock = threading.Lock()


# ---------------------------------------------------------------- журнал

def remember_press(chat_id, message_id, number, text, answer=''):
    entry = {'n': number, 'text': text, 'answer': answer or '', 'at': time.time()}
    with _lock:
        with db.transaction(db.private()) as conn:
            row = conn.execute(
                'SELECT data FROM button_presses WHERE chat_id = ? AND message_id = ?',
                (int(chat_id), int(message_id))).fetchone()
            try:
                entries = json.loads(row['data']) if row else []
                if not isinstance(entries, list): entries = []
            except (TypeError, ValueError):
                entries = []
            entries.append(entry)
            del entries[:-PRESSES_PER_MESSAGE]
            conn.execute(
                'INSERT INTO button_presses (chat_id, message_id, data) VALUES (?, ?, ?) '
                'ON CONFLICT(chat_id, message_id) DO UPDATE SET data = excluded.data',
                (int(chat_id), int(message_id), json.dumps(entries, ensure_ascii=False)))


def presses_for_chat(chat_id):
    rows = db.private().execute(
        'SELECT message_id, data FROM button_presses WHERE chat_id = ?',
        (int(chat_id),)).fetchall()
    result = {}
    for row in rows:
        try:
            value = json.loads(row['data'])
            if isinstance(value, list):
                result[str(row['message_id'])] = value
        except (TypeError, ValueError):
            continue
    return result


# ---------------------------------------------------------------- разметка

def _rows(markup):
    """Ряды кнопок ReplyInlineMarkup; для прочих клавиатур пусто."""
    if type(markup).__name__ != 'ReplyInlineMarkup':
        return []
    return [list(getattr(row, 'buttons', []) or []) for row in getattr(markup, 'rows', []) or []]


def is_pressable(button):
    kind = getattr(button, 'type', None)
    return (type(kind).__name__ == 'InlineButtonTypeCallback'
            and not getattr(kind, 'requires_password', False))


def _label(button):
    text = re.sub(r'\s+', ' ', getattr(button, 'text', '') or '').strip() or '…'
    if is_pressable(button):
        return text
    if type(getattr(button, 'type', None)).__name__ == 'InlineButtonTypeUrl':
        return f'{text} (ссылка)'
    return f'{text} (нельзя нажать)'


def history_block(message_id, markup, presses=None):
    """Текст блока кнопок или '' - если нажимать нечего (например, только ссылки)."""
    rows = _rows(markup)
    if not any(is_pressable(button) for row in rows for button in row):
        return ''
    lines, number = [f'кнопки({message_id}):'], 0
    for row in rows:
        cells = []
        for button in row:
            number += 1
            cells.append(f'[{number}] {_label(button)}')
        if cells:
            lines.append(' | '.join(cells))
    for press in presses or []:
        line = f'ты нажал(а) [{press.get("n")}] «{press.get("text", "")}»'
        answer = re.sub(r'\s+', ' ', press.get('answer') or '').strip()
        if answer:
            line += f', бот ответил: «{answer}»'
        lines.append(line)
    return '\n'.join(lines)


def strip_copied_blocks(text):
    """Убирает из ответа модели скопированные блоки кнопок и строки журнала."""
    return _LOG_LINE_RE.sub('', _BLOCK_RE.sub('', text or ''))


def extract_presses(text):
    """Вырезает press(ID)[кнопка] и возвращает (текст, [(message_id, выбор), ...])."""
    presses = []

    def collect(match):
        choice = match.group(2).strip().strip('"\'`«»').strip()
        if choice:
            presses.append((int(match.group(1)), choice))
        return ''

    cleaned = PRESS_RE.sub(collect, text or '')
    cleaned = _PRESS_BARE_RE.sub('', cleaned)
    return cleaned, presses


def resolve_button(markup, choice):
    """(номер, кнопка, None) или (None, None, ошибка). Выбор - номер или текст кнопки."""
    buttons = [button for row in _rows(markup) for button in row]
    if not buttons:
        return None, None, 'у сообщения нет инлайн-кнопок'
    choice = str(choice).strip()
    if choice.isdigit():
        index = int(choice)
        if not 1 <= index <= len(buttons):
            return None, None, f'кнопки [{index}] нет, всего {len(buttons)}'
        found = [(index, buttons[index - 1])]
    else:
        wanted = normalize_hint(choice)
        numbered = list(enumerate(buttons, 1))
        found = [(i, b) for i, b in numbered if normalize_hint(b.text) == wanted]
        if not found:
            found = [(i, b) for i, b in numbered if wanted and wanted in normalize_hint(b.text)]
        if len(found) != 1:
            return None, None, (f'кнопка «{choice}» не найдена' if not found
                                else f'«{choice}» подходит к нескольким кнопкам')
    index, button = found[0]
    if not is_pressable(button):
        return None, None, f'кнопку [{index}] «{button.text}» нажать нельзя'
    return index, button, None


def _signature(message):
    rows = _rows(getattr(message, 'reply_markup', None))
    return (getattr(message, 'message', None), getattr(message, 'edit_date', None),
            tuple((b.text, type(b.type).__name__, getattr(b.type, 'data', None))
                  for row in rows for b in row))


# ---------------------------------------------------------------- изменения после нажатия

def mark_changed(chat_id, message_id):
    with _changed_lock:
        ids = _changed.setdefault(chat_id, [])
        if message_id not in ids:
            ids.append(message_id)


def take_changed(chat_id):
    """ID сообщений, которые бот изменил после наших нажатий; список очищается."""
    with _changed_lock:
        return _changed.pop(chat_id, [])


def changed_event_text(message_ids):
    ids = ', '.join(str(i) for i in message_ids)
    return (f'сообщение с кнопками (ID: {ids}) изменилось после твоего нажатия. '
            'Посмотри его в истории и реши, что делать дальше.')


async def _wait_for_change(client, chat_id, message_id, before, newest_id, my_id):
    """True - бот отредактировал сообщение и нового сообщения от него не было."""
    for delay in CHANGE_POLL_S:
        await asyncio.sleep(delay)
        latest = await client.get_messages(chat_id, limit=1)
        if latest and latest[0] and latest[0].id > newest_id and latest[0].sender_id != my_id:
            # Бот ответил новым сообщением - его обработает обычная проверка чата.
            return False
        current = await client.get_messages(chat_id, ids=message_id)
        if current is None:
            return False
        if _signature(current) != before:
            return True
    return False


async def press_button(chat_id, message_id, choice):
    """Нажимает кнопку сообщения. Возвращает (ok, error_message)."""
    from telethon import errors
    from telethon.tl.functions.messages import GetBotCallbackAnswerRequest
    import telegram_utils

    client = telegram_utils.client
    if not client or not client.is_connected():
        return False, 'Клиент Telegram не подключен.'
    try:
        message = await client.get_messages(chat_id, ids=message_id)
        if message is None:
            return False, f'Сообщение {message_id} не найдено.'
        number, button, error = resolve_button(message.reply_markup, choice)
        if error:
            return False, f'press({message_id})[{choice}]: {error}.'
        before = _signature(message)
        latest = await client.get_messages(chat_id, limit=1)
        newest_id = latest[0].id if latest and latest[0] else message_id
        me = await client.get_me()
        peer = await client.get_input_entity(chat_id)
        answer_text = ''
        try:
            answer = await client(GetBotCallbackAnswerRequest(
                peer=peer, msg_id=message_id, data=button.type.data))
            answer_text = (getattr(answer, 'message', None) or '').strip()
        except errors.BotResponseTimeoutError:
            # Бот не ответил всплывающим текстом - нажатие при этом засчитано.
            pass
        except errors.DataInvalidError:
            return False, f'Кнопка [{number}] «{button.text}» устарела.'
        remember_press(chat_id, message_id, number, button.text, answer_text)
        logging.info('Нажата кнопка [%s] «%s» в сообщении %s чата %s.', number, button.text,
                     message_id, chat_id)
        if await _wait_for_change(client, chat_id, message_id, before, newest_id, me.id):
            mark_changed(chat_id, message_id)
        return True, None
    except Exception as exc:
        logging.exception('Не удалось нажать кнопку в сообщении %s чата %s', message_id, chat_id)
        return False, str(exc)
