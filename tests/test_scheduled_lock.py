"""Single-invocation run lock tests (scheduled digest delivery T3)."""

from __future__ import annotations

import multiprocessing
from pathlib import Path

import pytest


def _hold_lock_child(db_path: str, conn) -> None:
    from ai_news_agent.scheduling.lock import acquire_run_lock

    with acquire_run_lock(db_path) as acquired:
        conn.send(("acquired", acquired))
        if acquired:
            conn.recv()
    conn.close()


def test_acquire_run_lock_excludes_second_acquirer_and_is_per_database(
    tmp_path: Path,
) -> None:
    from ai_news_agent.scheduling.lock import acquire_run_lock

    db_path = tmp_path / "digest.db"
    db_path.write_bytes(b"")
    other_db = tmp_path / "other.db"
    other_db.write_bytes(b"")
    lock_path = db_path.resolve().with_name(db_path.name + ".scheduled.lock")

    with acquire_run_lock(db_path) as first:
        assert first is True
        assert lock_path.exists()
        with acquire_run_lock(db_path) as second:
            assert second is False
        with acquire_run_lock(other_db) as other_acquired:
            assert other_acquired is True

    # The lock is released at context exit and can be acquired again.
    with acquire_run_lock(db_path) as reacquired:
        assert reacquired is True


def test_acquire_run_lock_releases_on_body_exception_and_propagates_timeout(
    tmp_path: Path,
) -> None:
    from filelock import Timeout

    from ai_news_agent.scheduling.lock import acquire_run_lock

    db_path = tmp_path / "digest.db"
    db_path.write_bytes(b"")

    with pytest.raises(Timeout):
        with acquire_run_lock(db_path) as acquired:
            assert acquired is True
            raise Timeout("body timeout")

    with pytest.raises(RuntimeError, match="body boom"):
        with acquire_run_lock(db_path) as acquired:
            assert acquired is True
            raise RuntimeError("body boom")

    with acquire_run_lock(db_path) as reacquired:
        assert reacquired is True


def test_killed_holder_releases_lock_and_lock_file_stays_on_disk(
    tmp_path: Path,
) -> None:
    from ai_news_agent.scheduling.lock import acquire_run_lock

    db_path = tmp_path / "digest.db"
    db_path.write_bytes(b"")
    lock_path = db_path.resolve().with_name(db_path.name + ".scheduled.lock")

    ctx = multiprocessing.get_context("spawn")
    parent_conn, child_conn = ctx.Pipe(duplex=True)
    proc = ctx.Process(target=_hold_lock_child, args=(str(db_path), child_conn))
    proc.start()
    child_conn.close()
    try:
        assert parent_conn.poll(30), "child did not acquire the lock in time"
        assert parent_conn.recv() == ("acquired", True)
        assert lock_path.exists()

        with acquire_run_lock(db_path) as competing:
            assert competing is False

        proc.kill()
        proc.join(timeout=15)
        assert not proc.is_alive()
        assert proc.exitcode is not None
        assert proc.exitcode != 0

        assert lock_path.exists()
        with acquire_run_lock(db_path) as reacquired:
            assert reacquired is True
    finally:
        if proc.is_alive():
            proc.kill()
            proc.join(timeout=10)
        parent_conn.close()
