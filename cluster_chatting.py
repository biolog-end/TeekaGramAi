"""Авто-режим с личными ветками: основной чат + по одной личке за раз.

`BranchController` - контроллер любого авто-режима (группа или личка). Пока
ветки нет, он ведёт себя как обычный авто-режим одного чата. Команда модели
`write_person(кто)` открывает ветку: бот уходит в личку, основной чат ждёт.
В личке модель получает контекст основного чата одним блоком системного
промпта. Временный возврат в основной чат на один ответ: из группы - когда
бота позвали, из лички - когда там набралось `dm_branch_return_after_messages`
входящих. После `exit()`/`ignore()`/простоя ветка записывается в память
(если не «Без обязательств»), и бот сразу делает один ход в основном чате с
контекстом лички. Ответ человека в уже закрытую ветку открывает её снова.

`ClusterController` - тот же контроллер для группы, который вдобавок сам
подхватывает лички всех участников группы.
"""

import asyncio
from collections import defaultdict, deque
import hashlib
import logging
import queue
import re
import threading
import time

import app_state
import auto_activity
import bot_commands
import character_utils
import decision_gate
import events
import key_pool
import model_fallbacks
import settings_manager
from gemini_utils import BASE_GEMENI_MODEL, build_generation_config, generate_chat_reply_original
from instance_paths import private_path
from reply_protocol import ANSWER_RE, extract_reply, split_outside_reply
import db
from sticker_guard import generate_with_sticker_guard
from auto_chat_cycle import (AutoChatDecision, AutoChatState, AutoTarget, SEND_ATTEMPTED,
                             register_chat as register_auto_chat,
                             unregister_chat as unregister_auto_chat)


MEMORY_STATE_FILE = private_path('cluster_memory.json')
COMMAND_RE = re.compile(r'(?<![\w])(?P<name>exit|ignore)\s*\(\s*(?P<arg>[^)]*)\)', re.I)
_HISTORY_ID_RE = re.compile(r'\(ID:\s*(\d+)\s*\)')
_REACT_RE = re.compile(r'react\s*\(\s*\d+\s*\)\s*(?:\[[^\]\n]+?\]|[^\s\w\d,.<>{|}]+)', re.I)
AFTER_BRANCH_ATTEMPTS = 3

_registry_lock = threading.Lock()
_registry = {}
# Личка → корневой чат, чей авто-режим открыл в ней ветку.
_claims = {}

DM_OVERRIDE_KEYS = {
    'auto_mode_check_interval', 'auto_mode_initial_wait',
    'typing_delay_ms_min', 'typing_delay_ms_max', 'max_typing_duration_s',
    'base_thinking_delay_s_min', 'base_thinking_delay_s_max',
    'substitution_chance', 'transposition_chance', 'skip_chance',
    'duplication_chance', 'lower_chance', 'word_loss_chance', 'max_lost_words',
    'sticker_choosing_delay_min', 'sticker_choosing_delay_max',
    'image_choosing_delay_min', 'image_choosing_delay_max',
    'image_additional_delay_min', 'image_additional_delay_max',
}

# Ключи промптов ветки по типу основного чата.
_GROUP_TEMPLATES = {'branch': 'cluster_dm_prompt', 'return': 'cluster_group_prompt',
                    'after': 'cluster_group_after_prompt', 'context': 'cluster_context_prompt'}
_DM_TEMPLATES = {'branch': 'dm_branch_prompt', 'return': 'dm_branch_return_prompt',
                 'after': 'dm_branch_after_prompt', 'context': 'dm_branch_context_prompt'}


def _templates(root_id):
    return _GROUP_TEMPLATES if root_id < 0 else _DM_TEMPLATES


def dm_branch_settings(settings):
    """Возвращает настройки активной лички поверх настроек основной группы."""
    result = dict(settings)
    overrides = settings.get('cluster_dm_settings_overrides') or {}
    if isinstance(overrides, dict):
        result.update({key: value for key, value in overrides.items()
                       if key in DM_OVERRIDE_KEYS})
    return result


def extract_commands(text, allowed=None):
    """Убирает exit()/ignore() из любого места ответа, возвращает последнее действие."""
    allowed = set(allowed or ('exit', 'ignore'))
    action = None
    def remove(match):
        nonlocal action
        name = match.group('name').casefold()
        arg = match.group('arg').strip()
        if name not in allowed:
            return ''
        if name == 'exit' and not arg:
            action = ('exit', None)
        elif name == 'ignore' and re.fullmatch(r'-?\d+', arg):
            action = ('ignore', int(arg))
        return ''
    cleaned = COMMAND_RE.sub(remove, text or '')
    return cleaned.strip(), action


def _history_ids(history):
    """id сообщений, которые модель видела в истории чата."""
    ids = set()
    for entry in history or []:
        if entry.get('message_id'):
            ids.add(entry['message_id'])
        for part in entry.get('parts', []):
            ids.update(int(value) for value in _HISTORY_ID_RE.findall(part.get('text') or ''))
    return ids


def _split_after_write(tail, known_ids):
    """Текст после write_person(): (ответы в основной чат, первое сообщение лички).

    Есть answer() - адресат остального неясен: в основной чат уходят только ответы
    на сообщения из его истории, всё прочее (и answer() с чужим id) выкидывается.
    Без answer() текст - первое сообщение лички; реакции и ban_him() из него
    убираются, потому что их id и смысл относятся к основному чату.
    """
    parts = [part.strip() for part in split_outside_reply(tail, '{split}') if part.strip()]
    if any(ANSWER_RE.search(part) for part in parts):
        replies = [part for part in parts
                   if (extract_reply(part)[1] or {}).get('id') in known_ids]
        if len(replies) < len(parts):
            logging.info('write_person(): после команды выкинуто частей: %d из %d.',
                         len(parts) - len(replies), len(parts))
        return replies, ''
    opening = [_REACT_RE.sub('', bot_commands.BAN_RE.sub('', part)).strip() for part in parts]
    return [], '{split}'.join(part for part in opening if part)


