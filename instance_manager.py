"""Дополнительные процессы одного проекта: аккаунты, запуск и остановка; API-ключи общие (ai_router)."""

import atexit
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import threading
import time
from urllib.error import URLError
from urllib.request import Request, urlopen
import uuid

import ai_router

import db
import instance_paths as paths
from shared_storage import FileLease, file_lock

# Константы-маркеры для file_lock (раньше были путями к JSON).
CONFIG_FILE = 'instances'
ACCOUNTS_FILE = 'accounts'
_processes = {}
_leases = []
_own = {'id': paths.INSTANCE_ID, 'name': 'Основной инстанс', 'port': 5001,
        'pid': os.getpid(), 'token': secrets.token_hex(32), 'session': '', 'account_name': ''}
_server = None


def _runtime_lock_key(instance_id):
    """Ключ для file_lock: раньше брал путь runtime.json, теперь синтетический."""
    return f'runtime:{instance_id}'


def _load_runtime(instance_id):
    """{pid, started_at} этого инстанса из его приватного kv_private."""
    import sqlite3
    path = paths.ROOT / 'data' / 'instances' / instance_id / 'teeka.db' \
        if instance_id != 'main' else paths.ROOT / 'data' / 'teeka.db'
    if not path.exists():
        return {}
    try:
        conn = sqlite3.connect(str(path), timeout=5, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            tables = {row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            if 'kv_private' not in tables:
                return {}
            row = conn.execute("SELECT data FROM kv_private WHERE key='runtime'").fetchone()
            if row is None:
                return {}
            try:
                return json.loads(row['data']) or {}
            except (TypeError, ValueError):
                return {}
        finally:
            conn.close()
    except Exception:
        return {}


def _save_runtime(instance_id, value):
    """Пишет runtime в tracked kv_private того инстанса, что его запускает.

    Для текущего процесса (initialize) - прямо через db.private(). Для чужих инстансов
    (_control start) - открываем их teeka.db отдельно.
    """
    if instance_id == paths.INSTANCE_ID:
        with db.transaction(db.private()) as conn:
            db.kv_set(conn, 'kv_private', 'runtime', value)
        return
    import sqlite3
    base = paths.ROOT / 'data' / 'instances' / instance_id if instance_id != 'main' else paths.ROOT / 'data'
    base.mkdir(parents=True, exist_ok=True)
    path = base / 'teeka.db'
    conn = sqlite3.connect(str(path), timeout=5, isolation_level=None)
    try:
        conn.execute('PRAGMA journal_mode = WAL')
        conn.execute('CREATE TABLE IF NOT EXISTS kv_private (key TEXT PRIMARY KEY, data TEXT NOT NULL)')
        conn.execute(
            'INSERT INTO kv_private (key, data) VALUES (?, ?) '
            'ON CONFLICT(key) DO UPDATE SET data = excluded.data',
            ('runtime', json.dumps(value, ensure_ascii=False)),
        )
    finally:
        conn.close()


def profiles():
    """Все профили инстансов из общей БД."""
    try:
        rows = db.shared().execute('SELECT id, data FROM instances').fetchall()
    except Exception:
        return []
    result = []
    for row in rows:
        try:
            record = json.loads(row['data'])
        except (TypeError, ValueError):
            continue
        if isinstance(record, dict):
            record.setdefault('id', row['id'])
            result.append(record)
    return result


def profile(instance_id):
    return next((row for row in profiles() if row['id'] == instance_id), None)


def _save_profile(record):
    with db.transaction(db.shared()) as conn:
        conn.execute(
            'INSERT INTO instances (id, data) VALUES (?, ?) '
            'ON CONFLICT(id) DO UPDATE SET data = excluded.data',
            (str(record['id']), json.dumps(record, ensure_ascii=False)),
        )


def _delete_profile(instance_id):
    with db.transaction(db.shared()) as conn:
        conn.execute('DELETE FROM instances WHERE id = ?', (str(instance_id),))


def _load_accounts():
    try:
        rows = db.shared().execute('SELECT name, session FROM accounts').fetchall()
        return {row['name']: row['session'] for row in rows}
    except Exception:
        return {}


def _save_accounts(accounts):
    with db.transaction(db.shared()) as conn:
        conn.execute('DELETE FROM accounts')
        for name, session in (accounts or {}).items():
            conn.execute('INSERT INTO accounts (name, session) VALUES (?, ?)',
                         (str(name), str(session)))


def _session_path(session):
    value = Path(session)
    if not value.is_absolute(): value = paths.ROOT / value
    if value.suffix != '.session': value = Path(str(value) + '.session')
    return os.path.normcase(str(value.resolve()))


def _lease_path(kind, value):
    digest = hashlib.sha256(str(value).encode('utf-8')).hexdigest()
    return paths.ROOT / 'data' / 'instances' / 'locks' / f'{kind}_{digest}.lock'


def claim_session(session):
    try: _leases.append(FileLease(_lease_path('session', _session_path(session)), timeout=0))
    except TimeoutError: raise ValueError('Этот аккаунт уже запущен в другом инстансе.') from None


def claim_identity(user_id):
    try: _leases.append(FileLease(_lease_path('user', user_id), timeout=0))
    except TimeoutError: raise ValueError('Этот Telegram-аккаунт уже работает в другом инстансе.') from None


def _alive(pid):
    if not pid: return False
    if os.name == 'nt':
        import ctypes
        from ctypes import wintypes
        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = kernel.OpenProcess(0x1000, False, int(pid))
        if not handle: return False
        try:
            code = wintypes.DWORD()
            return bool(kernel.GetExitCodeProcess(handle, ctypes.byref(code))) and code.value == 259
        finally: kernel.CloseHandle(handle)
    try: os.kill(int(pid), 0); return True
    except OSError: return False


def _control(row, action='status'):
    request = Request(f'http://127.0.0.1:{row["port"]}/api/instance/control',
                      data=json.dumps({'action': action}).encode(),
                      headers={'Content-Type': 'application/json', 'X-Teeka-Control': row['token']})
    with urlopen(request, timeout=1.5) as response:
        result = json.load(response)
    if result.get('id') != row['id']: raise ValueError('Порт занят другим приложением.')
    return result


def _status(row):
    process = _processes.get(row['id'])
    runtime = _load_runtime(row['id'])
    if process is not None and process.poll() is not None:
        return {'state': 'stopped', 'message': f'Процесс завершён (код {process.returncode}).'}
    if not _alive(runtime.get('pid')):
        return {'state': 'stopped', 'message': 'Остановлен.'}
    try: return _control(row)
    except (URLError, OSError, ValueError):
        return {'state': 'starting' if time.time() - runtime.get('started_at', 0) < 60 else 'unavailable',
                'message': 'Запускается…' if time.time() - runtime.get('started_at', 0) < 60 else 'Интерфейс пока недоступен. Проверьте журнал запуска.'}


def _shared_key_counts():
    keys = ai_router.keys.list_keys()
    return {provider: sum(1 for key in keys if key.get('provider', 'gemini') == provider and key.get('enabled', True))
            for provider in ('gemini', 'openai')}


def _public(row, status, key_counts=None):
    # Ключи общие для всех инстансов: хранилище ai_router.
    return {'id': row['id'], 'name': row['name'], 'account_name': row['account_name'],
            'port': row['port'], 'url': f'http://127.0.0.1:{row["port"]}/',
            'keys': key_counts if key_counts is not None else _shared_key_counts(),
            'log': f'logs/instance_{row["id"]}.console.log',
            'state': status.get('state'), 'message': status.get('message', '')}


def list_instances():
    rows = profiles()
    if rows:
        with ThreadPoolExecutor(max_workers=min(16, len(rows))) as executor:
            states = list(executor.map(_status, rows))
    else: states = []
    accounts = _load_accounts()
    key_counts = _shared_key_counts()
    return {'instances': [_public(row, status, key_counts) for row, status in zip(rows, states)],
            'accounts': list(accounts), 'main': {'name': _own['name'], 'account_name': _own['account_name'],
                'url': f'http://127.0.0.1:{_own["port"]}/', 'state': 'ready', 'keys': key_counts}}


def _free_port(port):
    with socket.socket() as probe:
        try: probe.bind(('127.0.0.1', port)); return True
        except OSError: return False


def create(name, account_name='', new_account_name='', gemini_keys='', openai_keys=''):
    import re
    name = str(name).strip()
    if not name: raise ValueError('Введите название инстанса.')
    instance_id = uuid.uuid4().hex
    with file_lock(CONFIG_FILE), file_lock(ACCOUNTS_FILE):
        existing = profiles()
        accounts = _load_accounts()
        if account_name:
            if account_name not in accounts: raise ValueError('Telegram-аккаунт не найден.')
            session = accounts[account_name]
        else:
            account_name = str(new_account_name or name).strip()
            if account_name in accounts: raise ValueError('Аккаунт с этим названием уже существует. Выберите его из списка.')
            session = f'accounts/instance_{instance_id}'
            accounts[account_name] = session
        if _own['session'] and _session_path(session) == _session_path(_own['session']):
            raise ValueError('Этот аккаунт используется основным инстансом. Выберите другой.')
        if any(_session_path(row['session']) == _session_path(session) for row in existing):
            raise ValueError('Для этого аккаунта уже создан инстанс.')
        keys = [{'provider': provider, 'key': key, 'label': f'{provider} · {name}'}
                for provider, text in [('gemini', gemini_keys), ('openai', openai_keys)]
                for key in dict.fromkeys(re.split(r'[,;\s]+', str(text).strip())) if key]
        used_ports = {row['port'] for row in existing} | {_own['port']}
        port = next((port for port in range(max(5001, _own['port'] + 1), 65536) if port not in used_ports and _free_port(port)), None)
        if port is None: raise ValueError('Не найден свободный порт для инстанса.')
        number = max([int(os.getenv('INSTANCE_NUMBER', 1))] + [row['number'] for row in existing]) + 1
        row = {'id': instance_id, 'name': name, 'account_name': account_name, 'session': session,
               'port': port, 'number': number, 'token': secrets.token_hex(32)}
        if keys:
            ai_router.keys.import_keys(keys, source='TeekaGramAi')
        _save_accounts(accounts)
        _save_profile(row)
    return _public(row, {'state': 'stopped', 'message': 'Создан. Можно запускать.'})


def start(instance_id):
    with file_lock(CONFIG_FILE), file_lock(_runtime_lock_key(instance_id)):
        row = profile(instance_id)
        if row is None: raise ValueError('Инстанс не найден.')
        if _status(row)['state'] != 'stopped': raise ValueError('Инстанс уже запущен.')
        try: probe = FileLease(_lease_path('session', _session_path(row['session'])), timeout=0)
        except TimeoutError: raise ValueError('Этот аккаунт уже запущен в другом инстансе.') from None
        probe.close()
        if not _free_port(row['port']): raise ValueError('Порт инстанса занят. Освободите его и повторите запуск.')
        env = dict(os.environ, TEEKA_INSTANCE_ID=row['id'], INSTANCE_NUMBER=str(row['number']),
                   TEEKA_MANAGER_PORT=str(_own['port']), PYTHONIOENCODING='utf-8', PYTHONUNBUFFERED='1')
        log_path = paths.ROOT / 'logs' / f'instance_{row["id"]}.console.log'
        log_path.parent.mkdir(exist_ok=True)
        with open(log_path, 'ab') as output:
            process = subprocess.Popen([sys.executable, str(paths.ROOT / 'main.py'), '--instance', row['id'],
                '--port', str(row['port']), '--no-browser'], cwd=paths.ROOT, env=env,
                stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)
        _processes[row['id']] = process
        _save_runtime(row['id'], {'pid': process.pid, 'started_at': time.time()})
        return _public(row, {'state': 'starting', 'message': 'Запускается…'})


def stop(instance_id):
    with file_lock(_runtime_lock_key(instance_id)):
        return _stop(instance_id)


def _stop(instance_id):
    row = profile(instance_id)
    if row is None: raise ValueError('Инстанс не найден.')
    process = _processes.get(instance_id)
    try: _control(row, 'stop')
    except (URLError, OSError, ValueError):
        if process is not None and process.poll() is None:
            process.terminate()  # Только дескриптор процесса, запущенного этим менеджером.
        elif _status(row)['state'] != 'stopped':
            raise ValueError('Инстанс не отвечает на остановку. Проверьте его журнал запуска.') from None
    if process is not None:
        try: process.wait(timeout=35)
        except subprocess.TimeoutExpired: process.terminate(); process.wait(timeout=5)
    return {'state': 'stopped', 'message': 'Инстанс остановлен.'}


def delete(instance_id):
    with file_lock(CONFIG_FILE), file_lock(_runtime_lock_key(instance_id)):
        row = profile(instance_id)
        if row is None: raise ValueError('Инстанс не найден.')
        if _status(row)['state'] != 'stopped': raise ValueError('Сначала остановите инстанс.')
        _delete_profile(instance_id)
    # Аккаунт, его сессия и настройки сохраняются; общие данные не удаляются.


def initialize(port, session, name):
    if paths.IS_MANAGED:
        row = profile(paths.INSTANCE_ID)
        if row is None: raise ValueError('Профиль инстанса не найден.')
        _own.update(row)
    else:
        _own.update(port=port, session=session, account_name=name)
        # После сбоя основного окна живые дочерние процессы снова доступны менеджеру.
        for existing in profiles():
            runtime = _load_runtime(existing['id'])
            if _alive(runtime.get('pid')):
                _processes.setdefault(existing['id'], None)
    _own['pid'] = os.getpid()
    claim_session(session)
    _save_runtime(paths.INSTANCE_ID, {'pid': os.getpid(), 'started_at': time.time()})
    atexit.register(shutdown)


def own_snapshot():
    import instance_auth
    import telegram_utils
    state = instance_auth.snapshot()
    connected = telegram_utils.my_id is not None and telegram_utils.client and telegram_utils.client.is_connected()
    return {'id': paths.INSTANCE_ID, 'state': 'ready' if connected else 'login' if state['stage'] in ('phone', 'code', 'password', 'checking') else state['stage'],
            'message': 'Работает.' if connected else state['message']}


def set_server(server):
    global _server
    _server = server


def stop_own():
    """Stops the web server; main() then disconnects Telegram and the process exits."""
    if _server is not None:
        threading.Thread(target=_server.shutdown, daemon=True).start()
    return os.getpid()


def control(token, action):
    if not secrets.compare_digest(str(token or ''), _own['token']): raise PermissionError('Нет доступа.')
    result = own_snapshot()
    if action == 'stop' and _server is not None:
        threading.Thread(target=_server.shutdown, daemon=True).start()
    return result


def shutdown(parallel=False):
    try:
        if parallel and _processes:
            with ThreadPoolExecutor(max_workers=min(16, len(_processes))) as executor:
                list(executor.map(_quiet_stop, list(_processes)))
        else:
            # В atexit создавать ThreadPoolExecutor уже нельзя.
            for instance_id in list(_processes): _quiet_stop(instance_id)
    finally:
        _processes.clear()
        for lease in _leases: lease.close()
        _leases.clear()


def _quiet_stop(instance_id):
    try: stop(instance_id)
    except Exception: pass
