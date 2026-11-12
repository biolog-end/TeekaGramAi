"""Голосовые, отправленные ботом: ID сообщения → озвученный текст. Хранится без срока жизни."""

import threading
import time

import db


_lock = threading.RLock()


def remember(chat_id, message_id, text, **meta):
    entry = {'text': text, 'at': time.time(),
             **{k: v for k, v in meta.items() if v is not None}}
    with _lock:
        with db.transaction(db.private()) as conn:
            conn.execute(
                'INSERT INTO voice_message_map (chat_id, message_id, data) VALUES (?, ?, ?) '
                'ON CONFLICT(chat_id, message_id) DO UPDATE SET data = excluded.data',
                (int(chat_id), int(message_id),
                 __import__('json').dumps(entry, ensure_ascii=False)),
            )


def for_chat(chat_id):
    import json
    with _lock:
        rows = db.private().execute(
            'SELECT message_id, data FROM voice_message_map WHERE chat_id = ?',
            (int(chat_id),)).fetchall()
    result = {}
    for row in rows:
        try:
            result[str(row['message_id'])] = json.loads(row['data'])
        except (TypeError, ValueError):
            continue
    return result


def spoken_text(chat_id, message_id, entries=None):
    """Текст голосового бота или None, если сообщение не наше голосовое."""
    if entries is not None:
        entry = entries.get(str(message_id))
        return entry.get('text') if entry else None
    row = db.private().execute(
        'SELECT data FROM voice_message_map WHERE chat_id = ? AND message_id = ?',
        (int(chat_id), int(message_id))).fetchone()
    if row is None:
        return None
    import json
    try:
        return json.loads(row['data']).get('text')
    except (TypeError, ValueError):
        return None
