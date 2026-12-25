"""SQLite storage: shared across instances + private per instance.

Два файла базы данных заменяют 15 JSON-файлов и shared_storage.py:

- data/teeka_shared.db - общие между инстансами (characters, stickers, images,
  accounts, instances, kv_shared).
- data/teeka.db (main) или data/instances/<id>/teeka.db (managed) - приватные
  данные инстанса (chat_settings, scheduled_tasks, cluster_memory, per-message
  логи, kv_private).

WAL + busy_timeout обрабатывает параллельный доступ из потоков (Flask + Telethon
loop + авто-режимы) и между процессами (несколько инстансов, зашедших в общий
teeka_shared.db). Миграция из JSON идёт один раз при старте: ensure_schema()
создаёт таблицы, migrate_from_json() заливает данные и переименовывает файлы в
.json.bak - как страховку, если я где-то ошибся.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterable, Optional

import instance_paths as paths


SHARED_PATH = str(paths.ROOT / 'data' / 'teeka_shared.db')
PRIVATE_PATH = paths.private_path('teeka.db')


_lock = threading.Lock()
_shared_conn: Optional[sqlite3.Connection] = None
_private_conn: Optional[sqlite3.Connection] = None


def _open(path: str) -> sqlite3.Connection:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(
        path,
        timeout=10,
        isolation_level=None,
        check_same_thread=False,
    )
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA journal_mode = WAL')
    conn.execute('PRAGMA synchronous = NORMAL')
    conn.execute('PRAGMA foreign_keys = ON')
    conn.execute('PRAGMA busy_timeout = 5000')
    return conn


def shared() -> sqlite3.Connection:
    global _shared_conn
    if _shared_conn is None:
        with _lock:
            if _shared_conn is None:
                _shared_conn = _open(SHARED_PATH)
    return _shared_conn


def private() -> sqlite3.Connection:
    global _private_conn
    if _private_conn is None:
        with _lock:
            if _private_conn is None:
                _private_conn = _open(PRIVATE_PATH)
    return _private_conn


@contextmanager
def transaction(conn: sqlite3.Connection):
    """Группа запросов одной транзакцией - атомарно и быстрее, чем autocommit."""
    conn.execute('BEGIN IMMEDIATE')
    try:
        yield conn
        conn.execute('COMMIT')
    except Exception:
        conn.execute('ROLLBACK')
        raise


# ---------------------------------------------------------------------------
# KV helpers - для таблиц вида (key TEXT PK, data TEXT) с JSON-блоком
# ---------------------------------------------------------------------------

def kv_get(conn: sqlite3.Connection, table: str, key: str, default: Any = None) -> Any:
    row = conn.execute(f'SELECT data FROM {table} WHERE key = ?', (str(key),)).fetchone()
    if row is None:
        return default
    try:
        return json.loads(row['data'])
    except (TypeError, ValueError):
        return default


def kv_set(conn: sqlite3.Connection, table: str, key: str, value: Any) -> None:
    conn.execute(
        f'INSERT INTO {table} (key, data) VALUES (?, ?) '
        f'ON CONFLICT(key) DO UPDATE SET data = excluded.data',
        (str(key), json.dumps(value, ensure_ascii=False)),
    )


def kv_delete(conn: sqlite3.Connection, table: str, key: str) -> bool:
    cur = conn.execute(f'DELETE FROM {table} WHERE key = ?', (str(key),))
    return cur.rowcount > 0


def kv_all(conn: sqlite3.Connection, table: str) -> dict:
    """{key: decoded_value} для всей таблицы."""
    result = {}
    for row in conn.execute(f'SELECT key, data FROM {table}'):
        try:
            result[row['key']] = json.loads(row['data'])
        except (TypeError, ValueError):
            continue
    return result


# ---------------------------------------------------------------------------
# Схема
# ---------------------------------------------------------------------------

_SHARED_DDL = [
    # Простые KV (global_settings, sticker_ai_settings и прочие singleton'ы)
    """CREATE TABLE IF NOT EXISTS kv_shared (
        key TEXT PRIMARY KEY,
        data TEXT NOT NULL
    )""",
    # Персонажи: прямо JSON-блоб - структура слишком вложенная, чтобы
    # её расписывать по колонкам, а менять запись атомарно и так удобно.
    """CREATE TABLE IF NOT EXISTS characters (
        id TEXT PRIMARY KEY,
        data TEXT NOT NULL,
        updated_at REAL NOT NULL
    )""",
    # Стикеры v2: разделены на наборы и сами стикеры, чтобы фильтры по
    # карантину и подсчёт использований работали без загрузки всей базы.
    """CREATE TABLE IF NOT EXISTS sticker_sets (
        codename TEXT PRIMARY KEY,
        enabled INTEGER NOT NULL DEFAULT 1,
        description TEXT NOT NULL DEFAULT ''
    )""",
    """CREATE TABLE IF NOT EXISTS stickers (
        id INTEGER PRIMARY KEY,
        set_codename TEXT NOT NULL,
        access_hash INTEGER,
        set_id INTEGER,
        set_access_hash INTEGER,
        set_title TEXT NOT NULL DEFAULT '',
        set_short_name TEXT NOT NULL DEFAULT '',
        emoji TEXT NOT NULL DEFAULT '',
        quarantined INTEGER NOT NULL DEFAULT 0,
        reviewed INTEGER NOT NULL DEFAULT 0,
        use_count INTEGER NOT NULL DEFAULT 0,
        last_used_ts REAL NOT NULL DEFAULT 0,
        FOREIGN KEY (set_codename) REFERENCES sticker_sets(codename) ON DELETE CASCADE
    )""",
    "CREATE INDEX IF NOT EXISTS idx_stickers_set ON stickers(set_codename)",
    "CREATE INDEX IF NOT EXISTS idx_stickers_q ON stickers(quarantined)",
    # Картинки whitelist'а персонажей.
    """CREATE TABLE IF NOT EXISTS images (
        codename TEXT PRIMARY KEY,
        description TEXT NOT NULL DEFAULT '',
        filename TEXT NOT NULL DEFAULT ''
    )""",
    # Телеграм-аккаунты (name -> session file).
    """CREATE TABLE IF NOT EXISTS accounts (
        name TEXT PRIMARY KEY,
        session TEXT NOT NULL
    )""",
    # Реестр инстансов - целиком JSON-блоб, потому что его ковыряет
    # только instance_manager и у него уже свой API.
    """CREATE TABLE IF NOT EXISTS instances (
        id TEXT PRIMARY KEY,
        data TEXT NOT NULL
    )""",
]

_PRIVATE_DDL = [
    """CREATE TABLE IF NOT EXISTS kv_private (
        key TEXT PRIMARY KEY,
        data TEXT NOT NULL
    )""",
    # Настройки чатов. chat_id может быть отрицательным (группы) - INTEGER ок.
    """CREATE TABLE IF NOT EXISTS chat_settings (
        chat_id INTEGER PRIMARY KEY,
        data TEXT NOT NULL,
        updated_at REAL NOT NULL
    )""",
    # Отложенные отправки и уходы.
    """CREATE TABLE IF NOT EXISTS scheduled_tasks (
        id TEXT PRIMARY KEY,
        chat_id INTEGER NOT NULL,
        kind TEXT NOT NULL,
        status TEXT NOT NULL,
        due_at REAL,
        data TEXT NOT NULL,
        created_at REAL NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS idx_scheduled_chat ON scheduled_tasks(chat_id)",
    "CREATE INDEX IF NOT EXISTS idx_scheduled_status ON scheduled_tasks(status, due_at)",
    # Память кластерных личек (ключ - 'character:root:dm', значение - запись с
    # entry/anchor_id/last_history).
    """CREATE TABLE IF NOT EXISTS cluster_memory (
        key TEXT PRIMARY KEY,
        data TEXT NOT NULL
    )""",
    # Нажатия инлайн-кнопок, оставляемые в истории как якорь для модели.
    """CREATE TABLE IF NOT EXISTS button_presses (
        chat_id INTEGER NOT NULL,
        message_id INTEGER NOT NULL,
        data TEXT NOT NULL,
        PRIMARY KEY (chat_id, message_id)
    )""",
    # Нажатия reply-клавиатуры (бот-меню).
    """CREATE TABLE IF NOT EXISTS keyboard_presses (
        chat_id INTEGER NOT NULL,
        message_id INTEGER NOT NULL,
        text TEXT NOT NULL,
        PRIMARY KEY (chat_id, message_id)
    )""",
    # Какую картинку отправил бот каким сообщением - чтобы помнить.
    # at - момент отправки, используется для TTL-очистки.
    """CREATE TABLE IF NOT EXISTS image_message_map (
        chat_id INTEGER NOT NULL,
        message_id INTEGER NOT NULL,
        codename TEXT NOT NULL,
        at REAL NOT NULL DEFAULT 0,
        PRIMARY KEY (chat_id, message_id)
    )""",
    # Голосовые: вечный якорь message_id -> что мы озвучили.
    """CREATE TABLE IF NOT EXISTS voice_message_map (
        chat_id INTEGER NOT NULL,
        message_id INTEGER NOT NULL,
        data TEXT NOT NULL,
        PRIMARY KEY (chat_id, message_id)
    )""",
]


