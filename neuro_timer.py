"""Нейро-таймер: модель ставит время отправки в `[YYYY-MM-DD HH:MM:SS]` в начале
ответа, и авто-режим ждёт до этого времени, прежде чем печатать.

Двухфазное ожидание:
- Офлайн (`neuro_timer_offline_limit_s`): бот не читает чат. Входящее, пришедшее
  в этом окне, обрабатывается в конце: ход отменяется и генерируется заново.
- Слушаю: оставшееся время до цели. Первое входящее прерывает ожидание и
  отменяет ход. Если лимит ≥ интервалу ожидания, этой фазы нет.

Время в прошлом или некорректное - идём как обычно, без паузы. Сам таймстамп в
тексте уже вырезается `reply_protocol.sanitize_outgoing_text`, трогать не надо.
"""

from datetime import datetime
import logging
import re
import time


TIMESTAMP_RE = re.compile(r'\[(\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2}(?::\d{2})?)\]')


def parse_target_time(text):
    """datetime первого `[YYYY-MM-DD HH:MM[:SS]]` в тексте, либо None."""
    if not text:
        return None
    match = TIMESTAMP_RE.search(text)
    if not match:
        return None
    date_part, time_part = match.group(1), match.group(2)
    fmt = '%Y-%m-%d %H:%M:%S' if len(time_part) == 8 else '%Y-%m-%d %H:%M'
    try:
        return datetime.strptime(f'{date_part} {time_part}', fmt)
    except ValueError:
        return None


def wait_for_target(state, stop_event, target_dt, settings, progress,
                    now_fn=None, sleep_fn=None, wait_event_fn=None):
    """Ждёт до назначенного времени по двухфазной логике.

    Возвращает:
        'send' - настало время, отправляем;
        'obsolete' - пришло входящее, ход отменяется, нужна перегенерация;
        'stopped' - авто-режим выключен, уходим наружу.
    """
    now_fn = now_fn or datetime.now
    # По умолчанию прерываемся через stop_event, чтобы выключение авто-режима
    # не ждало до цели.
    sleep_fn = sleep_fn or stop_event.wait
    # Фазу «слушаю» будим одновременно и остановкой, и force_check.
    wait_event_fn = wait_event_fn or _default_wait_event

    offline_limit = max(0.0, float(settings.get('neuro_timer_offline_limit_s', 0) or 0))
    total_s = (target_dt - now_fn()).total_seconds()
    if total_s <= 0:
        return 'send'

    offline_s = min(offline_limit, total_s)
    if offline_s > 0:
        logging.info(
            f"Нейро-таймер: офлайн на {offline_s:.1f} с до {target_dt:%Y-%m-%d %H:%M:%S}.")
        progress('neuro_timer_offline',
                 f'Нейро-таймер: офлайн до {target_dt:%H:%M}.',
                 duration_s=offline_s)
        if sleep_fn(offline_s):
            return 'stopped'
        if state.pending_incoming():
            logging.info('Нейро-таймер: за время офлайна пришло сообщение. Отмена хода.')
            progress('neuro_timer_cancel',
                     'За время офлайна пришло сообщение. Генерирую заново.')
            state.force_check()
            return 'obsolete'

    remaining_s = (target_dt - now_fn()).total_seconds()
    if remaining_s <= 0:
        return 'send'

    logging.info(f'Нейро-таймер: слушаю чат ещё {remaining_s:.1f} с до цели.')
    progress('neuro_timer_listen',
             f'Нейро-таймер: слушаю чат до {target_dt:%H:%M}.',
             duration_s=remaining_s)
    woken = wait_event_fn(state, stop_event, remaining_s)
    if stop_event.is_set():
        return 'stopped'
    if woken or state.pending_incoming():
        logging.info('Нейро-таймер: во время ожидания пришло сообщение. Отмена хода.')
        progress('neuro_timer_cancel', 'Пришло сообщение, генерирую ответ заново.')
        state.force_check()
        return 'obsolete'
    return 'send'


def _default_wait_event(state, stop_event, timeout_s):
    """Возвращает True, если ход надо отменить (входящее или остановка)."""
    # wake_event поднимается и force_check(), и note_incoming() - любое событие
    # в чате разбудит ожидание. Чистим перед ждением, чтобы старый сигнал не
    # обрезал фазу сразу.
    state.wake_event.clear()
    deadline = time.monotonic() + max(0.0, timeout_s)
    while not stop_event.is_set():
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        if state.wake_event.wait(min(remaining, 1.0)):
            return True
    return False