def parse_root_reply(text, history=None):
    """Ответ в основном чате: write_person() → ('write', [цели], [первые сообщения лички]).

    Текст после команды в основной чат не идёт (см. `_split_after_write`).
    """
    pieces = bot_commands.WRITE_RE.split(text or '')
    head, tails = pieces[0], []
    for raw_target, tail in zip(pieces[1::2], pieces[2::2]):
        target = raw_target.strip().strip('"\'`«»')
        if target:
            tails.append([target, tail])
        elif tails:
            tails[-1][1] += tail
        else:
            head += tail
    if not tails:
        return head.strip(), None

    known_ids = _history_ids(history)
    root_parts, openings = [head.strip()], []
    for _target, tail in tails:
        replies, opening = _split_after_write(tail, known_ids)
        root_parts += replies
        openings.append(opening)
    cleaned = '{split}'.join(part for part in root_parts if part)
    return cleaned, ('write', [target for target, _tail in tails], openings)


def parse_branch_reply(text, history=None):
    """Ответ в личке: exit()/ignore() или write_person() (только как возврат назад)."""
    cleaned, action = extract_commands(text)
    cleaned, writes = bot_commands.extract_writes(cleaned)
    if writes and action is None:
        action = ('write', writes)
    return cleaned.strip(), action


def _format_template(template, **values):
    # str.format не подходит для редактируемого промпта: пользователь может
    # писать собственные скобки или JSON. Подставляем только наши маркеры.
    return re.sub(r'\{([a-z_]+)\}',
                  lambda match: str(values.get(match.group(1), match.group(0))), template)


def _template_values(root_name, dm_name, root_history, dm_history):
    root_text = _history_text(root_history or [])
    return {'group_name': root_name, 'origin_name': root_name, 'dm_name': dm_name,
            'group_context': root_text, 'origin_context': root_text,
            'dm_context': _history_text(dm_history or [])}


def _history_text(history):
    return character_utils.format_memory_transcript(history)


def _dm_context(dm_id, character_id):
    chat = settings_manager.load_chat_settings().get(dm_id, {})
    return (chat.get('character_specifics', {}).get(character_id, {})
            .get('chat_context_prompt', ''))


def _is_called(text, aliases):
    content = (text or '').casefold()
    return any(re.search(r'(?<!\w)@?' + re.escape(name.casefold()) + r'(?!\w)', content)
               for name in aliases if name and len(name) >= 2)


# --- реестр событий Telegram --------------------------------------------------

def register(root_id, inbox, aliases=(), own_id=None, *, auto_join=False, known=None,
             sessions=None, wake=None):
    """Подписывает авто-режим чата на входящие основного чата и его личек.

    auto_join - брать в очередь лички всех участников группы (кластер); иначе
    только лички из known (открытые write_person). wake будит ожидание
    основного чата, когда пишут в одну из личек.
    """
    with _registry_lock:
        _registry[root_id] = {'root_id': root_id, 'inbox': inbox, 'aliases': list(aliases),
                              'own_id': own_id, 'members': {}, 'auto_join': auto_join,
                              'known': known if known is not None else set(),
                              'sessions': sessions, 'wake': wake}


def update_identity(root_id, aliases, own_id):
    with _registry_lock:
        entry = _registry.get(root_id)
        if entry:
            entry['aliases'] = list(aliases)
            entry['own_id'] = own_id


def unregister(root_id):
    with _registry_lock:
        _registry.pop(root_id, None)
        for dm_id in [dm for dm, owner in _claims.items() if owner == root_id]:
            _claims.pop(dm_id, None)


def claim(dm_id, root_id):
    """Закрепляет личку за веткой авто-режима root_id. Возвращает владельца."""
    with _registry_lock:
        return _claims.setdefault(dm_id, root_id)


def branch_owner(chat_id):
    """Корневой чат, в чьей ветке сейчас эта личка, или None."""
    with _registry_lock:
        return _claims.get(chat_id)


def close_branch(dm_id):
    """Просит владельца ветки закрыть личку навсегда (собеседник заблокирован)."""
    with _registry_lock:
        entries = list(_registry.values())
    for entry in entries:
        if dm_id in entry['known'] or (entry['sessions'] is not None
                                       and entry['sessions'].active == dm_id):
            entry['inbox'].put(('blocked', dm_id, 0, False, time.monotonic()))


def notify(event):
    """Telethon callback: classification is async; no read acknowledgement."""
    with _registry_lock:
        entries = list(_registry.values())
    for entry in entries:
        asyncio.create_task(_classify(event, entry))


async def _member(client, registry, sender_id):
    if not sender_id:
        return False
    cached = registry['members'].get(sender_id)
    if cached and cached[1] > time.monotonic():
        return cached[0]
    try:
        await client.get_permissions(registry['root_id'], sender_id)
        result = True
    except Exception as exc:
        # Ошибка доступа не означает, что пользователь не состоит в группе.
        # Повторим проверку на следующем сообщении.
        logging.info('Кластер: не удалось проверить участника %s: %s', sender_id, exc)
        return False
    registry['members'][sender_id] = (result, time.monotonic() + 600)
    return result


async def _classify(event, registry):
    import telegram_utils
    try:
        client = telegram_utils.client
        if not client:
            return
        chat_id = event.chat_id
        message = event.message
        root_id = registry['root_id']
        if chat_id == root_id:
            sessions = registry.get('sessions')
            called = False
            # Упоминание нужно только группе и только пока бот в личке.
            if root_id < 0 and (sessions is None or sessions.active is not None):
                called = _is_called(message.message, registry['aliases'])
                reply_id = getattr(message, 'reply_to_msg_id', None)
                if reply_id and not called:
                    replied = await client.get_messages(chat_id, ids=reply_id)
                    called = bool(replied and replied.sender_id == registry.get('own_id'))
            registry['inbox'].put(('root', chat_id, message.id, called, time.monotonic()))
        elif getattr(event, 'is_private', False) and (
                chat_id in registry['known']
                or (registry['auto_join']
                    and await _member(client, registry, getattr(message, 'sender_id', None)))):
            registry['inbox'].put(('dm', chat_id, message.id, False, time.monotonic()))
            if registry.get('wake'):
                registry['wake']()
    except Exception:
        logging.exception('Ветки: ошибка классификации нового сообщения')


