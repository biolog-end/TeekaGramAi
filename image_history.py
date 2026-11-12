"""Временная связь отправленных картинок с ID сообщений, отдельно для каждого чата.

Старая схема хранила per-chat {msg_id: {codename, description, at, ttl_hours, photo_id}}.
В SQLite живёт только {chat_id, message_id, codename, at}: описание тянется из images,
photo_id нигде не читается, ttl задаётся на лету при чтении/очистке.
"""

import threading
import time

import db
import image_store


_lock = threading.RLock()
_DEFAULT_TTL_H = 168


def _prune(settings_for_chat=None):
    """Удаляет просроченные записи. True, если что-то удалилось."""
    now = time.time()
    with db.transaction(db.private()) as conn:
        rows = conn.execute(
            'SELECT chat_id, message_id, codename, at FROM image_message_map'
        ).fetchall()
        removed = 0
        for row in rows:
            cid = int(row['chat_id'])
            settings = settings_for_chat(cid) if settings_for_chat else None
            ttl = (max(0, float(settings.get('image_history_ttl_hours', _DEFAULT_TTL_H)))
                   if settings else _DEFAULT_TTL_H)
            if now >= float(row['at']) + ttl * 3600:
                conn.execute(
                    'DELETE FROM image_message_map WHERE chat_id = ? AND message_id = ?',
                    (cid, int(row['message_id'])))
                removed += 1
        return removed > 0


def cleanup(settings_for_chat=None):
    """Удаляет просроченные записи; фоновый вызов раз в минуту, без запросов к Telegram."""
    with _lock:
        _prune(settings_for_chat)


def remember(chat_id, sent_messages, images, ttl_hours=_DEFAULT_TTL_H):
    """Порядок отправленных сообщений соответствует порядку картинок альбома."""
    if ttl_hours <= 0:
        return
    now = time.time()
    with _lock:
        _prune()
        with db.transaction(db.private()) as conn:
            for message, image in zip(sent_messages, images):
                if not message:
                    continue
                conn.execute(
                    'INSERT INTO image_message_map (chat_id, message_id, codename, at) '
                    'VALUES (?, ?, ?, ?) ON CONFLICT(chat_id, message_id) '
                    'DO UPDATE SET codename = excluded.codename, at = excluded.at',
                    (int(chat_id), int(message.id), str(image['codename']), now))


def for_chat(chat_id, ttl_hours=_DEFAULT_TTL_H):
    """{message_id: {codename, description, at}} для чата, с очисткой по ttl на лету."""
    with _lock:
        _prune(lambda cid: {'image_history_ttl_hours': ttl_hours} if cid == int(chat_id) else {})
        rows = db.private().execute(
            'SELECT message_id, codename, at FROM image_message_map WHERE chat_id = ?',
            (int(chat_id),)).fetchall()
    descriptions = {img['codename']: img.get('description', '') for img in image_store.list_images()}
    result = {}
    for row in rows:
        codename = row['codename']
        result[str(row['message_id'])] = {
            'codename': codename,
            'description': descriptions.get(codename, ''),
            'at': float(row['at']),
        }
    return result
