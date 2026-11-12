"""Отложенные отправки: сообщение по заданию в назначенное время.

В срок персонаж пишет сообщение по своим обычным настройкам и бонусному
заданию из модалки. Если включён авто-режим, после этого он запускается так
же, как кнопкой (обычный, кластерный или разрозненный). Если задан уход,
в его время персонаж дописывает текущий ответ, прощается с заданием ухода,
и авто-режим выключается.

Если у чата уже работает авто-режим, сообщение и прощание идут разовым ходом
в его цикле (bot_logic.queue_special_turn), иначе - отдельным ходом с теми же
генерацией и отправкой (bot_logic.run_special_turn).

Статусы задачи:
    pending -> sending -> done | failed
    pending -> sending -> auto (ждёт ухода) -> leaving -> done
    pending -> cancelled | missed
    auto -> leaving -> done   (задача «только уход» для уже включённого авто-режима)
"""

import logging
import threading
import time
import uuid

import json

import auto_control
import db
import events
import scattered_chatting

# Задача, просроченная сильнее этого (приложение было выключено или Telegram
# не подключён), не отправляется: сообщение не к месту спустя часы.
MISSED_AFTER_S = 10 * 60
# Время в прошлом, которое ещё принимается при создании (часы браузера).
PAST_TOLERANCE_S = 60
MAX_PROMPT_LENGTH = 4000
KEEP_FINISHED_S = 7 * 24 * 3600
TICK_S = 1.0

ACTIVE_STATUSES = ('pending', 'sending', 'auto', 'leaving')
RUNNING_STATUSES = ('sending', 'leaving')

DEFAULT_LEAVE_PROMPT = ('Тебе нужно уйти из переписки, потому что ты хочешь спать. '
                        'Попрощайся со всеми.')

_lock = threading.RLock()
_running = set()
_thread = None
_stop = threading.Event()


def _load():
    rows = db.private().execute(
        'SELECT data FROM scheduled_tasks ORDER BY created_at').fetchall()
    tasks = []
    for row in rows:
        try:
            task = json.loads(row['data'])
        except (TypeError, ValueError):
            continue
        if isinstance(task, dict) and task.get('id'):
            tasks.append(task)
    return tasks


def _due_at(task):
    """Для индекса (status, due_at): run_at для pending/sending, leave_at для auto/leaving."""
    status = task.get('status')
    if status in ('auto', 'leaving'):
        return float(task.get('leave_at') or 0) or None
    return float(task.get('run_at') or 0) or None


def _upsert(task):
    """Пишет одну задачу; поля status/due_at/chat_id дублируются в колонки для фильтров."""
    with db.transaction(db.private()) as conn:
        conn.execute(
            'INSERT INTO scheduled_tasks (id, chat_id, kind, status, due_at, data, created_at) '
            'VALUES (?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET '
            'chat_id = excluded.chat_id, kind = excluded.kind, status = excluded.status, '
            'due_at = excluded.due_at, data = excluded.data',
            (str(task['id']), int(task.get('chat_id') or 0),
             str(task.get('kind') or 'send'), str(task.get('status') or 'pending'),
             _due_at(task), json.dumps(task, ensure_ascii=False),
             float(task.get('created_at') or time.time())),
        )


def _delete_row(task_id):
    with db.transaction(db.private()) as conn:
        conn.execute('DELETE FROM scheduled_tasks WHERE id = ?', (str(task_id),))


def _publish(task, removed=False):
    events.publish('scheduled', {'task': task, 'removed': removed},
                   chat_id=task.get('chat_id'))


def _update(task_id, **fields):
    """Меняет поля задачи и сообщает вкладкам. Возвращает новую копию или None."""
    with _lock, db.transaction(db.private()) as conn:
        row = conn.execute('SELECT data FROM scheduled_tasks WHERE id = ?',
                           (str(task_id),)).fetchone()
        if row is None:
            return None
        try:
            task = json.loads(row['data'])
        except (TypeError, ValueError):
            return None
        task.update(fields, updated_at=time.time())
        conn.execute(
            'UPDATE scheduled_tasks SET status = ?, due_at = ?, data = ? WHERE id = ?',
            (str(task.get('status') or 'pending'), _due_at(task),
             json.dumps(task, ensure_ascii=False), str(task_id)),
        )
        task = dict(task)
    _publish(task)
    return task


def _clock(value):
    return time.strftime('%H:%M', time.localtime(value))


# ---------------------------------------------------------------------------
# Задания для модели
# ---------------------------------------------------------------------------