async def scan_unread(group_id, member_cache):
    """Стартовая и резервная проверка всех личных диалогов без отметки прочтения."""
    import telegram_utils
    client = telegram_utils.client
    found = []
    for dialog in await client.get_dialogs(limit=None):
        if not dialog.unread_count or not dialog.message or dialog.message.out:
            continue
        chat_id = dialog.id
        if chat_id == group_id:
            found.append(('root', chat_id, dialog.message.id, False, time.monotonic()))
        elif getattr(dialog, 'is_user', False) and await _member(client, member_cache, chat_id):
            found.append(('dm', chat_id, dialog.message.id, False, time.monotonic()))
    return found, None


def request_write(chat_id, target):
    """write_person() вне хода авто-режима (ручная генерация, отдельный ход).

    Передаёт цель авто-режиму чата; если он не работает - включает его, и он
    сразу уходит в личку. Возвращает текст ошибки или None.
    """
    import auto_control
    import scattered_chatting

    if scattered_chatting.is_running():
        return 'Работает разрозненный режим: write_person() не выполняется.'
    owner = branch_owner(chat_id)
    if owner is not None:
        return f'Этот чат - личная ветка авто-режима чата {owner}; отсюда новую личку не открыть.'
    wake = None
    with app_state.auto_mode_lock:
        info = app_state.auto_mode_workers.get(chat_id)
        alive = bool(info and info.get('status') == 'active'
                     and info.get('thread') and info['thread'].is_alive())
        if alive:
            info.setdefault('write_requests', []).append(target)
            wake = info.get('wake')
    if alive:
        if wake:
            wake()
        return None
    error, _ = auto_control.start(chat_id, write_requests=[target])
    return error


def _take_write_requests(chat_id):
    with app_state.auto_mode_lock:
        info = app_state.auto_mode_workers.get(chat_id) or {}
        return info.pop('write_requests', None) or []


class SessionQueue:
    """Порядок личек и временные игноры живут только пока работает режим."""
    def __init__(self):
        self.active = None
        self.pending = deque()
        self.ignored = {}
        self.last_incoming = {}
        self.last_sent = {}
        self.exit_action = {}

    def add(self, chat_id, when):
        expiry = self.ignored.get(chat_id)
        if expiry == -1 or (expiry and expiry > time.monotonic()):
            return False
        if expiry:
            self.ignored.pop(chat_id, None)
        self.last_incoming[chat_id] = max(when, self.last_incoming.get(chat_id, 0))
        if chat_id != self.active and chat_id not in self.pending:
            self.pending.append(chat_id)
        return True

    def next(self):
        if self.active is None and self.pending:
            self.active = self.pending.popleft()
        return self.active

    def add_priority(self, chat_id, when):
        """Ставит явную write_person()-инициацию первой, не прерывая уже активную личку."""
        self.ignored.pop(chat_id, None)
        if not self.add(chat_id, when):
            return False
        if chat_id != self.active and chat_id in self.pending:
            self.pending.remove(chat_id)
            self.pending.appendleft(chat_id)
        return True

    def leave(self, ignore_minutes=None):
        old = self.active
        if old is not None:
            if ignore_minutes is not None:
                self.ignored[old] = -1 if ignore_minutes < 0 else time.monotonic() + 60 * ignore_minutes
            self.active = None
        return old


DM_MEMORY_ATTEMPTS = 3
DM_MEMORY_RETRY_S = 300
_dm_memory_locks = defaultdict(threading.Lock)
# Последняя начатая запись каждой лички: более старая, ждущая повтора, уступает ей.
_dm_memory_latest = {}


def _memory_state_key(character_id, group_id, dm_id):
    return f'{character_id}:{group_id}:{dm_id}'


def _save_dm_memory(character_id, group_id, dm_id, dm_name, history, model_name, settings, progress):
    ids = [m.get('message_id') for m in history if m.get('message_id') and not m.get('outside_context')]
    if not ids:
        return False
    key = _memory_state_key(character_id, group_id, dm_id)
    previous = db.kv_get(db.private(), 'cluster_memory', key, default={}) or {}
    signature = hashlib.sha256(_history_text(history).encode('utf-8')).hexdigest()
    if previous.get('last_history') == signature:
        return True
    if not decision_gate.worth_remembering(character_utils.get_character(character_id), dm_name, False,
                                           history, progress):
        with db.transaction(db.private()) as conn:
            db.kv_set(conn, 'cluster_memory', key, {**previous, 'last_history': signature})
        return True
    replace = previous.get('entry') if previous.get('anchor_id') in ids else None
    saved = []
    progress('memory', f'Сохраняю личный разговор с {dm_name}.')
    _, error = character_utils.update_character_memory(
        character_id, dm_name, False, history, model_name,
        bool(settings.get('allow_paid_overage')), replace_entry=replace, saved_entry=saved)
    if error:
        progress('error', f'Память личного чата: {error}', level='error')
        return False
    with db.transaction(db.private()) as conn:
        db.kv_set(conn, 'cluster_memory', key,
                  {'entry': saved[0], 'anchor_id': ids[-1], 'last_history': signature})
    progress('memory_done', f'Память личного чата с {dm_name} обновлена.')
    return True


def _save_dm_memory_in_background(character_id, group_id, dm_id, dm_name, history, model_name, settings,
                                  progress):
    """Запись лички, которую не ждёт возврат в основной чат. Ошибка - ещё попытки позже."""
    key = _memory_state_key(character_id, group_id, dm_id)
    token = _dm_memory_latest[key] = object()
    progress = auto_activity.in_background(progress)

    def run():
        for attempt in range(DM_MEMORY_ATTEMPTS):
            if attempt:
                time.sleep(DM_MEMORY_RETRY_S)
            with _dm_memory_locks[key]:
                # Личку записывают заново: в той истории есть и эти сообщения.
                if _dm_memory_latest.get(key) is not token:
                    return
                try:
                    if _save_dm_memory(character_id, group_id, dm_id, dm_name, history, model_name,
                                       settings, progress):
                        return
                except Exception:
                    logging.exception('Ошибка фоновой записи лички %s', dm_id)
        progress('error', f'Личный разговор с {dm_name} так и не записан в память.', level='error')

    threading.Thread(target=run, daemon=True, name=f'dm-memory-{dm_id}').start()