def ensure_schema() -> None:
    """Создаёт таблицы в обеих БД и доставляет недостающие колонки. Идемпотентно."""
    with transaction(shared()) as conn:
        for ddl in _SHARED_DDL:
            conn.execute(ddl)
    with transaction(private()) as conn:
        for ddl in _PRIVATE_DDL:
            conn.execute(ddl)
        cols = {row['name'] for row in conn.execute('PRAGMA table_info(image_message_map)').fetchall()}
        if 'at' not in cols:
            conn.execute('ALTER TABLE image_message_map ADD COLUMN at REAL NOT NULL DEFAULT 0')


# ---------------------------------------------------------------------------
# Миграция из JSON (запускается один раз при старте)
# ---------------------------------------------------------------------------

def _read_json(path: Path, default=None):
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError) as e:
        logging.warning('Не удалось прочитать %s: %s', path, e)
        return default


def _move_aside(path: Path) -> None:
    """Переименовывает в .json.bak, чтобы повторный старт не мигрировал заново."""
    if not path.exists():
        return
    backup = path.with_suffix(path.suffix + '.bak')
    try:
        path.replace(backup)
    except OSError as e:
        logging.warning('Не удалось переименовать %s: %s', path, e)


def _import_characters(data_dir: Path) -> int:
    path = data_dir / 'characters.json'
    data = _read_json(path, default={})
    if not isinstance(data, dict) or not data:
        return 0
    now = time.time()
    with transaction(shared()) as conn:
        for char_id, record in data.items():
            if not isinstance(record, dict):
                continue
            conn.execute(
                'INSERT INTO characters (id, data, updated_at) VALUES (?, ?, ?) '
                'ON CONFLICT(id) DO UPDATE SET data = excluded.data, updated_at = excluded.updated_at',
                (str(char_id), json.dumps(record, ensure_ascii=False), now),
            )
    _move_aside(path)
    return len(data)