def send_instruction(prompt):
    prompt = ' '.join(str(prompt or '').split())
    if not prompt:
        return ('Пришло время написать в этот чат: ты заранее решил написать сюда именно '
                'сейчас. Напиши что-нибудь уместное по ситуации, в своём стиле, и не '
                'упоминай, что сообщение было запланировано.')
    return ('Пришло время отложенного сообщения: ты заранее решил написать в этот чат '
            f'именно сейчас. Задание: {prompt} Напиши сообщение естественно, в своём '
            'стиле, будто сам решил написать, и не упоминай, что оно было запланировано.')


def leave_instruction(prompt):
    prompt = ' '.join(str(prompt or '').split())
    return (f'Тебе пора уйти из переписки. {prompt + " " if prompt else ""}Напиши одно последнее сообщение '
            'перед уходом, в своём стиле. После него ты перестанешь отвечать.')


# ---------------------------------------------------------------------------
# Публичные операции
# ---------------------------------------------------------------------------

def list_tasks(chat_id):
    tasks = [task for task in _load() if task.get('chat_id') == chat_id]
    active = sorted((task for task in tasks if task.get('status') in ACTIVE_STATUSES),
                    key=lambda task: task.get('run_at') or 0)
    finished = sorted((task for task in tasks if task.get('status') not in ACTIVE_STATUSES),
                      key=lambda task: task.get('updated_at') or 0, reverse=True)
    return active + finished[:20]


