"""Единая точка работы со стикерами в БД teeka_shared.db.

Схема v2: наборы (sticker_sets) + сами стикеры (stickers). У каждого стикера есть
quarantined, reviewed, use_count и last_used_ts. Карантин - это «модель получает
стикер только текстом sticker(id=…), без картинки». Туда стикер попадает только после
отказа модели (см. sticker_guard), а не при первой встрече. Незнакомые стикеры
запоминаются как raw_<id> - без имени, но с картинкой в vision-режиме.
"""

import logging
import threading
import time

import db

STICKER_JSON_FILE = 'stickers'   # back-compat alias
QUARANTINE_PREFIX = 'raw_'

_lock = threading.RLock()
_last_set_use = {}   # {set_name: ts} - только для «человечной» задержки


def _sticker_row_to_dict(row):
    return {
        'id': int(row['id']),
        'access_hash': row['access_hash'],
        'set_id': row['set_id'],
        'set_access_hash': row['set_access_hash'],
        'set_title': row['set_title'] or '',
        'set_short_name': row['set_short_name'] or '',
        'emoji': row['emoji'] or '',
        'quarantined': bool(row['quarantined']),
        'reviewed': bool(row['reviewed']),
        'use_count': int(row['use_count'] or 0),
        'last_used_ts': float(row['last_used_ts'] or 0),
    }


def load():
    """{codename: {enabled, description, stickers: [...]}} - как в старом JSON."""
    with _lock:
        try:
            sets = {row['codename']: {
                        'enabled': bool(row['enabled']),
                        'description': row['description'] or '',
                        'stickers': []}
                    for row in db.shared().execute(
                        'SELECT codename, enabled, description FROM sticker_sets').fetchall()}
            for row in db.shared().execute('SELECT * FROM stickers').fetchall():
                record = sets.setdefault(row['set_codename'],
                                         {'enabled': True, 'description': '', 'stickers': []})
                record['stickers'].append(_sticker_row_to_dict(row))
            return sets
        except Exception as e:
            logging.warning('Не удалось прочитать стикеры: %s', e)
            return {}


def save(data):
    """Полная перезапись (как старое write_json). Атомарно в одной транзакции."""
    with _lock:
        try:
            with db.transaction(db.shared()) as conn:
                conn.execute('DELETE FROM stickers')
                conn.execute('DELETE FROM sticker_sets')
                for codename, record in (data or {}).items():
                    if not isinstance(record, dict):
                        continue
                    conn.execute(
                        'INSERT INTO sticker_sets (codename, enabled, description) VALUES (?, ?, ?)',
                        (codename, int(bool(record.get('enabled', True))),
                         str(record.get('description') or '')),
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
                            'VALUES (?,?,?,?,?,?,?,?,?,?,?,?)',
                            (sid, codename, s.get('access_hash'),
                             s.get('set_id'), s.get('set_access_hash'),
                             s.get('set_title') or '', s.get('set_short_name') or '',
                             s.get('emoji') or '',
                             int(bool(s.get('quarantined', False))),
                             int(bool(s.get('reviewed', False))),
                             int(s.get('use_count') or 0),
                             float(s.get('last_used_ts') or 0)),
                        )
            return True
        except Exception as e:
            logging.error('Не удалось сохранить стикеры: %s', e)
            return False


# ---------------------------------------------------------------------------
# Поиск и итерация (над свежими данными из БД)
# ---------------------------------------------------------------------------

def all_stickers(data=None):
    """Плоский список (codename, sticker). Если data передан - работает по нему."""
    if data is not None:
        for codename, record in data.items():
            for sticker in record.get('stickers') or []:
                yield codename, sticker
        return
    for row in db.shared().execute('SELECT * FROM stickers').fetchall():
        yield row['set_codename'], _sticker_row_to_dict(row)


def telegram_sticker_meta(document):
    """Читает доступные без запроса метаданные Telegram-стикера.

    ``set_title`` обычно отсутствует у самого документа: его позже дополняет
    AI-поиск через ``messages.GetStickerSet``. ``set_reference`` нужен только
    для этого запроса и в БД не сохраняется.
    """
    reference = (getattr(document, 'set', None)
                 or getattr(document, 'stickerset', None))
    emoji = ''
    for attribute in getattr(document, 'attributes', None) or []:
        candidate = getattr(attribute, 'stickerset', None)
        if candidate is not None:
            reference = candidate
        alt = getattr(attribute, 'alt', None)
        if isinstance(alt, str) and alt:
            emoji = alt
    return {
        'set_id': getattr(reference, 'id', None) if reference else None,
        'set_access_hash': getattr(reference, 'access_hash', None) if reference else None,
        'set_title': getattr(reference, 'title', '') if reference else '',
        'set_short_name': getattr(reference, 'short_name', '') if reference else '',
        'emoji': emoji,
        'set_reference': reference,
    }


