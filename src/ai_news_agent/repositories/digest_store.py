"""SQLite persistence for digest runs, items, rankings, and digests (Task 4)."""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, Iterator

from pydantic import BaseModel, ConfigDict, Field

from ai_news_agent.connectors.base import ConnectorResult
from ai_news_agent.repositories.session_store import SessionStore
from ai_news_agent.research_evidence import ResearchObservation
from ai_news_agent.research_loop import ResearchAnswer, SourceOutcome
from ai_news_agent.history import HISTORY_CANDIDATE_CAP
from ai_news_agent.local_zone import local_timezone_name
from ai_news_agent.models import (
    ConnectorWarning,
    Digest,
    DigestEntry,
    FollowUpAction,
    NewsItem,
    RankedItem,
    SourceKind,
    utcnow,
)


SCHEMA_VERSION = "7"

_MIGRATION_BUSY_TIMEOUT_MS = 60_000


class ResearchRecord(BaseModel):
    """One immutable investigation bound to one session request."""

    model_config = ConfigDict(extra="forbid")

    session_id: str
    request_id: str
    question: str
    digest_id: int
    display_rank: int
    subject: str | None = None
    continuation_of: str | None = None
    evidence: list[ResearchObservation] = Field(default_factory=list)
    answer: ResearchAnswer | None = None
    outcomes: list[SourceOutcome] = Field(default_factory=list)
    limitations: list[str] = Field(default_factory=list)
    unresolved_gap: str | None = None
    stop_reason: str
    continuation_available: bool


def _research_record_from_row(row: sqlite3.Row) -> ResearchRecord:
    return ResearchRecord(
        session_id=row["session_id"],
        request_id=row["request_id"],
        question=row["question"],
        digest_id=row["digest_id"],
        display_rank=row["display_rank"],
        subject=row["subject"],
        continuation_of=row["continuation_of"],
        evidence=[
            ResearchObservation.model_validate(item)
            for item in json.loads(row["evidence_json"])
        ],
        answer=None
        if row["answer_json"] is None
        else ResearchAnswer.model_validate_json(row["answer_json"]),
        outcomes=[
            SourceOutcome.model_validate(item)
            for item in json.loads(row["outcomes_json"])
        ],
        limitations=json.loads(row["limitations_json"]),
        unresolved_gap=row["unresolved_gap"],
        stop_reason=row["stop_reason"],
        continuation_available=bool(row["continuation_available"]),
    )


@dataclass
class FollowupContext:
    """Snapshot for follow-up chat over the latest persisted digest run."""

    run_id: int | None
    digest: Digest | None
    news_items: list[NewsItem]
    ranked_items: list[RankedItem]
    warnings: list[ConnectorWarning]


