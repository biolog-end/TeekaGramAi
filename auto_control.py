"""Включение и выключение авто-режима чата.

Одна точка входа для кнопки на странице чата и для отложенных отправок:
выбор обычного, кластерного или разрозненного режима одинаков в обоих случаях.
Функции возвращают (error, payload) и не зависят от Flask.
"""

import logging
import threading

import app_state
import auto_activity
import events
import scattered_chatting
import settings_manager


def start(chat_id, write_requests=None):
    """Включает авто-режим так же, как кнопка. Возвращает (error, payload).

    write_requests - цели write_person(), с которых режим начнёт (ручная генерация).
    """
    from bot_logic import auto_mode_worker
    from cluster_chatting import branch_owner, cluster_mode_worker

    settings = settings_manager.get_chat_settings(chat_id)
    cluster_enabled = bool(settings.get('cluster_chatting_enabled'))
    scattered_config = scattered_chatting.load_config()
    scattered_enabled = bool(scattered_config.get('enabled')) and not cluster_enabled
    if cluster_enabled and chat_id >= 0:
        return 'Кластерный чатинг можно включить только в группе.', None
    if cluster_enabled and not settings.get('active_character_id'):
        return 'Сначала выберите персонажа для основной группы.', None
    if cluster_enabled and scattered_chatting.is_running():
        return 'Работает разрозненный режим. Сначала остановите его.', None
    if scattered_chatting.chat_status(chat_id):
        return 'Этим чатом уже управляет разрозненный режим.', None
    owner = branch_owner(chat_id)
    if owner is not None:
        return f'Эта личка сейчас - ветка авто-режима чата {owner}.', None

    if scattered_enabled:
        if scattered_chatting.is_running():
            return 'Разрозненный режим уже работает.', None
        error = scattered_chatting.start()
        if error:
            return error, None
        events.publish('auto_mode', {'status': 'active'}, chat_id=chat_id)
        return None, {'message': 'Разрозненный режим запущен.', 'auto_mode_status': 'active',
                      'scattered': scattered_chatting.status()}

    with app_state.auto_mode_lock:
        existing = app_state.auto_mode_workers.get(chat_id)
        if existing and existing['thread'] and existing['thread'].is_alive():
            return 'Авто-режим уже активен или останавливается.', None
        if cluster_enabled:
            other = [key for key, info in app_state.auto_mode_workers.items()
                     if key != chat_id and info.get('thread') and info['thread'].is_alive()]
            if other:
                return ('Кластерный режим управляет аккаунтом целиком. '
                        'Остановите другие авто-режимы.'), None
        elif any(info.get('cluster') and info.get('thread') and info['thread'].is_alive()
                 for info in app_state.auto_mode_workers.values()):
            return 'Кластерный режим уже управляет аккаунтом. Сначала остановите его.', None

        logging.info('Запуск потока авто-режима для чата %s...', chat_id)
        stop_event = threading.Event()
        thread = threading.Thread(
            target=cluster_mode_worker if cluster_enabled else auto_mode_worker,
            args=(chat_id, stop_event),
            name=f'AutoMode-{chat_id}',
            daemon=True,
        )
        app_state.auto_mode_workers[chat_id] = {
            'thread': thread,
            'stop_event': stop_event,
            'status': 'active',
            'cluster': cluster_enabled,
            'memory_window_anchor': None,
        }
        if write_requests:
            app_state.auto_mode_workers[chat_id]['write_requests'] = list(write_requests)
        auto_activity.reset(chat_id)
        auto_activity.record(chat_id, 'started',
                             'Кластерный режим включён. Слежу за группой и личками участников.'
                             if cluster_enabled else
                             'Авто-режим включён. Ожидаю сообщения собеседника.')
        thread.start()

    events.publish('auto_mode', {'status': 'active'}, chat_id=chat_id)
    return None, {'message': 'Авто-режим запущен.', 'auto_mode_status': 'active'}


def stop(chat_id):
    """Выключает авто-режим так же, как кнопка. Возвращает payload."""
    # Кнопка на странице чата останавливает всю сессию разрозненного режима,
    # а не отдельный чат; исключать один чат по отдельности пока незачем.
    if scattered_chatting.is_running():
        scattered_chatting.stop()
        return {'message': 'Разрозненный режим останавливается.',
                'auto_mode_status': 'stopping', 'scattered': scattered_chatting.status()}

    with app_state.auto_mode_lock:
        worker_info = app_state.auto_mode_workers.get(chat_id)

        if worker_info and worker_info['thread'] and worker_info['thread'].is_alive() \
                and worker_info['status'] == 'active':
            logging.info('Отправка сигнала остановки потоку авто-режима для чата %s...', chat_id)
            worker_info['stop_event'].set()
            from auto_chat_cycle import notify_chat
            notify_chat(chat_id)
            worker_info['status'] = 'stopping'
            status, message = 'stopping', 'Авто-режим останавливается...'
        elif worker_info and worker_info['status'] == 'stopping':
            status, message = 'stopping', 'Авто-режим уже останавливается.'
        else:
            if chat_id in app_state.auto_mode_workers:
                del app_state.auto_mode_workers[chat_id]
            status, message = 'inactive', 'Авто-режим не был активен.'

    events.publish('auto_mode', {'status': status}, chat_id=chat_id)
    return {'message': message, 'auto_mode_status': status}


def worker_active(chat_id):
    """Работает ли у чата собственный поток авто-режима (обычный или кластер)."""
    with app_state.auto_mode_lock:
        info = app_state.auto_mode_workers.get(chat_id)
        return bool(info and info.get('status') == 'active'
                    and info.get('thread') and info['thread'].is_alive())