def telegram_set_meta(document):
    """Возвращает ``(set_id, access_hash)`` из Telegram-документа стикера."""
    meta = telegram_sticker_meta(document)
    return meta['set_id'], meta['set_access_hash']


def find_by_id(sticker_id, data=None):
    """(codename, sticker) или (None, None), если такого id нет."""
    try:
        sticker_id = int(sticker_id)
    except (TypeError, ValueError):
        return None, None
    if data is not None:
        for codename, sticker in all_stickers(data):
            if sticker.get('id') == sticker_id:
                return codename, sticker
        return None, None
    row = db.shared().execute('SELECT * FROM stickers WHERE id = ?', (sticker_id,)).fetchone()
    if row is None:
        return None, None
    return row['set_codename'], _sticker_row_to_dict(row)


def id_to_codename(data=None):
    """{sticker_id: codename} для названных стикеров. raw_* пропускаем."""
    mapping = {}
    if data is not None:
        for codename, sticker in all_stickers(data):
            if codename.startswith(QUARANTINE_PREFIX):
                continue
            sid = sticker.get('id')
            if sid is not None:
                mapping[int(sid)] = codename
        return mapping
    for row in db.shared().execute(
            'SELECT id, set_codename FROM stickers WHERE set_codename NOT LIKE ?',
            (QUARANTINE_PREFIX + '%',)).fetchall():
        mapping[int(row['id'])] = row['set_codename']
    return mapping


def known_ids(data=None):
    """Все id из базы, включая безымянные raw_*."""
    if data is not None:
        return {int(s['id']) for _, s in all_stickers(data) if s.get('id') is not None}
    return {int(row['id']) for row in db.shared().execute('SELECT id FROM stickers').fetchall()}


def quarantined_ids(data=None):
    """id стикеров, которые модель должна получать только текстом."""
    if data is not None:
        return {int(s['id']) for _, s in all_stickers(data)
                if s.get('quarantined') and s.get('id') is not None}
    return {int(row['id']) for row in db.shared().execute(
        'SELECT id FROM stickers WHERE quarantined = 1').fetchall()}


# ---------------------------------------------------------------------------
# Автоматическое пополнение из чата
# ---------------------------------------------------------------------------

def ingest_unknown(sticker_id, access_hash, set_id=None, set_access_hash=None,
                   set_title='', set_short_name='', emoji=''):
    """Запоминает незнакомый стикер как raw_<id>.

    Идемпотентно: если стикер уже где-то есть - дописывает set_id/access_hash, если их нет.
    True, если это была новая запись.
    """
    try:
        sticker_id = int(sticker_id)
    except (TypeError, ValueError):
        return False
    with _lock, db.transaction(db.shared()) as conn:
        row = conn.execute('SELECT * FROM stickers WHERE id = ?', (sticker_id,)).fetchone()
        if row is not None:
            updates = []
            params = []
            for field, value in (('set_id', set_id), ('set_access_hash', set_access_hash),
                                 ('set_title', set_title), ('set_short_name', set_short_name),
                                 ('emoji', emoji)):
                if value and not row[field]:
                    updates.append(f'{field} = ?')
                    params.append(value)
            if updates:
                params.append(sticker_id)
                conn.execute(f'UPDATE stickers SET {", ".join(updates)} WHERE id = ?', params)
            return False

        codename = f"{QUARANTINE_PREFIX}{sticker_id}"
        conn.execute(
            'INSERT INTO sticker_sets (codename, enabled, description) VALUES (?, 1, \'\') '
            'ON CONFLICT(codename) DO NOTHING',
            (codename,),
        )
        conn.execute(
            'INSERT INTO stickers '
            '(id, set_codename, access_hash, set_id, set_access_hash, set_title, '
            'set_short_name, emoji, quarantined, reviewed, use_count, last_used_ts) '
            'VALUES (?,?,?,?,?,?,?,?,0,0,0,0)',
            (sticker_id, codename, access_hash, set_id, set_access_hash,
             set_title or '', set_short_name or '', emoji or ''),
        )
        return True


# ---------------------------------------------------------------------------
# Карантин и ревью
# ---------------------------------------------------------------------------

def quarantine(sticker_ids):
    """Отправляет стикеры в карантин после отказа модели. Возвращает число изменившихся."""
    wanted = set()
    for sid in sticker_ids or []:
        try:
            wanted.add(int(sid))
        except (TypeError, ValueError):
            continue
    if not wanted:
        return 0
    with _lock, db.transaction(db.shared()) as conn:
        placeholders = ','.join('?' for _ in wanted)
        cur = conn.execute(
            f'UPDATE stickers SET quarantined = 1, reviewed = 0 '
            f'WHERE quarantined = 0 AND id IN ({placeholders})',
            tuple(wanted),
        )
        return cur.rowcount or 0