def _import_stickers(data_dir: Path) -> int:
    path = data_dir / 'stickers.json'
    data = _read_json(path, default={})
    if not isinstance(data, dict) or not data:
        return 0
    count = 0
    with transaction(shared()) as conn:
        for codename, record in data.items():
            if not isinstance(record, dict):
                continue
            conn.execute(
                'INSERT INTO sticker_sets (codename, enabled, description) VALUES (?, ?, ?) '
                'ON CONFLICT(codename) DO UPDATE SET enabled = excluded.enabled, description = excluded.description',
                (codename, int(bool(record.get('enabled', True))), str(record.get('description') or '')),
            )
            for s in record.get('stickers') or []:
                if not isinstance(s, dict) or s.get('id') is None:
                    continue
                try:
                    sid = int(s['id'])
                except (TypeError, ValueError):
                    continue
                conn.execute(
                    'INSERT INTO stickers '
                    '(id, set_codename, access_hash, set_id, set_access_hash, set_title, '
                    'set_short_name, emoji, quarantined, reviewed, use_count, last_used_ts) '
                    'VALUES (?,?,?,?,?,?,?,?,?,?,?,?) '
                    'ON CONFLICT(id) DO UPDATE SET '
                    '  set_codename = excluded.set_codename, '
                    '  access_hash = excluded.access_hash, '
                    '  set_id = excluded.set_id, '
                    '  set_access_hash = excluded.set_access_hash, '
                    '  set_title = excluded.set_title, '
                    '  set_short_name = excluded.set_short_name, '
                    '  emoji = excluded.emoji, '
                    '  quarantined = excluded.quarantined, '
                    '  reviewed = excluded.reviewed, '
                    '  use_count = excluded.use_count, '
                    '  last_used_ts = excluded.last_used_ts',
                    (
                        sid, codename, s.get('access_hash'),
                        s.get('set_id'), s.get('set_access_hash'),
                        s.get('set_title') or '', s.get('set_short_name') or '',
                        s.get('emoji') or '',
                        int(bool(s.get('quarantined', False))),
                        int(bool(s.get('reviewed', False))),
                        int(s.get('use_count') or 0),
                        float(s.get('last_used_ts') or 0),
                    ),
                )
                count += 1
    _move_aside(path)
    return count