def _ensure_dm_context(character_id, root_id, dm_id, root_name, dm_name, root_history, dm_history,
                       settings, stop_event, progress):
    current = _dm_context(dm_id, character_id)
    if current.strip() or stop_event.is_set():
        return current
    template = settings.get(_templates(root_id)['context'], '')
    if not template.strip():
        return ''
    character = character_utils.get_character(character_id) or {}
    chain = character_utils.memory_model_chain(character)
    prompt = _format_template(template, **_template_values(root_name, dm_name,
                                                           root_history, dm_history))
    prompt += '\n\nЛичность персонажа:\n' + character.get('personality_prompt', '')
    prompt += '\n\nПамять персонажа:\n' + character.get('memory_prompt', '')
    progress('context', f'Создаю контекст личного чата: {" → ".join(chain)}', model=chain[0])
    text, error = generate_chat_reply_original(
        model_name=chain[0], chain=chain, system_prompt=prompt,
        chat_history=[{'role': 'user', 'parts': [{'text': 'Составь контекст для этой личной переписки.'}]}],
        config=character_utils.memory_generation_config(chain, settings.get('allow_paid_overage')),
        stop_event=stop_event)
    if error or not text or stop_event.is_set():
        progress('error', f'Не удалось создать контекст лички: {error or "пустой ответ"}', level='error')
        return ''
    saved = {'text': ''}
    def mutate(chat):
        specific = chat.setdefault('character_specifics', {}).setdefault(character_id, {})
        if not specific.get('chat_context_prompt', '').strip():
            specific['chat_context_prompt'] = text.strip()
            saved['text'] = specific['chat_context_prompt']
            return True
        saved['text'] = specific['chat_context_prompt']
        return False
    settings_manager.update_chat_settings_for(dm_id, mutate)
    return saved['text']


