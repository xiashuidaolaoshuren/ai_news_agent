"""CLI contract tests for ``scheduled-run`` (scheduled digest delivery T3)."""

from __future__ import annotations

import io
import multiprocessing
import sqlite3
from datetime import UTC, date, datetime, time
from pathlib import Path

import pytest

from ai_news_agent.cli import build_arg_parser, main
from ai_news_agent.models import SourceKind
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
