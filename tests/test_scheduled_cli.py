"""CLI contract tests for ``scheduled-run`` (scheduled digest delivery T3)."""

from __future__ import annotations

import io
import json
import multiprocessing
import sqlite3
import threading
from datetime import UTC, date, datetime, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from ai_news_agent.cli import build_arg_parser, main
from ai_news_agent.models import SourceKind
from ai_news_agent.source_settings import SourceSettingsService
from ai_news_agent.storage import DigestStore


class _CliStubConnector:
    def __init__(self, name: str, items: list, *, sleep_seconds: float = 0.0) -> None:
        self._name = name
        self._items = list(items)
        self._sleep_seconds = sleep_seconds

    def name(self) -> str:
        return self._name

    async def collect(self, request):  # noqa: ANN001, ARG002
        import asyncio

        if self._sleep_seconds:
            await asyncio.sleep(self._sleep_seconds)
        from ai_news_agent.connectors.base import ConnectorResult

        return ConnectorResult(
            items=list(self._items), warnings=[], raw_count=len(self._items)
        )

    async def aclose(self) -> None:
        return None


class _CliStubModel:
    def generate_entry_fields(self, context: dict) -> dict:  # noqa: ARG002
        return {
            "summary": "CLI stub summary",
            "why_it_matters": "CLI stub why",
            "background_knowledge": "CLI stub background",
            "follow_up_action": "read",
        }


def _cli_items() -> list:
    from ai_news_agent.models import ConfidenceLevel, NewsItem, SourceKind

    return [
        NewsItem(
            source=SourceKind.GITHUB,
            source_id="cli-gh-1",
            url="https://github.com/demo/cli-gh-1",
            title="CLI GitHub repo",
            collected_at=datetime(2026, 12, 26, 7, 0, tzinfo=UTC),
            metadata_completeness=0.9,
            content_confidence=ConfidenceLevel.HIGH,
            raw_snippet="Repo description",
        )
    ]


def cli_fake_composition(db_path, request):  # noqa: ANN001, ARG001
    name = (request.connector_names or ["github"])[0]
    return [_CliStubConnector(name, _cli_items())], _CliStubModel()


def cli_empty_composition(db_path, request):  # noqa: ANN001, ARG001
    name = (request.connector_names or ["github"])[0]
    return [_CliStubConnector(name, [])], _CliStubModel()


def cli_hang_composition(db_path, request):  # noqa: ANN001, ARG001
    name = (request.connector_names or ["github"])[0]
    return [_CliStubConnector(name, [], sleep_seconds=60.0)], _CliStubModel()


def _hold_lock_child(db_path: str, conn) -> None:
    from ai_news_agent.scheduling.lock import acquire_run_lock

    with acquire_run_lock(db_path) as acquired:
        conn.send(("acquired", acquired))
        if acquired:
            conn.recv()
    conn.close()


def _make_v5_db(db_path: Path) -> None:
    con = sqlite3.connect(db_path)
    try:
        con.executescript(
            """
            CREATE TABLE schema_meta (key TEXT PRIMARY KEY NOT NULL, value TEXT NOT NULL);
            INSERT INTO schema_meta (key, value) VALUES ('schema_version', '5');
            CREATE TABLE sessions (
              id TEXT PRIMARY KEY NOT NULL,
              title TEXT,
              connector_names TEXT,
              items_per_source INTEGER,
              created_at TEXT NOT NULL,
              updated_at TEXT NOT NULL
            );
            CREATE TABLE runs (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              requested_at TEXT NOT NULL,
              timeframe TEXT,
              request_topics_json TEXT NOT NULL,
              connector_names_json TEXT NOT NULL,
              session_id TEXT REFERENCES sessions(id) ON DELETE SET NULL
            );
            """
        )
        con.commit()
    finally:
        con.close()


def _v6_db_without_schedule(db_path: Path) -> None:
    DigestStore(db_path).init_schema()
    con = sqlite3.connect(db_path)
    try:
        con.execute("DELETE FROM digest_schedule")
        con.commit()
    finally:
        con.close()


def _file_state(directory: Path) -> dict[str, tuple[bytes, int]]:
    return {
        entry.name: (entry.read_bytes(), entry.stat().st_mtime_ns)
        for entry in sorted(directory.iterdir())
    }


def _seed_schedule(
    db_path: Path,
    *,
    enabled: bool,
    time_of_day: time = time(8, 0),
    timezone: str = "Asia/Shanghai",
    active_from: datetime | None = None,
    runs: tuple[tuple[date, dict[str, object]], ...] = (),
    sources: tuple[object, ...] | None = None,
) -> None:
    from ai_news_agent.scheduling import (
        DigestSchedule,
        ScheduledRun,
        ScheduleStore,
    )

    DigestStore(db_path).init_schema()
    store = ScheduleStore(db_path)
    kwargs: dict[str, object] = {
        "enabled": enabled,
        "time_of_day": time_of_day,
        "timezone": timezone,
        "active_from": active_from,
    }
    if sources is not None:
        kwargs["sources"] = sources
    store.save_schedule(DigestSchedule(**kwargs))  # type: ignore[arg-type]
    for day, overrides in runs:
        values: dict[str, object] = {"scheduled_date": day, "status": "pending"}
        values.update(overrides)
        store.save_run(ScheduledRun(**values))


