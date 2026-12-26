"""Cross-process locked persistence for the shared Desktop task queue file."""

from __future__ import annotations

import json
import os
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

try:
    import msvcrt
except ImportError:  # POSIX
    msvcrt = None  # type: ignore[assignment]
try:
    import fcntl
except ImportError:  # Windows
    fcntl = None  # type: ignore[assignment]


class PersistenceError(RuntimeError):
    """A desktop state file could not be read or durably replaced."""


class TaskQueueReadError(PersistenceError):
    """The task queue exists but cannot be read, parsed or validated safely."""


_LOCKS_GUARD = threading.Lock()
_THREAD_LOCKS: dict[str, threading.RLock] = {}
_LOCAL = threading.local()


def _lock_key(path: Path) -> str:
    return os.path.normcase(os.path.abspath(str(path)))


def _acquire_os_lock(fd: int, lock_path: Path, timeout: float) -> None:
    deadline = time.monotonic() + timeout
    while True:
        try:
            if msvcrt is not None:
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except OSError as error:
            if time.monotonic() >= deadline:
                raise PersistenceError(
                    f"Timed out waiting for task queue lock {lock_path.name}"
                ) from error
            time.sleep(0.01)


def _release_os_lock(fd: int) -> None:
    if msvcrt is not None:
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    else:
        fcntl.flock(fd, fcntl.LOCK_UN)


@contextmanager
def task_queue_lock(path: str | Path, *, timeout: float = 15.0) -> Iterator[None]:
    """Serialize the whole read-modify-write across threads and processes.

    Reentrant for the same thread so callers may compose Desktop store methods
    without unlocking between the read and the atomic replace.
    """
    queue_path = Path(path)
    key = _lock_key(queue_path)
    with _LOCKS_GUARD:
        thread_lock = _THREAD_LOCKS.setdefault(key, threading.RLock())
    thread_lock.acquire()
    depths = getattr(_LOCAL, "depths", None)
    if depths is None:
        depths = _LOCAL.depths = {}
    depth = depths.get(key, 0)
    fd: int | None = None
    try:
        if depth == 0:
            lock_path = queue_path.with_name(f"{queue_path.name}.lock")
            try:
                fd = os.open(str(lock_path), os.O_RDWR | os.O_CREAT, 0o600)
            except OSError as error:
                raise PersistenceError(
                    f"Cannot open task queue lock {lock_path.name}: {error}"
                ) from error
            try:
                _acquire_os_lock(fd, lock_path, timeout)
            except BaseException:
                os.close(fd)
                fd = None
                raise
        depths[key] = depth + 1
        try:
            yield
        finally:
            depths[key] -= 1
            if depths[key] == 0:
                del depths[key]
                if fd is not None:
                    try:
                        _release_os_lock(fd)
                    finally:
                        os.close(fd)
    finally:
        thread_lock.release()


def read_task_records_unlocked(path: str | Path) -> list[dict[str, Any]]:
    """Read and validate the queue; caller must hold ``task_queue_lock``."""
    queue_path = Path(path)
    try:
        raw = queue_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    except (OSError, UnicodeError) as error:
        raise TaskQueueReadError(
            f"Cannot read task queue without data loss: {error}"
        ) from error
    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, ValueError) as error:
        raise TaskQueueReadError(
            f"Cannot parse task queue without data loss: {error}"
        ) from error
    if not isinstance(data, list) or not all(isinstance(item, dict) for item in data):
        raise TaskQueueReadError("Task queue must be a JSON array of objects")
    for item in data:
        record_id = item.get("id")
        if not isinstance(record_id, str) or not record_id.strip():
            raise TaskQueueReadError(
                "Task queue contains a record without a usable non-empty string id"
            )
    return data


def write_json_atomic(path: str | Path, value: Any) -> None:
    target = Path(path)
    temporary = target.with_name(
        f".{target.name}.{os.getpid()}.{threading.get_ident()}.tmp"
    )
    try:
        temporary.write_text(
            json.dumps(value, indent=2, ensure_ascii=False), encoding="utf-8"
        )
        temporary.replace(target)
    except Exception as error:
        try:
            temporary.unlink()
        except OSError:
            pass
        raise PersistenceError(
            f"Cannot atomically write {target.name}: {error}"
        ) from error


def write_task_records_unlocked(
    path: str | Path, records: list[dict[str, Any]], *, limit: int = 100
) -> None:
    """Atomically replace the queue; caller must hold ``task_queue_lock``."""
    write_json_atomic(path, records[:limit])
