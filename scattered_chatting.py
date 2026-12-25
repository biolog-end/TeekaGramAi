"""Разрозненный режим: персонаж отвечает в личках всем, кто написал после запуска.

Каждый такой чат ведёт обычный авто-режим со своими настройками. Одновременно идёт
не больше `max_threads` ходов, остальные чаты ждут в очереди непрочитанными. После
ответа чат отдаёт поток и снова встаёт в конец очереди только при новом входящем
или когда подходит обычное напоминание о молчании.
"""

import asyncio
from collections import deque
from datetime import datetime, timezone
import logging
import math
import queue
import re
import threading
import time

import app_state
import auto_activity
import character_utils
import events
import settings_manager
import telegram_utils
from auto_chat_cycle import (AutoChatState, check_auto_chat,
                             register_chat as register_auto_chat,
                             unregister_chat as unregister_auto_chat)
import db


CONFIG_KEY = 'scattered_mode'
DEFAULT_CONFIG = {'character_id': None, 'max_threads': 1, 'default_context': '',
                  'blacklist': [], 'enabled': False}
# От этого аккаунта приходят коды входа и прочие служебные уведомления Telegram.
TELEGRAM_SERVICE_ID = 777000
SCAN_INTERVAL_S = 30
ERROR_RETRY_S = 30

_lock = threading.Lock()
_run = None


# ---------------------------------------------------------------------------
# Настройки
# ---------------------------------------------------------------------------

def parse_blacklist(text):
    """«@name», «name» или числовой id; разделители - пробелы, запятые и переносы."""
    result = []
    for item in re.split(r'[\s,;]+', text or ''):
        if not item:
            continue
        entry = item if item.isdigit() else '@' + item.lstrip('@').casefold()
        if entry != '@' and entry not in result:
            result.append(entry)
    return result


def is_blacklisted(blacklist, peer):
    entries = set(blacklist or [])
    names = {'@' + name.casefold() for name in peer.get('usernames', [])}
    return str(peer.get('id')) in entries or bool(names & entries)


def load_config():
    config = dict(DEFAULT_CONFIG)
    stored = db.kv_get(db.private(), 'kv_private', CONFIG_KEY, default={}) or {}
    if isinstance(stored, dict):
        config.update({key: stored[key] for key in DEFAULT_CONFIG if key in stored})
    return config


def _save_raw(config):
    with db.transaction(db.private()) as conn:
        db.kv_set(conn, 'kv_private', CONFIG_KEY, config)


def save_config(character_id, max_threads, default_context, blacklist_text, enabled=None):
    """Проверяет и сохраняет настройки. `enabled` меняется, если передано.

    Возвращает (config, error).
    """
    if not character_id or not character_utils.get_character(character_id):
        return None, 'Выберите персонажа.'
    try:
        threads = int(str(max_threads).strip())
    except (TypeError, ValueError):
        threads = 0
    if threads < 1:
        return None, 'Число потоков должно быть целым и не меньше 1.'
    run = _current()
    if run and run.character_id != character_id:
        return None, 'Персонажа можно сменить только после остановки режима.'
    existing = load_config()
    config = {'character_id': character_id, 'max_threads': threads,
              'default_context': (default_context or '').strip(),
              'blacklist': parse_blacklist(blacklist_text),
              'enabled': bool(existing.get('enabled')) if enabled is None else bool(enabled)}
    _save_raw(config)
    if run:
        run.wake.set()
    return config, None


def set_enabled(value):
    """Меняет только флаг «включать разрозненный при старте авто» без остальных полей."""
    config = load_config()
    config['enabled'] = bool(value)
    _save_raw(config)
    return config


# ---------------------------------------------------------------------------
# Состояние для веба
# ---------------------------------------------------------------------------

def _current():
    with _lock:
        return _run


def is_running():
    return _current() is not None


def chat_status(chat_id):
    """'active' / 'stopping' для чата под разрозненным режимом, иначе None."""
    run = _current()
    if run is None:
        return None
    with run.lock:
        chat = run.chats.get(chat_id)
        if chat is None:
            return None
        return 'stopping' if chat['stop'].is_set() else 'active'


