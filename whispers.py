"""Одноразовый «шёпот» нейросети для следующего ответа в чате.

Хранится в памяти процесса по chat_id: пользователь вводит подсказку в модалке «Отложить → Прошептать»,
на следующем ответе она попадает в системный промпт отдельным блоком «Что я хочу сейчас сделать:»
сразу после памяти персонажа, а после успешной отправки/генерации автоматически сбрасывается.
"""

import logging
import threading
import time

import events

_lock = threading.Lock()
_whispers: dict[int, dict] = {}
_seq = 0


def get_whisper(chat_id: int) -> dict | None:
    """Текущий ожидающий шёпот для чата (копия словаря) или None."""
    with _lock:
        item = _whispers.get(int(chat_id))
        return dict(item) if item is not None else None


def set_whisper(chat_id: int, text: str) -> dict | None:
    """Сохраняет шёпот для следующего ответа; пустой текст очищает его."""
    global _seq
    cid = int(chat_id)
    cleaned = (text or '').strip()
    if not cleaned:
        clear_whisper(cid)
        return None
    with _lock:
        _seq += 1
        item = {
            'id': _seq,
            'chat_id': cid,
            'text': cleaned,
            'created_at': time.time(),
        }
        _whispers[cid] = item
        payload = dict(item)
    logging.info(f"Шёпот задан для чата {cid} (id={payload['id']}): {cleaned[:160]!r}")
    events.publish('whisper', {'chat_id': cid, 'whisper': payload}, chat_id=cid)
    return payload


def clear_whisper(chat_id: int, expected_id: int | None = None) -> bool:
    """Сбрасывает шёпот. Если задан expected_id, удаляет только совпавшую версию."""
    cid = int(chat_id)
    with _lock:
        current = _whispers.get(cid)
        if current is None:
            return False
        if expected_id is not None and current.get('id') != expected_id:
            return False
        _whispers.pop(cid, None)
    logging.info(f"Шёпот сброшен для чата {cid} (id={current.get('id')}).")
    events.publish('whisper', {'chat_id': cid, 'whisper': None}, chat_id=cid)
    return True