def _import_images(data_dir: Path) -> int:
    path = data_dir / 'images.json'
    data = _read_json(path, default={})
    if not isinstance(data, dict) or not data:
        return 0
    with transaction(shared()) as conn:
        for codename, record in data.items():
            if not isinstance(record, dict):
                continue
            conn.execute(
                'INSERT INTO images (codename, description, filename) VALUES (?, ?, ?) '
                'ON CONFLICT(codename) DO UPDATE SET description = excluded.description, filename = excluded.filename',
                (codename, str(record.get('description') or ''), str(record.get('filename') or '')),
            )
    _move_aside(path)
    return len(data)


def _import_accounts(data_dir: Path) -> int:
    path = data_dir / 'accounts.json'
    data = _read_json(path, default={})
    if not isinstance(data, dict) or not data:
        return 0
    with transaction(shared()) as conn:
        for name, session_path in data.items():
            if not isinstance(session_path, str):
                continue
            conn.execute(
                'INSERT INTO accounts (name, session) VALUES (?, ?) '
                'ON CONFLICT(name) DO UPDATE SET session = excluded.session',
                (name, session_path),
            )
    _move_aside(path)
    return len(data)


def _import_instances(data_dir: Path) -> int:
    path = data_dir / 'instances.json'
    data = _read_json(path, default={})
    if not isinstance(data, dict):
        return 0
    entries = data.get('instances') or {}
    if not isinstance(entries, dict):
        return 0
    with transaction(shared()) as conn:
        for inst_id, record in entries.items():
            conn.execute(
                'INSERT INTO instances (id, data) VALUES (?, ?) '
                'ON CONFLICT(id) DO UPDATE SET data = excluded.data',
                (str(inst_id), json.dumps(record, ensure_ascii=False)),
            )
    _move_aside(path)
    return len(entries)


def _import_shared_kv(data_dir: Path) -> int:
    """global_settings.json + sticker_ai_settings.json -> kv_shared."""
    count = 0
    for name in ('global_settings', 'sticker_ai_settings'):
        path = data_dir / f'{name}.json'
        data = _read_json(path, default=None)
        if data is None:
            continue
        with transaction(shared()) as conn:
            kv_set(conn, 'kv_shared', name, data)
        _move_aside(path)
        count += 1
    return count