def status():
    config = load_config()
    character = (character_utils.get_character(config['character_id'])
                 if config['character_id'] else None)
    result = {'state': 'inactive', 'config': config,
              'character_name': (character or {}).get('name', ''),
              'active': [], 'waiting': [], 'chats': 0}
    run = _current()
    if run is not None:
        with run.lock:
            def row(chat_id):
                chat = run.chats.get(chat_id)
                return {'id': chat_id, 'name': chat['name'] if chat else str(chat_id)}
            result.update(state='stopping' if run.stop_event.is_set() else 'active',
                          active=[row(chat_id) for chat_id in run.active],
                          waiting=[row(chat_id) for chat_id in run.waiting],
                          chats=len(run.chats))
    return result


def publish_status():
    events.publish('scattered_mode', status())


# ---------------------------------------------------------------------------
# Запуск и остановка
# ---------------------------------------------------------------------------

def start():
    """Запускает режим с сохранёнными настройками. Возвращает текст ошибки или None."""
    global _run
    config = load_config()
    character_id = config.get('character_id')
    if not character_id or not character_utils.get_character(character_id):
        return 'Выберите персонажа и сохраните настройки.'
    with app_state.auto_mode_lock:
        if any(info.get('cluster') and info.get('thread') and info['thread'].is_alive()
               for info in app_state.auto_mode_workers.values()):
            return 'Кластерный режим управляет аккаунтом. Сначала остановите его.'
    with _lock:
        if _run is not None:
            return 'Разрозненный режим уже работает или останавливается.'
        run = ScatteredRun(character_id)
        run.thread = threading.Thread(target=run.dispatch, name='ScatteredMode', daemon=True)
        _run = run
        run.thread.start()
    logging.info('Разрозненный режим запущен (персонаж %s).', character_id)
    publish_status()
    return None


def stop():
    run = _current()
    if run is None:
        return False
    run.stop_event.set()
    with run.lock:
        for chat in run.chats.values():
            chat['stop'].set()
            chat['state'].wake_event.set()
    run.wake.set()
    publish_status()
    return True


def exclude(chat_id):
    """Убирает чат из режима до перезапуска. True - ход ещё завершается."""
    run = _current()
    if run is None:
        return False
    return run.drop(chat_id, 'Чат исключён из разрозненного режима до его перезапуска.',
                    exclude=True)


# ---------------------------------------------------------------------------
# Telegram
# ---------------------------------------------------------------------------

def _peer(user):
    names = [getattr(user, 'username', None)]
    names += [getattr(item, 'username', None) for item in (getattr(user, 'usernames', None) or [])]
    usernames = [name for name in names if name]
    first = (getattr(user, 'first_name', '') or '').strip()
    last = (getattr(user, 'last_name', '') or '').strip()
    user_id = getattr(user, 'id', None)
    name = ' '.join(part for part in (first, last) if part)
    return {'id': user_id,
            'name': name or ('@' + usernames[0] if usernames else str(user_id)),
            'usernames': usernames,
            'bot': bool(getattr(user, 'bot', False)),
            'is_self': bool(getattr(user, 'is_self', False)),
            'deleted': bool(getattr(user, 'deleted', False))}


def _after_start(message, started_at):
    date = getattr(message, 'date', None)
    return date is not None and date > started_at


def notify(event):
    """Telethon callback: только разбор события, без чтения переписки."""
    run = _current()
    if run and not run.stop_event.is_set() and getattr(event, 'is_private', False):
        asyncio.create_task(_classify(event, run))


async def _classify(event, run):
    try:
        message = event.message
        if getattr(message, 'out', False) or not _after_start(message, run.started_at):
            return
        user = await event.get_chat()
        if user is not None:
            run.offer(event.chat_id, _peer(user))
    except Exception:
        logging.exception('Разрозненный режим: ошибка разбора нового сообщения')