class BranchController:
    """Правила авто-режима с личными ветками для общего bot_logic.auto_mode_worker.

    Цикл проверки, паузы, генерация и отправка - те же, что в обычном
    авто-режиме. Контроллер только выбирает чат на каждом обороте (основной
    или активная личка), добавляет промпты ветки и после хода обрабатывает
    write_person()/exit()/ignore() и выход из лички.
    """

    auto_join = False

    def __init__(self, root_id, *, bridge=None, get_history=None, get_info=None,
                 wait_slot=None, load_settings=None, now=None):
        from telegram_utils import (get_chat_info, get_formatted_history, run_in_telegram_loop,
                                    wait_for_chat_send_slot)
        self.chat_id = root_id
        self.worker_name = f'AutoMode-{root_id}'
        self.stopped_message = 'Авто-режим выключен.'
        self.progress = lambda phase, message, **details: auto_activity.record(
            root_id, phase, message, **details)
        self.bridge = bridge or run_in_telegram_loop
        self.get_history = get_history or get_formatted_history
        self.get_info = get_info or get_chat_info
        self.wait_slot = wait_slot or wait_for_chat_send_slot
        self.load_settings = load_settings or settings_manager.get_chat_settings
        self.now = now or time.monotonic
        self.root_state = AutoChatState(last_own_sent_at=self.now())
        self.states = {root_id: self.root_state}
        self.inbox = queue.Queue()
        self.sessions = SessionQueue()
        self.known = set()
        self.seen = {}
        self.start_requests = {}
        self.root_requested = False
        self.root_unread = 0
        self.after_branch = None
        self.visible_chat = root_id
        self.next_scan = 0.0
        self.registered = False
        self.identity_loaded = False
        self.settings = {}
        self.character_id = None
        self.character = None
        self.root_name = str(root_id)
        self.own_id = None

    # --- жизненный цикл -------------------------------------------------

    def start(self, stop_event):
        self._register()
        return True

    def _register(self, aliases=()):
        register(self.chat_id, self.inbox, aliases, self.own_id, auto_join=self.auto_join,
                 known=self.known, sessions=self.sessions, wake=self.root_state.wake_event.set)
        register_auto_chat(self.chat_id, self.root_state)
        self.registered = True

    def _load_identity(self):
        """Имя основного чата и свой аккаунт: нужны только веткам, грузятся один раз."""
        if self.identity_loaded:
            return None
        info, error = self.bridge(self.get_info(self.chat_id))
        if error or not info:
            return f'Не удалось открыть чат: {error}'
        me, me_error = self.bridge(_get_me())
        if me_error or not me:
            return f'Не удалось определить Telegram-аккаунт: {me_error}'
        self.root_name = info['name']
        self.own_id = getattr(me, 'id', None)
        aliases = [(self.character or {}).get('name', ''), getattr(me, 'username', ''),
                   getattr(me, 'first_name', '')]
        update_identity(self.chat_id, aliases, self.own_id)
        self.identity_loaded = True
        return None

    def close(self):
        if self.registered:
            unregister(self.chat_id)
        for tracked_chat_id, tracked_state in list(self.states.items()):
            unregister_auto_chat(tracked_chat_id, tracked_state)
        if self.sessions.active is not None:
            try:
                self._leave(self.sessions.active, closing=True)
            except Exception:
                logging.exception('Не удалось записать личку при остановке авто-режима')
        if self.registered:
            self._show(self.chat_id)

    # --- выбор чата -----------------------------------------------------

    def _refresh(self, stop_event):
        """Перечитывает настройки и персонажа. True / None (повторить) / False (стоп)."""
        settings = self.load_settings(self.chat_id)
        character_id = settings.get('active_character_id')
        character = character_utils.get_character(character_id) if character_id else None
        if not character:
            self.progress('error', 'Персонаж не выбран или не найден.', level='error')
            self.progress('idle', 'Повторная проверка персонажа через 60 секунд.', duration_s=60)
            stop_event.wait(60)
            return None
        with app_state.auto_mode_lock:
            status = app_state.auto_mode_workers.get(self.chat_id, {}).get('status', 'inactive')
        if status != 'active':
            return False
        self.settings, self.character_id, self.character = settings, character_id, character
        return True

    def _branching(self):
        """Есть ли ветки: тогда очередь событий опрашивается часто, а не по интервалу."""
        return self.auto_join or self.sessions.active is not None or bool(self.sessions.pending) \
            or self.after_branch is not None

    def root_target(self, stop_event):
        """Ход в основном чате по правилам веток (для разовых ходов)."""
        settings = self.load_settings(self.chat_id)
        character_id = settings.get('active_character_id')
        character = character_utils.get_character(character_id) if character_id else None
        if not character:
            self.progress('error', 'Персонаж не выбран или не найден.', level='error')
            return None
        self.settings, self.character_id, self.character = settings, character_id, character
        self._show(self.chat_id)
        target_settings, turn_kwargs = self._rules(self.chat_id, stop_event,
                                                   active_dm=self.sessions.active)
        return AutoTarget(self.chat_id, self.root_state, target_settings, character_id,
                          character, turn_kwargs=turn_kwargs)

    def select(self, stop_event):
        """Возвращает AutoTarget, None (повторить оборот) или False (остановиться)."""
        refreshed = self._refresh(stop_event)
        if not refreshed:
            return refreshed
        root_id = self.chat_id
        settings = self.settings

        for target in _take_write_requests(root_id):
            self._open_branch([target])
        self._scan_if_due()
        self._drain_inbox(block=self._branching())

        if self.sessions.active is None and self.after_branch is not None:
            return self._after_branch_target(stop_event)

        active = self.sessions.next()
        if active is not None and active in self.sessions.exit_action:
            action = self.sessions.exit_action[active]
            ignore = action[1] if action[0] == 'ignore' else None
            if self._leave(active, ignore_minutes=ignore):
                self.sessions.exit_action.pop(active, None)
            else:
                stop_event.wait(30)
            return None

        if active is not None and self.root_requested:
            chat_id, state, chat_settings = root_id, self.root_state, settings
            allow_timeout, active_dm = False, active
        elif active is not None:
            chat_id, state = active, self._state_for(active)
            chat_settings = dm_branch_settings(settings) if root_id < 0 else dict(settings)
            allow_timeout, active_dm = False, None
        else:
            chat_id, state, chat_settings = root_id, self.root_state, settings
            allow_timeout, active_dm = True, None
        self._show(chat_id)

        target_settings, turn_kwargs = self._rules(chat_id, stop_event, chat_settings,
                                                   active_dm=active_dm)
        forced_trigger = ('start_dm' if chat_id != root_id
                          and chat_id in self.start_requests else None)
        if forced_trigger and self.start_requests[chat_id].get('opening'):
            turn_kwargs = dict(turn_kwargs, prepared_reply=self.start_requests[chat_id]['opening'])
        # Пока есть ветки, очередь событий опрашивается каждые полсекунды, поэтому
        # проверка чата не спит до срока интервала, а сразу возвращает управление.
        return AutoTarget(chat_id, state, target_settings, self.character_id, self.character,
                          allow_timeout=allow_timeout, block_until_due=not self._branching(),
                          forced_trigger=forced_trigger, turn_kwargs=turn_kwargs)

    def _after_branch_target(self, stop_event):
        """Бонусный ход в основном чате сразу после конца лички."""
        self._show(self.chat_id)
        target_settings, turn_kwargs = self._rules(
            self.chat_id, stop_event, after_dm=self.after_branch['id'])
        return AutoTarget(self.chat_id, self.root_state, target_settings, self.character_id,
                          self.character, allow_timeout=False, block_until_due=False,
                          forced_trigger='branch_done', turn_kwargs=turn_kwargs)

    def _rules(self, chat_id, stop_event, chat_settings=None, active_dm=None, after_dm=None):
        return _turn_rules(
            chat_id, self.chat_id, self.root_name, self.character_id,
            self.settings if chat_settings is None else chat_settings,
            stop_event, self.progress, self.get_history, self.get_info, self.bridge,
            active_dm=active_dm, after_dm=after_dm)

    def _scan_if_due(self):
        pass

    def _drain_inbox(self, block=True):
        pending_events = []
        try:
            if block:
                pending_events.append(self.inbox.get(timeout=0.5))
            while True:
                pending_events.append(self.inbox.get_nowait())
        except queue.Empty:
            pass
        for kind, chat_id, message_id, called, when in pending_events:
            if kind == 'blocked':
                self.known.discard(chat_id)
                self.start_requests.pop(chat_id, None)
                if chat_id in self.sessions.pending:
                    self.sessions.pending.remove(chat_id)
                if self.sessions.active == chat_id:
                    self.sessions.exit_action[chat_id] = ('ignore', -1)
                else:
                    self.sessions.ignored[chat_id] = -1
                continue
            if message_id <= self.seen.get(chat_id, 0):
                continue
            self.seen[chat_id] = message_id
            if kind == 'dm':
                # Если адресат write_person() успел написать сам, отвечаем на его
                # реальное сообщение вместо искусственного начала диалога.
                self.start_requests.pop(chat_id, None)
                if self.sessions.add(chat_id, when):
                    self._state_for(chat_id).force_check()
                    chosen = self.sessions.next()
                    if chosen == chat_id:
                        self.progress('cluster_queue', f'Личка {chat_id}: активная саб-сессия.')
                    else:
                        place = list(self.sessions.pending).index(chat_id) + 1
                        self.progress('cluster_queue', f'Личка {chat_id}: pending, место {place}.')
            elif kind == 'root' and self.sessions.active is not None:
                # Событие выбирает основной чат для следующего хода, но не запускает
                # генерацию. Решение принимает обычная проверка истории.
                if self.chat_id < 0:
                    requested = called
                else:
                    self.root_unread += 1
                    limit = int(self.settings.get('dm_branch_return_after_messages', 0) or 0)
                    requested = limit > 0 and self.root_unread >= limit
                if requested and not self.root_requested:
                    self.root_requested = True
                    self.root_state.force_check()

    # --- реакция на итог проверки и хода ---------------------------------

    def on_check_error(self, target, error, stop_event):
        self.progress('error', f'Не удалось проверить чат {target.chat_id}: {error}',
                      duration_s=30, level='error')
        if self._branching():
            target.state.next_check_at = time.monotonic() + 30
        else:
            stop_event.wait(30)

    def after_idle(self, target, stop_event):
        state = target.state
        nothing_to_answer = (state.latest_role == 'model'
                             or state.latest_marker == state.last_processed_marker)
        if target.chat_id == self.chat_id:
            # Позвали, но отвечать уже не на что: возвращаемся в личку.
            if self.root_requested and self.sessions.active is not None \
                    and nothing_to_answer and not state.pending_incoming():
                self.root_requested = False
                self.root_unread = 0
            return
        # В активной личке таймаут означает завершение саб-сессии, а не
        # инициативное сообщение. Общий цикл уже проверил реальную историю,
        # поэтому новое входящее здесь не потеряется.
        active = self.sessions.active
        if active is None or target.chat_id != active:
            return
        idle_minutes = max(0.1, float(self.settings.get('cluster_dm_idle_minutes', 4)))
        last_sent = self.sessions.last_sent.get(active)
        if not nothing_to_answer or state.pending_incoming() or last_sent is None \
                or time.monotonic() - last_sent < idle_minutes * 60:
            return
        if not self._leave(active):
            self.sessions.last_sent[active] = time.monotonic() - idle_minutes * 60 + 30

    def after_turn(self, target, decision, outcome, action, stop_event):
        """False останавливает авто-режим."""
        root_id = self.chat_id
        chat_id = target.chat_id
        if outcome == 'forbidden':
            if chat_id == root_id:
                return self._stop_forbidden()
            # В эту личку писать нельзя: уходим без записи памяти и больше
            # не возвращаемся в неё до перезапуска режима.
            self.start_requests.pop(chat_id, None)
            if self.sessions.active == chat_id:
                self.sessions.leave(-1)
                self.progress('cluster_queue',
                              f'Личка {chat_id}: писать туда нельзя, возвращаюсь назад.')
                self._activate_next()
            return True

        if decision.trigger == 'branch_done':
            self.after_branch['attempts'] = self.after_branch.get('attempts', 0) + 1
            if outcome in SEND_ATTEMPTED or outcome == 'obsolete' \
                    or self.after_branch['attempts'] >= AFTER_BRANCH_ATTEMPTS:
                left_id = self.after_branch['id']
                # Ход ответил и на входящее, если оно было последним.
                target.state.last_processed_marker = target.state.latest_marker
                self.after_branch = None
                if outcome == 'sent' and action and action[0] == 'write':
                    self._open_branch(action[1], skip=left_id, openings=action[2])
                self._activate_next()
            return True

        if decision.trigger == 'start_dm':
            if outcome in ('sent', 'failed'):
                self.start_requests.pop(chat_id, None)
            if outcome == 'failed' and self.sessions.active == chat_id:
                # Первое сообщение не ушло: разговора нет, записывать нечего.
                self.sessions.leave()
                self.progress('cluster_queue',
                              f'Личка {chat_id}: не удалось начать разговор, возвращаюсь назад.')
                self._activate_next()
                return True
            if outcome == 'retry':
                # Ошибка генерации не должна добавлять к 20-секундной паузе
                # ещё и обычный интервал проверки перед инициативной личкой.
                target.state.force_check()

        if action and action[0] in ('away', 'quit'):
            # Decision увёл персонажа (молча или после прощания): из основного чата
            # насовсем - конец режима, из лички - выход из ветки, как ignore(N) / ignore(-1).
            if chat_id == root_id:
                if action[0] == 'quit':
                    self.stopped_message = 'Авто-режим выключен: персонаж ушёл из разговора.'
                    return False
            else:
                self.sessions.exit_action[chat_id] = (
                    'ignore', action[1] if action[0] == 'away' else -1)
            action = None

        if chat_id != root_id and outcome in SEND_ATTEMPTED:
            # Время последней попытки: от него считается выход из лички по простою.
            self.sessions.last_sent[chat_id] = time.monotonic()
            if outcome == 'sent' and action:
                if action[0] == 'write':
                    self._write_from_branch(chat_id, action[1])
                else:
                    self.sessions.exit_action[chat_id] = action
        elif chat_id == root_id and outcome == 'sent' and action and action[0] == 'write':
            self._open_branch(action[1], openings=action[2])

        if chat_id == root_id and self.root_requested:
            if outcome == 'obsolete' or (outcome in SEND_ATTEMPTED
                                         and not target.state.pending_incoming()):
                self.root_requested = False
                self.root_unread = 0
        return True

    def _stop_forbidden(self):
        from bot_logic import FORBIDDEN_STOP_MESSAGE
        self.stopped_message = FORBIDDEN_STOP_MESSAGE
        return False

    # --- ветки ----------------------------------------------------------

    def _open_branch(self, targets, skip=None, openings=None):
        """write_person() из основного чата: ставит лички первыми в очередь.

        openings - текст после каждой команды; он станет первым сообщением лички,
        только если в ней ещё нет ни одного сообщения.
        """
        import auto_control

        error = self._load_identity()
        if error:
            self.progress('error', f'write_person(): {error}', level='error')
            return
        openings = list(openings or [''] * len(targets))
        for target, opening in reversed(list(zip(targets, openings))):
            resolved, error = self.bridge(bot_commands.resolve_write_target(target, self.chat_id))
            if error or not resolved:
                self.progress('error', f'write_person({target}): {error or "не найден"}',
                              level='error')
                continue
            dm_id, name = resolved['id'], resolved['name']
            if dm_id in (self.chat_id, self.own_id):
                self.progress('idle', f'write_person({target}): это текущий чат, пропускаю.')
                continue
            if dm_id == skip:
                self.progress('idle', f'write_person({target}): разговор с {name} только что '
                              'закончился, заново не открываю.')
                continue
            if dm_id == self.sessions.active:
                continue
            owner = claim(dm_id, self.chat_id)
            if owner != self.chat_id:
                self.progress('error', f'write_person({target}): личкой с {name} уже управляет '
                              f'авто-режим чата {owner}.', level='error')
                continue
            if auto_control.worker_active(dm_id):
                self.progress('error', f'write_person({target}): в личке с {name} работает '
                              'свой авто-режим.', level='error')
                continue
            if self.character_id:
                bot_commands.ensure_character_in_dm(dm_id, self.character_id)
            self.known.add(dm_id)
            if not self.sessions.add_priority(dm_id, time.monotonic()):
                continue
            self.start_requests[dm_id] = dict(resolved, opening=self._opening_for(dm_id, name, opening))
            self._state_for(dm_id).force_check()
            self.progress('cluster_queue', f'write_person(): начинаю личный разговор с {name}.')

    def _opening_for(self, dm_id, name, opening):
        # Модель не видела их личной переписки, и её текст может туда не подойти.
        if not opening:
            return ''
        empty, error = self.bridge(bot_commands.dm_is_empty(dm_id))
        if error or not empty:
            self.progress('idle', f'write_person(): с {name} уже есть переписка, текст после '
                          'команды не отправляю - первое сообщение напишу заново.')
            return ''
        return opening

    def _write_from_branch(self, dm_id, targets):
        """write_person() из лички: к основному чату - это выход, остальное игнорируется."""
        if any(self._is_root_target(target, dm_id) for target in targets):
            self.sessions.exit_action[dm_id] = ('exit', None)
            self.progress('cluster_queue', 'write_person() из лички ведёт назад - выхожу из лички.')
            return
        self.progress('idle', f'write_person({", ".join(targets)}) из лички не выполняется: '
                      'сначала нужно закончить этот разговор.')

    def _is_root_target(self, target, dm_id):
        query = (target or '').strip()
        if query.casefold().lstrip('@') == self.root_name.casefold().lstrip('@'):
            return True
        if query.startswith('@'):
            resolved, _ = self.bridge(bot_commands.resolve_write_target(query, dm_id))
            return bool(resolved and resolved['id'] == self.chat_id)
        return False

    def _state_for(self, chat_id):
        state = self.states.get(chat_id)
        if state is None:
            state = AutoChatState(last_own_sent_at=time.monotonic())
            self.states[chat_id] = state
            register_auto_chat(chat_id, state)
        return state

    def _show(self, chat_id):
        if chat_id == self.visible_chat:
            return
        self.visible_chat = chat_id
        events.publish('cluster_active_chat', {
            'root_chat_id': self.chat_id,
            'active_chat_id': chat_id,
        })

    def _activate_next(self):
        if self.after_branch is not None:
            return
        following = self.sessions.next()
        if following is not None:
            self._state_for(following).force_check()
            self.progress('cluster_queue', f'Личка {following}: следующая активная саб-сессия.')

    def _leave(self, dm_id, ignore_minutes=None, closing=False):
        info, _ = self.bridge(self.get_info(dm_id))
        dm_name = (info or {}).get('name', str(dm_id))
        left = _leave_dm(dm_id, self.sessions, self.character_id, self.chat_id, self.settings,
                         self.progress, self.get_history, self.get_info, self.bridge,
                         ignore_minutes=ignore_minutes, dm_name=dm_name, closing=closing)
        if left and not closing:
            self.root_requested = False
            self.root_unread = 0
            # Пустой промпт «после лички» - без бонусного хода.
            if (self.settings.get(_templates(self.chat_id)['after']) or '').strip():
                self.after_branch = {'id': dm_id, 'name': dm_name}
                self.root_state.force_check()
            else:
                self._activate_next()
        return left


