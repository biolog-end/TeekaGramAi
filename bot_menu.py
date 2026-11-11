"""Личка с ботом: клавиатура под полем ввода и меню команд.

Клавиатура (ReplyKeyboardMarkup) - кнопки, которые бот показывает вместо обычной
клавиатуры. Нажатие - это просто сообщение с текстом кнопки, поэтому в Telegram оно
выглядит как обычная реплика. Чтобы модель видела, что это было нажатие, отправленные
так сообщения пишутся в `data/keyboard_presses.json` и в истории показываются той же
командой, которой модель их отправила: `keyboard_p(текст кнопки)`.

Текущая клавиатура и команды кэшируются здесь при каждом чтении истории
(`refresh` из get_formatted_history) - промпт и разбор ответа берут их отсюда.
"""
import json
import logging
import os
import re
import threading
import time

from instance_paths import private_path
from reply_protocol import normalize_hint

FILE = private_path('keyboard_presses.json')
PRESSES_PER_CHAT = 200
COMMANDS_TTL_S = 1800
# Клавиатуру бот мог прислать давно (на /start): если в окне истории её нет, смотрим глубже.
DEEP_SCAN_LIMIT = 200

_START_RE = re.compile(r'(?<![\w])keyboard_p\s*\(', re.I)
_FALLBACK_RE = re.compile(r'([^)\r\n]*)\)')

_lock = threading.RLock()
# chat_id -> {'newest': id сообщения, по которому посчитано, 'buttons': [...], 'single_use': bool}
_keyboards = {}
# chat_id -> (время запроса, [(команда, описание), ...])
_commands = {}


# ---------------------------------------------------------------- журнал нажатий

def _load():
    try:
        with open(FILE, encoding='utf-8') as stream:
            data = json.load(stream)
        return data if isinstance(data, dict) else {}
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        logging.warning('Не удалось прочитать журнал нажатий клавиатуры бота.')
        return {}


def _save(data):
    os.makedirs(os.path.dirname(FILE), exist_ok=True)
    temp = FILE + '.tmp'
    with open(temp, 'w', encoding='utf-8') as stream:
        json.dump(data, stream, ensure_ascii=False)
    os.replace(temp, FILE)


def remember_press(chat_id, message_id, text):
    with _lock:
        data = _load()
        chat = data.setdefault(str(chat_id), {})
        chat[str(message_id)] = {'text': text, 'at': time.time()}
        for old in sorted(chat, key=int)[:-PRESSES_PER_CHAT]:
            del chat[old]
        _save(data)


def presses_for_chat(chat_id):
    with _lock:
        return dict(_load().get(str(chat_id), {}))


def history_text(message_id, presses):
    """`keyboard_p(текст)` для своего сообщения-нажатия, иначе None."""
    press = presses.get(str(message_id))
    return f'keyboard_p({press["text"]})' if press else None


# ---------------------------------------------------------------- клавиатура

def is_pressable(button):
    # Остальные виды (телефон, геопозиция, опрос, выбор чата, веб-приложение) отдают
    # данные аккаунта или требуют интерфейса - их не нажимаем.
    kind = getattr(button, 'type', None)
    return (type(button).__name__ == 'KeyboardButton'
            and (kind is None or type(kind).__name__ == 'ButtonTypeDefault'))


def _clean(text):
    return re.sub(r'\s+', ' ', text or '').strip()


def keyboard_state(markup):
    """None - сообщение не меняет клавиатуру; {} - убирает её; иначе новая клавиатура."""
    kind = type(markup).__name__
    if kind == 'ReplyKeyboardHide':
        return {}
    if kind != 'ReplyKeyboardMarkup':
        return None
    buttons = [{'text': _clean(getattr(button, 'text', '')), 'pressable': is_pressable(button)}
               for row in getattr(markup, 'rows', []) or []
               for button in getattr(row, 'buttons', []) or []]
    return {'buttons': [b for b in buttons if b['text']],
            'single_use': bool(getattr(markup, 'single_use', False))}


def _scan(messages, my_id):
    """Клавиатура по сообщениям (новые первыми): (найдена ли, состояние)."""
    own_texts = []
    for message in messages:
        if not message:
            continue
        if getattr(message, 'sender_id', None) == my_id or getattr(message, 'out', False):
            own_texts.append(_clean(getattr(message, 'message', '')))
            continue
        state = keyboard_state(getattr(message, 'reply_markup', None))
        if state is None:
            continue
        if state and state['single_use']:
            labels = {b['text'] for b in state['buttons']}
            if any(text in labels for text in own_texts):
                state = {}
        return True, state
    return False, {}


def current(chat_id):
    state = _keyboards.get(chat_id) or {}
    return state.get('buttons') or []


def buttons_text(chat_id):
    """Строки `[N] текст` для {buttons}; '' - нажимать нечего."""
    buttons = current(chat_id)
    if not any(b['pressable'] for b in buttons):
        return ''
    return '\n'.join(f'[{n}] {b["text"]}' + ('' if b['pressable'] else ' (нельзя нажать)')
                     for n, b in enumerate(buttons, 1))