async def scan_unread(started_at, limit=100):
    """Резерв к событиям Telethon: непрочитанные входящие в личках после запуска."""
    client = telegram_utils.client
    if not client:
        return None, 'Telegram не подключён.'
    found = []
    for dialog in await client.get_dialogs(limit=limit):
        message = dialog.message
        if (getattr(dialog, 'is_user', False) and dialog.unread_count and message
                and not message.out and _after_start(message, started_at)):
            found.append((dialog.id, _peer(dialog.entity)))
    return found, None


# ---------------------------------------------------------------------------
# Работа режима
# ---------------------------------------------------------------------------

def _has_own_worker(chat_id):
    with app_state.auto_mode_lock:
        info = app_state.auto_mode_workers.get(chat_id)
        return bool(info and info.get('thread') and info['thread'].is_alive())


def _adopt_chat(chat_id, character_id, default_context):
    """Делает персонажа режима активным в чате и заполняет пустой контекст."""
    def mutate(chat):
        specific = chat.setdefault('character_specifics', {}).setdefault(character_id, {})
        changed = chat.get('active_character_id') != character_id
        chat['active_character_id'] = character_id
        if default_context and not (specific.get('chat_context_prompt') or '').strip():
            specific['chat_context_prompt'] = default_context
            changed = True
        return changed
    settings_manager.update_chat_settings_for(chat_id, mutate)


def _next_wake(state, settings):
    """Срок напоминания о молчании, как у обычного авто-режима."""
    if state.latest_role == 'user':
        # Входящее уже взято в работу, но ответ не ушёл: как и обычный цикл,
        # ждём следующего сообщения собеседника.
        return None
    defaults = settings_manager.DEFAULT_CHAT_SETTINGS
    timeout_s = 60 * max(0.0, float(settings.get(
        'auto_mode_no_reply_timeout', defaults['auto_mode_no_reply_timeout'])))
    interval = max(0.5, float(settings.get(
        'auto_mode_check_interval', defaults['auto_mode_check_interval'])))
    return max(state.last_own_sent_at + timeout_s, time.monotonic() + interval)


def _release(chat_id, chat, reason):
    unregister_auto_chat(chat_id, chat['state'])
    auto_activity.record(chat_id, 'stopped', reason)
    events.publish('auto_mode', {'status': 'inactive'}, chat_id=chat_id)


