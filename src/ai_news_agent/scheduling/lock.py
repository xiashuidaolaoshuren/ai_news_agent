"""Single-invocation run lock for scheduled digest checks (T3)."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from filelock import FileLock, Timeout

LOCK_SUFFIX = ".scheduled.lock"


def run_lock_path(db_path: str | Path) -> Path:
    """Return the lock file path beside the resolved database file."""
    path = Path(db_path).resolve()
    return path.with_name(path.name + LOCK_SUFFIX)


@contextmanager
def acquire_run_lock(db_path: str | Path) -> Iterator[bool]:
    """Try to take the non-blocking run lock for ``db_path``.

    Yields ``True`` while holding the lock and ``False`` when another process
    (or another holder in this process) already holds it. The lock file stays
    on disk; the OS releases the lock when the holder exits or is killed.
    """
    lock = FileLock(str(run_lock_path(db_path)))
    try:
        lock.acquire(blocking=False, timeout=0)
    except Timeout:
        yield False
        return
    try:
        yield True
    finally:
        lock.release()


__all__ = ["acquire_run_lock", "run_lock_path"]