class DigestStore:
    """Hybrid SQLite store: normalized columns plus JSON snapshots."""

    def __init__(self, db_path: str | Path, *, conn: sqlite3.Connection | None = None) -> None:
        self.db_path = Path(db_path)
        self._bound_conn = conn

    def _backup_path_for_version(self, version: str) -> Path:
        return self.db_path.with_name(f"{self.db_path.name}.v{version}.bak")

    def _ensure_backup(self, version: str) -> None:
        backup_path = self._backup_path_for_version(version)
        fd, raw_tmp = tempfile.mkstemp(
            dir=backup_path.parent,
            prefix=f".{self.db_path.name}.v{version}.",
            suffix=".bak.tmp",
        )
        os.close(fd)
        tmp_path = Path(raw_tmp)
        source: sqlite3.Connection | None = None
        destination: sqlite3.Connection | None = None
        try:
            source = sqlite3.connect(self.db_path, timeout=_MIGRATION_BUSY_TIMEOUT_MS / 1000)
            destination = sqlite3.connect(tmp_path)
            source.backup(destination)
        except BaseException:
            if destination is not None:
                destination.close()
            if source is not None:
                source.close()
            tmp_path.unlink(missing_ok=True)
            raise
        destination.close()
        source.close()
        try:
            os.replace(tmp_path, backup_path)
        except BaseException:
            tmp_path.unlink(missing_ok=True)
            raise

    def _apply_v2_ddl(self, conn: sqlite3.Connection) -> None:
        statements = (
            """
            CREATE TABLE IF NOT EXISTS sessions (
              id TEXT PRIMARY KEY NOT NULL,
              title TEXT,
              connector_names TEXT,
              items_per_source INTEGER,
              created_at TEXT NOT NULL,
              updated_at TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS session_messages (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
              sequence INTEGER NOT NULL,
              role TEXT NOT NULL CHECK (role IN ('user', 'assistant')),
              content TEXT NOT NULL,
              run_id INTEGER REFERENCES runs(id) ON DELETE SET NULL,
              created_at TEXT NOT NULL,
              UNIQUE (session_id, sequence)
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS session_requests (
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
              interpretation_json TEXT,
              started_at TEXT NOT NULL,
              completed_at TEXT,
              PRIMARY KEY (session_id, id)
            )
            """,
            """
            ALTER TABLE runs ADD COLUMN session_id TEXT REFERENCES sessions(id) ON DELETE SET NULL
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_runs_session_id_id ON runs(session_id, id DESC)
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_session_messages_session_sequence
              ON session_messages(session_id, sequence)
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_session_requests_session_started
              ON session_requests(session_id, started_at DESC)
            """,
        )
        for statement in statements:
            conn.execute(statement)

    def _apply_v3_ddl(self, conn: sqlite3.Connection) -> None:
        columns = {
            row[1] for row in conn.execute("PRAGMA table_info(session_requests)").fetchall()
        }
        if "interpretation_json" not in columns:
            conn.execute("ALTER TABLE session_requests ADD COLUMN interpretation_json TEXT")

    def _apply_v4_ddl(self, conn: sqlite3.Connection) -> None:
        statements = (
            """
            CREATE TABLE IF NOT EXISTS source_settings (
              source TEXT PRIMARY KEY NOT NULL,
              settings_json TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS secrets (
              name TEXT PRIMARY KEY NOT NULL,
              ciphertext TEXT NOT NULL,
              updated_at TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS app_settings (
              key TEXT PRIMARY KEY NOT NULL,
              value TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS credential_health (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              source TEXT NOT NULL,
              observed_at TEXT NOT NULL,
              credential_version TEXT NOT NULL,
              kind TEXT NOT NULL CHECK (kind IN ('connector', 'test')),
              result TEXT NOT NULL
            )
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_credential_health_source
              ON credential_health(source, credential_version, observed_at DESC)
            """,
        )
        for statement in statements:
            conn.execute(statement)
        table_names = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        if "digest_entries" in table_names:
            entry_columns = {
                row[1] for row in conn.execute("PRAGMA table_info(digest_entries)").fetchall()
            }
            if "language" not in entry_columns:
                conn.execute("ALTER TABLE digest_entries ADD COLUMN language TEXT")

    def _apply_v5_ddl(self, conn: sqlite3.Connection) -> None:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS research_records (
              session_id TEXT NOT NULL,
              request_id TEXT NOT NULL,
              question TEXT NOT NULL,
              digest_id INTEGER NOT NULL,
              display_rank INTEGER NOT NULL,
              subject TEXT,
              continuation_of TEXT,
              evidence_json TEXT NOT NULL,
              answer_json TEXT,
              outcomes_json TEXT NOT NULL,
              limitations_json TEXT NOT NULL,
              unresolved_gap TEXT,
              stop_reason TEXT NOT NULL,
              continuation_available INTEGER NOT NULL,
              PRIMARY KEY (session_id, request_id),
              FOREIGN KEY (session_id, request_id)
                REFERENCES session_requests(session_id, id) ON DELETE CASCADE
            )
            """
        )

    def _apply_v6_ddl(self, conn: sqlite3.Connection) -> None:
        columns = {
            row[1] for row in conn.execute("PRAGMA table_info(runs)").fetchall()
        }
        if "scheduled_date" not in columns:
            conn.execute(
                """
                ALTER TABLE runs ADD COLUMN scheduled_date TEXT CHECK (
                  scheduled_date IS NULL OR (
                    session_id IS NULL
                    AND date(scheduled_date, '+0 days') IS scheduled_date
                  )
                )
                """
            )
        statements = (
            """
            CREATE INDEX IF NOT EXISTS idx_runs_scheduled_date_id
              ON runs(scheduled_date, id DESC) WHERE scheduled_date IS NOT NULL
            """,
            """
            CREATE TABLE IF NOT EXISTS digest_schedule (
              id INTEGER PRIMARY KEY CHECK (id = 1),
              enabled INTEGER NOT NULL CHECK (enabled IN (0, 1)),
              time_of_day TEXT NOT NULL,
              timezone TEXT NOT NULL,
              sources_json TEXT NOT NULL,
              topic TEXT,
              active_from TEXT,
              last_checked_at TEXT
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS delivery_channels (
              channel TEXT PRIMARY KEY CHECK (channel IN ('email', 'wecom', 'whatsapp')),
              enabled INTEGER NOT NULL CHECK (enabled IN (0, 1)),
              settings_json TEXT NOT NULL,
              destination_fingerprint TEXT,
              confirmed_at TEXT,
              CHECK (confirmed_at IS NULL OR destination_fingerprint IS NOT NULL)
            )
            """,
            """
            INSERT OR IGNORE INTO delivery_channels (
              channel, enabled, settings_json, destination_fingerprint, confirmed_at
            ) VALUES
              ('email', 0, '{}', NULL, NULL),
              ('wecom', 0, '{}', NULL, NULL),
              ('whatsapp', 0, '{}', NULL, NULL)
            """,
            """
            CREATE TABLE IF NOT EXISTS scheduled_runs (
              scheduled_date TEXT PRIMARY KEY,
              status TEXT NOT NULL CHECK (
                status IN ('pending', 'generating', 'failed', 'quiet', 'generated', 'missed')
              ),
              generation_attempts INTEGER NOT NULL DEFAULT 0 CHECK (
                generation_attempts BETWEEN 0 AND 2
              ),
              run_id INTEGER UNIQUE REFERENCES runs(id),
              scheduled_for TEXT,
              collected_at TEXT,
              failed_sources_json TEXT NOT NULL DEFAULT '[]',
              juya_omitted_count INTEGER NOT NULL DEFAULT 0 CHECK (juya_omitted_count >= 0),
              reason TEXT
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS delivery_records (
              id INTEGER PRIMARY KEY,
              kind TEXT NOT NULL CHECK (kind IN ('scheduled', 'test')),
              scheduled_date TEXT REFERENCES scheduled_runs(scheduled_date),
              channel TEXT NOT NULL REFERENCES delivery_channels(channel),
              digest_id INTEGER REFERENCES digests(id),
              destination_fingerprint TEXT,
              status TEXT NOT NULL CHECK (
                status IN (
                  'pending', 'submitting', 'accepted', 'retryable',
                  'failed', 'unknown', 'cancelled', 'skipped'
                )
              ),
              attempt_count INTEGER NOT NULL DEFAULT 0 CHECK (attempt_count BETWEEN 0 AND 3),
              created_at TEXT NOT NULL,
              updated_at TEXT NOT NULL,
              last_attempt_at TEXT,
              next_attempt_at TEXT,
              provider_message_id TEXT,
              error_summary TEXT,
              CHECK (
                (kind = 'scheduled' AND scheduled_date IS NOT NULL AND digest_id IS NOT NULL)
                OR (
                  kind = 'test' AND scheduled_date IS NULL AND digest_id IS NULL
                  AND attempt_count <= 1
                )
              )
            )
            """,
            """
            CREATE UNIQUE INDEX IF NOT EXISTS idx_delivery_records_scheduled_slot
              ON delivery_records(scheduled_date, channel) WHERE kind = 'scheduled'
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_delivery_records_updated
              ON delivery_records(updated_at DESC, id DESC)
            """,
            """
            CREATE TABLE IF NOT EXISTS scheduled_chats (
              run_id INTEGER PRIMARY KEY REFERENCES runs(id) ON DELETE CASCADE,
              session_id TEXT NOT NULL UNIQUE REFERENCES sessions(id) ON DELETE CASCADE
            )
            """,
        )
        for statement in statements:
            conn.execute(statement)
        # A new schedule starts in this machine's zone; an existing row keeps its own.
        conn.execute(
            """
            INSERT OR IGNORE INTO digest_schedule (
              id, enabled, time_of_day, timezone, sources_json, topic,
              active_from, last_checked_at
            ) VALUES (1, 0, '08:00', ?, '["juya"]', NULL, NULL, NULL)
            """,
            (local_timezone_name(),),
        )

    def _apply_v7_ddl(self, conn: sqlite3.Connection) -> None:
        run_columns = {
            row[1] for row in conn.execute("PRAGMA table_info(scheduled_runs)").fetchall()
        }
        if "delivery_closed_at" not in run_columns:
            conn.execute(
                "ALTER TABLE scheduled_runs ADD COLUMN delivery_closed_at TEXT"
            )
        statements = (
            """
            CREATE TABLE IF NOT EXISTS automation_state (
              id INTEGER PRIMARY KEY CHECK (id = 1),
              last_background_check_at TEXT,
              last_manual_check_at TEXT,
              background_outcome TEXT,
              background_reason TEXT,
              background_duration_ms INTEGER CHECK (background_duration_ms >= 0),
              blocker TEXT,
              blocker_at TEXT,
              automation_id TEXT,
              config_changed_at TEXT
            )
            """,
            "INSERT OR IGNORE INTO automation_state (id) VALUES (1)",
            """
            CREATE TABLE IF NOT EXISTS check_executions (
              execution_id TEXT PRIMARY KEY NOT NULL,
              requested_at TEXT NOT NULL,
              started_at TEXT,
              finished_at TEXT,
              status TEXT NOT NULL CHECK (
                status IN (
                  'pending', 'running', 'completed',
                  'already_running', 'failed', 'interrupted'
                )
              ),
              outcome TEXT,
              reason TEXT
            )
            """,
        )
        for statement in statements:
            conn.execute(statement)

    def _apply_base_ddl(self, conn: sqlite3.Connection) -> None:
        statements = (
            """
            CREATE TABLE IF NOT EXISTS sessions (
              id TEXT PRIMARY KEY NOT NULL,
              title TEXT,
              connector_names TEXT,
              items_per_source INTEGER,
              created_at TEXT NOT NULL,
              updated_at TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS runs (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              requested_at TEXT NOT NULL,
              timeframe TEXT,
              request_topics_json TEXT NOT NULL,
              connector_names_json TEXT NOT NULL,
              session_id TEXT REFERENCES sessions(id) ON DELETE SET NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS news_items (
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
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS ranked_items (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              run_id INTEGER NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
              news_item_id INTEGER NOT NULL REFERENCES news_items(id) ON DELETE CASCADE,
              score_total REAL NOT NULL,
              selected INTEGER NOT NULL,
              selection_reason TEXT NOT NULL,
              score_breakdown_json TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS digests (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              run_id INTEGER NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
              generated_at TEXT NOT NULL,
              topics_json TEXT NOT NULL,
              timeframe TEXT
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS digest_entries (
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
              confidence_caveat TEXT,
              language TEXT
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS connector_warnings (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              run_id INTEGER NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
              connector TEXT NOT NULL,
              code TEXT NOT NULL,
              message TEXT NOT NULL,
              detail TEXT
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS session_messages (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
              sequence INTEGER NOT NULL,
              role TEXT NOT NULL CHECK (role IN ('user', 'assistant')),
              content TEXT NOT NULL,
              run_id INTEGER REFERENCES runs(id) ON DELETE SET NULL,
              created_at TEXT NOT NULL,
              UNIQUE (session_id, sequence)
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS session_requests (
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
              interpretation_json TEXT,
              started_at TEXT NOT NULL,
              completed_at TEXT,
              PRIMARY KEY (session_id, id)
            )
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_news_items_run ON news_items(run_id)
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_ranked_run ON ranked_items(run_id)
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_digest_run ON digests(run_id)
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_warnings_run ON connector_warnings(run_id)
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_runs_session_id_id ON runs(session_id, id DESC)
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_session_messages_session_sequence
              ON session_messages(session_id, sequence)
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_session_requests_session_started
              ON session_requests(session_id, started_at DESC)
            """,
        )
        for statement in statements:
            conn.execute(statement)

    @contextmanager
    def _conn(self) -> Iterator[sqlite3.Connection]:
        if self._bound_conn is not None:
            yield self._bound_conn
            return

        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def init_schema(self) -> None:
        conn = sqlite3.connect(self.db_path, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute(f"PRAGMA busy_timeout = {_MIGRATION_BUSY_TIMEOUT_MS}")
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS schema_meta (
                      key TEXT PRIMARY KEY NOT NULL,
                      value TEXT NOT NULL
                    )
                    """
                )
                row = conn.execute(
                    "SELECT value FROM schema_meta WHERE key = 'schema_version'"
                ).fetchone()
                stored_version = row["value"] if row is not None else None

                if stored_version == SCHEMA_VERSION:
                    conn.execute("COMMIT")
                    return

                if stored_version is not None and stored_version not in (
                    "1",
                    "2",
                    "3",
                    "4",
                    "5",
                    "6",
                ):
                    raise RuntimeError(
                        f"Unsupported DB schema version {stored_version!r}; "
                        f"expected {SCHEMA_VERSION!r}"
                    )

                if stored_version is None:
                    self._apply_base_ddl(conn)
                    self._apply_v4_ddl(conn)
                    self._apply_v5_ddl(conn)
                    self._apply_v6_ddl(conn)
                    self._apply_v7_ddl(conn)
                else:
                    self._ensure_backup(stored_version)
                    if stored_version == "1":
                        self._apply_v2_ddl(conn)
                    if stored_version in ("1", "2"):
                        self._apply_v3_ddl(conn)
                    if stored_version in ("1", "2", "3"):
                        self._apply_v4_ddl(conn)
                    if stored_version in ("1", "2", "3", "4"):
                        self._apply_v5_ddl(conn)
                    if stored_version in ("1", "2", "3", "4", "5"):
                        self._apply_v6_ddl(conn)
                    self._apply_v7_ddl(conn)
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO schema_meta (key, value)
                        VALUES ('schema_version', ?)
                        """,
                        (SCHEMA_VERSION,),
                    )
                if stored_version is None:
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO schema_meta (key, value)
                        VALUES ('schema_version', ?)
                        """,
                        (SCHEMA_VERSION,),
                    )
                conn.execute("COMMIT")
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
        finally:
            conn.close()

    def save_research_record(self, record: ResearchRecord) -> None:
        """Insert one record during the transaction that completes its request."""
        if self._bound_conn is None:
            raise RuntimeError("a research record requires the completion transaction")
        request = self._bound_conn.execute(
            """
            SELECT status, run_id FROM session_requests
            WHERE session_id = ? AND id = ?
            """,
            (record.session_id, record.request_id),
        ).fetchone()
        if request is None or request["status"] != "active" or request["run_id"] is not None:
            raise RuntimeError("research record requires its active request")
        retained = [
            observation.model_copy(
                update={
                    "candidate_links": [],
                    "data": {
                        "formatted_text": observation.data["formatted_text"]
                    }
                    if isinstance(observation.data.get("formatted_text"), str)
                    else {},
                }
            )
            for observation in record.evidence
        ]
        self._bound_conn.execute(
            """
            INSERT INTO research_records (
              session_id, request_id, question, digest_id, display_rank, subject,
              continuation_of, evidence_json, answer_json, outcomes_json,
              limitations_json, unresolved_gap, stop_reason, continuation_available
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                record.session_id,
                record.request_id,
                record.question,
                record.digest_id,
                record.display_rank,
                record.subject,
                record.continuation_of,
                json.dumps([item.model_dump(mode="json") for item in retained]),
                None
                if record.answer is None
                else record.answer.model_dump_json(),
                json.dumps([item.model_dump(mode="json") for item in record.outcomes]),
                json.dumps(record.limitations),
                record.unresolved_gap,
                record.stop_reason,
                int(record.continuation_available),
            ),
        )

    def research_summaries_for_messages(
        self, session_id: str, message_ids: list[int]
    ) -> dict[int, dict[str, object]]:
        """Saved-record controls for the assistant replies on one message page.

        Only a succeeded request that actually saved a record qualifies, and only
        the three control fields come back, never the evidence or the answer.
        """
        if not message_ids:
            return {}
        placeholders = ", ".join("?" for _ in message_ids)
        with self._conn() as conn:
            rows = conn.execute(
                f"""
                SELECT request.assistant_message_id AS message_id,
                       record.request_id AS record_request_id,
                       record.stop_reason AS stop_reason,
                       record.continuation_available AS continuation_available
                FROM session_requests AS request
                JOIN research_records AS record
                  ON record.session_id = request.session_id
                 AND record.request_id = request.id
                WHERE request.session_id = ?
                  AND request.status = 'succeeded'
                  AND request.assistant_message_id IN ({placeholders})
                """,
                (session_id, *message_ids),
            ).fetchall()
        return {
            int(row["message_id"]): {
                "record_request_id": row["record_request_id"],
                "stop_reason": row["stop_reason"],
                "continuation_available": bool(row["continuation_available"]),
            }
            for row in rows
        }

    def get_research_record(self, session_id: str, request_id: str) -> ResearchRecord | None:
        """Load one session-owned record, or none when that request has no record."""
        with self._conn() as conn:
            row = conn.execute(
                """
                SELECT * FROM research_records
                WHERE session_id = ? AND request_id = ?
                """,
                (session_id, request_id),
            ).fetchone()
        if row is None:
            return None
        return _research_record_from_row(row)

    def research_records_for_messages(
        self, session_id: str, message_ids: list[int]
    ) -> dict[int, ResearchRecord]:
        """Full saved records behind the given assistant replies of one session.

        Only a succeeded request whose record was saved in this session qualifies.
        """
        if not message_ids:
            return {}
        placeholders = ", ".join("?" for _ in message_ids)
        with self._conn() as conn:
            rows = conn.execute(
                f"""
                SELECT request.assistant_message_id AS message_id, record.*
                FROM session_requests AS request
                JOIN research_records AS record
                  ON record.session_id = request.session_id
                 AND record.request_id = request.id
                WHERE request.session_id = ?
                  AND request.status = 'succeeded'
                  AND request.assistant_message_id IN ({placeholders})
                """,
                (session_id, *message_ids),
            ).fetchall()
        return {int(row["message_id"]): _research_record_from_row(row) for row in rows}

    def save_run(
        self,
        *,
        requested_at: datetime | None,
        timeframe: str | None,
        topics: list[str],
        connector_names: list[str],
        session_id: str | None = None,
        scheduled_date: date | None = None,
    ) -> int:
        ts = requested_at if requested_at is not None else utcnow()
        payload: tuple[object, ...] = (
            ts.isoformat(),
            timeframe,
            json.dumps(topics),
            json.dumps(connector_names),
            session_id,
        )
        with self._conn() as conn:
            if scheduled_date is None:
                cur = conn.execute(
                    """
                    INSERT INTO runs (
                      requested_at, timeframe, request_topics_json, connector_names_json, session_id
                    )
                    VALUES (?,?,?,?,?)
                    """,
                    payload,
                )
            else:
                cur = conn.execute(
                    """
                    INSERT INTO runs (
                      requested_at, timeframe, request_topics_json, connector_names_json,
                      session_id, scheduled_date
                    )
                    VALUES (?,?,?,?,?,?)
                    """,
                    (*payload, scheduled_date.isoformat()),
                )
            return int(cur.lastrowid)

    def save_connector_result(self, run_id: int, result: ConnectorResult) -> None:
        self.save_connector_warnings(run_id, result.warnings)
        for item in result.items:
            self._insert_news_item(run_id, item)

    def save_connector_warnings(self, run_id: int, warnings: list[ConnectorWarning]) -> None:
        with self._conn() as conn:
            for w in warnings:
                conn.execute(
                    """
                    INSERT INTO connector_warnings (run_id, connector, code, message, detail)
                    VALUES (?,?,?,?,?)
                    """,
                    (run_id, w.connector, w.code, w.message, w.detail),
                )

    def upsert_news_item(self, run_id: int, item: NewsItem) -> None:
        """Insert or replace a normalized news row for a run."""
        self._insert_news_item(run_id, item)

    def _insert_news_item(self, run_id: int, item: NewsItem) -> None:
        payload_json = json.dumps(item.model_dump(mode="json"), ensure_ascii=False)
        with self._conn() as conn:
            conn.execute(
                """
                INSERT INTO news_items (
                  run_id, source, source_id, url, title, published_at, collected_at,
                  author, stars_or_views, language, metadata_completeness, raw_snippet,
                  tags_json, topic_matches_json, content_confidence, raw_payload_json
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(run_id, source, source_id) DO UPDATE SET
                  url=excluded.url,
                  title=excluded.title,
                  published_at=excluded.published_at,
                  collected_at=excluded.collected_at,
                  author=excluded.author,
                  stars_or_views=excluded.stars_or_views,
                  language=excluded.language,
                  metadata_completeness=excluded.metadata_completeness,
                  raw_snippet=excluded.raw_snippet,
                  tags_json=excluded.tags_json,
                  topic_matches_json=excluded.topic_matches_json,
                  content_confidence=excluded.content_confidence,
                  raw_payload_json=excluded.raw_payload_json
                """,
                (
                    run_id,
                    item.source.value,
                    item.source_id,
                    item.url,
                    item.title,
                    item.published_at.isoformat() if item.published_at else None,
                    item.collected_at.isoformat(),
                    item.author,
                    item.stars_or_views,
                    item.language,
                    item.metadata_completeness,
                    item.raw_snippet,
                    json.dumps(item.tags),
                    json.dumps(item.topic_matches),
                    item.content_confidence.value if item.content_confidence else None,
                    payload_json,
                ),
            )

    def save_ranked_items(self, run_id: int, ranked: list[RankedItem]) -> None:
        with self._conn() as conn:
            conn.execute("DELETE FROM ranked_items WHERE run_id = ?", (run_id,))
            for ri in ranked:
                cur = conn.execute(
                    """
                    SELECT id FROM news_items
                    WHERE run_id = ? AND source = ? AND source_id = ?
                    """,
                    (run_id, ri.item.source.value, ri.item.source_id),
                )
                row = cur.fetchone()
                if row is None:
                    raise ValueError(
                        f"No news_item for run {run_id} source={ri.item.source!r} id={ri.item.source_id!r}"
                    )
                news_item_id = int(row["id"])
                conn.execute(
                    """
                    INSERT INTO ranked_items (
                      run_id, news_item_id, score_total, selected, selection_reason, score_breakdown_json
                    ) VALUES (?,?,?,?,?,?)
                    """,
                    (
                        run_id,
                        news_item_id,
                        ri.score_total,
                        1 if ri.selected else 0,
                        ri.selection_reason,
                        json.dumps(ri.score_breakdown),
                    ),
                )

    @staticmethod
    def _digest_entries_supports_language(conn: sqlite3.Connection) -> bool:
        columns = {
            row[1] for row in conn.execute("PRAGMA table_info(digest_entries)").fetchall()
        }
        return "language" in columns

    def _insert_digest_entry(
        self,
        conn: sqlite3.Connection,
        *,
        digest_id: int,
        entry: DigestEntry,
    ) -> None:
        if self._digest_entries_supports_language(conn):
            conn.execute(
                """
                INSERT INTO digest_entries (
                  digest_id, source_kind, source_id, title, source_name, source_url,
                  summary, why_it_matters, background_knowledge, follow_up_action,
                  confidence_caveat, language
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    digest_id,
                    entry.source_kind.value,
                    entry.source_id,
                    entry.title,
                    entry.source_name,
                    entry.source_url,
                    entry.summary,
                    entry.why_it_matters,
                    entry.background_knowledge,
                    entry.follow_up_action.value,
                    entry.confidence_caveat,
                    entry.language,
                ),
            )
            return
        conn.execute(
            """
            INSERT INTO digest_entries (
              digest_id, source_kind, source_id, title, source_name, source_url,
              summary, why_it_matters, background_knowledge, follow_up_action, confidence_caveat
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                digest_id,
                entry.source_kind.value,
                entry.source_id,
                entry.title,
                entry.source_name,
                entry.source_url,
                entry.summary,
                entry.why_it_matters,
                entry.background_knowledge,
                entry.follow_up_action.value,
                entry.confidence_caveat,
            ),
        )

    def save_digest(self, run_id: int, digest: Digest) -> int:
        with self._conn() as conn:
            cur = conn.execute(
                """
                INSERT INTO digests (run_id, generated_at, topics_json, timeframe)
                VALUES (?,?,?,?)
                """,
                (
                    run_id,
                    digest.generated_at.isoformat(),
                    json.dumps(digest.topics),
                    digest.timeframe,
                ),
            )
            digest_id = int(cur.lastrowid)
            for entry in digest.entries:
                self._insert_digest_entry(conn, digest_id=digest_id, entry=entry)
            return digest_id

    def save_digest_bundle(
        self,
        *,
        requested_at: datetime | None,
        timeframe: str | None,
        topics: list[str],
        connector_names: list[str],
        items: list[NewsItem],
        warnings: list[ConnectorWarning],
        ranked: list[RankedItem],
        digest: Digest,
        session_id: str | None = None,
        request_id: str | None = None,
        scheduled_date: date | None = None,
    ) -> int:
        """Persist a complete digest bundle in one SQLite transaction."""
        with self._conn() as conn:
            bound = DigestStore(self.db_path, conn=conn)
            run_id = bound.save_run(
                requested_at=requested_at,
                timeframe=timeframe,
                topics=topics,
                connector_names=connector_names,
                session_id=session_id,
                scheduled_date=scheduled_date,
            )
            if scheduled_date is not None and digest.entries:
                duplicate = conn.execute(
                    """
                    SELECT r.id
                    FROM runs r
                    JOIN digests d ON d.run_id = r.id
                    WHERE r.scheduled_date = ?
                      AND EXISTS (
                        SELECT 1 FROM digest_entries de WHERE de.digest_id = d.id
                      )
                    ORDER BY r.id DESC
                    LIMIT 1
                    """,
                    (scheduled_date.isoformat(),),
                ).fetchone()
                if duplicate is not None:
                    raise ValueError(
                        "a usable scheduled digest already exists for "
                        f"{scheduled_date.isoformat()}"
                    )
            bound.save_connector_result(
                run_id,
                ConnectorResult(
                    items=items,
                    warnings=warnings,
                    raw_count=len(items),
                ),
            )
            bound.save_ranked_items(run_id, ranked)
            bound.save_digest(run_id, digest)
            if session_id is not None:
                session_store = SessionStore(self.db_path, conn=conn)
                if request_id is not None:
                    session_store.update_request_run_id(
                        session_id,
                        request_id,
                        run_id,
                    )
                else:
                    session_store.link_active_request_run(
                        session_id,
                        run_id,
                    )
            return run_id

    def get_latest_digest(self) -> Digest | None:
        row = self._latest_digest_row()
        if row is None:
            return None
        return self._digest_from_row(row)

    @staticmethod
    def _runs_supports_scheduled_date(conn: sqlite3.Connection) -> bool:
        return any(
            row[1] == "scheduled_date"
            for row in conn.execute("PRAGMA table_info(runs)").fetchall()
        )

    def get_scheduled_date_for_run(self, run_id: int) -> str | None:
        """The local date a scheduled run was collected for; None for other runs."""
        with self._conn() as conn:
            if not self._runs_supports_scheduled_date(conn):
                return None
            row = conn.execute(
                "SELECT scheduled_date FROM runs WHERE id = ?", (run_id,)
            ).fetchone()
        return None if row is None else row["scheduled_date"]

    def get_scheduled_times(self, run_id: int) -> dict[str, str | None]:
        """``scheduled_for`` and ``collected_at`` of a run; both None unless scheduled.

        The date row's collection time counts only when that row owns this run.
        """
        times: dict[str, str | None] = {
            "scheduled_for": None,
            "collected_at": None,
            "schedule_timezone": None,
        }
        with self._conn() as conn:
            if not self._runs_supports_scheduled_date(conn):
                return times
            row = conn.execute(
                """
                SELECT s.scheduled_for, s.collected_at, s.run_id AS owner_run_id,
                       d.generated_at
                FROM runs r
                JOIN digests d ON d.run_id = r.id
                LEFT JOIN scheduled_runs s ON s.scheduled_date = r.scheduled_date
                WHERE r.id = ? AND r.scheduled_date IS NOT NULL
                """,
                (run_id,),
            ).fetchone()
            zone = None
            if row is not None and conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'digest_schedule'"
            ).fetchone():
                zone_row = conn.execute(
                    "SELECT timezone FROM digest_schedule WHERE id = 1"
                ).fetchone()
                zone = zone_row["timezone"] if zone_row is not None else None
        if row is None:
            return times
        owned = row["owner_run_id"] == run_id
        times["scheduled_for"] = row["scheduled_for"]
        times["collected_at"] = (owned and row["collected_at"]) or row["generated_at"]
        times["schedule_timezone"] = zone
        return times

    def _latest_digest_row(self) -> sqlite3.Row | None:
        with self._conn() as conn:
            scheduled_filter = (
                " AND r.scheduled_date IS NULL"
                if self._runs_supports_scheduled_date(conn)
                else ""
            )
            return conn.execute(
                f"""
                SELECT d.*
                FROM digests d
                JOIN runs r ON r.id = d.run_id
                WHERE r.session_id IS NULL{scheduled_filter}
                ORDER BY d.id DESC
                LIMIT 1
                """
            ).fetchone()

    def _digest_from_row(self, row: sqlite3.Row) -> Digest:
        digest_id = int(row["id"])
        with self._conn() as conn:
            erows = conn.execute(
                "SELECT * FROM digest_entries WHERE digest_id = ? ORDER BY id ASC",
                (digest_id,),
            ).fetchall()
        entries: list[DigestEntry] = []
        for er in erows:
            entries.append(
                DigestEntry(
                    source_kind=SourceKind(er["source_kind"]),
                    source_id=er["source_id"],
                    title=er["title"],
                    source_name=er["source_name"],
                    source_url=er["source_url"],
                    summary=er["summary"],
                    why_it_matters=er["why_it_matters"],
                    background_knowledge=er["background_knowledge"],
                    follow_up_action=FollowUpAction(er["follow_up_action"]),
                    confidence_caveat=er["confidence_caveat"],
                    language=er["language"] if "language" in er.keys() else None,
                )
            )
        return Digest(
            generated_at=datetime.fromisoformat(row["generated_at"].replace("Z", "+00:00")),
            entries=entries,
            topics=json.loads(row["topics_json"]),
            timeframe=row["timeframe"],
        )

    def get_latest_followup_context(self) -> FollowupContext:
        drow = self._latest_digest_row()
        if drow is not None:
            run_id = int(drow["run_id"])
            digest = self._digest_from_row(drow)
        else:
            digest = None
            run_id = self._latest_run_id()

        if run_id is None:
            return FollowupContext(
                run_id=None,
                digest=None,
                news_items=[],
                ranked_items=[],
                warnings=[],
            )

        news_items = self._load_news_items(run_id)
        ranked_items = self._load_ranked_items(run_id)
        warnings = self._load_warnings(run_id)
        return FollowupContext(
            run_id=run_id,
            digest=digest,
            news_items=news_items,
            ranked_items=ranked_items,
            warnings=warnings,
        )

    def _latest_run_id(self) -> int | None:
        with self._conn() as conn:
            scheduled_filter = (
                " AND scheduled_date IS NULL"
                if self._runs_supports_scheduled_date(conn)
                else ""
            )
            row = conn.execute(
                f"""
                SELECT id FROM runs
                WHERE session_id IS NULL{scheduled_filter}
                ORDER BY id DESC
                LIMIT 1
                """
            ).fetchone()
            return int(row["id"]) if row else None

    def _load_news_items(self, run_id: int) -> list[NewsItem]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM news_items WHERE run_id = ? ORDER BY id ASC",
                (run_id,),
            ).fetchall()
        out: list[NewsItem] = []
        for r in rows:
            out.append(NewsItem.model_validate(json.loads(r["raw_payload_json"])))
        return out

    def _load_warnings(self, run_id: int) -> list[ConnectorWarning]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM connector_warnings WHERE run_id = ? ORDER BY id ASC",
                (run_id,),
            ).fetchall()
        return [
            ConnectorWarning(
                connector=r["connector"],
                code=r["code"],
                message=r["message"],
                detail=r["detail"],
            )
            for r in rows
        ]

    def _load_ranked_items(self, run_id: int) -> list[RankedItem]:
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT r.*, n.raw_payload_json AS item_json
                FROM ranked_items r
                JOIN news_items n ON n.id = r.news_item_id
                WHERE r.run_id = ?
                ORDER BY r.id ASC
                """,
                (run_id,),
            ).fetchall()
        out: list[RankedItem] = []
        for r in rows:
            item = NewsItem.model_validate(json.loads(r["item_json"]))
            ri = RankedItem(
                item=item,
                score_total=float(r["score_total"]),
                score_breakdown=json.loads(r["score_breakdown_json"]),
                selected=bool(r["selected"]),
                selection_reason=r["selection_reason"],
            )
            out.append(ri)
        return out

    def _parse_stored_datetime(self, value: str) -> datetime:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))

    def _historical_row_to_candidate(self, row: sqlite3.Row) -> dict[str, Any]:
        return {
            "title": row["title"],
            "summary": row["summary"],
            "why_it_matters": row["why_it_matters"],
            "background_knowledge": row["background_knowledge"],
            "digest_topics": json.loads(row["topics_json"]),
            "generated_at": self._parse_stored_datetime(row["generated_at"]),
            "digest_id": int(row["digest_id"]),
            "rank": int(row["display_rank"]),
            "run_id": int(row["run_id"]),
            "entry_id": int(row["id"]),
            "source_kind": SourceKind(row["source_kind"]),
            "source_id": row["source_id"],
            "source_name": row["source_name"],
            "source_url": row["source_url"],
            "session_id": row["session_id"],
            "scheduled": row["scheduled_date"] is not None,
            "scheduled_chat_id": row["scheduled_chat_id"],
        }

    def _utc_day_start(self, day: date) -> datetime:
        return datetime(day.year, day.month, day.day, tzinfo=UTC)

    def _utc_day_end_exclusive(self, day: date) -> datetime:
        return self._utc_day_start(day + timedelta(days=1))

    def list_historical_digest_entries(
        self,
        *,
        sources: list[str] | None = None,
        since: date | None = None,
        until: date | None = None,
        cap: int = HISTORY_CANDIDATE_CAP,
    ) -> tuple[list[dict[str, Any]], bool]:
        with self._conn() as conn:
            count = conn.execute("SELECT COUNT(*) AS c FROM digest_entries").fetchone()["c"]
            if count == 0:
                return [], False

            where_clauses: list[str] = []
            params: list[Any] = []
            if sources:
                placeholders = ",".join("?" for _ in sources)
                where_clauses.append(f"re.source_kind IN ({placeholders})")
                params.extend(sources)
            if since is not None:
                where_clauses.append("re.generated_at >= ?")
                params.append(self._utc_day_start(since).isoformat())
            if until is not None:
                where_clauses.append("re.generated_at < ?")
                params.append(self._utc_day_end_exclusive(until).isoformat())
            where_sql = f"WHERE {' AND '.join(where_clauses)}" if where_clauses else ""

            if self._runs_supports_scheduled_date(conn):
                scheduled_columns = (
                    "r.scheduled_date, sc.session_id AS scheduled_chat_id"
                )
                scheduled_join = "LEFT JOIN scheduled_chats sc ON sc.run_id = d.run_id"
            else:
                scheduled_columns = "NULL AS scheduled_date, NULL AS scheduled_chat_id"
                scheduled_join = ""

            query = f"""
                WITH ranked_entries AS (
                  SELECT
                    de.*,
                    d.run_id,
                    d.generated_at,
                    d.topics_json,
                    d.id AS digest_id,
                    r.session_id,
                    {scheduled_columns},
                    ROW_NUMBER() OVER (
                      PARTITION BY de.digest_id ORDER BY de.id ASC
                    ) AS display_rank
                  FROM digest_entries de
                  JOIN digests d ON d.id = de.digest_id
                  LEFT JOIN runs r ON r.id = d.run_id
                  {scheduled_join}
                )
                SELECT * FROM ranked_entries re
                {where_sql}
                ORDER BY re.generated_at DESC, re.digest_id DESC, re.display_rank ASC
                LIMIT ?
            """
            params.append(cap + 1)
            rows = conn.execute(query, params).fetchall()

        truncated = len(rows) > cap
        if truncated:
            rows = rows[:cap]
        return [self._historical_row_to_candidate(row) for row in rows], truncated

    def get_digest_by_run_id(self, run_id: int) -> Digest | None:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM digests WHERE run_id = ?",
                (run_id,),
            ).fetchone()
        if row is None:
            return None
        return self._digest_from_row(row)

    def get_digest_id_for_run(self, run_id: int) -> int | None:
        """Return the saved digest row id for a run, or None when absent."""
        with self._conn() as conn:
            row = conn.execute(
                "SELECT id FROM digests WHERE run_id = ?",
                (run_id,),
            ).fetchone()
        return int(row["id"]) if row is not None else None

    def get_news_items_for_run(self, run_id: int) -> list[NewsItem]:
        return self._load_news_items(run_id)

    def get_connector_warnings_for_run(self, run_id: int) -> list[ConnectorWarning]:
        """Return persisted connector warnings for a saved digest run."""
        return self._load_warnings(run_id)

    def get_followup_context_for_digest(self, digest_id: int) -> FollowupContext | None:
        with self._conn() as conn:
            row = conn.execute("SELECT * FROM digests WHERE id = ?", (digest_id,)).fetchone()
        if row is None:
            return None
        run_id = int(row["run_id"])
        digest = self._digest_from_row(row)
        return FollowupContext(
            run_id=run_id,
            digest=digest,
            news_items=self._load_news_items(run_id),
            ranked_items=self._load_ranked_items(run_id),
            warnings=self._load_warnings(run_id),
        )

    def get_followup_context_for_session(self, session_id: str) -> FollowupContext:
        with self._conn() as conn:
            row = conn.execute(
                """
                SELECT d.*
                FROM session_requests sr
                JOIN digests d ON d.run_id = sr.run_id
                WHERE sr.session_id = ?
                  AND sr.status = 'succeeded'
                  AND sr.run_id IS NOT NULL
                ORDER BY sr.started_at DESC, sr.id DESC
                LIMIT 1
                """,
                (session_id,),
            ).fetchone()

        if row is None:
            return FollowupContext(
                run_id=None,
                digest=None,
                news_items=[],
                ranked_items=[],
                warnings=[],
            )

        run_id = int(row["run_id"])
        digest = self._digest_from_row(row)
        return FollowupContext(
            run_id=run_id,
            digest=digest,
            news_items=self._load_news_items(run_id),
            ranked_items=self._load_ranked_items(run_id),
            warnings=self._load_warnings(run_id),
        )