class ScatteredRun:
    """Один запуск режима: очередь чатов и ограниченный набор потоков-ходов."""

    def __init__(self, character_id):
        self.character_id = character_id
        self.started_at = datetime.now(timezone.utc)
        self.stop_event = threading.Event()
        self.wake = threading.Event()
        self.lock = threading.RLock()
        self.inbox = queue.Queue()
        self.chats = {}         # chat_id -> {state, name, peer, stop, wake_at, announced}
        self.waiting = deque()
        self.active = {}        # chat_id -> поток текущего хода
        self.requeue = set()
        self.excluded = set()
        self.thread = None

    def offer(self, chat_id, peer):
        self.inbox.put((chat_id, peer))
        self.wake.set()

    # --- диспетчер -------------------------------------------------------

    def dispatch(self):
        next_scan = time.monotonic() + SCAN_INTERVAL_S
        published = None
        try:
            while not self.stop_event.is_set():
                self.wake.clear()
                config = load_config()
                if time.monotonic() >= next_scan:
                    found, error = telegram_utils.run_in_telegram_loop(
                        scan_unread(self.started_at), timeout=120)
                    if error:
                        logging.warning('Разрозненный режим: не удалось проверить диалоги: %s', error)
                    for item in found or []:
                        self.inbox.put(item)
                    next_scan = time.monotonic() + SCAN_INTERVAL_S
                self._drain(config)
                self._drop_blacklisted(config)
                self._wake_due()
                self._fill(config)
                with self.lock:
                    signature = (tuple(self.active), tuple(self.waiting), len(self.chats))
                if signature != published:
                    published = signature
                    publish_status()
                self.wake.wait(0.5)
        except Exception:
            logging.exception('Разрозненный режим прерван из-за ошибки')
        finally:
            self._shutdown()

    def _drain(self, config):
        while True:
            try:
                chat_id, peer = self.inbox.get_nowait()
            except queue.Empty:
                return
            self._accept(chat_id, peer, config)

    def _accept(self, chat_id, peer, config):
        if (peer['bot'] or peer['is_self'] or peer['deleted'] or chat_id == TELEGRAM_SERVICE_ID
                or chat_id in self.excluded or is_blacklisted(config['blacklist'], peer)):
            return
        with self.lock:
            chat = self.chats.get(chat_id)
            if chat is not None:
                chat['peer'] = peer
                self._enqueue(chat_id)
                return
        if _has_own_worker(chat_id):
            return
        try:
            _adopt_chat(chat_id, self.character_id, config['default_context'])
        except Exception:
            logging.exception('Разрозненный режим: не удалось настроить чат %s', chat_id)
            return
        state = AutoChatState(last_own_sent_at=time.monotonic())
        register_auto_chat(chat_id, state)
        auto_activity.reset(chat_id)
        auto_activity.record(chat_id, 'started', 'Разрозненный режим: чат взят под авто-режим.')
        events.publish('auto_mode', {'status': 'active'}, chat_id=chat_id)
        with self.lock:
            self.chats[chat_id] = {'state': state, 'name': peer['name'], 'peer': peer,
                                   'stop': threading.Event(), 'wake_at': None,
                                   'announced': False}
            self._enqueue(chat_id)

    def _enqueue(self, chat_id):
        if chat_id in self.active:
            self.requeue.add(chat_id)
        elif chat_id not in self.waiting:
            self.chats[chat_id]['wake_at'] = None
            self.waiting.append(chat_id)

    def _drop_blacklisted(self, config):
        with self.lock:
            targets = [chat_id for chat_id, chat in self.chats.items()
                       if not chat['stop'].is_set()
                       and is_blacklisted(config['blacklist'], chat['peer'])]
        for chat_id in targets:
            self.drop(chat_id, 'Собеседник в блеклисте: разрозненный режим здесь больше не отвечает.')

    def drop(self, chat_id, reason, exclude=False):
        """Останавливает один чат. True - его ход ещё завершается."""
        with self.lock:
            if exclude:
                self.excluded.add(chat_id)
            chat = self.chats.get(chat_id)
            if chat is None:
                return False
            chat['reason'] = reason
            chat['stop'].set()
            chat['state'].wake_event.set()
            if chat_id in self.waiting:
                self.waiting.remove(chat_id)
            self.requeue.discard(chat_id)
            busy = chat_id in self.active
            if not busy:
                self.chats.pop(chat_id)
        if not busy:
            _release(chat_id, chat, reason)
        self.wake.set()
        return busy

    def _wake_due(self):
        now = time.monotonic()
        with self.lock:
            for chat_id, chat in self.chats.items():
                if (chat['wake_at'] is not None and chat['wake_at'] <= now
                        and chat_id not in self.active and chat_id not in self.waiting):
                    chat['wake_at'] = None
                    self.waiting.append(chat_id)

    def _fill(self, config):
        limit = max(1, int(config.get('max_threads') or 1))
        with self.lock:
            while len(self.active) < limit and self.waiting:
                chat_id = self.waiting.popleft()
                chat = self.chats.get(chat_id)
                if chat is None or chat['stop'].is_set():
                    continue
                chat['announced'] = False
                thread = threading.Thread(target=self._session_main, args=(chat_id, chat),
                                          name=f'Scattered-{chat_id}', daemon=True)
                self.active[chat_id] = thread
                thread.start()
            for place, chat_id in enumerate(self.waiting, 1):
                chat = self.chats.get(chat_id)
                if chat and not chat['announced']:
                    chat['announced'] = True
                    auto_activity.record(chat_id, 'scattered_queue',
                                         f'Все потоки заняты. Жду в очереди, место {place}.')

    def _shutdown(self):
        global _run
        with self.lock:
            for chat in self.chats.values():
                chat['stop'].set()
                chat['state'].wake_event.set()
            threads = list(self.active.values())
        for thread in threads:
            thread.join()
        with self.lock:
            chats = list(self.chats.items())
            self.chats.clear()
            self.waiting.clear()
        for chat_id, chat in chats:
            _release(chat_id, chat, 'Разрозненный режим выключен.')
        with _lock:
            if _run is self:
                _run = None
        logging.info('Разрозненный режим остановлен.')
        publish_status()

    # --- ход в одном чате ------------------------------------------------

    def _session_main(self, chat_id, chat):
        wake_at = time.monotonic() + ERROR_RETRY_S
        try:
            wake_at = self._session(chat_id, chat)
        except Exception:
            logging.exception('Разрозненный режим: ошибка в чате %s', chat_id)
            auto_activity.record(chat_id, 'error', 'Ошибка авто-режима. Повтор через 30 секунд.',
                                 duration_s=ERROR_RETRY_S, level='error')
        finally:
            self._finish(chat_id, chat, wake_at)

    def _session(self, chat_id, chat):
        """Один ход обычного авто-режима. Возвращает срок следующей самостоятельной проверки."""
        from bot_logic import generate_auto_turn
        state, stop = chat['state'], chat['stop']
        progress = lambda phase, message, **details: auto_activity.record(
            chat_id, phase, message, **details)
        progress('scattered_queue', 'Поток свободен, проверяю сообщения.')
        while not stop.is_set():
            if state.away_until > time.monotonic():
                # Decision увёл персонажа из чата: поток не держим до его возвращения.
                return state.away_until if math.isfinite(state.away_until) else None
            settings = settings_manager.get_chat_settings(chat_id)
            character_id = settings.get('active_character_id')
            character = character_utils.get_character(character_id) if character_id else None
            if not character:
                progress('error', 'Персонаж чата не найден. Повтор через 30 секунд.',
                         duration_s=ERROR_RETRY_S, level='error')
                return time.monotonic() + ERROR_RETRY_S
            before = state.next_check_at
            decision, error = check_auto_chat(
                chat_id, settings, state, stop, progress, telegram_utils.run_in_telegram_loop,
                telegram_utils.get_formatted_history, telegram_utils.wait_for_chat_send_slot,
                now_fn=time.monotonic)
            if error == 'stopped':
                return None
            if error:
                progress('error', f'Не удалось проверить сообщения: {error}',
                         duration_s=ERROR_RETRY_S, level='error')
                return time.monotonic() + ERROR_RETRY_S
            if decision is None:
                # Отдаём поток, только когда история прочитана и отвечать не на что;
                # иначе это было ожидание интервала или новый отсчёт паузы.
                read = state.next_check_at not in (before, 0.0)
                answered = (state.latest_role != 'user'
                            or state.latest_marker == state.last_processed_marker)
                if read and answered and not state.pending_incoming():
                    return _next_wake(state, settings)
                continue
            state.begin_turn()
            try:
                outcome, _ = generate_auto_turn(
                    chat_id, settings, character_id, character, state, decision, stop, progress)
                state.complete_turn(decision, outcome, settings, now_fn=time.monotonic)
            finally:
                state.finish_turn()
            if outcome == 'obsolete':
                continue
            return None if outcome == 'stopped' else _next_wake(state, settings)
        return None

    def _finish(self, chat_id, chat, wake_at):
        with self.lock:
            self.active.pop(chat_id, None)
            requeue = chat_id in self.requeue or bool(chat['state'].pending_incoming())
            self.requeue.discard(chat_id)
            dropped = chat['stop'].is_set()
            if dropped:
                if not self.stop_event.is_set():
                    self.chats.pop(chat_id, None)
            elif requeue:
                self.waiting.append(chat_id)
            else:
                chat['wake_at'] = wake_at
        if dropped and not self.stop_event.is_set():
            _release(chat_id, chat, chat.get('reason', 'Разрозненный режим здесь больше не отвечает.'))
        self.wake.set()