def _import_private_kv(data_dir: Path) -> int:
    """scattered_mode.json и прочие singleton'ы инстанса -> kv_private."""
    count = 0
    for name in ('scattered_mode', 'runtime'):
        path = data_dir / f'{name}.json'
        data = _read_json(path, default=None)
        if data is None:
            continue
        with transaction(private()) as conn:
            kv_set(conn, 'kv_private', name, data)
        _move_aside(path)
        count += 1
    return count


def _import_chat_settings(data_dir: Path) -> int:
    path = data_dir / 'chat_settings.json'
    data = _read_json(path, default={})
    if not isinstance(data, dict) or not data:
        return 0
    now = time.time()
    with transaction(private()) as conn:
        for chat_id, record in data.items():
            if not isinstance(record, dict):
                continue
            try:
                cid = int(chat_id)
            except (TypeError, ValueError):
                continue
            conn.execute(
                'INSERT INTO chat_settings (chat_id, data, updated_at) VALUES (?, ?, ?) '
                'ON CONFLICT(chat_id) DO UPDATE SET data = excluded.data, updated_at = excluded.updated_at',
                (cid, json.dumps(record, ensure_ascii=False), now),
            )
    _move_aside(path)
    return len(data)


def _import_scheduled(data_dir: Path) -> int:
    path = data_dir / 'scheduled_sends.json'
    data = _read_json(path, default={})
    if not isinstance(data, dict):
        return 0
    tasks = data.get('tasks') or []
    if not isinstance(tasks, list) or not tasks:
        _move_aside(path)
        return 0
    with transaction(private()) as conn:
        for task in tasks:
            if not isinstance(task, dict) or not task.get('id'):
                continue
            conn.execute(
                'INSERT INTO scheduled_tasks (id, chat_id, kind, status, due_at, data, created_at) '
                'VALUES (?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET '
                'chat_id = excluded.chat_id, kind = excluded.kind, status = excluded.status, '
                'due_at = excluded.due_at, data = excluded.data',
                (
                    str(task['id']),
                    int(task.get('chat_id') or 0),
                    str(task.get('kind') or 'send'),
                    str(task.get('status') or 'pending'),
                    float(task.get('due_at') or task.get('leave_at') or 0) or None,
                    json.dumps(task, ensure_ascii=False),
                    float(task.get('created_at') or time.time()),
                ),
            )
    _move_aside(path)
    return len(tasks)


def _import_cluster_memory(data_dir: Path) -> int:
    path = data_dir / 'cluster_memory.json'
    data = _read_json(path, default={})
    if not isinstance(data, dict) or not data:
        return 0
    with transaction(private()) as conn:
        for key, record in data.items():
            if not isinstance(record, dict):
                continue
            conn.execute(
                'INSERT INTO cluster_memory (key, data) VALUES (?, ?) '
                'ON CONFLICT(key) DO UPDATE SET data = excluded.data',
                (str(key), json.dumps(record, ensure_ascii=False)),
            )
    _move_aside(path)
    return len(data)


