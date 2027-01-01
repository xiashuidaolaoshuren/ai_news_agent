"""Schema v2 migration and backup tests (Milestone 8A.1 T2)."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import pytest

from ai_news_agent.storage import SCHEMA_VERSION, DigestStore


class _BrokenMigrationStore(DigestStore):
    migration_hook_ran = False

    def _apply_v2_ddl(self, conn: sqlite3.Connection) -> None:
        type(self).migration_hook_ran = True
        super()._apply_v2_ddl(conn)
        raise RuntimeError("migration failed")


def _table_names(db_path: Path) -> set[str]:
    con = sqlite3.connect(db_path)
    try:
        cur = con.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")
        return {row[0] for row in cur.fetchall()}
    finally:
        con.close()


def _column_names(db_path: Path, table: str) -> set[str]:
    con = sqlite3.connect(db_path)
    try:
        cur = con.execute(f"PRAGMA table_info({table})")
        return {row[1] for row in cur.fetchall()}
    finally:
        con.close()


def _stored_schema_version(db_path: Path) -> str | None:
    con = sqlite3.connect(db_path)
    try:
        row = con.execute(
            "SELECT value FROM schema_meta WHERE key = 'schema_version'"
        ).fetchone()
        return row[0] if row else None
    finally:
        con.close()


def _backup_path(db_path: Path) -> Path:
    return db_path.with_name(f"{db_path.name}.v1.bak")


def _assert_v4_settings_tables(db_path: Path) -> None:
    names = _table_names(db_path)
    assert "source_settings" in names
    assert "secrets" in names
    assert "app_settings" in names
    assert "credential_health" in names
    if "digest_entries" in names:
        assert "language" in _column_names(db_path, "digest_entries")


def _seed_v1_database(db_path: Path) -> int:
    con = sqlite3.connect(db_path)
    try:
        con.executescript(
            """
            CREATE TABLE schema_meta (
              key TEXT PRIMARY KEY NOT NULL,
              value TEXT NOT NULL
            );

            CREATE TABLE runs (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              requested_at TEXT NOT NULL,
              timeframe TEXT,
              request_topics_json TEXT NOT NULL,
              connector_names_json TEXT NOT NULL
            );

            CREATE TABLE news_items (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              run_id INTEGER NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
              source TEXT NOT NULL,
              source_id TEXT NOT NULL,
              url TEXT NOT NULL,
              title TEXT NOT NULL,
              published_at TEXT,
              collected_at TEXT NOT NULL,
              author TEXT,
              stars_or_views INTEGER,
              language TEXT,
              metadata_completeness REAL NOT NULL,
              raw_snippet TEXT,
              tags_json TEXT NOT NULL,
              topic_matches_json TEXT NOT NULL,
              content_confidence TEXT,
              raw_payload_json TEXT NOT NULL,
              UNIQUE (run_id, source, source_id)
            );

            CREATE TABLE ranked_items (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              run_id INTEGER NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
              news_item_id INTEGER NOT NULL REFERENCES news_items(id) ON DELETE CASCADE,
              score_total REAL NOT NULL,
              selected INTEGER NOT NULL,
              selection_reason TEXT NOT NULL,
              score_breakdown_json TEXT NOT NULL
            );

            CREATE TABLE digests (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              run_id INTEGER NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
              generated_at TEXT NOT NULL,
              topics_json TEXT NOT NULL,
              timeframe TEXT
            );

            CREATE TABLE digest_entries (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              digest_id INTEGER NOT NULL REFERENCES digests(id) ON DELETE CASCADE,
              source_kind TEXT NOT NULL,
              source_id TEXT NOT NULL,
              title TEXT NOT NULL,
              source_name TEXT NOT NULL,
              source_url TEXT NOT NULL,
              summary TEXT NOT NULL,
              why_it_matters TEXT NOT NULL,
              background_knowledge TEXT NOT NULL,
              follow_up_action TEXT NOT NULL,
              confidence_caveat TEXT
            );

            CREATE TABLE connector_warnings (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              run_id INTEGER NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
              connector TEXT NOT NULL,
              code TEXT NOT NULL,
              message TEXT NOT NULL,
              detail TEXT
            );

            INSERT INTO schema_meta (key, value) VALUES ('schema_version', '1');
            """
        )
        cur = con.execute(
            """
            INSERT INTO runs (requested_at, timeframe, request_topics_json, connector_names_json)
            VALUES ('2026-01-01T00:00:00+00:00', 'today', '["RAG"]', '["github"]')
            """
        )
        run_id = int(cur.lastrowid)
        con.commit()
        return run_id
    finally:
        con.close()


def _seed_v2_database(db_path: Path) -> None:
    con = sqlite3.connect(db_path)
    try:
        con.executescript(
            """
            CREATE TABLE schema_meta (
              key TEXT PRIMARY KEY NOT NULL,
              value TEXT NOT NULL
            );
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
            CREATE TABLE session_messages (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
              sequence INTEGER NOT NULL,
              role TEXT NOT NULL CHECK (role IN ('user', 'assistant')),
              content TEXT NOT NULL,
              run_id INTEGER REFERENCES runs(id) ON DELETE SET NULL,
              created_at TEXT NOT NULL,
              UNIQUE (session_id, sequence)
            );
            CREATE TABLE session_requests (
              id TEXT NOT NULL,
              session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
              status TEXT NOT NULL CHECK (
                status IN ('active', 'succeeded', 'failed', 'cancelled', 'interrupted')
              ),
              user_message_id INTEGER NOT NULL REFERENCES session_messages(id) ON DELETE RESTRICT,
              assistant_message_id INTEGER REFERENCES session_messages(id) ON DELETE RESTRICT,
              run_id INTEGER REFERENCES runs(id) ON DELETE SET NULL,
              correlation_id TEXT NOT NULL,
              error_code TEXT,
              error_message TEXT,
              started_at TEXT NOT NULL,
              completed_at TEXT,
              PRIMARY KEY (session_id, id)
            );
            INSERT INTO schema_meta (key, value) VALUES ('schema_version', '2');
            INSERT INTO sessions (id, created_at, updated_at)
              VALUES ('kept-session', '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00');
            INSERT INTO session_messages (session_id, sequence, role, content, created_at)
              VALUES ('kept-session', 0, 'user', 'hello', '2026-01-01T00:00:00+00:00');
            INSERT INTO session_requests (
              id, session_id, status, user_message_id, correlation_id, started_at
            ) VALUES ('kept-request', 'kept-session', 'active', 1, 'corr', '2026-01-01T00:00:00+00:00');
            """
        )
    finally:
        con.close()


def test_fresh_init_schema_is_v4_with_request_interpretation(tmp_path: Path) -> None:
    db_path = tmp_path / "fresh.db"
    store = DigestStore(db_path)
    store.init_schema()

    assert SCHEMA_VERSION == "7"
    assert _stored_schema_version(db_path) == "7"
    assert "interpretation_json" in _column_names(db_path, "session_requests")
    assert "research_records" in _table_names(db_path)


def test_v2_database_gains_interpretation_column_and_keeps_rows(tmp_path: Path) -> None:
    db_path = tmp_path / "v2.db"
    _seed_v2_database(db_path)

    store = DigestStore(db_path)
    store.init_schema()

    assert _stored_schema_version(db_path) == "7"
    assert "interpretation_json" in _column_names(db_path, "session_requests")
    assert "research_records" in _table_names(db_path)
    _assert_v4_settings_tables(db_path)

    con = sqlite3.connect(db_path)
    try:
        row = con.execute(
            "SELECT id, interpretation_json FROM session_requests"
        ).fetchone()
        assert row is not None
        assert row[0] == "kept-request"
        assert row[1] is None
    finally:
        con.close()

    store.init_schema()
    assert _stored_schema_version(db_path) == "7"


def test_fresh_init_schema_is_v4_with_session_tables_and_no_backup(tmp_path: Path) -> None:
    db_path = tmp_path / "fresh.db"
    store = DigestStore(db_path)
    store.init_schema()

    assert SCHEMA_VERSION == "7"
    assert _stored_schema_version(db_path) == "7"

    names = _table_names(db_path)
    assert "research_records" in names
    assert "sessions" in names
    assert "session_messages" in names
    assert "session_requests" in names
    assert "session_id" in _column_names(db_path, "runs")
    assert not _backup_path(db_path).exists()


def test_v1_database_migrates_in_place_preserving_rows(tmp_path: Path) -> None:
    db_path = tmp_path / "v1.db"
    run_id = _seed_v1_database(db_path)

    store = DigestStore(db_path)
    store.init_schema()

    assert _stored_schema_version(db_path) == "7"
    names = _table_names(db_path)
    assert "research_records" in names
    assert "sessions" in names
    assert "session_messages" in names
    assert "session_requests" in names
    assert "session_id" in _column_names(db_path, "runs")
    _assert_v4_settings_tables(db_path)

    con = sqlite3.connect(db_path)
    try:
        row = con.execute(
            "SELECT id, session_id FROM runs WHERE id = ?",
            (run_id,),
        ).fetchone()
        assert row is not None
        assert row[1] is None
    finally:
        con.close()

    store.init_schema()
    assert _stored_schema_version(db_path) == "7"


def test_v1_upgrade_creates_sibling_backup_once(tmp_path: Path) -> None:
    db_path = tmp_path / "v1.db"
    _seed_v1_database(db_path)
    backup = _backup_path(db_path)

    store = DigestStore(db_path)
    store.init_schema()

    assert backup.exists()
    assert _stored_schema_version(backup) == "1"
    assert "sessions" not in _table_names(backup)
    assert _stored_schema_version(db_path) == "7"

    store.init_schema()
    assert backup.exists()
    assert _stored_schema_version(backup) == "1"


def test_failed_migration_leaves_original_at_v1(tmp_path: Path) -> None:
    db_path = tmp_path / "v1.db"
    _seed_v1_database(db_path)
    backup = _backup_path(db_path)

    _BrokenMigrationStore.migration_hook_ran = False
    store = _BrokenMigrationStore(db_path)

    with pytest.raises(RuntimeError, match="migration failed"):
        store.init_schema()

    assert _BrokenMigrationStore.migration_hook_ran
    assert _stored_schema_version(db_path) == "1"
    assert "sessions" not in _table_names(db_path)
    assert backup.exists()
    assert _stored_schema_version(backup) == "1"


def _backup_path_for(db_path: Path, version: str) -> Path:
    return db_path.with_name(f"{db_path.name}.v{version}.bak")


def _seed_version_database(db_path: Path, version: str) -> int:
    """Build a genuine schema 1..5 database from the v1 fixture plus old DDL steps."""
    run_id = _seed_v1_database(db_path)
    con = sqlite3.connect(db_path)
    try:
        store = DigestStore(db_path)
        if version in ("2", "3", "4", "5"):
            store._apply_v2_ddl(con)
        if version in ("3", "4", "5"):
            store._apply_v3_ddl(con)
        if version in ("4", "5"):
            store._apply_v4_ddl(con)
        if version == "5":
            store._apply_v5_ddl(con)
        con.execute(
            "UPDATE schema_meta SET value = ? WHERE key = 'schema_version'",
            (version,),
        )
        con.commit()
    finally:
        con.close()
    assert _stored_schema_version(db_path) == version
    return run_id


def _sample_digest():
    from ai_news_agent.models import Digest, DigestEntry, FollowUpAction, SourceKind

    return Digest(
        generated_at=datetime(2026, 5, 1, 12, 0, tzinfo=UTC),
        entries=[
            DigestEntry(
                source_kind=SourceKind.GITHUB,
                source_id="repo-kept",
                title="Kept digest entry",
                source_name="GitHub",
                source_url="https://github.com/a/kept",
                summary="S",
                why_it_matters="W",
                background_knowledge="B",
                follow_up_action=FollowUpAction.READ,
            )
        ],
        topics=["RAG"],
        timeframe="today",
    )


def test_fresh_init_schema_is_v6_with_schedule_storage(tmp_path: Path) -> None:
    db_path = tmp_path / "fresh-v6.db"
    store = DigestStore(db_path)
    store.init_schema()

    assert SCHEMA_VERSION == "7"
    assert _stored_schema_version(db_path) == "7"
    names = _table_names(db_path)
    for table in (
        "digest_schedule",
        "delivery_channels",
        "scheduled_runs",
        "delivery_records",
        "scheduled_chats",
        "research_records",
        "automation_state",
        "check_executions",
    ):
        assert table in names
    assert "scheduled_date" in _column_names(db_path, "runs")

    con = sqlite3.connect(db_path)
    try:
        schedule = con.execute(
            """
            SELECT enabled, time_of_day, timezone, sources_json, topic,
                   active_from, last_checked_at
            FROM digest_schedule WHERE id = 1
            """
        ).fetchone()
        assert schedule == (0, "08:00", "UTC", '["juya"]', None, None, None)
        channels = con.execute(
            """
            SELECT channel, enabled, settings_json, destination_fingerprint, confirmed_at
            FROM delivery_channels ORDER BY channel
            """
        ).fetchall()
        assert channels == [
            ("email", 0, "{}", None, None),
            ("wecom", 0, "{}", None, None),
            ("whatsapp", 0, "{}", None, None),
        ]
    finally:
        con.close()

    for version in ("1", "2", "3", "4", "5", "6", "7"):
        assert not _backup_path_for(db_path, version).exists()


def test_v4_database_migrates_to_v6_with_v4_backup_and_data(tmp_path: Path) -> None:
    db_path = tmp_path / "v4.db"
    run_id = _seed_version_database(db_path, "4")
    store = DigestStore(db_path)
    digest_id = store.save_digest(run_id, _sample_digest())
    backup = _backup_path_for(db_path, "4")

    store.init_schema()

    assert _stored_schema_version(db_path) == "7"
    assert "scheduled_date" in _column_names(db_path, "runs")
    assert "digest_schedule" in _table_names(db_path)
    assert backup.exists()
    assert _stored_schema_version(backup) == "4"
    assert "scheduled_date" not in _column_names(backup, "runs")
    assert "digest_schedule" not in _table_names(backup)

    con = sqlite3.connect(backup)
    try:
        assert con.execute("SELECT COUNT(*) FROM digest_entries").fetchone()[0] == 1
    finally:
        con.close()

    ctx = store.get_followup_context_for_digest(digest_id)
    assert ctx is not None
    assert ctx.run_id == run_id
    assert ctx.digest is not None
    assert ctx.digest.entries[0].title == "Kept digest entry"


def test_v5_database_migrates_to_v6_preserving_data_with_v5_backup(tmp_path: Path) -> None:
    from ai_news_agent.repositories.session_store import SessionStore

    db_path = tmp_path / "v5.db"
    run_id = _seed_version_database(db_path, "5")
    store = DigestStore(db_path)
    digest_id = store.save_digest(run_id, _sample_digest())
    sessions = SessionStore(db_path)
    sessions.create_session("sess-v5", title="Kept session")
    message_id = sessions.insert_message("sess-v5", role="user", content="hello")
    sessions.create_request(
        "sess-v5", "req-v5", user_message_id=message_id, correlation_id="corr-v5"
    )
    backup = _backup_path_for(db_path, "5")

    store.init_schema()

    assert _stored_schema_version(db_path) == "7"
    assert "scheduled_date" in _column_names(db_path, "runs")
    assert "digest_schedule" in _table_names(db_path)
    assert backup.exists()
    assert _stored_schema_version(backup) == "5"
    assert "scheduled_date" not in _column_names(backup, "runs")
    assert "digest_schedule" not in _table_names(backup)

    con = sqlite3.connect(db_path)
    try:
        run_row = con.execute(
            "SELECT id, scheduled_date FROM runs WHERE id = ?", (run_id,)
        ).fetchone()
        assert run_row == (run_id, None)
        assert con.execute("SELECT COUNT(*) FROM digest_entries").fetchone()[0] == 1
    finally:
        con.close()
    assert SessionStore(db_path).get_request("sess-v5", "req-v5") is not None
    assert store.get_followup_context_for_digest(digest_id) is not None

    backup_bytes = backup.read_bytes()
    store.init_schema()
    assert _stored_schema_version(db_path) == "7"
    assert backup.read_bytes() == backup_bytes


class _BrokenV6MigrationStore(DigestStore):
    migration_hook_ran = False

    def _apply_v6_ddl(self, conn: sqlite3.Connection) -> None:
        type(self).migration_hook_ran = True
        super()._apply_v6_ddl(conn)
        raise RuntimeError("v6 migration failed")


def _seed_v5_with_current_digest(db_path: Path, title: str) -> tuple[int, int]:
    from ai_news_agent.models import Digest, DigestEntry, FollowUpAction, SourceKind

    run_id = _seed_version_database(db_path, "5")
    store = DigestStore(db_path)
    digest_id = store.save_digest(
        run_id,
        Digest(
            generated_at=datetime(2026, 5, 2, 12, 0, tzinfo=UTC),
            entries=[
                DigestEntry(
                    source_kind=SourceKind.GITHUB,
                    source_id="repo-current",
                    title=title,
                    source_name="GitHub",
                    source_url="https://github.com/a/current",
                    summary="S",
                    why_it_matters="W",
                    background_knowledge="B",
                    follow_up_action=FollowUpAction.READ,
                )
            ],
            topics=["RAG"],
            timeframe="today",
        ),
    )
    return run_id, digest_id


def test_failed_v6_migration_keeps_v5_data_and_refreshes_stale_backup(
    tmp_path: Path,
) -> None:
    import shutil

    db_path = tmp_path / "v5-fail.db"
    _seed_v5_with_current_digest(db_path, "Current digest")
    stale_source = tmp_path / "stale.db"
    _seed_version_database(stale_source, "5")
    backup = _backup_path_for(db_path, "5")
    shutil.copyfile(stale_source, backup)
    assert _stored_schema_version(backup) == "5"
    con = sqlite3.connect(backup)
    try:
        assert con.execute("SELECT COUNT(*) FROM digest_entries").fetchone()[0] == 0
    finally:
        con.close()

    _BrokenV6MigrationStore.migration_hook_ran = False
    store = _BrokenV6MigrationStore(db_path)
    with pytest.raises(RuntimeError, match="v6 migration failed"):
        store.init_schema()

    assert _BrokenV6MigrationStore.migration_hook_ran
    assert _stored_schema_version(db_path) == "5"
    assert "scheduled_date" not in _column_names(db_path, "runs")
    assert "digest_schedule" not in _table_names(db_path)
    con = sqlite3.connect(db_path)
    try:
        assert con.execute("SELECT title FROM digest_entries").fetchone() == (
            "Current digest",
        )
    finally:
        con.close()

    assert _stored_schema_version(backup) == "5"
    con = sqlite3.connect(backup)
    try:
        assert con.execute("SELECT title FROM digest_entries").fetchone() == (
            "Current digest",
        )
        assert con.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 1
    finally:
        con.close()


def test_failed_v6_migration_can_be_retried(tmp_path: Path) -> None:
    db_path = tmp_path / "v5-retry.db"
    _, digest_id = _seed_v5_with_current_digest(db_path, "Current digest")

    with pytest.raises(RuntimeError, match="v6 migration failed"):
        _BrokenV6MigrationStore(db_path).init_schema()
    assert _stored_schema_version(db_path) == "5"

    DigestStore(db_path).init_schema()

    assert _stored_schema_version(db_path) == "7"
    assert "scheduled_date" in _column_names(db_path, "runs")
    assert "digest_schedule" in _table_names(db_path)
    ctx = DigestStore(db_path).get_followup_context_for_digest(digest_id)
    assert ctx is not None
    assert ctx.digest is not None
    assert ctx.digest.entries[0].title == "Current digest"
    backup = _backup_path_for(db_path, "5")
    assert backup.exists()
    assert _stored_schema_version(backup) == "5"
    con = sqlite3.connect(backup)
    try:
        assert con.execute("SELECT title FROM digest_entries").fetchone() == (
            "Current digest",
        )
    finally:
        con.close()


def test_failed_backup_aborts_and_cleans_temp_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import ai_news_agent.repositories.digest_store as digest_store_module

    db_path = tmp_path / "v5-backup-fail.db"
    _seed_v5_with_current_digest(db_path, "Current digest")

    real_replace = digest_store_module.os.replace

    def failing_replace(src, dst):  # type: ignore[no-untyped-def]
        if str(dst).endswith(".bak"):
            raise OSError("replace failed")
        return real_replace(src, dst)

    monkeypatch.setattr(digest_store_module.os, "replace", failing_replace)
    with pytest.raises(OSError, match="replace failed"):
        DigestStore(db_path).init_schema()

    assert _stored_schema_version(db_path) == "5"
    assert "digest_schedule" not in _table_names(db_path)
    leftovers = list(tmp_path.glob("*.bak.tmp")) + list(tmp_path.glob(".*.bak.tmp"))
    assert leftovers == []


def test_two_processes_upgrade_v5_database_at_once(tmp_path: Path) -> None:
    import subprocess
    import sys
    import time

    db_path = tmp_path / "concurrent.db"
    _, digest_id = _seed_v5_with_current_digest(db_path, "Current digest")
    backup = _backup_path_for(db_path, "5")
    assert not backup.exists()

    child_code = (
        "import sys, time\n"
        "start_at = float(sys.argv[2])\n"
        "while time.time() < start_at:\n"
        "    time.sleep(0.001)\n"
        "import ai_news_agent.repositories.digest_store as digest_store\n"
        "digest_store.local_timezone_name = lambda: 'UTC'\n"
        "from ai_news_agent.storage import DigestStore\n"
        "DigestStore(sys.argv[1]).init_schema()\n"
        "print('migrated')\n"
    )
    start_at = time.time() + 1.5
    processes = [
        subprocess.Popen(
            [sys.executable, "-c", child_code, str(db_path), str(start_at)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for _ in range(2)
    ]
    results = []
    try:
        for process in processes:
            stdout, stderr = process.communicate(timeout=30)
            results.append((process.returncode, stdout, stderr))
    finally:
        for process in processes:
            if process.poll() is None:
                process.kill()

    for returncode, stdout, stderr in results:
        assert returncode == 0, stderr
        assert "migrated" in stdout

    assert _stored_schema_version(db_path) == "7"
    assert "scheduled_date" in _column_names(db_path, "runs")
    assert "digest_schedule" in _table_names(db_path)
    assert backup.exists()
    assert _stored_schema_version(backup) == "5"
    assert "scheduled_date" not in _column_names(backup, "runs")

    con = sqlite3.connect(db_path)
    try:
        assert con.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert con.execute("PRAGMA foreign_key_check").fetchall() == []
        assert con.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 1
        assert con.execute("SELECT COUNT(*) FROM digest_entries").fetchone()[0] == 1
        schedule = con.execute(
            "SELECT time_of_day, timezone, sources_json FROM digest_schedule WHERE id = 1"
        ).fetchone()
        assert schedule == ("08:00", "UTC", '["juya"]')
    finally:
        con.close()
    assert DigestStore(db_path).get_followup_context_for_digest(digest_id) is not None
    assert list(tmp_path.glob("*.bak.tmp")) == []


def test_fake_copy_upgrades_to_v6_and_cleanup_removes_backups(tmp_path: Path) -> None:
    from ai_news_agent.app.fake_runtime_db import (
        materialize_fake_db,
        remove_fake_runtime_db,
    )

    source = tmp_path / "prototype.sqlite"
    _, digest_id = _seed_v5_with_current_digest(source, "Current digest")
    source_bytes = source.read_bytes()

    runtime_db = materialize_fake_db(source)
    assert _stored_schema_version(runtime_db) == "5"
    assert runtime_db.read_bytes() != b""
    DigestStore(runtime_db).init_schema()

    assert _stored_schema_version(runtime_db) == "7"
    backup = runtime_db.with_name(f"{runtime_db.name}.v5.bak")
    assert backup.exists()
    assert _stored_schema_version(backup) == "5"
    assert source.read_bytes() == source_bytes
    assert _stored_schema_version(source) == "5"

    ctx = DigestStore(source).get_followup_context_for_digest(digest_id)
    assert ctx is not None
    assert ctx.digest is not None
    assert ctx.digest.entries[0].title == "Current digest"

    for suffix in ("-wal", "-shm"):
        Path(f"{runtime_db}{suffix}").write_bytes(b"sidecar")
    for version in ("1", "2", "3", "4", "6"):
        runtime_db.with_name(f"{runtime_db.name}.v{version}.bak").write_bytes(b"old")
    unrelated = runtime_db.with_name(f"{runtime_db.name}.v7.bak")
    unrelated.write_bytes(b"keep")

    remove_fake_runtime_db(runtime_db)

    assert not runtime_db.exists()
    for suffix in ("-wal", "-shm"):
        assert not Path(f"{runtime_db}{suffix}").exists()
    for version in ("1", "2", "3", "4", "5", "6"):
        assert not runtime_db.with_name(f"{runtime_db.name}.v{version}.bak").exists()
    assert unrelated.exists()
    unrelated.unlink()


def test_fresh_schema_is_v7_with_automation_tables_and_delivery_closed_at(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "fresh-v7.db"
    DigestStore(db_path).init_schema()

    assert SCHEMA_VERSION == "7"
    assert _stored_schema_version(db_path) == "7"
    assert "delivery_closed_at" in _column_names(db_path, "scheduled_runs")
    tables = _table_names(db_path)
    assert "automation_state" in tables
    assert "check_executions" in tables

    con = sqlite3.connect(db_path)
    try:
        auto_cols = {row[1] for row in con.execute("PRAGMA table_info(automation_state)")}
        assert auto_cols == {
            "id",
            "last_background_check_at",
            "last_manual_check_at",
            "background_outcome",
            "background_reason",
            "background_duration_ms",
            "blocker",
            "blocker_at",
            "automation_id",
            "config_changed_at",
        }
        assert con.execute("SELECT id FROM automation_state").fetchall() == [(1,)]
        exec_cols = {row[1] for row in con.execute("PRAGMA table_info(check_executions)")}
        assert exec_cols == {
            "execution_id",
            "requested_at",
            "started_at",
            "finished_at",
            "status",
            "outcome",
            "reason",
        }
        # Constraints enforce single automation_state row, non-negative duration, valid execution status.
        with pytest.raises(sqlite3.IntegrityError):
            con.execute("INSERT INTO automation_state (id) VALUES (2)")
        with pytest.raises(sqlite3.IntegrityError):
            con.execute(
                "UPDATE automation_state SET background_duration_ms = -1 WHERE id = 1"
            )
        with pytest.raises(sqlite3.IntegrityError):
            con.execute(
                "INSERT INTO check_executions (execution_id, requested_at, status) "
                "VALUES ('bad', '2026-12-26T00:00:00+00:00', 'bogus')"
            )
    finally:
        con.close()


def _seed_v6_database(db_path: Path) -> tuple[int, int]:
    """Build a genuine schema 6 database with a run, digest, schedule, and delivery."""
    from ai_news_agent.repositories.session_store import SessionStore

    run_id = _seed_version_database(db_path, "5")
    con = sqlite3.connect(db_path)
    try:
        store = DigestStore(db_path)
        store._apply_v6_ddl(con)
        con.execute(
            "UPDATE schema_meta SET value = '6' WHERE key = 'schema_version'"
        )
        con.execute(
            """
            UPDATE digest_schedule SET
              enabled = 1, time_of_day = '09:00', timezone = 'Asia/Shanghai',
              sources_json = '["github"]', topic = 'agents'
            WHERE id = 1
            """
        )
        con.commit()
    finally:
        con.close()
    store = DigestStore(db_path)
    digest_id = store.save_digest(run_id, _sample_digest())
    sessions = SessionStore(db_path)
    sessions.create_session("sess-v6", title="Kept v6 session")
    con = sqlite3.connect(db_path)
    try:
        con.execute("PRAGMA foreign_keys = ON")
        con.execute(
            """
            INSERT INTO scheduled_runs (
              scheduled_date, status, generation_attempts, run_id,
              scheduled_for, collected_at, failed_sources_json,
              juya_omitted_count, reason
            ) VALUES (
              '2026-12-26', 'generated', 1, ?,
              '2026-12-26T01:00:00+00:00', '2026-12-26T01:05:00+00:00', '[]',
              0, NULL
            )
            """,
            (run_id,),
        )
        con.execute(
            """
            INSERT INTO delivery_records (
              kind, scheduled_date, channel, digest_id, destination_fingerprint,
              status, attempt_count, created_at, updated_at, last_attempt_at,
              next_attempt_at, provider_message_id, error_summary
            ) VALUES (
              'scheduled', '2026-12-26', 'email', ?, 'fp-email',
              'retryable', 1, '2026-12-26T01:06:00+00:00',
              '2026-12-26T01:06:00+00:00', '2026-12-26T01:06:00+00:00',
              '2026-12-26T01:21:00+00:00', NULL, 'temporary_failure'
            )
            """,
            (digest_id,),
        )
        con.commit()
    finally:
        con.close()
    assert _stored_schema_version(db_path) == "6"
    return run_id, digest_id


class _BrokenV7MigrationStore(DigestStore):
    migration_hook_ran = False

    def _apply_v7_ddl(self, conn: sqlite3.Connection) -> None:
        type(self).migration_hook_ran = True
        super()._apply_v7_ddl(conn)
        raise RuntimeError("v7 migration failed")


def test_v6_database_migrates_to_v7_preserving_data_with_v6_backup(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "v6.db"
    run_id, digest_id = _seed_v6_database(db_path)
    backup = _backup_path_for(db_path, "6")

    DigestStore(db_path).init_schema()

    assert _stored_schema_version(db_path) == "7"
    assert "delivery_closed_at" in _column_names(db_path, "scheduled_runs")
    assert "automation_state" in _table_names(db_path)
    assert "check_executions" in _table_names(db_path)
    assert backup.exists()
    assert _stored_schema_version(backup) == "6"
    assert "delivery_closed_at" not in _column_names(backup, "scheduled_runs")
    assert "automation_state" not in _table_names(backup)

    con = sqlite3.connect(db_path)
    try:
        assert con.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert con.execute("PRAGMA foreign_key_check").fetchall() == []
        sr = con.execute(
            "SELECT run_id, status, delivery_closed_at FROM scheduled_runs "
            "WHERE scheduled_date = '2026-12-26'"
        ).fetchone()
        assert sr == (run_id, "generated", None)
        dr = con.execute(
            "SELECT digest_id, status, attempt_count, error_summary "
            "FROM delivery_records WHERE scheduled_date = '2026-12-26'"
        ).fetchone()
        assert dr == (digest_id, "retryable", 1, "temporary_failure")
        sched = con.execute(
            "SELECT enabled, timezone, topic FROM digest_schedule WHERE id = 1"
        ).fetchone()
        assert sched == (1, "Asia/Shanghai", "agents")
        assert con.execute("SELECT id FROM automation_state").fetchall() == [(1,)]
    finally:
        con.close()

    # Reopening is idempotent and does not touch the v6 backup.
    backup_bytes = backup.read_bytes()
    DigestStore(db_path).init_schema()
    assert _stored_schema_version(db_path) == "7"
    assert backup.read_bytes() == backup_bytes


def test_failed_v7_migration_rolls_back_and_retries_cleanly(tmp_path: Path) -> None:
    import shutil

    db_path = tmp_path / "v6-fail.db"
    _seed_v6_database(db_path)
    stale_source = tmp_path / "stale-v6.db"
    _seed_version_database(stale_source, "5")
    con = sqlite3.connect(stale_source)
    try:
        DigestStore(stale_source)._apply_v6_ddl(con)
        con.execute("UPDATE schema_meta SET value = '6' WHERE key = 'schema_version'")
        con.commit()
    finally:
        con.close()
    backup = _backup_path_for(db_path, "6")
    shutil.copyfile(stale_source, backup)

    _BrokenV7MigrationStore.migration_hook_ran = False
    with pytest.raises(RuntimeError, match="v7 migration failed"):
        _BrokenV7MigrationStore(db_path).init_schema()

    assert _BrokenV7MigrationStore.migration_hook_ran
    assert _stored_schema_version(db_path) == "6"
    assert "delivery_closed_at" not in _column_names(db_path, "scheduled_runs")
    assert "automation_state" not in _table_names(db_path)
    # Stale backup was refreshed from the real live v6 DB.
    con = sqlite3.connect(backup)
    try:
        assert con.execute("SELECT COUNT(*) FROM scheduled_runs").fetchone()[0] == 1
    finally:
        con.close()

    # Retry succeeds.
    DigestStore(db_path).init_schema()
    assert _stored_schema_version(db_path) == "7"
    assert "delivery_closed_at" in _column_names(db_path, "scheduled_runs")
    assert "automation_state" in _table_names(db_path)
    assert "check_executions" in _table_names(db_path)


def test_dry_run_and_cli_read_schema_6_without_upgrading_or_mutating(
    tmp_path: Path,
) -> None:
    import io

    from ai_news_agent.cli import main
    from ai_news_agent.scheduling.preview import dry_run

    db_path = tmp_path / "ro-v6.db"
    _seed_v6_database(db_path)
    before_bytes = db_path.read_bytes()
    before_files = sorted(p.name for p in tmp_path.iterdir())

    result = dry_run(db_path, now=datetime(2026, 12, 26, 2, 0, tzinfo=UTC))
    assert result.due is False
    assert result.reason == "not_due"

    buf = io.StringIO()
    exit_code = main(
        ["scheduled-run", "--db-path", str(db_path), "--dry-run"],
        stdout=buf,
    )
    assert exit_code == 0, buf.getvalue()

    assert _stored_schema_version(db_path) == "6"
    assert db_path.read_bytes() == before_bytes
    assert sorted(p.name for p in tmp_path.iterdir()) == before_files


def test_fake_runtime_db_cleanup_removes_v6_backup_and_keeps_v7_sentinel(
    tmp_path: Path,
) -> None:
    from ai_news_agent.app.fake_runtime_db import (
        materialize_fake_db,
        remove_fake_runtime_db,
    )

    source = tmp_path / "proto-v6.sqlite"
    _seed_v6_database(source)
    runtime_db = materialize_fake_db(source)
    assert _stored_schema_version(runtime_db) == "6"
    DigestStore(runtime_db).init_schema()
    assert _stored_schema_version(runtime_db) == "7"
    v6_backup = _backup_path_for(runtime_db, "6")
    assert v6_backup.exists()
    unrelated = _backup_path_for(runtime_db, "7")
    unrelated.write_bytes(b"keep")

    remove_fake_runtime_db(runtime_db)

    assert not runtime_db.exists()
    assert not v6_backup.exists()
    assert unrelated.exists()
    unrelated.unlink()
