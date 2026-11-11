"""Голосовые, отправленные ботом: ID сообщения → озвученный текст. Хранится без срока жизни."""
import json
import logging
import os
import threading
import time

from instance_paths import private_path

FILE = private_path('voice_message_map.json')
_lock = threading.RLock()


def _load():
    try:
        with open(FILE, encoding='utf-8') as stream:
            data = json.load(stream)
        return data if isinstance(data, dict) else {}
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        logging.warning('Не удалось прочитать тексты отправленных голосовых.')
        return {}


def _save(data):
    os.makedirs(os.path.dirname(FILE), exist_ok=True)
    temp = FILE + '.tmp'
    with open(temp, 'w', encoding='utf-8') as stream:
        json.dump(data, stream, ensure_ascii=False)
    os.replace(temp, FILE)


def remember(chat_id, message_id, text, **meta):
    with _lock:
        data = _load()
        data.setdefault(str(chat_id), {})[str(message_id)] = {
            'text': text, 'at': time.time(), **{k: v for k, v in meta.items() if v is not None}}
        _save(data)


def for_chat(chat_id):
    with _lock:
        return dict(_load().get(str(chat_id), {}))


def spoken_text(chat_id, message_id, entries=None):
    """Текст голосового бота или None, если сообщение не наше голосовое."""
    entry = (entries if entries is not None else for_chat(chat_id)).get(str(message_id))
    return entry.get('text') if entry else None