def list_quarantined():
    """Карантинные стикеры, по которым пользователь ещё не принял решение."""
    rows = db.shared().execute(
        'SELECT s.id, s.set_codename, s.set_id, COALESCE(ss.description, \'\') AS description '
        'FROM stickers s LEFT JOIN sticker_sets ss ON ss.codename = s.set_codename '
        'WHERE s.quarantined = 1 AND s.reviewed = 0').fetchall()
    return [{'sticker_id': int(row['id']), 'codename': row['set_codename'],
             'set_id': row['set_id'], 'description': row['description'] or ''}
            for row in rows]


def release(sticker_id):
    """Снимает карантин: модель снова получит стикер картинкой (имя не меняется)."""
    with _lock, db.transaction(db.shared()) as conn:
        row = conn.execute('SELECT set_codename FROM stickers WHERE id = ?',
                           (int(sticker_id),)).fetchone()
        if row is None:
            return False, 'Стикер не найден.'
        conn.execute('UPDATE stickers SET quarantined = 0, reviewed = 0 WHERE id = ?',
                     (int(sticker_id),))
        return True, row['set_codename']


def ignore(sticker_id):
    """Оставляет стикер в карантине (текстом), но убирает из списка ревью."""
    with _lock, db.transaction(db.shared()) as conn:
        row = conn.execute('SELECT set_codename FROM stickers WHERE id = ?',
                           (int(sticker_id),)).fetchone()
        if row is None:
            return False, 'Стикер не найден.'
        conn.execute('UPDATE stickers SET reviewed = 1 WHERE id = ?', (int(sticker_id),))
        return True, row['set_codename']


def describe(sticker_id, new_codename, description=''):
    """Переносит стикер под новое кодовое имя и пишет описание.

    Карантин не трогает: карантинный стикер остаётся «текстовым», но теперь
    с именем - модель понимает, что это, и может его отправить.
    """
    new_codename = (new_codename or '').strip().lower()
    if not new_codename:
        return False, 'Пустое кодовое имя.'
    if not all(ch.isalnum() or ch in '_-' for ch in new_codename):
        return False, 'В имени только латиница, цифры, _ и -.'

    with _lock, db.transaction(db.shared()) as conn:
        row = conn.execute('SELECT set_codename FROM stickers WHERE id = ?',
                           (int(sticker_id),)).fetchone()
        if row is None:
            return False, 'Стикер не найден.'
        old_codename = row['set_codename']
        if old_codename != new_codename:
            conn.execute(
                'INSERT INTO sticker_sets (codename, enabled, description) VALUES (?, 1, ?) '
                'ON CONFLICT(codename) DO UPDATE SET description = CASE WHEN ? != \'\' '
                'THEN excluded.description ELSE sticker_sets.description END',
                (new_codename, description or '', description or ''),
            )
            conn.execute('UPDATE stickers SET set_codename = ?, reviewed = 1 WHERE id = ?',
                         (new_codename, int(sticker_id)))
            # Пустой raw_ набор больше ничего не значит.
            if old_codename.startswith(QUARANTINE_PREFIX):
                remaining = conn.execute('SELECT 1 FROM stickers WHERE set_codename = ? LIMIT 1',
                                         (old_codename,)).fetchone()
                if remaining is None:
                    conn.execute('DELETE FROM sticker_sets WHERE codename = ?', (old_codename,))
        else:
            conn.execute('UPDATE stickers SET reviewed = 1 WHERE id = ?', (int(sticker_id),))
            if description:
                conn.execute('UPDATE sticker_sets SET description = ? WHERE codename = ?',
                             (description, new_codename))
        return True, new_codename


def describe_set(set_name, description):
    """Пишет описание пака (набора)."""
    set_name = (set_name or '').strip().lower()
    if not set_name:
        return False
    with _lock, db.transaction(db.shared()) as conn:
        conn.execute(
            'INSERT INTO sticker_sets (codename, enabled, description) VALUES (?, 1, ?) '
            'ON CONFLICT(codename) DO UPDATE SET description = excluded.description',
            (set_name, description),
        )
        return True


# ---------------------------------------------------------------------------
# Учёт использования - для «человечной» задержки перед отправкой
# ---------------------------------------------------------------------------

def record_use(sticker_id):
    """Отмечает, что стикер только что был отправлен нами."""
    now = time.time()
    with _lock, db.transaction(db.shared()) as conn:
        row = conn.execute('SELECT set_codename FROM stickers WHERE id = ?',
                           (int(sticker_id),)).fetchone()
        if row is None:
            return
        conn.execute(
            'UPDATE stickers SET use_count = use_count + 1, last_used_ts = ? WHERE id = ?',
            (now, int(sticker_id)),
        )
        codename = row['set_codename']
    set_key = codename.rsplit('_', 1)[0] if '_' in codename else codename
    _last_set_use[set_key] = now


def last_set_use_ago(codename):
    """Секунд назад мы отправляли стикер из этого набора; None - ни разу."""
    set_key = codename.rsplit('_', 1)[0] if '_' in codename else codename
    ts = _last_set_use.get(set_key)
    if ts is None:
        return None
    return time.time() - ts