class ClusterController(BranchController):
    """Кластер: ветки группы плюс лички всех её участников без write_person()."""

    auto_join = True

    def __init__(self, group_id):
        super().__init__(group_id)
        self.stopped_message = 'Кластерный режим выключен.'
        self.visible_chat = None

    def start(self, stop_event):
        group_id = self.chat_id
        self.settings = self.load_settings(group_id)
        self.character_id = self.settings.get('active_character_id')
        self.character = (character_utils.get_character(self.character_id)
                          if self.character_id else None)
        if not self.character:
            return self._fail_start('Для кластерного режима выберите персонажа группы.')
        self._register()
        error = self._load_identity()
        if error:
            return self._fail_start(error)
        self._show(group_id)
        return True

    def _fail_start(self, message):
        self.progress('error', message, level='error')
        self.stopped_message = 'Кластерный режим не запущен: ' + message
        return False

    def _refresh(self, stop_event):
        self.settings = settings = self.load_settings(self.chat_id)
        if settings.get('active_character_id') != self.character_id:
            self.progress('error', 'Персонаж группы изменился. Перезапустите кластерный режим.',
                          level='error')
            self.stopped_message = 'Кластерный режим остановлен: персонаж группы изменился.'
            return False
        return True

    def _stop_forbidden(self):
        self.stopped_message = ('Кластерный режим остановлен: аккаунт не может писать '
                                'в основную группу. Проверьте, что он состоит в группе '
                                'и ему разрешено отправлять сообщения.')
        return False

    def _scan_if_due(self):
        if time.monotonic() < self.next_scan:
            return
        with _registry_lock:
            registry = _registry.get(self.chat_id)
        if registry:
            found, scan_error = self.bridge(scan_unread(self.chat_id, registry), timeout=120)
            if scan_error:
                self.progress('error', f'Не удалось проверить непрочитанные чаты: {scan_error}',
                              level='error')
            else:
                for item in found or []:
                    self.inbox.put(item)
        self.next_scan = time.monotonic() + 30