def _import_message_map(data_dir: Path, filename: str, table: str, value_mode: str) -> int:
    """Общая форма для voice_message_map / image_message_map / button_presses / keyboard_presses."""
    path = data_dir / filename
    data = _read_json(path, default={})
    if not isinstance(data, dict) or not data:
        return 0
    total = 0
    with transaction(private()) as conn:
        for chat_id, messages in data.items():
            if not isinstance(messages, dict):
                continue
            try:
                cid = int(chat_id)
            except (TypeError, ValueError):
                continue
            for mid, value in messages.items():
                try:
                    mid_i = int(mid)
                except (TypeError, ValueError):
                    continue
                if value_mode == 'json':
                    conn.execute(
                        f'INSERT INTO {table} (chat_id, message_id, data) VALUES (?, ?, ?) '
                        f'ON CONFLICT(chat_id, message_id) DO UPDATE SET data = excluded.data',
                        (cid, mid_i, json.dumps(value, ensure_ascii=False)),
                    )
                elif value_mode == 'codename':
                    codename = value.get('codename') if isinstance(value, dict) else value
                    at_value = float(value.get('at') or 0) if isinstance(value, dict) else 0.0
                    conn.execute(
                        f'INSERT INTO {table} (chat_id, message_id, codename, at) VALUES (?, ?, ?, ?) '
                        f'ON CONFLICT(chat_id, message_id) DO UPDATE SET '
                        f'codename = excluded.codename, at = excluded.at',
                        (cid, mid_i, str(codename), at_value),
                    )
                elif value_mode == 'text':
                    conn.execute(
                        f'INSERT INTO {table} (chat_id, message_id, text) VALUES (?, ?, ?) '
                        f'ON CONFLICT(chat_id, message_id) DO UPDATE SET text = excluded.text',
                        (cid, mid_i, str(value)),
                    )
                total += 1
    _move_aside(path)
    return total


def migrate_from_json() -> dict:
    """Один раз на старте: читает все JSON под data/ и заливает в БД.

    JSON-файлы после успешного импорта переименовываются в .json.bak.
    Если файл уже .bak - второй раз не трогаем. Безопасно вызывать на каждом старте.
    """
    data_dir = Path(paths.ROOT) / 'data'
    instance_dir = Path(paths.private_path(''))

    stats = {}
    try:
        stats['characters'] = _import_characters(data_dir)
        stats['stickers'] = _import_stickers(data_dir)
        stats['images'] = _import_images(data_dir)
        stats['accounts'] = _import_accounts(data_dir)
        stats['instances'] = _import_instances(data_dir)
        stats['shared_kv'] = _import_shared_kv(data_dir)

        # Приватные - читаем из каталога инстанса, а для main - из data/.
        private_sources = [instance_dir]
        if paths.IS_MANAGED and data_dir not in private_sources:
            # у managed инстанса приватные файлы уже в своей папке
            pass
        else:
            private_sources = [data_dir]

        for source in private_sources:
            stats['private_kv'] = _import_private_kv(source)
            stats['chat_settings'] = _import_chat_settings(source)
            stats['scheduled'] = _import_scheduled(source)
            stats['cluster_memory'] = _import_cluster_memory(source)
            stats['voice_map'] = _import_message_map(source, 'voice_message_map.json',
                                                    'voice_message_map', 'json')
            stats['image_map'] = _import_message_map(source, 'image_message_map.json',
                                                    'image_message_map', 'codename')
            stats['button_presses'] = _import_message_map(source, 'button_presses.json',
                                                         'button_presses', 'json')
            stats['keyboard_presses'] = _import_message_map(source, 'keyboard_presses.json',
                                                           'keyboard_presses', 'text')

        logged = {k: v for k, v in stats.items() if v}
        if logged:
            logging.info('Миграция JSON -> SQLite: %s', logged)
    except Exception as e:
        logging.exception('Миграция JSON -> SQLite не завершилась: %s', e)
    return stats


# ---------------------------------------------------------------------------
# Тестовая изоляция: переопределение путей и сброс соединений
# ---------------------------------------------------------------------------

def _reset_for_tests(shared_path: str, private_path: str) -> None:
    """Для тестов: указать новые пути БД и сбросить закэшированные соединения."""
    global SHARED_PATH, PRIVATE_PATH, _shared_conn, _private_conn
    with _lock:
        if _shared_conn is not None:
            try: _shared_conn.close()
            except Exception: pass
            _shared_conn = None
        if _private_conn is not None:
            try: _private_conn.close()
            except Exception: pass
            _private_conn = None
        SHARED_PATH = shared_path
        PRIVATE_PATH = private_path