def resolve(buttons, choice):
    """(номер, текст, None) или (None, None, ошибка). Выбор - номер или текст кнопки."""
    if not buttons:
        return None, None, 'клавиатуры бота нет'
    choice = str(choice).strip().strip('"\'`«»').strip()
    numbered = list(enumerate(buttons, 1))
    if choice.isdigit():
        index = int(choice)
        if not 1 <= index <= len(buttons):
            return None, None, f'кнопки [{index}] нет, всего {len(buttons)}'
        found = [numbered[index - 1]]
    else:
        wanted = normalize_hint(choice)
        found = [(i, b) for i, b in numbered if normalize_hint(b['text']) == wanted]
        if not found:
            found = [(i, b) for i, b in numbered if wanted and wanted in normalize_hint(b['text'])]
        if len(found) != 1:
            return None, None, (f'кнопка «{choice}» не найдена' if not found
                                else f'«{choice}» подходит к нескольким кнопкам')
    index, button = found[0]
    if not button['pressable']:
        return None, None, f'кнопку [{index}] «{button["text"]}» нажать нельзя'
    return index, button['text'], None


def extract_presses(chat_id, text):
    """Вырезает keyboard_p(…) и возвращает (текст, [выбор, ...]).

    Без клавиатуры текст не трогается: тогда `keyboard_p(4)` - просто слова модели.
    """
    buttons = current(chat_id)
    if not text or not any(b['pressable'] for b in buttons):
        return text, []
    # Текст кнопки может содержать скобки: сначала пробуем целиком известные подписи.
    labels = sorted({b['text'] for b in buttons}, key=len, reverse=True)
    choices, pieces, pos = [], [], 0
    for start in _START_RE.finditer(text):
        if start.start() < pos:
            continue
        rest = text[start.end():]
        lead = len(rest) - len(rest.lstrip(' \t'))
        end = None
        for label in labels:
            if rest[lead:].startswith(label):
                tail = re.match(r'[ \t]*\)', rest[lead + len(label):])
                if tail:
                    choices.append(label)
                    end = lead + len(label) + tail.end()
                    break
        if end is None:
            match = _FALLBACK_RE.match(rest)
            if not match:
                continue
            choice = match.group(1).strip()
            if choice:
                choices.append(choice)
            end = match.end()
        pieces.append(text[pos:start.start()])
        pos = start.end() + end
    pieces.append(text[pos:])
    return ''.join(pieces), choices


# ---------------------------------------------------------------- команды

def commands_text(chat_id):
    entry = _commands.get(chat_id)
    if not entry:
        return ''
    return '\n'.join(f'/{command} - {description}' if description else f'/{command}'
                     for command, description in entry[1])


async def _fetch_commands(client, chat_id):
    from telethon.tl.functions.users import GetFullUserRequest
    entry = _commands.get(chat_id)
    if entry and time.time() - entry[0] < COMMANDS_TTL_S:
        return
    commands = []
    try:
        full = await client(GetFullUserRequest(await client.get_input_entity(chat_id)))
        info = getattr(full.full_user, 'bot_info', None)
        commands = [(c.command, _clean(c.description)) for c in getattr(info, 'commands', None) or []]
    except Exception as exc:
        logging.warning(f'Не удалось получить команды бота {chat_id}: {exc}')
    # Ошибка тоже кэшируется на TTL - иначе запрос повторялся бы на каждом чтении истории.
    _commands[chat_id] = (time.time(), commands)


# ---------------------------------------------------------------- обновление и нажатие

async def refresh(client, chat_id, messages, my_id):
    """Пересчитывает клавиатуру и команды по свежей истории (сообщения - новые первыми)."""
    if chat_id <= 0 or not messages:
        return
    chat = next((getattr(m, 'chat', None) for m in messages if m and getattr(m, 'chat', None)), None)
    if not getattr(chat, 'bot', False):
        _keyboards.pop(chat_id, None)
        _commands.pop(chat_id, None)
        return
    try:
        newest = messages[0].id
        cached = _keyboards.get(chat_id)
        if not cached or cached.get('newest') != newest:
            found, state = _scan(messages, my_id)
            if not found:
                older = await client.get_messages(chat_id, limit=DEEP_SCAN_LIMIT,
                                                  offset_id=messages[-1].id)
                found, state = _scan(list(messages) + list(older or []), my_id)
            _keyboards[chat_id] = {**state, 'newest': newest}
        await _fetch_commands(client, chat_id)
    except Exception:
        logging.exception(f'Не удалось обновить клавиатуру бота в чате {chat_id}')


async def press(chat_id, choice):
    """Нажимает кнопку текущей клавиатуры. Возвращает (ok, error_message)."""
    import telegram_utils

    client = telegram_utils.client
    if not client or not client.is_connected():
        return False, 'Клиент Telegram не подключен.'
    number, text, error = resolve(current(chat_id), choice)
    if error:
        return False, f'keyboard_p({choice}): {error}.'
    try:
        sent = await client.send_message(chat_id, text)
    except Exception as exc:
        logging.exception(f'Не удалось нажать кнопку клавиатуры в чате {chat_id}')
        return False, str(exc)
    remember_press(chat_id, sent.id, text)
    state = _keyboards.get(chat_id) or {}
    if state.get('single_use'):
        _keyboards[chat_id] = {'newest': sent.id}
    logging.info(f'Нажата кнопка клавиатуры [{number}] «{text}» в чате {chat_id}.')
    return True, None