def cluster_mode_worker(group_id, stop_event):
    """Кластерный режим - это обычный авто-режим с правилами ClusterController."""
    from bot_logic import auto_mode_worker
    auto_mode_worker(group_id, stop_event, ClusterController(group_id))


async def _get_me():
    import telegram_utils
    return await telegram_utils.client.get_me(), None


def _member_labels(user):
    username = (getattr(user, 'username', '') or '').strip()
    first = (getattr(user, 'first_name', '') or '').strip()
    last = (getattr(user, 'last_name', '') or '').strip()
    full = ' '.join(part for part in (first, last) if part)
    display = full or (('@' + username) if username else str(getattr(user, 'id', '')))
    aliases = {value.casefold() for value in (username, '@' + username if username else '',
                                               first, last, full) if value}
    return display, aliases


async def resolve_group_member(group_id, query, own_id=None):
    """Ищет участника группы для write_person(имя) и возвращает его личный chat id."""
    import telegram_utils
    wanted = ' '.join(str(query or '').strip().split())
    if not wanted:
        return None, 'В команде write_person() не указано имя пользователя.'
    normalized = wanted.casefold()
    try:
        participants = await telegram_utils.client.get_participants(
            group_id, search=wanted.lstrip('@'), limit=100)
    except Exception as exc:
        return None, f'Не удалось найти участника «{wanted}» в группе: {exc}'

    candidates = [user for user in participants
                  if getattr(user, 'id', None) is not None
                  and getattr(user, 'id', None) != own_id
                  and not getattr(user, 'deleted', False)]
    exact = []
    for user in candidates:
        display, aliases = _member_labels(user)
        if normalized in aliases:
            exact.append((user, display))
    matches = exact or ([(candidates[0], _member_labels(candidates[0])[0])]
                        if len(candidates) == 1 else [])
    if not matches:
        if candidates:
            names = ', '.join(_member_labels(user)[0] for user in candidates[:5])
            return None, (f'Имя «{wanted}» неоднозначно. Уточните полное имя или @username. '
                          f'Найдены: {names}.')
        return None, f'Участник «{wanted}» в этой группе не найден.'
    if len(matches) > 1:
        names = ', '.join(display for _, display in matches[:5])
        return None, (f'Имя «{wanted}» неоднозначно. Уточните @username. '
                      f'Совпадения: {names}.')
    user, display = matches[0]
    return {'id': int(user.id), 'name': display}, None


