"""Остатки файловых блокировок после перехода на SQLite.

Хранилищем данных теперь занимается db.py (SQLite + WAL). Этот модуль оставлен ради
двух вещей:

- FileLease / file_lock - тонкий OS-mutex на отдельном `.lock`-файле. Нужен только
  instance_manager, чтобы отметить «эту .session держит этот процесс», - на уровне
  ОС, через msvcrt/fcntl. На JSON он больше не намекает.
- locked - декоратор-обёртка над threading.RLock для серверных маршрутов, которые
  делают read-modify-write по нескольким таблицам в одном HTTP-запросе: SQLite
  изолирует отдельные statement'ы, но не всю цепочку. Ключ - произвольная строка
  (раньше был пут к файлу); блокировка живёт в рамках процесса.
"""

from contextlib import contextmanager
from functools import wraps
import os
from pathlib import Path
import threading
import time


_guard = threading.Lock()
_locks: dict = {}
_held = threading.local()


class FileLease:
    """ОС освобождает блокировку при завершении процесса, даже после сбоя."""
    def __init__(self, path, timeout=10):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        self.file = open(path, 'a+b')
        self.file.seek(0, os.SEEK_END)
        if not self.file.tell():
            self.file.write(b'0'); self.file.flush()
        deadline = time.monotonic() + timeout
        while True:
            try:
                self.file.seek(0)
                if os.name == 'nt':
                    import msvcrt
                    msvcrt.locking(self.file.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(self.file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    self.file.close()
                    raise TimeoutError('Файл занят другим инстансом.')
                time.sleep(.05)

    def close(self):
        if self.file.closed:
            return
        try:
            self.file.seek(0)
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(self.file.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.file.fileno(), fcntl.LOCK_UN)
        finally:
            self.file.close()


@contextmanager
def file_lock(key):
    """Потоковая сериализация по произвольному ключу (раньше - пут к файлу)."""
    key = os.path.normcase(str(key))
    with _guard:
        lock = _locks.setdefault(key, threading.RLock())
    with lock:
        held = getattr(_held, 'paths', None)
        if held is None:
            held = _held.paths = set()
        if key in held:
            yield
            return
        held.add(key)
        try:
            yield
        finally:
            held.remove(key)


def locked(keys):
    """Серверная сериализация по ключам: ключи можно вычислить при вызове."""
    def decorate(fn):
        @wraps(fn)
        def wrapped(*args, **kwargs):
            from contextlib import ExitStack
            values = keys() if callable(keys) else keys
            if isinstance(values, (str, Path)):
                values = [values]
            with ExitStack() as stack:
                for key in sorted(set(str(value) for value in values)):
                    stack.enter_context(file_lock(key))
                return fn(*args, **kwargs)
        return wrapped
    return decorate