@pytest.mark.parametrize("extra", [[], ["--dry-run"]])
def test_scheduled_run_requires_db_path(
    monkeypatch, tmp_path: Path, capsys, extra: list[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("ai_news_agent.cli.load_local_env", lambda **kwargs: None)

    code = main(["scheduled-run", *extra])

    err = capsys.readouterr().err
    assert code == 2
    assert "--db-path" in err
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("extra", [[], ["--dry-run"]])
def test_scheduled_run_rejects_relative_and_empty_db_path(
    monkeypatch, tmp_path: Path, capsys, extra: list[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("ai_news_agent.cli.load_local_env", lambda **kwargs: None)

    for value in ("digest.sqlite", "./nested/digest.sqlite", ""):
        code = main(["scheduled-run", "--db-path", value, *extra])

        captured = capsys.readouterr()
        assert code == 2
        assert "--db-path" in captured.err
        assert "must be absolute" in captured.err
        assert captured.out == ""
        assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("extra", [[], ["--dry-run"]])
def test_scheduled_run_rejects_nonexistent_and_directory_db_path(
    tmp_path: Path, capsys, extra: list[str]
) -> None:
    case = tmp_path / "case"
    case.mkdir()
    missing = case / "missing.db"
    directory = case / "folder"
    directory.mkdir()

    for bad in (missing, directory):
        code = main(["scheduled-run", "--db-path", str(bad), *extra])

        captured = capsys.readouterr()
        assert code == 2
        assert "--db-path" in captured.err
        assert "must point to an existing database file" in captured.err
        assert captured.out == ""
        assert list(case.iterdir()) == [directory]
        assert list(directory.iterdir()) == []
        assert not missing.exists()


def test_scheduled_run_accepts_dry_run_flag_and_rejects_abbreviations(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "existing.db"
    db_path.write_bytes(b"")

    ns = build_arg_parser().parse_args(
        ["scheduled-run", "--db-path", str(db_path), "--dry-run"]
    )
    assert ns.command == "scheduled-run"
    assert ns.db_path == db_path.resolve()
    assert ns.dry_run is True

    with pytest.raises(SystemExit) as excinfo:
        build_arg_parser().parse_args(["scheduled-run", "--db-path", str(db_path), "--dry"])
    assert excinfo.value.code == 2


def test_scheduled_run_has_no_force_flag_while_demo_db_keeps_it(
    tmp_path: Path, capsys
) -> None:
    db_path = tmp_path / "existing.db"
    db_path.write_bytes(b"unchanged")

    code = main(["scheduled-run", "--db-path", str(db_path), "--force"])

    captured = capsys.readouterr()
    assert code == 2
    assert "--force" in captured.err
    assert db_path.read_bytes() == b"unchanged"
    assert not (tmp_path / "existing.db.scheduled.lock").exists()

    ns = build_arg_parser().parse_args(["demo-db", "--force"])
    assert ns.command == "demo-db"
    assert ns.force is True


def test_dry_run_pre_v6_reports_no_schedule_and_does_not_upgrade(
    tmp_path: Path,
) -> None:
    from ai_news_agent.scheduling.preview import DryRunResult, dry_run

    case = tmp_path / "legacy"
    case.mkdir()
    db_path = case / "legacy-v5.db"
    _make_v5_db(db_path)
    before = _file_state(case)
    assert set(before) == {"legacy-v5.db"}

    result = dry_run(db_path, now=datetime(2026, 12, 26, 1, 0, tzinfo=UTC))

    assert result == DryRunResult(
        due=False, reason="no_schedule", action="none", next_due_at=None
    )
    assert _file_state(case) == before
    con = sqlite3.connect(db_path)
    try:
        version = con.execute(
            "SELECT value FROM schema_meta WHERE key = 'schema_version'"
        ).fetchone()
        tables = {
            row[0]
            for row in con.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
    finally:
        con.close()
    assert version == ("5",)
    assert "digest_schedule" not in tables


def test_scheduled_run_dry_run_pre_v6_reports_no_schedule_without_upgrading(
    tmp_path: Path, capsys
) -> None:
    case = tmp_path / "legacy-cli"
    case.mkdir()
    db_path = case / "legacy-v5.db"
    _make_v5_db(db_path)
    before = _file_state(case)

    buf = io.StringIO()
    code = main(["scheduled-run", "--db-path", str(db_path), "--dry-run"], stdout=buf)

    captured = capsys.readouterr()
    assert code == 0
    assert captured.err == ""
    assert buf.getvalue() == "Not due: no schedule exists; no work\n"
    assert _file_state(case) == before
    assert set(before) == {"legacy-v5.db"}


def test_dry_run_handles_special_character_db_path(
    tmp_path: Path, capsys
) -> None:
    from ai_news_agent.scheduling.preview import DryRunResult, dry_run

    case = tmp_path / "weird dir #2 50% & 数据"
    case.mkdir()
    db_path = case / "sched #1 100% & unicode-测试.db"
    _v6_db_without_schedule(db_path)
    before = _file_state(case)
    assert set(before) == {db_path.name}

    result = dry_run(db_path, now=datetime(2026, 12, 26, 1, 0, tzinfo=UTC))

    assert result == DryRunResult(
        due=False, reason="no_schedule", action="none", next_due_at=None
    )
    assert _file_state(case) == before

    buf = io.StringIO()
    code = main(["scheduled-run", "--db-path", str(db_path), "--dry-run"], stdout=buf)
    captured = capsys.readouterr()
    assert code == 0
    assert captured.err == ""
    assert "Not due: no schedule exists; no work" in buf.getvalue()
    assert _file_state(case) == before


def test_dry_run_takes_no_lock(tmp_path: Path, capsys) -> None:
    from ai_news_agent.scheduling.lock import acquire_run_lock

    case = tmp_path / "no-lock"
    case.mkdir()
    db_path = case / "v6.db"
    _v6_db_without_schedule(db_path)
    before = _file_state(case)

    buf = io.StringIO()
    code = main(["scheduled-run", "--db-path", str(db_path), "--dry-run"], stdout=buf)
    captured = capsys.readouterr()
    assert code == 0
    assert captured.err == ""
    assert _file_state(case) == before
    assert list(case.glob("*.scheduled.lock")) == []

    with acquire_run_lock(db_path) as acquired:
        assert acquired is True
        buf = io.StringIO()
        code = main(
            ["scheduled-run", "--db-path", str(db_path), "--dry-run"], stdout=buf
        )
        captured = capsys.readouterr()
        assert code == 0
        assert captured.err == ""
        assert "Skipped" not in buf.getvalue()
        assert "Not due: no schedule exists; no work" in buf.getvalue()


def test_preview_reports_disabled_schedule(tmp_path: Path) -> None:
    from ai_news_agent.scheduling.preview import DryRunResult, dry_run

    db_path = tmp_path / "disabled.db"
    _seed_schedule(db_path, enabled=False)

    result = dry_run(db_path, now=datetime(2026, 12, 26, 0, 5, tzinfo=UTC))

    assert result == DryRunResult(False, "disabled", "none", None)


def test_preview_reports_not_due_with_next_due_at(tmp_path: Path) -> None:
    from ai_news_agent.scheduling.preview import DryRunResult, dry_run

    db_path = tmp_path / "not-due.db"
    _seed_schedule(db_path, enabled=True)

    result = dry_run(db_path, now=datetime(2026, 12, 25, 23, 30, tzinfo=UTC))

    assert result == DryRunResult(
        due=False,
        reason="not_due",
        action="none",
        next_due_at=datetime(2026, 12, 26, 0, 0, tzinfo=UTC),
    )


def test_preview_reports_due(tmp_path: Path) -> None:
    from ai_news_agent.scheduling.preview import DryRunResult, dry_run

    db_path = tmp_path / "due.db"
    _seed_schedule(db_path, enabled=True)

    result = dry_run(db_path, now=datetime(2026, 12, 26, 0, 5, tzinfo=UTC))

    assert result == DryRunResult(
        due=True,
        reason="due",
        action="run_scheduled_check",
        next_due_at=datetime(2026, 12, 26, 0, 0, tzinfo=UTC),
    )


def test_preview_uses_saved_runs_for_not_due_and_next_due(tmp_path: Path) -> None:
    from ai_news_agent.scheduling.preview import DryRunResult, dry_run

    db_path = tmp_path / "terminal.db"
    _seed_schedule(
        db_path,
        enabled=True,
        runs=(
            (
                date(2026, 12, 26),
                {
                    "status": "generated",
                    "scheduled_for": datetime(2026, 12, 26, 0, 0, tzinfo=UTC),
                },
            ),
        ),
    )

    result = dry_run(db_path, now=datetime(2026, 12, 26, 1, 0, tzinfo=UTC))

    assert result == DryRunResult(
        due=False,
        reason="not_due",
        action="none",
        next_due_at=datetime(2026, 12, 27, 0, 0, tzinfo=UTC),
    )


def test_dry_run_result_is_frozen_and_rejects_naive_now(tmp_path: Path) -> None:
    import dataclasses

    from ai_news_agent.scheduling.preview import DryRunResult, dry_run

    result = DryRunResult(False, "disabled", "none", None)
    with pytest.raises(dataclasses.FrozenInstanceError):
        result.due = True  # type: ignore[misc]

    db_path = tmp_path / "naive.db"
    _seed_schedule(db_path, enabled=True)
    with pytest.raises(ValueError):
        dry_run(db_path, now=datetime(2026, 12, 26, 0, 5))


def test_cli_dry_run_disabled_schedule_prints_reason_and_leaves_db_unchanged(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    db_path = tmp_path / "disabled-cli.db"
    _seed_schedule(db_path, enabled=False)
    before = _file_state(tmp_path)
    monkeypatch.setattr(
        "ai_news_agent.cli._utc_now",
        lambda: datetime(2026, 12, 26, 0, 5, tzinfo=UTC),
    )

    buf = io.StringIO()
    code = main(["scheduled-run", "--db-path", str(db_path), "--dry-run"], stdout=buf)

    captured = capsys.readouterr()
    assert code == 0
    assert captured.err == ""
    assert buf.getvalue() == "Not due: schedule disabled; no work\n"
    assert _file_state(tmp_path) == before


def test_cli_dry_run_not_due_prints_next_due_and_leaves_db_unchanged(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    db_path = tmp_path / "not-due-cli.db"
    _seed_schedule(db_path, enabled=True)
    before = _file_state(tmp_path)
    monkeypatch.setattr(
        "ai_news_agent.cli._utc_now",
        lambda: datetime(2026, 12, 25, 23, 30, tzinfo=UTC),
    )

    buf = io.StringIO()
    code = main(["scheduled-run", "--db-path", str(db_path), "--dry-run"], stdout=buf)

    captured = capsys.readouterr()
    assert code == 0
    assert captured.err == ""
    assert buf.getvalue() == (
        "Not due: no eligible run now; next due 2026-12-26T00:00:00+00:00\n"
    )
    assert _file_state(tmp_path) == before


def test_cli_dry_run_due_prints_due_and_leaves_db_unchanged(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    from ai_news_agent.scheduling import ScheduleStore

    db_path = tmp_path / "due-cli.db"
    _seed_schedule(db_path, enabled=True)
    before = _file_state(tmp_path)
    monkeypatch.setattr(
        "ai_news_agent.cli._utc_now",
        lambda: datetime(2026, 12, 26, 0, 5, tzinfo=UTC),
    )

    buf = io.StringIO()
    code = main(["scheduled-run", "--db-path", str(db_path), "--dry-run"], stdout=buf)

    captured = capsys.readouterr()
    assert code == 0
    assert captured.err == ""
    assert buf.getvalue() == (
        "Due: scheduled time reached; would run the scheduled check\n"
    )
    assert _file_state(tmp_path) == before
    store = ScheduleStore(db_path)
    schedule = store.get_schedule()
    assert schedule is not None
    assert schedule.last_checked_at is None
    assert store.list_runs() == {}


def test_scheduling_package_reexports_preview_and_lock_api() -> None:
    from ai_news_agent.scheduling import DryRunResult, acquire_run_lock, dry_run
    from ai_news_agent.scheduling.lock import (
        acquire_run_lock as lock_fn,
    )
    from ai_news_agent.scheduling.preview import (
        DryRunResult as PreviewResult,
    )
    from ai_news_agent.scheduling.preview import dry_run as preview_fn

    assert DryRunResult is PreviewResult
    assert dry_run is preview_fn
    assert acquire_run_lock is lock_fn


def test_preview_import_does_not_import_cli() -> None:
    import subprocess
    import sys

    code = (
        "import sys; import ai_news_agent.scheduling.preview; "
        "assert 'ai_news_agent.cli' not in sys.modules"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_dry_run_closed_wal_database_leaves_no_sidecars_or_changes(
    tmp_path: Path,
) -> None:
    from ai_news_agent.scheduling.preview import DryRunResult, dry_run

    case = tmp_path / "closed-wal"
    case.mkdir()
    db_path = case / "wal.db"
    con = sqlite3.connect(db_path)
    try:
        assert con.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
        con.execute("CREATE TABLE note (value TEXT)")
        con.execute("INSERT INTO note VALUES ('x')")
        con.commit()
    finally:
        con.close()
    assert db_path.read_bytes()[18:20] == b"\x02\x02"
    assert set(_file_state(case)) == {"wal.db"}
    before = _file_state(case)

    result = dry_run(db_path, now=datetime(2026, 12, 26, 0, 5, tzinfo=UTC))

    assert result == DryRunResult(
        due=False, reason="no_schedule", action="none", next_due_at=None
    )
    assert set(_file_state(case)) == {"wal.db"}
    assert _file_state(case) == before


def test_dry_run_open_wal_database_reads_wal_schedule_without_touching_files(
    tmp_path: Path,
) -> None:
    from ai_news_agent.scheduling import DigestSchedule, ScheduleStore
    from ai_news_agent.scheduling.preview import DryRunResult, dry_run

    case = tmp_path / "open-wal"
    case.mkdir()
    db_path = case / "wal.db"
    DigestStore(db_path).init_schema()

    keeper = sqlite3.connect(db_path)
    try:
        assert keeper.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
        keeper.execute("PRAGMA wal_autocheckpoint=0")
        assert keeper.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] == 0
        main_before_save = db_path.read_bytes()

        store = ScheduleStore(db_path, conn=keeper)
        store.save_schedule(
            DigestSchedule(
                enabled=True,
                time_of_day=time(8, 0),
                timezone="Asia/Shanghai",
            )
        )
        keeper.commit()
        assert db_path.read_bytes() == main_before_save
        wal_path = Path(str(db_path) + "-wal")
        assert wal_path.exists()
        assert wal_path.stat().st_size > 0

        before = _file_state(case)
        assert set(before) == {"wal.db", "wal.db-wal", "wal.db-shm"}

        result = dry_run(db_path, now=datetime(2026, 12, 26, 0, 5, tzinfo=UTC))

        assert result == DryRunResult(
            due=True,
            reason="due",
            action="run_scheduled_check",
            next_due_at=datetime(2026, 12, 26, 0, 0, tzinfo=UTC),
        )
        assert _file_state(case) == before
    finally:
        keeper.close()


def test_overlapping_scheduled_run_exits_zero_without_touching_database(
    tmp_path: Path, capsys
) -> None:
    from ai_news_agent.scheduling import ScheduleStore
    from ai_news_agent.scheduling.lock import acquire_run_lock

    db_path = tmp_path / "overlap.db"
    _seed_schedule(db_path, enabled=True)
    db_before = _file_state(tmp_path)["overlap.db"]

    with acquire_run_lock(db_path) as acquired:
        assert acquired is True
        buf = io.StringIO()
        code = main(["scheduled-run", "--db-path", str(db_path)], stdout=buf)
        captured = capsys.readouterr()
        assert code == 0
        assert buf.getvalue() == "Skipped: another scheduled check is running\n"
        assert captured.err == ""

    assert _file_state(tmp_path)["overlap.db"] == db_before
    store = ScheduleStore(db_path)
    schedule = store.get_schedule()
    assert schedule is not None
    assert schedule.last_checked_at is None
    assert store.list_runs() == {}


def test_scheduled_run_skips_when_subprocess_holds_lock_without_migrating_v5(
    tmp_path: Path, capsys
) -> None:
    from ai_news_agent.scheduling.lock import acquire_run_lock

    case = tmp_path / "v5-case"
    case.mkdir()
    db_path = case / "legacy.db"
    _make_v5_db(db_path)
    db_before = (db_path.read_bytes(), db_path.stat().st_mtime_ns)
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

        buf = io.StringIO()
        code = main(["scheduled-run", "--db-path", str(db_path)], stdout=buf)
        captured = capsys.readouterr()
        assert code == 0
        assert buf.getvalue() == "Skipped: another scheduled check is running\n"
        assert captured.err == ""
        assert {entry.name for entry in case.iterdir()} == {
            "legacy.db",
            "legacy.db.scheduled.lock",
        }
        assert (db_path.read_bytes(), db_path.stat().st_mtime_ns) == db_before

        con = sqlite3.connect(db_path)
        try:
            version = con.execute(
                "SELECT value FROM schema_meta WHERE key = 'schema_version'"
            ).fetchone()
            tables = {
                row[0]
                for row in con.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
            }
        finally:
            con.close()
        assert version == ("5",)
        assert "digest_schedule" not in tables
    finally:
        if proc.is_alive():
            proc.kill()
            proc.join(timeout=15)
        parent_conn.close()


def test_real_check_updates_last_checked_at_once_and_evaluates(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    from ai_news_agent.scheduling import ScheduleStore
    from ai_news_agent.scheduling.lock import acquire_run_lock

    db_path = tmp_path / "real-check.db"
    _seed_schedule(db_path, enabled=True)
    fixed_now = datetime(2026, 12, 25, 23, 30, tzinfo=UTC)
    monkeypatch.setattr("ai_news_agent.cli._utc_now", lambda: fixed_now)

    init_calls: list[None] = []
    original_init = DigestStore.init_schema

    def spy_init(self):
        init_calls.append(None)
        return original_init(self)

    monkeypatch.setattr(DigestStore, "init_schema", spy_init)

    mark_calls: list[datetime] = []
    original_mark = ScheduleStore.mark_checked

    def spy_mark(self, at):
        mark_calls.append(at)
        return original_mark(self, at)

    monkeypatch.setattr(ScheduleStore, "mark_checked", spy_mark)

    buf = io.StringIO()
    code = main(["scheduled-run", "--db-path", str(db_path)], stdout=buf)

    captured = capsys.readouterr()
    assert code == 0
    assert captured.err == ""
    assert buf.getvalue() == (
        "Not due: no eligible run now; next due 2026-12-26T00:00:00+00:00\n"
    )
    assert init_calls == [None]
    assert mark_calls == [fixed_now]
    store = ScheduleStore(db_path)
    schedule = store.get_schedule()
    assert schedule is not None
    assert schedule.last_checked_at == fixed_now
    assert store.list_runs() == {}
    with acquire_run_lock(db_path) as reacquired:
        assert reacquired is True


def test_real_check_updates_last_checked_at_even_when_disabled(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    from ai_news_agent.scheduling import ScheduleStore
    from ai_news_agent.scheduling.lock import acquire_run_lock

    db_path = tmp_path / "disabled-real.db"
    _seed_schedule(db_path, enabled=False)
    fixed_now = datetime(2026, 12, 26, 0, 5, tzinfo=UTC)
    monkeypatch.setattr("ai_news_agent.cli._utc_now", lambda: fixed_now)

    buf = io.StringIO()
    code = main(["scheduled-run", "--db-path", str(db_path)], stdout=buf)

    captured = capsys.readouterr()
    assert code == 0
    assert captured.err == ""
    assert buf.getvalue() == "Not due: schedule disabled; no work\n"
    store = ScheduleStore(db_path)
    schedule = store.get_schedule()
    assert schedule is not None
    assert schedule.last_checked_at == fixed_now
    with acquire_run_lock(db_path) as reacquired:
        assert reacquired is True


def test_real_check_due_without_llm_records_reason_with_zero_attempts(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    from ai_news_agent.scheduling import ScheduleStore
    from ai_news_agent.scheduling.lock import acquire_run_lock

    monkeypatch.setattr("ai_news_agent.cli.load_local_env", lambda **kwargs: None)
    for name in (
        "OPENAI_API_KEY",
        "OPENAI_BASE_URL",
        "OPENAI_MODEL",
        "AI_NEWS_AGENT_SECRET_KEY",
    ):
        monkeypatch.delenv(name, raising=False)
    db_path = tmp_path / "due-real.db"
    _seed_schedule(db_path, enabled=True)
    fixed_now = datetime(2026, 12, 26, 0, 5, tzinfo=UTC)
    monkeypatch.setattr("ai_news_agent.cli._utc_now", lambda: fixed_now)

    buf = io.StringIO()
    code = main(["scheduled-run", "--db-path", str(db_path)], stdout=buf)

    captured = capsys.readouterr()
    assert code == 1
    assert buf.getvalue() == ""
    assert "llm_unset" in captured.err
    assert "not a database" not in captured.err
    store = ScheduleStore(db_path)
    schedule = store.get_schedule()
    assert schedule is not None
    assert schedule.last_checked_at == fixed_now
    row = store.get_run(date(2026, 12, 26))
    assert row is not None
    assert row.status == "failed"
    assert row.generation_attempts == 0
    assert row.reason == "llm_unset"
    con = sqlite3.connect(db_path)
    try:
        run_count = con.execute("SELECT COUNT(*) FROM runs").fetchone()[0]
    finally:
        con.close()
    assert run_count == 0
    with acquire_run_lock(db_path) as reacquired:
        assert reacquired is True


def test_real_check_generates_digest_with_fake_composition_and_is_idempotent(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    from ai_news_agent.scheduling import ScheduleStore
    from ai_news_agent.scheduling.lock import acquire_run_lock

    monkeypatch.setattr("ai_news_agent.cli.load_local_env", lambda **kwargs: None)
    monkeypatch.delenv("AI_NEWS_AGENT_SECRET_KEY", raising=False)
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    monkeypatch.delenv("OPENAI_MODEL", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setattr(
        "ai_news_agent.cli.compose_scheduled_runtime", cli_fake_composition
    )
    db_path = tmp_path / "due-generate.db"
    _seed_schedule(
        db_path, enabled=True, sources=(SourceKind.GITHUB,)
    )
    fixed_now = datetime(2026, 12, 26, 0, 5, tzinfo=UTC)
    monkeypatch.setattr("ai_news_agent.cli._utc_now", lambda: fixed_now)

    buf = io.StringIO()
    code = main(["scheduled-run", "--db-path", str(db_path)], stdout=buf)

    captured = capsys.readouterr()
    assert code == 0
    assert captured.err == ""
    assert buf.getvalue() == "Generated: scheduled digest saved for 2026-12-26\n"
    store = ScheduleStore(db_path)
    row = store.get_run(date(2026, 12, 26))
    assert row is not None
    assert row.status == "generated"
    assert row.generation_attempts == 1
    assert row.run_id == store.find_usable_run_id(date(2026, 12, 26))
    assert row.run_id is not None
    with acquire_run_lock(db_path) as reacquired:
        assert reacquired is True

    second_buf = io.StringIO()
    second_code = main(
        ["scheduled-run", "--db-path", str(db_path)], stdout=second_buf
    )
    second_captured = capsys.readouterr()
    assert second_code == 0
    assert second_captured.err == ""
    assert second_buf.getvalue() == (
        "Not due: no eligible run now; next due 2026-12-27T00:00:00+00:00\n"
    )
    after = store.get_run(date(2026, 12, 26))
    assert after is not None
    assert after.generation_attempts == 1


def test_real_check_quiet_day_exits_zero(tmp_path: Path, monkeypatch, capsys) -> None:
    from ai_news_agent.scheduling import ScheduleStore

    monkeypatch.setattr("ai_news_agent.cli.load_local_env", lambda **kwargs: None)
    monkeypatch.delenv("AI_NEWS_AGENT_SECRET_KEY", raising=False)
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    monkeypatch.delenv("OPENAI_MODEL", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setattr(
        "ai_news_agent.cli.compose_scheduled_runtime", cli_empty_composition
    )
    db_path = tmp_path / "quiet-cli.db"
    _seed_schedule(db_path, enabled=True, sources=(SourceKind.GITHUB,))
    fixed_now = datetime(2026, 12, 26, 0, 5, tzinfo=UTC)
    monkeypatch.setattr("ai_news_agent.cli._utc_now", lambda: fixed_now)

    buf = io.StringIO()
    code = main(["scheduled-run", "--db-path", str(db_path)], stdout=buf)

    captured = capsys.readouterr()
    assert code == 0
    assert captured.err == ""
    assert buf.getvalue() == "Quiet: no eligible items for 2026-12-26\n"
    row = ScheduleStore(db_path).get_run(date(2026, 12, 26))
    assert row is not None
    assert row.status == "quiet"


def test_real_check_timeout_records_failure_and_frees_lock(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    import time as _time

    from ai_news_agent.scheduling import ScheduleStore
    from ai_news_agent.scheduling.lock import acquire_run_lock

    monkeypatch.setattr("ai_news_agent.cli.load_local_env", lambda **kwargs: None)
    monkeypatch.delenv("AI_NEWS_AGENT_SECRET_KEY", raising=False)
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    monkeypatch.delenv("OPENAI_MODEL", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setattr(
        "ai_news_agent.cli.compose_scheduled_runtime", cli_hang_composition
    )
    monkeypatch.setattr(
        "ai_news_agent.scheduling.runner.DEFAULT_SCHEDULED_TIMEOUT_SECONDS",
        3.0,
    )
    db_path = tmp_path / "hang-cli.db"
    _seed_schedule(db_path, enabled=True, sources=(SourceKind.GITHUB,))
    fixed_now = datetime(2026, 12, 26, 0, 5, tzinfo=UTC)
    monkeypatch.setattr("ai_news_agent.cli._utc_now", lambda: fixed_now)

    started = _time.monotonic()
    buf = io.StringIO()
    code = main(["scheduled-run", "--db-path", str(db_path)], stdout=buf)
    elapsed = _time.monotonic() - started

    captured = capsys.readouterr()
    assert elapsed < 15.0
    assert code == 1
    assert buf.getvalue() == ""
    assert "timeout" in captured.err
    row = ScheduleStore(db_path).get_run(date(2026, 12, 26))
    assert row is not None
    assert row.status == "failed"
    assert row.generation_attempts == 1
    assert row.reason == "timeout"
    with acquire_run_lock(db_path) as reacquired:
        assert reacquired is True


def test_real_check_database_failure_exits_one_with_fixed_stderr_and_releases_lock(
    tmp_path: Path, capsys
) -> None:
    from ai_news_agent.scheduling.lock import acquire_run_lock

    case = tmp_path / "corrupt-real"
    case.mkdir()
    db_path = case / "corrupt.db"
    db_path.write_bytes(b"not a sqlite database")
    before = _file_state(case)

    buf = io.StringIO()
    code = main(["scheduled-run", "--db-path", str(db_path)], stdout=buf)

    captured = capsys.readouterr()
    assert code == 1
    assert buf.getvalue() == ""
    assert "scheduled-run failed: could not update or read the database" in captured.err
    assert "not a database" not in captured.err
    assert "DatabaseError" not in captured.err
    assert db_path.read_bytes() == before["corrupt.db"][0]
    with acquire_run_lock(db_path) as reacquired:
        assert reacquired is True


def test_real_check_invalid_configuration_exits_two_without_echoing_config_and_releases_lock(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    from ai_news_agent.scheduling import ScheduleStore
    from ai_news_agent.scheduling.lock import acquire_run_lock

    db_path = tmp_path / "bad-config-real.db"
    _seed_schedule(db_path, enabled=True, timezone="Not/A_Real_Zone")
    fixed_now = datetime(2026, 12, 26, 0, 5, tzinfo=UTC)
    monkeypatch.setattr("ai_news_agent.cli._utc_now", lambda: fixed_now)

    buf = io.StringIO()
    code = main(["scheduled-run", "--db-path", str(db_path)], stdout=buf)

    captured = capsys.readouterr()
    assert code == 2
    assert buf.getvalue() == ""
    assert "scheduled-run failed: invalid schedule configuration" in captured.err
    assert "Not/A_Real_Zone" not in captured.err
    assert "ZoneInfo" not in captured.err
    schedule = ScheduleStore(db_path).get_schedule()
    assert schedule is not None
    assert schedule.last_checked_at == fixed_now
    with acquire_run_lock(db_path) as reacquired:
        assert reacquired is True


def test_dry_run_invalid_configuration_exits_two_without_echoing_config(
    tmp_path: Path, capsys
) -> None:
    db_path = tmp_path / "bad-config-dry.db"
    _seed_schedule(db_path, enabled=True, timezone="Not/A_Real_Zone")
    before = _file_state(tmp_path)

    buf = io.StringIO()
    code = main(["scheduled-run", "--db-path", str(db_path), "--dry-run"], stdout=buf)

    captured = capsys.readouterr()
    assert code == 2
    assert buf.getvalue() == ""
    assert "scheduled-run failed: invalid schedule configuration" in captured.err
    assert "Not/A_Real_Zone" not in captured.err
    assert "ZoneInfo" not in captured.err
    assert _file_state(tmp_path) == before


def test_dry_run_database_failure_exits_one_with_fixed_safe_error(
    tmp_path: Path, capsys
) -> None:
    case = tmp_path / "corrupt-dry"
    case.mkdir()
    db_path = case / "corrupt.db"
    db_path.write_bytes(b"not a sqlite database")
    before = _file_state(case)

    buf = io.StringIO()
    code = main(["scheduled-run", "--db-path", str(db_path), "--dry-run"], stdout=buf)

    captured = capsys.readouterr()
    assert code == 1
    assert buf.getvalue() == ""
    assert "scheduled-run failed: could not read the database" in captured.err
    assert "not a database" not in captured.err
    assert "DatabaseError" not in captured.err
    assert _file_state(case) == before


def test_real_check_resamples_clock_after_midnight_for_admission(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    from ai_news_agent.scheduling import ScheduleStore
    from ai_news_agent.scheduling.lock import acquire_run_lock

    monkeypatch.setattr("ai_news_agent.cli.load_local_env", lambda **kwargs: None)
    monkeypatch.delenv("AI_NEWS_AGENT_SECRET_KEY", raising=False)
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    monkeypatch.delenv("OPENAI_MODEL", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setattr(
        "ai_news_agent.cli.compose_scheduled_runtime", cli_fake_composition
    )
    db_path = tmp_path / "midnight-cli.db"
    _seed_schedule(
        db_path,
        enabled=True,
        time_of_day=time(23, 0),
        timezone="UTC",
        sources=(SourceKind.GITHUB,),
    )
    clock = iter(
        [
            datetime(2026, 12, 26, 23, 59, tzinfo=UTC),
            datetime(2026, 12, 27, 0, 1, tzinfo=UTC),
            datetime(2026, 12, 27, 0, 1, tzinfo=UTC),
        ]
    )
    monkeypatch.setattr("ai_news_agent.cli._utc_now", lambda: next(clock))

    buf = io.StringIO()
    code = main(["scheduled-run", "--db-path", str(db_path)], stdout=buf)

    captured = capsys.readouterr()
    assert code == 0
    assert captured.err == ""
    assert buf.getvalue() == (
        "Not due: no eligible run now; next due 2026-12-27T23:00:00+00:00\n"
    )
    store = ScheduleStore(db_path)
    assert store.get_run(date(2026, 12, 26)) is None
    assert store.get_run(date(2026, 12, 27)) is None
    with acquire_run_lock(db_path) as reacquired:
        assert reacquired is True


def _persist_usable_scheduled_digest(db_path: Path, *, day: date) -> int:
    from ai_news_agent.models import Digest, DigestEntry, FollowUpAction

    generated_at = datetime(2026, 12, 26, 8, 1, tzinfo=UTC)
    item = _cli_items()[0]
    entry = DigestEntry(
        source_kind=SourceKind.GITHUB,
        source_id=item.source_id,
        title=item.title,
        source_name="GitHub",
        source_url=item.url,
        summary="Saved summary",
        why_it_matters="Saved why",
        background_knowledge="Saved bg",
        follow_up_action=FollowUpAction.READ,
    )
    digest = Digest(
        generated_at=generated_at,
        entries=[entry],
        topics=[],
        timeframe=None,
    )
    return DigestStore(db_path).save_digest_bundle(
        requested_at=generated_at,
        timeframe=None,
        topics=[],
        connector_names=["github"],
        items=[item],
        warnings=[],
        ranked=[],
        digest=digest,
        scheduled_date=day,
    )


def test_preview_reports_due_for_generating_run_without_marker_and_retryable_attempts(
    tmp_path: Path,
) -> None:
    from ai_news_agent.scheduling.preview import DryRunResult, dry_run

    db_path = tmp_path / "generating-no-marker.db"
    _seed_schedule(
        db_path,
        enabled=True,
        time_of_day=time(8, 0),
        timezone="UTC",
        sources=(SourceKind.GITHUB,),
        runs=(
            (
                date(2026, 12, 26),
                {
                    "status": "generating",
                    "generation_attempts": 1,
                    "scheduled_for": datetime(2026, 12, 26, 8, 0, tzinfo=UTC),
                    "collected_at": datetime(2026, 12, 26, 8, 0, tzinfo=UTC),
                },
            ),
        ),
    )
    before = _file_state(tmp_path)

    result = dry_run(db_path, now=datetime(2026, 12, 26, 8, 30, tzinfo=UTC))

    assert result == DryRunResult(
        due=True,
        reason="due",
        action="run_scheduled_check",
        next_due_at=datetime(2026, 12, 26, 8, 0, tzinfo=UTC),
    )
    assert _file_state(tmp_path) == before


def test_preview_generating_run_without_stored_due_time_uses_effective_due(
    tmp_path: Path,
) -> None:
    from ai_news_agent.scheduling.preview import DryRunResult, dry_run

    db_path = tmp_path / "generating-no-due.db"
    _seed_schedule(
        db_path,
        enabled=True,
        time_of_day=time(8, 0),
        timezone="UTC",
        sources=(SourceKind.GITHUB,),
        runs=(
            (
                date(2026, 12, 26),
                {"status": "generating", "generation_attempts": 1},
            ),
        ),
    )

    result = dry_run(db_path, now=datetime(2026, 12, 26, 8, 30, tzinfo=UTC))

    assert result == DryRunResult(
        due=True,
        reason="due",
        action="run_scheduled_check",
        next_due_at=datetime(2026, 12, 26, 8, 0, tzinfo=UTC),
    )


def test_preview_reports_not_due_for_generating_run_at_attempt_limit_without_marker(
    tmp_path: Path,
) -> None:
    from ai_news_agent.scheduling.preview import DryRunResult, dry_run

    db_path = tmp_path / "generating-exhausted.db"
    _seed_schedule(
        db_path,
        enabled=True,
        time_of_day=time(8, 0),
        timezone="UTC",
        sources=(SourceKind.GITHUB,),
        runs=(
            (
                date(2026, 12, 26),
                {
                    "status": "generating",
                    "generation_attempts": 2,
                    "scheduled_for": datetime(2026, 12, 26, 8, 0, tzinfo=UTC),
                },
            ),
        ),
    )

    result = dry_run(db_path, now=datetime(2026, 12, 26, 8, 30, tzinfo=UTC))

    assert result == DryRunResult(
        due=False,
        reason="not_due",
        action="none",
        next_due_at=datetime(2026, 12, 27, 8, 0, tzinfo=UTC),
    )


def test_preview_respects_active_from_for_crashed_generating_run(
    tmp_path: Path,
) -> None:
    from ai_news_agent.scheduling.preview import DryRunResult, dry_run

    db_path = tmp_path / "generating-superseded.db"
    active_from = datetime(2026, 12, 27, 8, 0, tzinfo=UTC)
    _seed_schedule(
        db_path,
        enabled=True,
        time_of_day=time(8, 0),
        timezone="UTC",
        active_from=active_from,
        sources=(SourceKind.GITHUB,),
        runs=(
            (
                date(2026, 12, 26),
                {
                    "status": "generating",
                    "generation_attempts": 1,
                    "scheduled_for": datetime(2026, 12, 26, 8, 0, tzinfo=UTC),
                    "collected_at": datetime(2026, 12, 26, 8, 0, tzinfo=UTC),
                },
            ),
        ),
    )
    before = _file_state(tmp_path)

    result = dry_run(db_path, now=datetime(2026, 12, 26, 8, 30, tzinfo=UTC))

    assert result == DryRunResult(
        due=False,
        reason="not_due",
        action="none",
        next_due_at=datetime(2026, 12, 27, 8, 0, tzinfo=UTC),
    )
    assert _file_state(tmp_path) == before


def test_preview_reports_not_due_for_generating_run_with_usable_digest(
    tmp_path: Path,
) -> None:
    from ai_news_agent.scheduling.preview import DryRunResult, dry_run

    db_path = tmp_path / "generating-with-marker.db"
    day = date(2026, 12, 26)
    _seed_schedule(
        db_path,
        enabled=True,
        time_of_day=time(8, 0),
        timezone="UTC",
        sources=(SourceKind.GITHUB,),
    )
    usable_run_id = _persist_usable_scheduled_digest(db_path, day=day)
    assert usable_run_id > 0
    _seed_schedule(
        db_path,
        enabled=True,
        time_of_day=time(8, 0),
        timezone="UTC",
        sources=(SourceKind.GITHUB,),
        runs=(
            (
                day,
                {
                    "status": "generating",
                    "generation_attempts": 1,
                    "scheduled_for": datetime(2026, 12, 26, 8, 0, tzinfo=UTC),
                },
            ),
        ),
    )

    result = dry_run(db_path, now=datetime(2026, 12, 26, 8, 30, tzinfo=UTC))

    assert result == DryRunResult(
        due=False,
        reason="not_due",
        action="none",
        next_due_at=datetime(2026, 12, 27, 8, 0, tzinfo=UTC),
    )


def test_cli_dry_run_generating_without_marker_reports_due_and_leaves_db_unchanged(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    db_path = tmp_path / "generating-dry-cli.db"
    _seed_schedule(
        db_path,
        enabled=True,
        time_of_day=time(8, 0),
        timezone="UTC",
        sources=(SourceKind.GITHUB,),
        runs=(
            (
                date(2026, 12, 26),
                {
                    "status": "generating",
                    "generation_attempts": 1,
                    "scheduled_for": datetime(2026, 12, 26, 8, 0, tzinfo=UTC),
                    "collected_at": datetime(2026, 12, 26, 8, 0, tzinfo=UTC),
                },
            ),
        ),
    )
    before = _file_state(tmp_path)
    monkeypatch.setattr(
        "ai_news_agent.cli._utc_now",
        lambda: datetime(2026, 12, 26, 8, 30, tzinfo=UTC),
    )

    buf = io.StringIO()
    code = main(["scheduled-run", "--db-path", str(db_path), "--dry-run"], stdout=buf)

    captured = capsys.readouterr()
    assert code == 0
    assert captured.err == ""
    assert buf.getvalue() == (
        "Due: scheduled time reached; would run the scheduled check\n"
    )
    assert _file_state(tmp_path) == before


def test_real_check_after_exhausted_attempts_exits_zero_as_not_due(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    from ai_news_agent.scheduling import ScheduleStore
    from ai_news_agent.scheduling.lock import acquire_run_lock

    monkeypatch.setattr("ai_news_agent.cli.load_local_env", lambda **kwargs: None)
    monkeypatch.delenv("AI_NEWS_AGENT_SECRET_KEY", raising=False)
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    monkeypatch.delenv("OPENAI_MODEL", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    db_path = tmp_path / "exhausted-cli.db"
    collected_at = datetime(2026, 12, 26, 8, 1, tzinfo=UTC)
    _seed_schedule(
        db_path,
        enabled=True,
        time_of_day=time(8, 0),
        timezone="UTC",
        sources=(SourceKind.GITHUB,),
        runs=(
            (
                date(2026, 12, 26),
                {
                    "status": "failed",
                    "generation_attempts": 2,
                    "scheduled_for": datetime(2026, 12, 26, 8, 0, tzinfo=UTC),
                    "collected_at": collected_at,
                    "failed_sources": (SourceKind.GITHUB,),
                    "reason": "source_failed",
                },
            ),
        ),
    )
    fixed_now = datetime(2026, 12, 26, 8, 25, tzinfo=UTC)
    monkeypatch.setattr("ai_news_agent.cli._utc_now", lambda: fixed_now)

    buf = io.StringIO()
    code = main(["scheduled-run", "--db-path", str(db_path)], stdout=buf)

    captured = capsys.readouterr()
    assert code == 0
    assert captured.err == ""
    assert buf.getvalue() == (
        "Not due: generation attempts exhausted for 2026-12-26; no work\n"
    )
    row = ScheduleStore(db_path).get_run(date(2026, 12, 26))
    assert row is not None
    assert row.status == "failed"
    assert row.generation_attempts == 2
    assert row.reason == "source_failed"
    assert row.failed_sources == (SourceKind.GITHUB,)
    assert row.collected_at == collected_at
    with acquire_run_lock(db_path) as reacquired:
        assert reacquired is True


def test_real_check_lock_failure_exits_one_with_fixed_safe_stderr(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    from contextlib import contextmanager

    db_path = tmp_path / "lock-fail.db"
    _seed_schedule(db_path, enabled=True)

    @contextmanager
    def broken_lock(_db_path: str | Path):
        raise OSError("permission denied on secret path")
        yield False

    monkeypatch.setattr("ai_news_agent.cli.acquire_run_lock", broken_lock)

    buf = io.StringIO()
    code = main(["scheduled-run", "--db-path", str(db_path)], stdout=buf)

    captured = capsys.readouterr()
    assert code == 1
    assert buf.getvalue() == ""
    assert (
        "scheduled-run failed: could not update or read the database"
        in captured.err
    )
    assert "permission denied" not in captured.err
    assert "secret path" not in captured.err


# ---------------------------------------------------------------------------
# T9 delivery in scheduled-run with fake SMTP, WeCom, and Twilio servers
# ---------------------------------------------------------------------------


class _CliDeliveryWarningConnector:
    def __init__(self, name: str, *, items: list | None = None, warnings: list | None = None) -> None:
        self._name = name
        self._items = list(items or [])
        self._warnings = list(warnings or [])

    def name(self) -> str:
        return self._name

    async def collect(self, request):  # noqa: ANN001, ARG002
        from ai_news_agent.connectors.base import ConnectorResult

        return ConnectorResult(
            items=list(self._items),
            warnings=list(self._warnings),
            raw_count=len(self._items),
        )

    async def aclose(self) -> None:
        return None


def _cli_juya_story_items(count: int, *, long_title: bool = False) -> list:
    from ai_news_agent.models import NewsItem

    now = datetime(2026, 6, 16, 12, 0, tzinfo=UTC)
    title_prefix = "Long headline " + ("x" * 180) + " " if long_title else "story "
    return [
        NewsItem(
            source=SourceKind.JUYA,
            source_id=f"cli-juya-story-{i}",
            url=f"https://daily.juya.uk/2026/06/16/#story-{i}",
            title=f"{title_prefix}{i}",
            collected_at=now,
            raw_snippet=f"Evidence for story {i}",
            source_evidence={
                "juya_item_type": "story",
                "story_number": i,
                "issue_id": "juya-rss-issue-1",
                "issue_lead_title": "2026-06-16",
            },
        )
        for i in range(1, count + 1)
    ]


def cli_long_juya_all_composition(db_path, request):  # noqa: ANN001, ARG001
    connector = _CliStubConnector(
        "juya", _cli_juya_story_items(34, long_title=True)
    )
    return [connector], _CliStubModel()


def cli_partial_composition(db_path, request):  # noqa: ANN001, ARG001
    from ai_news_agent.models import ConnectorWarning

    juya = _CliDeliveryWarningConnector(
        "juya",
        items=_cli_juya_story_items(1),
        warnings=[
            ConnectorWarning(
                connector="juya",
                code="auth_rejected",
                message="juya reported auth_rejected",
            )
        ],
    )

    class _RaisingConnector:
        def name(self) -> str:
            return "github"

        async def collect(self, request):  # noqa: ANN001, ARG002
            raise RuntimeError("github collection failed")

        async def aclose(self) -> None:
            return None

    return [juya, _RaisingConnector()], _CliStubModel()


class _FakeProviderHTTP:
    """Loopback HTTP server impersonating WeCom and Twilio endpoints."""

    def __init__(self) -> None:
        self.requests: list[dict] = []
        self.wecom_requests: list[dict] = []
        self.twilio_approval_requests: list[dict] = []
        self.twilio_messages: list[dict] = []
        self.wecom_status = 200
        self.wecom_body = b'{"errcode":0,"errmsg":"ok"}'
        self.approval_status = "approved"
        self.approval_http_status = 200
        self.template_id = "HX" + "a" * 32
        self.account_sid = "AC" + "b" * 32
        owner = self

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def _handle(self, method: str) -> None:
                length = int(self.headers.get("Content-Length", "0") or 0)
                raw = self.rfile.read(length) if length else b""
                record = {
                    "method": method,
                    "path": self.path,
                    "headers": dict(self.headers.items()),
                    "body": raw,
                }
                owner.requests.append(record)
                status = 200
                body = b"{}"
                if self.path.startswith("/cgi-bin/webhook/send"):
                    owner.wecom_requests.append(record)
                    status = owner.wecom_status
                    body = owner.wecom_body
                elif "/ApprovalRequests" in self.path:
                    owner.twilio_approval_requests.append(record)
                    status = owner.approval_http_status
                    body = json.dumps(
                        {
                            "sid": owner.template_id,
                            "account_sid": owner.account_sid,
                            "whatsapp": {"status": owner.approval_status},
                        }
                    ).encode("utf-8")
                elif self.path.endswith("/Messages.json"):
                    owner.twilio_messages.append(record)
                    status = 201
                    body = json.dumps(
                        {"sid": "SM" + "c" * 32, "status": "queued"}
                    ).encode("utf-8")
                else:
                    status = 404
                    body = b"{}"
                try:
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.write(body)
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass

            def do_GET(self) -> None:  # noqa: N802
                self._handle("GET")

            def do_POST(self) -> None:  # noqa: N802
                self._handle("POST")

            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                return

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._server.daemon_threads = True
        self._thread = threading.Thread(
            target=self._server.serve_forever, daemon=True
        )
        self._thread.start()

    @property
    def base_url(self) -> str:
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}"

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2)

    def __enter__(self) -> "_FakeProviderHTTP":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


def _forward_handler(base_url: str):
    import httpx

    def handler(request: httpx.Request) -> httpx.Response:
        target = base_url.rstrip("/") + request.url.path
        if request.url.query:
            target += "?" + request.url.query.decode("ascii")
        headers: dict[str, str] = {}
        content_type = request.headers.get("content-type")
        if content_type:
            headers["Content-Type"] = content_type
        with httpx.Client(timeout=5.0, trust_env=False) as client:
            response = client.request(
                request.method,
                target,
                content=request.read(),
                headers=headers,
            )
        return httpx.Response(
            response.status_code,
            content=response.content,
            headers={
                "Content-Type": response.headers.get(
                    "content-type", "application/json"
                )
            },
        )

    return handler


def cli_fake_delivery_factory(db_path):  # noqa: ANN001
    """Spawn-worker composition: real channels wired to loopback fake servers."""
    import os
    import ssl

    import httpx

    from ai_news_agent.credentials import CredentialsProvider, key_file_path_for
    from ai_news_agent.delivery.channel import ChannelRegistry
    from ai_news_agent.delivery.email import EmailChannel
    from ai_news_agent.delivery.whatsapp import WhatsAppChannel
    from ai_news_agent.delivery.wecom import WeComChannel
    from ai_news_agent.scheduling.runner import DeliveryRuntime

    db = Path(db_path)
    provider = CredentialsProvider(db, key_file=key_file_path_for(db))
    ca_path = os.environ.get("T9_FAKE_CA_CERT", "")
    ssl_context = (
        ssl.create_default_context(cafile=ca_path) if ca_path else None
    )
    email_channel = EmailChannel(
        provider, timeout=5.0, ssl_context=ssl_context
    )
    wecom_url = os.environ.get("T9_FAKE_WECOM_URL", "")
    wecom_channel = WeComChannel(
        provider,
        transport=httpx.MockTransport(_forward_handler(wecom_url))
        if wecom_url
        else None,
        timeout=5.0,
    )
    twilio_url = os.environ.get("T9_FAKE_TWILIO_URL", "")
    whatsapp_channel = WhatsAppChannel(
        provider,
        transport=httpx.MockTransport(_forward_handler(twilio_url))
        if twilio_url
        else None,
        timeout=5.0,
    )
    registry = ChannelRegistry(
        {
            "email": email_channel,
            "wecom": wecom_channel,
            "whatsapp": whatsapp_channel,
        }
    )
    raw_now = os.environ.get("T9_FAKE_NOW", "")
    now_fn = (
        (lambda: datetime.fromisoformat(raw_now)) if raw_now else None
    )
    return DeliveryRuntime(registry=registry, now_fn=now_fn)


@pytest.fixture(scope="module")
def t9_smtp_tls(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Path]:
    from test_delivery_email import _write_self_signed

    directory = tmp_path_factory.mktemp("t9-smtp-certs")
    return _write_self_signed(
        directory, "t9good", ip_addresses=("127.0.0.1",)
    )


def _set_cli_now(monkeypatch, clock: dict[str, datetime], now: datetime) -> None:
    clock["now"] = now
    monkeypatch.setenv("T9_FAKE_NOW", now.isoformat())


def _configure_cli_fake_env(
    monkeypatch,
    *,
    cert_path: Path,
    http_base_url: str,
    clock: dict[str, datetime],
    now: datetime,
    composition=None,  # noqa: ANN001
) -> str:
    from cryptography.fernet import Fernet

    monkeypatch.setattr("ai_news_agent.cli.load_local_env", lambda **kwargs: None)
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    monkeypatch.delenv("OPENAI_MODEL", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    for name in (
        "SMTP_PASSWORD",
        "WECOM_WEBHOOK_URL",
        "TWILIO_ACCOUNT_SID",
        "TWILIO_AUTH_TOKEN",
    ):
        monkeypatch.delenv(name, raising=False)
    secret_key = Fernet.generate_key().decode()
    monkeypatch.setenv("AI_NEWS_AGENT_SECRET_KEY", secret_key)
    monkeypatch.setenv("T9_FAKE_CA_CERT", str(cert_path))
    monkeypatch.setenv("T9_FAKE_WECOM_URL", http_base_url)
    monkeypatch.setenv("T9_FAKE_TWILIO_URL", http_base_url)
    monkeypatch.setattr(
        "ai_news_agent.cli.compose_scheduled_runtime",
        composition or cli_fake_composition,
    )
    monkeypatch.setattr(
        "ai_news_agent.cli.compose_scheduled_delivery",
        cli_fake_delivery_factory,
    )
    monkeypatch.setattr(
        "ai_news_agent.cli._utc_now", lambda: clock["now"]
    )
    _set_cli_now(monkeypatch, clock, now)
    return secret_key


def _enable_email_channel(
    db_path: Path,
    *,
    port: int,
    now: datetime,
    tls_mode: str = "implicit",
    password: str = "smtp-secret-password-123",
    host: str = "127.0.0.1",
) -> None:
    from ai_news_agent.credentials import CredentialsProvider, key_file_path_for
    from ai_news_agent.delivery.email import email_destination_fingerprint
    from ai_news_agent.scheduling import ChannelConfig, ScheduleStore
    from ai_news_agent.scheduling.models import EmailSettings

    request_config = _email_config_for(host, port, tls_mode, now)
    provider = CredentialsProvider(
        db_path, key_file=key_file_path_for(db_path)
    )
    provider.save_smtp_config(request_config, password=password)


def _email_config_for(
    host: str, port: int, tls_mode: str, now: datetime
):
    from ai_news_agent.delivery.email import email_destination_fingerprint
    from ai_news_agent.scheduling import ChannelConfig
    from ai_news_agent.scheduling.models import EmailSettings

    recipient = "owner@example.com"
    return ChannelConfig(
        channel="email",
        enabled=True,
        settings=EmailSettings(
            host=host,
            port=port,
            tls_mode=tls_mode,  # type: ignore[arg-type]
            username="news",
            sender="news@example.com",
            recipient=recipient,
        ),
        destination_fingerprint=email_destination_fingerprint(recipient),
        confirmed_at=now,
    )


def _enable_wecom_channel(db_path: Path, *, url: str, now: datetime) -> None:
    from ai_news_agent.delivery.wecom import wecom_destination_fingerprint
    from ai_news_agent.scheduling import ChannelConfig, ScheduleStore
    from ai_news_agent.scheduling.models import WeComSettings

    config = ChannelConfig(
        channel="wecom",
        enabled=True,
        settings=WeComSettings(),
        destination_fingerprint=wecom_destination_fingerprint(url),
        confirmed_at=now,
    )
    ScheduleStore(db_path).save_channel(config, at=now)


def _enable_whatsapp_channel(
    db_path: Path,
    *,
    now: datetime,
    sender: str = "+14155550100",
    template_id: str | None = None,
    destination: str = "+15551234567",
    enabled: bool = True,
    confirmed: bool = True,
) -> None:
    from ai_news_agent.delivery.whatsapp import whatsapp_destination_fingerprint
    from ai_news_agent.scheduling import ChannelConfig, ScheduleStore
    from ai_news_agent.scheduling.models import WhatsAppSettings

    template = template_id or ("HX" + "a" * 32)
    fingerprint = (
        whatsapp_destination_fingerprint(sender, template, destination)
        if confirmed
        else None
    )
    config = ChannelConfig(
        channel="whatsapp",
        enabled=enabled,
        settings=WhatsAppSettings(
            sender=sender,
            template_id=template,
            destination=destination,
        ),
        destination_fingerprint=fingerprint,
        confirmed_at=now if confirmed else None,
    )
    ScheduleStore(db_path).save_channel(config, at=now)


def test_cli_scheduled_run_delivers_each_confirmed_channel_once(
    tmp_path: Path, monkeypatch, capsys, t9_smtp_tls: tuple[Path, Path]
) -> None:
    from test_delivery_email import FakeSMTPServer

    from ai_news_agent.scheduling import ScheduleStore

    cert, key = t9_smtp_tls
    now = datetime(2026, 12, 26, 8, 0, tzinfo=UTC)
    clock = {"now": now}
    with FakeSMTPServer(
        implicit_tls=True, certfile=str(cert), keyfile=str(key)
    ) as smtp, _FakeProviderHTTP() as http:
        http.template_id = "HX" + "a" * 32
        http.account_sid = "AC" + "b" * 32
        db_path = tmp_path / "deliver-all.db"
        _seed_schedule(
            db_path,
            enabled=True,
            time_of_day=time(8, 0),
            timezone="UTC",
            sources=(SourceKind.GITHUB,),
        )
        _configure_cli_fake_env(
            monkeypatch,
            cert_path=cert,
            http_base_url=http.base_url,
            clock=clock,
            now=now,
        )
        _enable_email_channel(
            db_path, port=smtp.port, now=now, password="smtp-secret-pass-1"
        )
        webhook = (
            "https://qyapi.weixin.qq.com/cgi-bin/webhook/send"
            "?key=t9-webhook-key-0123456789"
        )
        monkeypatch.setenv("WECOM_WEBHOOK_URL", webhook)
        _enable_wecom_channel(db_path, url=webhook, now=now)
        monkeypatch.setenv("TWILIO_ACCOUNT_SID", http.account_sid)
        monkeypatch.setenv("TWILIO_AUTH_TOKEN", "twilio-secret-token-42")
        _enable_whatsapp_channel(
            db_path, now=now, template_id=http.template_id
        )

        buf = io.StringIO()
        code = main(
            ["scheduled-run", "--db-path", str(db_path)], stdout=buf
        )
        captured = capsys.readouterr()

        assert code == 0
        assert captured.err == ""
        output = buf.getvalue()
        assert output.startswith(
            "Generated: scheduled digest saved for 2026-12-26\n"
        )
        for channel in ("email", "wecom", "whatsapp"):
            assert f"Delivery {channel}: accepted by provider" in output
        assert "delivered" not in output.lower()
        for secret in (
            "smtp-secret-pass-1",
            "t9-webhook-key-0123456789",
            "twilio-secret-token-42",
        ):
            assert secret not in output
            assert secret not in captured.err
        assert smtp.data_complete is True
        assert len(http.wecom_requests) == 1
        assert len(http.twilio_messages) == 1
        assert len(http.twilio_approval_requests) == 1
        store = ScheduleStore(db_path)
        for channel in ("email", "wecom", "whatsapp"):
            record = store.get_scheduled_delivery(
                date(2026, 12, 26), channel
            )
            assert record is not None
            assert record.status == "accepted"
            assert record.attempt_count == 1

        _set_cli_now(monkeypatch, clock, datetime(2026, 12, 26, 8, 15, tzinfo=UTC))
        connections = smtp.connections
        buf2 = io.StringIO()
        code2 = main(
            ["scheduled-run", "--db-path", str(db_path)], stdout=buf2
        )
        captured2 = capsys.readouterr()
        assert code2 == 0
        assert captured2.err == ""
        assert smtp.connections == connections == 1
        assert len(http.wecom_requests) == 1
        assert len(http.twilio_messages) == 1
        assert "accepted by provider" not in buf2.getvalue()
        assert store.get_run(date(2026, 12, 26)).generation_attempts == 1


def test_cli_temporary_email_rejection_retries_without_regenerating_or_resending_wecom(
    tmp_path: Path, monkeypatch, capsys, t9_smtp_tls: tuple[Path, Path]
) -> None:
    from test_delivery_email import FakeSMTPServer

    from ai_news_agent.scheduling import ScheduleStore

    cert, key = t9_smtp_tls
    now = datetime(2026, 12, 26, 8, 0, tzinfo=UTC)
    clock = {"now": now}
    with FakeSMTPServer(
        implicit_tls=True, certfile=str(cert), keyfile=str(key)
    ) as smtp, _FakeProviderHTTP() as http:
        smtp.rcpt_reply = b"451 4.3.0 temporary failure marker-rcpt"
        db_path = tmp_path / "retry-email.db"
        _seed_schedule(
            db_path,
            enabled=True,
            time_of_day=time(8, 0),
            timezone="UTC",
            sources=(SourceKind.GITHUB,),
        )
        _configure_cli_fake_env(
            monkeypatch,
            cert_path=cert,
            http_base_url=http.base_url,
            clock=clock,
            now=now,
        )
        _enable_email_channel(
            db_path, port=smtp.port, now=now, password="smtp-secret-pass-2"
        )
        webhook = (
            "https://qyapi.weixin.qq.com/cgi-bin/webhook/send"
            "?key=t9-webhook-key-retry-01"
        )
        monkeypatch.setenv("WECOM_WEBHOOK_URL", webhook)
        _enable_wecom_channel(db_path, url=webhook, now=now)
        store = ScheduleStore(db_path)

        buf = io.StringIO()
        code = main(
            ["scheduled-run", "--db-path", str(db_path)], stdout=buf
        )
        captured = capsys.readouterr()
        assert code == 0
        assert captured.err == ""
        output = buf.getvalue()
        assert "Delivery wecom: accepted by provider" in output
        assert "Delivery email: temporary failure" in output
        email_record = store.get_scheduled_delivery(
            date(2026, 12, 26), "email"
        )
        assert email_record is not None
        assert email_record.status == "retryable"
        assert email_record.attempt_count == 1
        assert email_record.next_attempt_at == datetime(
            2026, 12, 26, 8, 15, tzinfo=UTC
        )
        wecom_record = store.get_scheduled_delivery(
            date(2026, 12, 26), "wecom"
        )
        assert wecom_record is not None
        assert wecom_record.status == "accepted"
        assert smtp.connections == 1
        assert len(http.wecom_requests) == 1
        run_id = store.get_run(date(2026, 12, 26)).run_id

        _set_cli_now(monkeypatch, clock, datetime(2026, 12, 26, 8, 14, tzinfo=UTC))
        buf2 = io.StringIO()
        code2 = main(
            ["scheduled-run", "--db-path", str(db_path)], stdout=buf2
        )
        captured2 = capsys.readouterr()
        assert code2 == 0
        assert captured2.err == ""
        assert smtp.connections == 1
        assert len(http.wecom_requests) == 1
        assert "accepted by provider" not in buf2.getvalue()
        email_record = store.get_scheduled_delivery(
            date(2026, 12, 26), "email"
        )
        assert email_record is not None
        assert email_record.status == "retryable"
        assert email_record.attempt_count == 1

        smtp.rcpt_reply = b"250 2.1.5 recipient ok marker-rcpt"
        _set_cli_now(monkeypatch, clock, datetime(2026, 12, 26, 8, 15, tzinfo=UTC))
        buf3 = io.StringIO()
        code3 = main(
            ["scheduled-run", "--db-path", str(db_path)], stdout=buf3
        )
        captured3 = capsys.readouterr()
        assert code3 == 0
        assert captured3.err == ""
        assert "Delivery email: accepted by provider" in buf3.getvalue()
        assert smtp.connections == 2
        assert len(http.wecom_requests) == 1
        email_record = store.get_scheduled_delivery(
            date(2026, 12, 26), "email"
        )
        assert email_record is not None
        assert email_record.status == "accepted"
        assert email_record.attempt_count == 2
        assert store.get_run(date(2026, 12, 26)).generation_attempts == 1
        assert store.get_run(date(2026, 12, 26)).run_id == run_id
        con = sqlite3.connect(db_path)
        try:
            assert con.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 1
        finally:
            con.close()


def test_cli_unknown_send_outcome_exits_nonzero_and_is_never_retried(
    tmp_path: Path, monkeypatch, capsys, t9_smtp_tls: tuple[Path, Path]
) -> None:
    from test_delivery_email import FakeSMTPServer

    from ai_news_agent.scheduling import ScheduleStore

    cert, key = t9_smtp_tls
    now = datetime(2026, 12, 26, 8, 0, tzinfo=UTC)
    clock = {"now": now}
    with FakeSMTPServer(
        implicit_tls=True,
        certfile=str(cert),
        keyfile=str(key),
        drop_after_terminator=True,
    ) as smtp, _FakeProviderHTTP() as http:
        db_path = tmp_path / "unknown-send.db"
        _seed_schedule(
            db_path,
            enabled=True,
            time_of_day=time(8, 0),
            timezone="UTC",
            sources=(SourceKind.GITHUB,),
        )
        _configure_cli_fake_env(
            monkeypatch,
            cert_path=cert,
            http_base_url=http.base_url,
            clock=clock,
            now=now,
        )
        _enable_email_channel(
            db_path, port=smtp.port, now=now, password="smtp-secret-pass-3"
        )
        webhook = (
            "https://qyapi.weixin.qq.com/cgi-bin/webhook/send"
            "?key=t9-webhook-key-unknown"
        )
        monkeypatch.setenv("WECOM_WEBHOOK_URL", webhook)
        _enable_wecom_channel(db_path, url=webhook, now=now)
        store = ScheduleStore(db_path)

        buf = io.StringIO()
        code = main(
            ["scheduled-run", "--db-path", str(db_path)], stdout=buf
        )
        captured = capsys.readouterr()
        assert code == 1
        output = buf.getvalue()
        assert "Delivery email: unknown outcome" in output
        assert "Delivery wecom: accepted by provider" in output
        email_record = store.get_scheduled_delivery(
            date(2026, 12, 26), "email"
        )
        assert email_record is not None
        assert email_record.status == "unknown"
        assert email_record.attempt_count == 1
        wecom_record = store.get_scheduled_delivery(
            date(2026, 12, 26), "wecom"
        )
        assert wecom_record is not None
        assert wecom_record.status == "accepted"
        assert smtp.connections == 1
        assert len(http.wecom_requests) == 1

        _set_cli_now(monkeypatch, clock, datetime(2026, 12, 26, 8, 15, tzinfo=UTC))
        buf2 = io.StringIO()
        code2 = main(
            ["scheduled-run", "--db-path", str(db_path)], stdout=buf2
        )
        captured2 = capsys.readouterr()
        assert code2 == 0
        assert captured2.err == ""
        assert smtp.connections == 1
        assert len(http.wecom_requests) == 1
        email_record = store.get_scheduled_delivery(
            date(2026, 12, 26), "email"
        )
        assert email_record is not None
        assert email_record.status == "unknown"
        assert email_record.attempt_count == 1

        monkeypatch.setattr(
            "ai_news_agent.cli.compose_scheduled_runtime",
            cli_empty_composition,
        )
        _set_cli_now(monkeypatch, clock, datetime(2026, 12, 27, 8, 5, tzinfo=UTC))
        buf3 = io.StringIO()
        code3 = main(
            ["scheduled-run", "--db-path", str(db_path)], stdout=buf3
        )
        captured3 = capsys.readouterr()
        assert code3 == 0
        assert captured3.err == ""
        assert buf3.getvalue().startswith("Quiet:")
        assert smtp.connections == 1
        assert len(http.wecom_requests) == 1
        email_record = store.get_scheduled_delivery(
            date(2026, 12, 26), "email"
        )
        assert email_record is not None
        assert email_record.status == "unknown"


def test_cli_smtp_auth_rejection_marks_health_and_temporary_failure_does_not(
    tmp_path: Path, monkeypatch, capsys, t9_smtp_tls: tuple[Path, Path]
) -> None:
    from test_delivery_email import FakeSMTPServer

    from ai_news_agent.scheduling import ScheduleStore

    cert, key = t9_smtp_tls
    now = datetime(2026, 12, 26, 8, 0, tzinfo=UTC)
    clock = {"now": now}
    with FakeSMTPServer(
        implicit_tls=True,
        certfile=str(cert),
        keyfile=str(key),
        auth_statuses=[535],
    ) as smtp, _FakeProviderHTTP() as http:
        db_path = tmp_path / "auth-reject.db"
        _seed_schedule(
            db_path,
            enabled=True,
            time_of_day=time(8, 0),
            timezone="UTC",
            sources=(SourceKind.GITHUB,),
        )
        _configure_cli_fake_env(
            monkeypatch,
            cert_path=cert,
            http_base_url=http.base_url,
            clock=clock,
            now=now,
        )
        password = "smtp-auth-secret-987"
        _enable_email_channel(
            db_path, port=smtp.port, now=now, password=password
        )

        buf = io.StringIO()
        code = main(
            ["scheduled-run", "--db-path", str(db_path)], stdout=buf
        )
        captured = capsys.readouterr()
        assert code == 1
        assert password not in buf.getvalue()
        assert password not in captured.err
        record = ScheduleStore(db_path).get_scheduled_delivery(
            date(2026, 12, 26), "email"
        )
        assert record is not None
        assert record.status == "failed"
        assert record.attempt_count == 1
        assert password not in (record.error_summary or "")
        con = sqlite3.connect(db_path)
        try:
            health = con.execute(
                "SELECT source, result, kind FROM credential_health "
                "WHERE source = 'smtp' ORDER BY id DESC LIMIT 1"
            ).fetchone()
        finally:
            con.close()
        assert health == ("smtp", "auth_error", "connector")

    # A connection failure/timeout must not change credential health.
    with FakeSMTPServer(
        implicit_tls=True,
        certfile=str(cert),
        keyfile=str(key),
        drop_at="ehlo",
    ) as smtp, _FakeProviderHTTP() as http:
        db_path = tmp_path / "temp-failure.db"
        _seed_schedule(
            db_path,
            enabled=True,
            time_of_day=time(8, 0),
            timezone="UTC",
            sources=(SourceKind.GITHUB,),
        )
        _configure_cli_fake_env(
            monkeypatch,
            cert_path=cert,
            http_base_url=http.base_url,
            clock=clock,
            now=now,
        )
        _enable_email_channel(
            db_path, port=smtp.port, now=now, password="smtp-temp-pass-11"
        )
        buf = io.StringIO()
        code = main(
            ["scheduled-run", "--db-path", str(db_path)], stdout=buf
        )
        assert code == 0
        con = sqlite3.connect(db_path)
        try:
            rows = con.execute(
                "SELECT COUNT(*) FROM credential_health WHERE source = 'smtp'"
            ).fetchone()[0]
        finally:
            con.close()
        assert rows == 0


def test_cli_unreadable_smtp_password_blocks_email_only(
    tmp_path: Path, monkeypatch, capsys, t9_smtp_tls: tuple[Path, Path]
) -> None:
    from cryptography.fernet import Fernet
    from test_delivery_email import FakeSMTPServer

    from ai_news_agent.scheduling import ScheduleStore

    cert, key = t9_smtp_tls
    now = datetime(2026, 12, 26, 8, 0, tzinfo=UTC)
    clock = {"now": now}
    with FakeSMTPServer(
        implicit_tls=True, certfile=str(cert), keyfile=str(key)
    ) as smtp, _FakeProviderHTTP() as http:
        db_path = tmp_path / "unreadable-smtp.db"
        _seed_schedule(
            db_path,
            enabled=True,
            time_of_day=time(8, 0),
            timezone="UTC",
            sources=(SourceKind.GITHUB,),
        )
        _configure_cli_fake_env(
            monkeypatch,
            cert_path=cert,
            http_base_url=http.base_url,
            clock=clock,
            now=now,
        )
        _enable_email_channel(
            db_path, port=smtp.port, now=now, password="smtp-lost-secret-55"
        )
        webhook = (
            "https://qyapi.weixin.qq.com/cgi-bin/webhook/send"
            "?key=t9-webhook-key-unread"
        )
        monkeypatch.setenv("WECOM_WEBHOOK_URL", webhook)
        _enable_wecom_channel(db_path, url=webhook, now=now)
        monkeypatch.setenv(
            "AI_NEWS_AGENT_SECRET_KEY", Fernet.generate_key().decode()
        )

        buf = io.StringIO()
        code = main(
            ["scheduled-run", "--db-path", str(db_path)], stdout=buf
        )
        captured = capsys.readouterr()
        assert code == 0
        assert captured.err == ""
        assert "Delivery email: accepted by provider" not in buf.getvalue()
        assert "Delivery wecom: accepted by provider" in buf.getvalue()
        assert smtp.connections == 0
        assert len(http.wecom_requests) == 1
        assert "smtp-lost-secret-55" not in buf.getvalue()
        store = ScheduleStore(db_path)
        assert store.get_scheduled_delivery(date(2026, 12, 26), "email") is None
        wecom_record = store.get_scheduled_delivery(
            date(2026, 12, 26), "wecom"
        )
        assert wecom_record is not None
        assert wecom_record.status == "accepted"


def test_cli_partial_digest_delivered_with_failed_sources_named(
    tmp_path: Path, monkeypatch, capsys, t9_smtp_tls: tuple[Path, Path]
) -> None:
    from email import message_from_bytes, policy as email_policy
    from test_delivery_email import FakeSMTPServer

    cert, key = t9_smtp_tls
    now = datetime(2026, 12, 26, 8, 0, tzinfo=UTC)
    clock = {"now": now}
    with FakeSMTPServer(
        implicit_tls=True, certfile=str(cert), keyfile=str(key)
    ) as smtp, _FakeProviderHTTP() as http:
        db_path = tmp_path / "partial-delivery.db"
        _seed_schedule(
            db_path,
            enabled=True,
            time_of_day=time(8, 0),
            timezone="UTC",
            sources=(SourceKind.JUYA, SourceKind.GITHUB),
        )
        _configure_cli_fake_env(
            monkeypatch,
            cert_path=cert,
            http_base_url=http.base_url,
            clock=clock,
            now=now,
            composition=cli_partial_composition,
        )
        _enable_email_channel(
            db_path, port=smtp.port, now=now, password="smtp-partial-pass-9"
        )
        webhook = (
            "https://qyapi.weixin.qq.com/cgi-bin/webhook/send"
            "?key=t9-webhook-key-partial"
        )
        monkeypatch.setenv("WECOM_WEBHOOK_URL", webhook)
        _enable_wecom_channel(db_path, url=webhook, now=now)

        buf = io.StringIO()
        code = main(
            ["scheduled-run", "--db-path", str(db_path)], stdout=buf
        )
        captured = capsys.readouterr()
        assert code == 0
        assert captured.err == ""
        assert "Delivery email: accepted by provider" in buf.getvalue()
        assert "Delivery wecom: accepted by provider" in buf.getvalue()
        parsed = message_from_bytes(
            smtp.message_bytes(), policy=email_policy.default
        )
        text_body = parsed.get_body(preferencelist=("plain",)).get_content()
        assert "Failed sources: GitHub, Juya" in text_body
        wecom_body = json.loads(http.wecom_requests[0]["body"].decode("utf-8"))
        markdown = wecom_body["markdown"]["content"]
        assert "Failed sources: GitHub, Juya" in markdown


def test_cli_juya_cap_digest_reports_cap_and_size_omissions_to_wecom(
    tmp_path: Path, monkeypatch, capsys, t9_smtp_tls: tuple[Path, Path]
) -> None:
    import re

    from test_delivery_email import FakeSMTPServer

    cert, key = t9_smtp_tls
    now = datetime(2026, 12, 26, 8, 0, tzinfo=UTC)
    clock = {"now": now}
    with FakeSMTPServer(
        implicit_tls=True, certfile=str(cert), keyfile=str(key)
    ) as smtp, _FakeProviderHTTP() as http:
        db_path = tmp_path / "juya-cap-delivery.db"
        _seed_schedule(
            db_path,
            enabled=True,
            time_of_day=time(8, 0),
            timezone="UTC",
            sources=(SourceKind.JUYA,),
        )
        _configure_cli_fake_env(
            monkeypatch,
            cert_path=cert,
            http_base_url=http.base_url,
            clock=clock,
            now=now,
            composition=cli_long_juya_all_composition,
        )
        SourceSettingsService(db_path).save_profile(
            "juya", {"item_count": "all"}
        )
        webhook = (
            "https://qyapi.weixin.qq.com/cgi-bin/webhook/send"
            "?key=t9-webhook-key-juya-cap"
        )
        monkeypatch.setenv("WECOM_WEBHOOK_URL", webhook)
        _enable_wecom_channel(db_path, url=webhook, now=now)

        buf = io.StringIO()
        code = main(
            ["scheduled-run", "--db-path", str(db_path)], stdout=buf
        )
        captured = capsys.readouterr()
        assert code == 0
        assert captured.err == ""
        assert "Delivery wecom: accepted by provider" in buf.getvalue()
        assert len(http.wecom_requests) == 1
        markdown = json.loads(
            http.wecom_requests[0]["body"].decode("utf-8")
        )["markdown"]["content"]
        assert "14 Juya stories omitted by cap" in markdown
        match = re.search(r"(\d+) saved entries remain in app", markdown)
        assert match is not None
        size_omitted = int(match.group(1))
        assert size_omitted > 0
        headings = re.findall(r"\*\*#\d+ ", markdown)
        assert len(headings) + size_omitted == 20
        assert len(markdown.encode("utf-8")) <= 4096


@pytest.mark.parametrize("variant", ["sandbox", "unapproved"])
def test_cli_whatsapp_gated_until_approved_template(
    tmp_path: Path, monkeypatch, capsys, t9_smtp_tls: tuple[Path, Path], variant: str
) -> None:
    from test_delivery_email import FakeSMTPServer

    from ai_news_agent.scheduling import ScheduleStore

    cert, key = t9_smtp_tls
    now = datetime(2026, 12, 26, 8, 0, tzinfo=UTC)
    clock = {"now": now}
    with FakeSMTPServer(
        implicit_tls=True, certfile=str(cert), keyfile=str(key)
    ) as smtp, _FakeProviderHTTP() as http:
        http.template_id = "HX" + "a" * 32
        http.account_sid = "AC" + "b" * 32
        http.approval_status = "pending"
        db_path = tmp_path / f"whatsapp-{variant}.db"
        _seed_schedule(
            db_path,
            enabled=True,
            time_of_day=time(8, 0),
            timezone="UTC",
            sources=(SourceKind.GITHUB,),
        )
        _configure_cli_fake_env(
            monkeypatch,
            cert_path=cert,
            http_base_url=http.base_url,
            clock=clock,
            now=now,
        )
        monkeypatch.setenv("TWILIO_ACCOUNT_SID", http.account_sid)
        monkeypatch.setenv("TWILIO_AUTH_TOKEN", "twilio-secret-token-gated")
        if variant == "sandbox":
            _enable_whatsapp_channel(
                db_path,
                now=now,
                sender="+14155238886",
                template_id=http.template_id,
            )
        else:
            _enable_whatsapp_channel(
                db_path, now=now, template_id=http.template_id
            )

        buf = io.StringIO()
        code = main(
            ["scheduled-run", "--db-path", str(db_path)], stdout=buf
        )
        captured = capsys.readouterr()
        if variant == "sandbox":
            assert code == 0
            assert captured.err == ""
            assert http.twilio_approval_requests == []
            assert http.twilio_messages == []
            assert (
                ScheduleStore(db_path).get_scheduled_delivery(
                    date(2026, 12, 26), "whatsapp"
                )
                is None
            )
        else:
            assert code == 1
            assert http.twilio_approval_requests
            assert http.twilio_messages == []
            record = ScheduleStore(db_path).get_scheduled_delivery(
                date(2026, 12, 26), "whatsapp"
            )
            assert record is not None
            assert record.status == "failed"
            assert record.attempt_count == 1
            con = sqlite3.connect(db_path)
            try:
                rows = con.execute(
                    "SELECT COUNT(*) FROM credential_health "
                    "WHERE source = 'twilio'"
                ).fetchone()[0]
            finally:
                con.close()
            assert rows == 0


def test_cli_no_active_channel_still_saves_digest_and_exits_zero(
    tmp_path: Path, monkeypatch, capsys, t9_smtp_tls: tuple[Path, Path]
) -> None:
    from test_delivery_email import FakeSMTPServer

    from ai_news_agent.scheduling import ScheduleStore

    cert, key = t9_smtp_tls
    now = datetime(2026, 12, 26, 8, 0, tzinfo=UTC)
    clock = {"now": now}
    with FakeSMTPServer(
        implicit_tls=True, certfile=str(cert), keyfile=str(key)
    ) as smtp, _FakeProviderHTTP() as http:
        db_path = tmp_path / "no-active.db"
        _seed_schedule(
            db_path,
            enabled=True,
            time_of_day=time(8, 0),
            timezone="UTC",
            sources=(SourceKind.GITHUB,),
        )
        _configure_cli_fake_env(
            monkeypatch,
            cert_path=cert,
            http_base_url=http.base_url,
            clock=clock,
            now=now,
        )
        _enable_whatsapp_channel(
            db_path, now=now, enabled=False, confirmed=False
        )
        buf = io.StringIO()
        code = main(
            ["scheduled-run", "--db-path", str(db_path)], stdout=buf
        )
        captured = capsys.readouterr()
        assert code == 0
        assert captured.err == ""
        assert buf.getvalue() == (
            "Generated: scheduled digest saved for 2026-12-26\n"
        )
        assert smtp.connections == 0
        assert http.requests == []
        store = ScheduleStore(db_path)
        row = store.get_run(date(2026, 12, 26))
        assert row is not None
        assert row.status == "generated"
        assert store.find_usable_run_id(date(2026, 12, 26)) == row.run_id


def test_cli_dry_run_with_active_channel_and_orphan_submitting_changes_nothing(
    tmp_path: Path, monkeypatch, capsys, t9_smtp_tls: tuple[Path, Path]
) -> None:
    from test_delivery_email import FakeSMTPServer

    from ai_news_agent.models import Digest, DigestEntry, FollowUpAction
    from ai_news_agent.scheduling import DeliveryRecord, ScheduledRun, ScheduleStore

    cert, key = t9_smtp_tls
    now = datetime(2026, 12, 26, 8, 5, tzinfo=UTC)
    clock = {"now": now}
    with FakeSMTPServer(
        implicit_tls=True, certfile=str(cert), keyfile=str(key)
    ) as smtp, _FakeProviderHTTP() as http:
        db_path = tmp_path / "dry-run-delivery.db"
        _seed_schedule(
            db_path,
            enabled=True,
            time_of_day=time(8, 0),
            timezone="UTC",
            sources=(SourceKind.GITHUB,),
        )
        _configure_cli_fake_env(
            monkeypatch,
            cert_path=cert,
            http_base_url=http.base_url,
            clock=clock,
            now=now,
        )
        _enable_email_channel(
            db_path, port=smtp.port, now=now, password="smtp-dry-secret-1"
        )
        store = ScheduleStore(db_path)
        marker_run_id = _persist_usable_scheduled_digest(
            db_path, day=date(2026, 12, 26)
        )
        store.save_run(
            ScheduledRun(
                scheduled_date=date(2026, 12, 26),
                status="generated",
                generation_attempts=1,
                run_id=marker_run_id,
                scheduled_for=datetime(2026, 12, 26, 8, 0, tzinfo=UTC),
                collected_at=datetime(2026, 12, 26, 7, 50, tzinfo=UTC),
            )
        )
        digest_id = DigestStore(db_path).get_digest_id_for_run(marker_run_id)
        assert digest_id is not None
        created = datetime(2026, 12, 26, 7, 50, tzinfo=UTC)
        record_id = store.insert_delivery(
            DeliveryRecord(
                kind="scheduled",
                scheduled_date=date(2026, 12, 26),
                channel="email",
                digest_id=digest_id,
                destination_fingerprint="fp-email",
                status="submitting",
                attempt_count=1,
                created_at=created,
                updated_at=created,
                last_attempt_at=created,
            )
        )
        before = _file_state(tmp_path)

        buf = io.StringIO()
        code = main(
            ["scheduled-run", "--db-path", str(db_path), "--dry-run"],
            stdout=buf,
        )
        captured = capsys.readouterr()
        assert code == 0
        assert captured.err == ""
        assert "Not due" in buf.getvalue()
        assert _file_state(tmp_path) == before
        assert smtp.connections == 0
        assert http.requests == []
        record = store.get_delivery(record_id)
        assert record is not None
        assert record.status == "submitting"


def test_cli_orphan_submitting_exits_nonzero_then_later_check_exits_zero(
    tmp_path: Path, monkeypatch, capsys, t9_smtp_tls: tuple[Path, Path]
) -> None:
    from test_delivery_email import FakeSMTPServer

    from ai_news_agent.scheduling import (
        DeliveryRecord,
        ScheduledRun,
        ScheduleStore,
    )

    cert, key = t9_smtp_tls
    now = datetime(2026, 12, 26, 8, 5, tzinfo=UTC)
    clock = {"now": now}
    with FakeSMTPServer(
        implicit_tls=True, certfile=str(cert), keyfile=str(key)
    ) as smtp, _FakeProviderHTTP() as http:
        db_path = tmp_path / "orphan-cli.db"
        _seed_schedule(
            db_path,
            enabled=False,
            time_of_day=time(8, 0),
            timezone="UTC",
            sources=(SourceKind.GITHUB,),
        )
        _configure_cli_fake_env(
            monkeypatch,
            cert_path=cert,
            http_base_url=http.base_url,
            clock=clock,
            now=now,
        )
        _enable_email_channel(
            db_path, port=smtp.port, now=now, password="smtp-orphan-pass-1"
        )
        store = ScheduleStore(db_path)
        marker_run_id = _persist_usable_scheduled_digest(
            db_path, day=date(2026, 12, 25)
        )
        store.save_run(
            ScheduledRun(
                scheduled_date=date(2026, 12, 25),
                status="generated",
                generation_attempts=1,
                run_id=marker_run_id,
                scheduled_for=datetime(2026, 12, 25, 8, 0, tzinfo=UTC),
                collected_at=datetime(2026, 12, 25, 8, 0, tzinfo=UTC),
            )
        )
        digest_id = DigestStore(db_path).get_digest_id_for_run(marker_run_id)
        assert digest_id is not None
        created = datetime(2026, 12, 25, 8, 0, tzinfo=UTC)
        record_id = store.insert_delivery(
            DeliveryRecord(
                kind="scheduled",
                scheduled_date=date(2026, 12, 25),
                channel="email",
                digest_id=digest_id,
                destination_fingerprint="fp-email",
                status="submitting",
                attempt_count=1,
                created_at=created,
                updated_at=created,
                last_attempt_at=created,
            )
        )

        buf = io.StringIO()
        code = main(
            ["scheduled-run", "--db-path", str(db_path)], stdout=buf
        )
        captured = capsys.readouterr()
        assert code == 1
        assert "Delivery email: unknown outcome" in buf.getvalue()
        assert smtp.connections == 0
        assert http.requests == []
        record = store.get_delivery(record_id)
        assert record is not None
        assert record.status == "unknown"

        _set_cli_now(monkeypatch, clock, datetime(2026, 12, 26, 8, 20, tzinfo=UTC))
        buf2 = io.StringIO()
        code2 = main(
            ["scheduled-run", "--db-path", str(db_path)], stdout=buf2
        )
        captured2 = capsys.readouterr()
        assert code2 == 0
        assert captured2.err == ""
        assert "unknown outcome" not in buf2.getvalue()
        record = store.get_delivery(record_id)
        assert record is not None
        assert record.status == "unknown"


def _corrupt_channel_row(
    db_path: Path,
    channel: str = "email",
    *,
    now: datetime,
    settings_json: str = '{"tls_mode": "plaintext"}',
    enabled: int = 1,
) -> None:
    con = sqlite3.connect(db_path)
    try:
        con.execute(
            "UPDATE delivery_channels SET enabled = ?, settings_json = ?, "
            "destination_fingerprint = 'fp-corrupt', confirmed_at = ? "
            "WHERE channel = ?",
            (enabled, settings_json, now.isoformat(), channel),
        )
        con.commit()
    finally:
        con.close()


def test_cli_corrupt_channel_config_delivers_wecom_and_exits_nonzero(
    tmp_path: Path,
    monkeypatch,
    capsys,
    t9_smtp_tls: tuple[Path, Path],
) -> None:
    from ai_news_agent.scheduling import ScheduleStore

    cert, _key = t9_smtp_tls
    now = datetime(2026, 12, 26, 8, 0, tzinfo=UTC)
    clock = {"now": now}
    with _FakeProviderHTTP() as http:
        db_path = tmp_path / "corrupt-with-wecom.db"
        _seed_schedule(
            db_path,
            enabled=True,
            time_of_day=time(8, 0),
            timezone="UTC",
            sources=(SourceKind.GITHUB,),
        )
        _configure_cli_fake_env(
            monkeypatch,
            cert_path=cert,
            http_base_url=http.base_url,
            clock=clock,
            now=now,
        )
        webhook = (
            "https://qyapi.weixin.qq.com/cgi-bin/webhook/send"
            "?key=t9-webhook-key-0123456789"
        )
        monkeypatch.setenv("WECOM_WEBHOOK_URL", webhook)
        _enable_wecom_channel(db_path, url=webhook, now=now)
        _corrupt_channel_row(db_path, "email", now=now)

        buf = io.StringIO()
        code = main(["scheduled-run", "--db-path", str(db_path)], stdout=buf)
        captured = capsys.readouterr()

    assert code == 1
    output = buf.getvalue()
    assert "Generated: scheduled digest saved for 2026-12-26" in output
    assert "Delivery wecom: accepted by provider" in output
    assert "Delivery email: failed (invalid_config)" in output
    for text in (output, captured.err):
        assert "tls_mode" not in text
        assert "plaintext" not in text
    record = ScheduleStore(db_path).get_scheduled_delivery(
        date(2026, 12, 26), "wecom"
    )
    assert record is not None
    assert record.status == "accepted"


def test_cli_corrupt_channel_without_enabled_valid_channel_exits_nonzero(
    tmp_path: Path,
    monkeypatch,
    capsys,
    t9_smtp_tls: tuple[Path, Path],
) -> None:
    cert, _key = t9_smtp_tls
    now = datetime(2026, 12, 26, 8, 0, tzinfo=UTC)
    clock = {"now": now}
    with _FakeProviderHTTP() as http:
        db_path = tmp_path / "corrupt-only.db"
        _seed_schedule(
            db_path,
            enabled=True,
            time_of_day=time(8, 0),
            timezone="UTC",
            sources=(SourceKind.GITHUB,),
        )
        _configure_cli_fake_env(
            monkeypatch,
            cert_path=cert,
            http_base_url=http.base_url,
            clock=clock,
            now=now,
        )
        _corrupt_channel_row(db_path, "email", now=now)

        buf = io.StringIO()
        code = main(["scheduled-run", "--db-path", str(db_path)], stdout=buf)
        captured = capsys.readouterr()

    assert code == 1
    output = buf.getvalue()
    assert "Delivery email: failed (invalid_config)" in output
    for text in (output, captured.err):
        assert "tls_mode" not in text
        assert "plaintext" not in text


def test_cli_corrupt_channel_without_usable_digest_exits_nonzero(
    tmp_path: Path,
    monkeypatch,
    capsys,
    t9_smtp_tls: tuple[Path, Path],
) -> None:
    cert, _key = t9_smtp_tls
    now = datetime(2026, 12, 26, 8, 0, tzinfo=UTC)
    clock = {"now": now}
    with _FakeProviderHTTP() as http:
        db_path = tmp_path / "corrupt-not-due.db"
        _seed_schedule(
            db_path,
            enabled=True,
            time_of_day=time(23, 0),
            timezone="UTC",
            sources=(SourceKind.GITHUB,),
        )
        _configure_cli_fake_env(
            monkeypatch,
            cert_path=cert,
            http_base_url=http.base_url,
            clock=clock,
            now=now,
        )
        _corrupt_channel_row(db_path, "email", now=now)

        buf = io.StringIO()
        code = main(["scheduled-run", "--db-path", str(db_path)], stdout=buf)
        captured = capsys.readouterr()

    assert code == 1
    assert "scheduled-run failed: delivery invalid_config" in captured.err
    for text in (buf.getvalue(), captured.err):
        assert "tls_mode" not in text
        assert "plaintext" not in text