def _leave_dm(dm_id, sessions, character_id, root_id, settings, progress,
              get_formatted_history, get_chat_info, run_in_telegram_loop, ignore_minutes=None,
              dm_name=None, closing=False):
    """Выход из лички; память пишется в фоне, а при остановке режима (closing) - сразу."""
    back = 'в группу' if root_id < 0 else 'назад'
    if settings.get('cluster_no_commitment'):
        sessions.leave(ignore_minutes)
        progress('cluster_queue', f'Вернулся {back} после разговора в личке {dm_id}; память отключена.')
        return True
    if dm_name is None:
        info, _ = run_in_telegram_loop(get_chat_info(dm_id))
        dm_name = (info or {}).get('name', str(dm_id))
    history, error = run_in_telegram_loop(get_formatted_history(
        dm_id, limit=settings.get('num_messages_to_fetch', 65), settings=settings, acknowledge=False))
    if error or not history:
        progress('error', f'Не удалось сохранить личку {dm_name}: {error or "история пуста"}', level='error')
        return False
    job = (character_id, root_id, dm_id, dm_name, history,
           settings.get('model_name') or BASE_GEMENI_MODEL, settings, progress)
    if closing:
        key = _memory_state_key(character_id, root_id, dm_id)
        _dm_memory_latest[key] = object()
        with _dm_memory_locks[key]:
            if not _save_dm_memory(*job):
                return False
    else:
        _save_dm_memory_in_background(*job)
    sessions.leave(ignore_minutes)
    progress('cluster_queue', f'Вернулся {back} после разговора с {dm_name}.')
    return True


def _turn_rules(chat_id, root_id, root_name, character_id, settings, stop_event, progress,
                get_formatted_history, get_chat_info, run_in_telegram_loop, active_dm=None,
                after_dm=None):
    """Правила одного хода с ветками: настройки чата и аргументы generate_auto_turn.

    В личке - контекст основного чата; в основном чате - контекст лички, пока
    бот в ней (active_dm) или сразу после неё (after_dm). Контекст всегда
    идёт одним блоком в системный промпт, а не репликами истории.
    """
    is_dm = chat_id != root_id
    templates = _templates(root_id)
    limit = settings.get('num_messages_to_fetch', 65)
    target_settings = dict(settings)
    if is_dm:
        target_settings['chat_context_prompt'] = _dm_context(chat_id, character_id)

    def add_branch_context(prompt, history, chat_info):
        chat_name = (chat_info or {}).get('name', str(chat_id))
        if is_dm:
            root_history, root_error = run_in_telegram_loop(get_formatted_history(
                root_id, limit=limit, settings=settings, acknowledge=False))
            if root_error:
                return prompt, f'Не удалось загрузить контекст основного чата: {root_error}'
            context = _ensure_dm_context(
                character_id, root_id, chat_id, root_name, chat_name,
                root_history, history, settings, stop_event, progress)
            if context and context not in prompt:
                prompt += '\n\nКонтекст именно этого личного чата:\n' + context
            template = settings.get(templates['branch']) or ''
            if template.strip():
                prompt += '\n\n' + _format_template(
                    template, **_template_values(root_name, chat_name, root_history, history))
            return prompt, None
        dm_id, key = ((active_dm, 'return') if active_dm is not None else
                      (after_dm, 'after') if after_dm is not None else (None, None))
        template = settings.get(templates[key]) or '' if key else ''
        if template.strip():
            dm_info, _ = run_in_telegram_loop(get_chat_info(dm_id))
            dm_name = (dm_info or {}).get('name', str(dm_id))
            dm_history, dm_error = run_in_telegram_loop(get_formatted_history(
                dm_id, limit=limit, settings=settings, acknowledge=False))
            if dm_error:
                return prompt, f'Не удалось загрузить контекст лички: {dm_error}'
            prompt += '\n\n' + _format_template(
                template, **_template_values(root_name, dm_name, history, dm_history))
        return prompt, None

    # Память лички пишется при выходе из неё (_save_dm_memory), поэтому
    # обычная память авто-режима включена только для основного чата.
    return target_settings, {
        'prompt_modifier': add_branch_context,
        'response_parser': parse_branch_reply if is_dm else parse_root_reply,
        'enable_standard_memory': not is_dm,
        'activity_chat_id': root_id,
    }


def _reply(chat_id, group_id, group_name, character_id, settings, stop_event, progress,
           send_generated_reply, get_formatted_history, get_chat_info,
           wait_for_chat_send_slot, run_in_telegram_loop, active_dm=None,
           timeout_trigger=False, state=None, decision=None, character=None, after_dm=None):
    """Один ход с правилами веток вне цикла (ручные вызовы и офлайн-тесты)."""
    from bot_logic import generate_auto_turn

    character = character or character_utils.get_character(character_id) or {}
    state = state or AutoChatState(last_own_sent_at=time.monotonic())
    if decision is None:
        slot, slot_error = run_in_telegram_loop(wait_for_chat_send_slot(
            chat_id, stop_event=stop_event, progress=progress, force_refresh=True))
        if slot_error or not slot or not slot.get('ready') or stop_event.is_set():
            return 'retry', None
        if slot.get('waited'):
            state.force_check()
            return 'retry', None
        decision = AutoChatDecision('timeout' if timeout_trigger else 'incoming')

    target_settings, turn_kwargs = _turn_rules(
        chat_id, group_id, group_name, character_id, settings, stop_event, progress,
        get_formatted_history, get_chat_info, run_in_telegram_loop, active_dm=active_dm,
        after_dm=after_dm)
    return generate_auto_turn(
        chat_id, target_settings, character_id, character, state, decision,
        stop_event, progress, bridge=run_in_telegram_loop,
        get_history_fn=get_formatted_history, get_info_fn=get_chat_info,
        send_fn=send_generated_reply, **turn_kwargs)
