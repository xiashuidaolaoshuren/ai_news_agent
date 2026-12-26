"""Read-only dry-run preview for scheduled digest checks (T3)."""

from __future__ import annotations

import shutil
import sqlite3
import tempfile
from collections.abc import Iterator
from contextlib import closing, contextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo

from ai_news_agent.scheduling.store import ScheduleStore
from ai_news_agent.scheduling.timing import (
    effective_due_instant,
    is_due,
    next_due,
)

DryRunReason = Literal["no_schedule", "disabled", "not_due", "due"]
DryRunAction = Literal["none", "run_scheduled_check"]

_SQLITE_MAGIC = b"SQLite format 3\x00"
_WAL_SNAPSHOT_ATTEMPTS = 5
_MAX_GENERATION_ATTEMPTS = 2


@dataclass(frozen=True)
class DryRunResult:
    """Outcome of evaluating the saved schedule without changing anything."""

    due: bool
    reason: DryRunReason
    action: DryRunAction
    next_due_at: datetime | None


def _require_aware(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("now must be timezone-aware")
    return value.astimezone(UTC)


def evaluate_schedule(store: ScheduleStore, now: datetime) -> DryRunResult:
    """Evaluate the saved schedule and runs at ``now`` without writing."""
    now_utc = _require_aware(now)
    schedule = store.get_schedule()
    if schedule is None:
        return DryRunResult(False, "no_schedule", "none", None)
    if not schedule.enabled:
        return DryRunResult(False, "disabled", "none", None)
    runs = store.list_runs()
    today = now_utc.astimezone(ZoneInfo(schedule.timezone)).date()
    today_run = runs.get(today)
    if today_run is not None and today_run.status == "generating":
        # A real check reconciles leftover "generating" rows first: reuse a
        # usable digest if one was saved, otherwise retry while attempts remain.
        if store.find_usable_run_id(today) is not None:
            return DryRunResult(
                False, "not_due", "none", next_due(schedule, runs, now_utc)
            )
        if today_run.generation_attempts < _MAX_GENERATION_ATTEMPTS:
            due_at = today_run.scheduled_for or effective_due_instant(
                schedule, today
            )
            return DryRunResult(True, "due", "run_scheduled_check", due_at)
        return DryRunResult(
            False, "not_due", "none", next_due(schedule, runs, now_utc)
        )
    due_now = is_due(schedule, runs, now_utc)
    next_at = next_due(schedule, runs, now_utc)
    if due_now:
        return DryRunResult(True, "due", "run_scheduled_check", next_at)
    return DryRunResult(False, "not_due", "none", next_at)


@contextmanager
def _connect_read_only(path: Path) -> Iterator[sqlite3.Connection]:
    uri = f"{path.resolve(strict=True).as_uri()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    with closing(conn):
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN")
        yield conn


def _is_wal_database(path: Path) -> bool:
    try:
        with path.open("rb") as handle:
            header = handle.read(20)
    except OSError:
        return False
    if len(header) < 20 or header[:16] != _SQLITE_MAGIC:
        return False
    return header[18] == 2 or header[19] == 2


def _wal_path(path: Path) -> Path:
    return path.with_name(path.name + "-wal")


def _file_signature(path: Path) -> tuple[int, int] | None:
    try:
        stat = path.stat()
    except FileNotFoundError:
        return None
    return (stat.st_size, stat.st_mtime_ns)


def _copy_wal_snapshot(source: Path, destination_dir: Path) -> Path:
    """Copy a WAL database (main + -wal, never -shm) into a private snapshot.

    The copy is retried while the source files change size or mtime, and fails
    closed if they keep changing, so a half-copied snapshot is never queried.
    """
    wal_source = _wal_path(source)
    snapshot = destination_dir / "snapshot.sqlite"
    snapshot_wal = _wal_path(snapshot)
    for _ in range(_WAL_SNAPSHOT_ATTEMPTS):
        for leftover in (snapshot, snapshot_wal):
            with suppress(FileNotFoundError):
                leftover.unlink()
        before = (_file_signature(source), _file_signature(wal_source))
        try:
            shutil.copyfile(source, snapshot)
            if before[1] is not None:
                shutil.copyfile(wal_source, snapshot_wal)
        except FileNotFoundError:
            continue
        after = (_file_signature(source), _file_signature(wal_source))
        if before == after and before[0] is not None:
            return snapshot
    raise RuntimeError("database changed while preparing the dry-run snapshot")


@contextmanager
def _read_only_connection(path: Path) -> Iterator[sqlite3.Connection]:
    if _is_wal_database(path):
        with tempfile.TemporaryDirectory(prefix="ai-news-agent-preview-") as tmp_dir:
            snapshot = _copy_wal_snapshot(path, Path(tmp_dir))
            with _connect_read_only(snapshot) as conn:
                yield conn
        return
    with _connect_read_only(path) as conn:
        yield conn


def dry_run(db_path: str | Path, *, now: datetime) -> DryRunResult:
    """Report whether a scheduled check is due without modifying the database."""
    _require_aware(now)
    path = Path(db_path).resolve(strict=True)
    with _read_only_connection(path) as conn:
        store = ScheduleStore(path, conn=conn)
        return evaluate_schedule(store, now)


__all__ = ["DryRunResult", "dry_run", "evaluate_schedule"]