def _number(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number == number else None


def _flag(value):
    if isinstance(value, str):
        return value.strip().lower() in ('1', 'true', 'on', 'yes')
    return bool(value)


def create(chat_id, data, now=None):
    """Создаёт задачу из данных модалки. Возвращает (error, task)."""
    now = time.time() if now is None else now
    data = data or {}
    if data.get('kind') == 'leave':
        return _create_leave(chat_id, data, now)
    run_at = _number(data.get('run_at'))
    if run_at is None:
        return 'Укажите время отправки.', None
    if run_at < now - PAST_TOLERANCE_S:
        return 'Время отправки уже прошло.', None
    prompt = str(data.get('prompt') or '').strip()
    leave_prompt = str(data.get('leave_prompt') or '').strip()
    if len(prompt) > MAX_PROMPT_LENGTH or len(leave_prompt) > MAX_PROMPT_LENGTH:
        return f'Задание длиннее {MAX_PROMPT_LENGTH} символов.', None
    start_auto = _flag(data.get('start_auto'))
    leave_enabled = start_auto and _flag(data.get('leave_enabled'))
    leave_at = _number(data.get('leave_at')) if leave_enabled else None
    if leave_enabled:
        if leave_at is None:
            return 'Укажите время ухода.', None
        if leave_at <= run_at:
            return 'Время ухода должно быть позже времени отправки.', None

    error = _character_error(chat_id)
    if error:
        return error, None
    return None, _store({
        'id': uuid.uuid4().hex,
        'chat_id': chat_id,
        'kind': 'send',
        'run_at': run_at,
        'prompt': prompt,
        'start_auto': start_auto,
        'leave_enabled': leave_enabled,
        'leave_at': leave_at,
        'leave_prompt': leave_prompt if leave_enabled else '',
        'status': 'pending',
        'note': '',
        'created_at': now,
        'updated_at': now,
    }, now)


def _create_leave(chat_id, data, now):
    """Только уход: авто-режим уже включён вручную, в срок персонаж прощается.

    Задача сразу получает статус auto - дальше её ведёт та же ветка tick(),
    что и уход после отложенного сообщения.
    """
    leave_at = _number(data.get('leave_at'))
    if leave_at is None:
        return 'Укажите время ухода.', None
    if leave_at < now - PAST_TOLERANCE_S:
        return 'Время ухода уже прошло.', None
    leave_at = max(leave_at, now)
    leave_prompt = str(data.get('leave_prompt') or '').strip()
    if len(leave_prompt) > MAX_PROMPT_LENGTH:
        return f'Задание длиннее {MAX_PROMPT_LENGTH} символов.', None
    if not _auto_running(chat_id):
        return 'Авто-режим в этом чате не включён - уходить неоткуда.', None
    error = _character_error(chat_id)
    if error:
        return error, None
    note = 'Уход сейчас.' if leave_at - now < 60 else f'Уход в {_clock(leave_at)}.'
    return None, _store({
        'id': uuid.uuid4().hex,
        'chat_id': chat_id,
        'kind': 'leave',
        'run_at': leave_at,
        'prompt': '',
        'start_auto': False,
        'leave_enabled': True,
        'leave_at': leave_at,
        'leave_prompt': leave_prompt,
        'status': 'auto',
        'note': note,
        'created_at': now,
        'updated_at': now,
    }, now)


def _character_error(chat_id):
    import character_utils
    import settings_manager
    settings = settings_manager.get_chat_settings(chat_id)
    character_id = settings.get('active_character_id')
    if not character_id or not character_utils.get_character(character_id):
        return 'Сначала выберите персонажа для этого чата.'
    return None


def _store(task, now):
    """Сохраняет новую задачу, заодно выбрасывая давно завершённые."""
    with _lock:
        _upsert(task)
        # Чистим старьё: завершённые задачи старше KEEP_FINISHED_S.
        cutoff = now - KEEP_FINISHED_S
        with db.transaction(db.private()) as conn:
            for row in conn.execute(
                    'SELECT id, data FROM scheduled_tasks WHERE status NOT IN '
                    "('pending','sending','auto','leaving')").fetchall():
                try:
                    old = json.loads(row['data'])
                except (TypeError, ValueError):
                    continue
                if float(old.get('updated_at') or 0) < cutoff:
                    conn.execute('DELETE FROM scheduled_tasks WHERE id = ?', (row['id'],))
    _publish(task)
    return dict(task)


def cancel(chat_id, task_id):
    """Отменяет отправку или запланированный уход. Возвращает (error, task)."""
    with _lock:
        task = next((item for item in _load()
                     if item['id'] == task_id and item.get('chat_id') == chat_id), None)
        if task is None:
            return 'Задача не найдена.', None
        status = task.get('status')
        if status in RUNNING_STATUSES or task_id in _running:
            return 'Задача уже выполняется, отменить её нельзя.', None
        if status == 'pending':
            return None, _update(task_id, status='cancelled', note='Отменено.')
        if status == 'auto':
            return None, _update(task_id, status='done',
                                 note='Уход отменён, авто-режим продолжает работать.')
        return 'Задача уже завершена.', None


def delete(chat_id, task_id):
    """Удаляет задачу из списка; ожидающая задача при этом отменяется."""
    with _lock:
        task = next((item for item in _load()
                     if item['id'] == task_id and item.get('chat_id') == chat_id), None)
        if task is None:
            return 'Задача не найдена.', None
        if task.get('status') in RUNNING_STATUSES or task_id in _running:
            return 'Задача выполняется, удалить её можно после завершения.', None
        _delete_row(task_id)
    _publish(task, removed=True)
    return None, task


# ---------------------------------------------------------------------------
# Выполнение
# ---------------------------------------------------------------------------

OUTCOME_NOTES = {
    'failed': 'не удалось сгенерировать или отправить сообщение',
    'forbidden': 'аккаунт не может писать в этот чат',
    'stopped': 'приложение останавливается',
    'not_run': 'авто-режим выключился раньше',
}


def _auto_running(chat_id):
    return auto_control.worker_active(chat_id) or scattered_chatting.is_running()


def _queued_turn(chat_id, kind, instruction):
    """Разовый ход в работающем авто-режиме. None - режим не работает."""
    import bot_logic
    done = threading.Event()
    result = {}

    def on_done(outcome):
        result['outcome'] = outcome
        done.set()

    if not bot_logic.queue_special_turn(chat_id, kind, instruction, on_done):
        return None
    # Авто-режим всегда сообщает итог: после хода или при своём завершении.
    done.wait()
    return result.get('outcome', 'failed')


def _execute_send(task):
    import bot_logic
    task_id, chat_id = task['id'], task['chat_id']
    _update(task_id, status='sending', note='Персонаж пишет отложенное сообщение.')
    instruction = send_instruction(task.get('prompt'))
    outcome = _queued_turn(chat_id, 'scheduled', instruction)
    if outcome in (None, 'not_run'):
        outcome = bot_logic.run_special_turn(chat_id, 'scheduled', instruction,
                                             stop_event=_stop)
    if outcome != 'sent':
        reason = OUTCOME_NOTES.get(outcome, outcome)
        note = f'Сообщение не отправлено: {reason}.'
        if task.get('start_auto'):
            note += ' Авто-режим не включался.'
        _update(task_id, status='failed', note=note)
        return

    if not task.get('start_auto'):
        _update(task_id, status='done', note='Сообщение отправлено.')
        return
    if _auto_running(chat_id):
        note = 'Сообщение отправлено, авто-режим уже работал.'
    else:
        error, _payload = auto_control.start(chat_id)
        if error:
            _update(task_id, status='done',
                    note=f'Сообщение отправлено, но авто-режим не включился: {error}')
            return
        note = 'Сообщение отправлено, авто-режим включён.'
    if task.get('leave_enabled'):
        _update(task_id, status='auto', note=f'{note} Уход в {_clock(task["leave_at"])}.')
    else:
        _update(task_id, status='done', note=note)


def _execute_leave(task):
    import bot_logic
    task_id, chat_id = task['id'], task['chat_id']
    instruction = leave_instruction(task.get('leave_prompt'))
    if auto_control.worker_active(chat_id):
        _update(task_id, status='leaving',
                note='Жду, пока персонаж допишет текущий ответ, затем прощание.')
        outcome = _queued_turn(chat_id, 'leave', instruction)
        if outcome == 'sent':
            note = 'Персонаж попрощался, авто-режим выключен.'
        elif outcome in (None, 'not_run'):
            note = 'Авто-режим выключился раньше времени ухода, прощание не понадобилось.'
        else:
            note = (f'Прощание не отправлено ({OUTCOME_NOTES.get(outcome, outcome)}), '
                    'авто-режим выключен.')
        _update(task_id, status='done', note=note)
        return
    if scattered_chatting.is_running():
        # У разрозненного режима нет общего цикла для разовых ходов: прощаемся
        # отдельным ходом и выключаем режим так же, как кнопкой.
        _update(task_id, status='leaving', note='Прощаюсь и выключаю разрозненный режим.')
        outcome = bot_logic.run_special_turn(chat_id, 'leave', instruction, stop_event=_stop)
        auto_control.stop(chat_id)
        if outcome == 'sent':
            note = 'Персонаж попрощался, разрозненный режим выключен.'
        else:
            note = (f'Прощание не отправлено ({OUTCOME_NOTES.get(outcome, outcome)}), '
                    'разрозненный режим выключен.')
        _update(task_id, status='done', note=note)
        return
    _update(task_id, status='done',
            note='Авто-режим выключен раньше времени ухода, прощание не понадобилось.')


def _launch(task, function):
    with _lock:
        if task['id'] in _running:
            return False
        _running.add(task['id'])

    def run():
        try:
            function(task)
        except Exception as exc:
            logging.exception('Ошибка отложенной отправки %s', task['id'])
            _update(task['id'], status='failed', note=f'Ошибка: {exc}')
        finally:
            with _lock:
                _running.discard(task['id'])

    threading.Thread(target=run, name=f'Scheduled-{task["id"][:8]}', daemon=True).start()
    return True


def _telegram_ready():
    import telegram_utils
    client = telegram_utils.client
    return bool(client and client.is_connected())


def tick(now=None, ready_fn=None):
    """Один проход планировщика: запускает задачи, у которых наступил срок."""
    now = time.time() if now is None else now
    ready = (ready_fn or _telegram_ready)()
    for task in _load():
        status = task.get('status')
        with _lock:
            busy = task['id'] in _running
        if busy:
            continue
        if status == 'pending' and (task.get('run_at') or 0) <= now:
            if now - task['run_at'] > MISSED_AFTER_S:
                _update(task['id'], status='missed',
                        note='Время отправки прошло, пока приложение было выключено '
                             'или Telegram не был подключён.')
            elif ready:
                _launch(task, _execute_send)
        elif status == 'auto':
            if not _auto_running(task['chat_id']):
                _update(task['id'], status='done',
                        note='Авто-режим выключен раньше времени ухода, '
                             'прощание не понадобилось.')
            elif ready and (task.get('leave_at') or 0) <= now:
                _launch(task, _execute_leave)


def recover():
    """После перезапуска: прерванные задачи не продолжаются вслепую."""
    for task in _load():
        if task.get('status') == 'sending':
            _update(task['id'], status='failed',
                    note='Отправка прервана перезапуском приложения.')
        elif task.get('status') == 'leaving':
            _update(task['id'], status='done',
                    note='Прервано перезапуском; авто-режим выключился вместе с приложением.')


def _loop():
    while not _stop.is_set():
        try:
            tick()
        except Exception:
            logging.exception('Ошибка планировщика отложенных отправок')
        _stop.wait(TICK_S)


def start():
    """Запускает поток планировщика один раз за процесс."""
    global _thread
    with _lock:
        if _thread and _thread.is_alive():
            return
        try:
            recover()
        except Exception:
            logging.exception('Не удалось восстановить отложенные отправки')
        _thread = threading.Thread(target=_loop, name='ScheduledSends', daemon=True)
        _thread.start()
    logging.info('Планировщик отложенных отправок запущен.')
