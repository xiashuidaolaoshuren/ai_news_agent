"""SQLite repository for sessions, messages, and session requests (Milestone 8A.1 T3/T4)."""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from ai_news_agent.models import utcnow
from ai_news_agent.repositories.session_records import (
    MessageRecord,
    SessionRecord,
    SessionRequestRecord,
    SessionRequestStats,
    message_record_from_row,
    request_record_from_row,
    session_record_from_row,
)

_TERMINAL_REQUEST_STATUSES = frozenset(
    {"succeeded", "failed", "cancelled", "interrupted"}
)


class SessionStore:
    """Session, message, and session-request SQL only."""

    def __init__(self, db_path: str | Path, *, conn: sqlite3.Connection | None = None) -> None:
        self.db_path = Path(db_path)
        self._bound_conn = conn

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

    def _encode_connector_names(self, connector_names: list[str] | None) -> str | None:
        if connector_names is None:
            return None
        if not connector_names:
            raise ValueError("connector_names must be non-empty when provided")
        return json.dumps(connector_names)

    def create_session(
        self,
        session_id: str,
        *,
        title: str | None = None,
        connector_names: list[str] | None = None,
        items_per_source: int | None = None,
    ) -> None:
        now = utcnow().isoformat()
        with self._conn() as conn:
            conn.execute(
                """
                INSERT INTO sessions (
                  id, title, connector_names, items_per_source, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    session_id,
                    title,
                    self._encode_connector_names(connector_names),
                    items_per_source,
                    now,
                    now,
                ),
            )

    def get_session(self, session_id: str) -> SessionRecord | None:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM sessions WHERE id = ?",
                (session_id,),
            ).fetchone()
        return session_record_from_row(row) if row is not None else None

    def list_sessions(self) -> list[SessionRecord]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM sessions ORDER BY updated_at DESC, id DESC"
            ).fetchall()
        return [session_record_from_row(row) for row in rows]

    def rename_session(self, session_id: str, title: str) -> None:
        with self._conn() as conn:
            conn.execute(
                """
                UPDATE sessions
                SET title = ?, updated_at = ?
                WHERE id = ?
                """,
                (title, utcnow().isoformat(), session_id),
            )

    def update_preferences(
        self,
        session_id: str,
        *,
        connector_names: list[str] | None,
        items_per_source: int | None,
    ) -> None:
        with self._conn() as conn:
            conn.execute(
                """
                UPDATE sessions
                SET connector_names = ?, items_per_source = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    self._encode_connector_names(connector_names),
                    items_per_source,
                    utcnow().isoformat(),
                    session_id,
                ),
            )

    def insert_message(
        self,
        session_id: str,
        *,
        role: str,
        content: str,
        run_id: int | None = None,
    ) -> int:
        now = utcnow().isoformat()
        with self._conn() as conn:
            row = conn.execute(
                """
                SELECT COALESCE(MAX(sequence), 0) AS max_sequence
                FROM session_messages
                WHERE session_id = ?
                """,
                (session_id,),
            ).fetchone()
            sequence = int(row["max_sequence"]) + 1
            cur = conn.execute(
                """
                INSERT INTO session_messages (
                  session_id, sequence, role, content, run_id, created_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (session_id, sequence, role, content, run_id, now),
            )
            conn.execute(
                "UPDATE sessions SET updated_at = ? WHERE id = ?",
                (now, session_id),
            )
            return int(cur.lastrowid)

    def list_messages(self, session_id: str) -> list[MessageRecord]:
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT * FROM session_messages
                WHERE session_id = ?
                ORDER BY sequence ASC
                """,
                (session_id,),
            ).fetchall()
        return [message_record_from_row(row) for row in rows]

    def list_all_messages(self) -> list[MessageRecord]:
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT * FROM session_messages
                ORDER BY session_id ASC, sequence ASC
                """
            ).fetchall()
        return [message_record_from_row(row) for row in rows]

    def delete_session(self, session_id: str) -> None:
        with self._conn() as conn:
            conn.execute("DELETE FROM sessions WHERE id = ?", (session_id,))

    def create_request(
        self,
        session_id: str,
        request_id: str,
        *,
        user_message_id: int,
        correlation_id: str,
        started_at: str | None = None,
    ) -> None:
        started = started_at if started_at is not None else utcnow().isoformat()
        with self._conn() as conn:
            conn.execute(
                """
                INSERT INTO session_requests (
                  id, session_id, status, user_message_id, correlation_id, started_at
                ) VALUES (?, ?, 'active', ?, ?, ?)
                """,
                (request_id, session_id, user_message_id, correlation_id, started),
            )

    def get_request(
        self,
        session_id: str,
        request_id: str,
    ) -> SessionRequestRecord | None:
        with self._conn() as conn:
            row = conn.execute(
                """
                SELECT * FROM session_requests
                WHERE session_id = ? AND id = ?
                """,
                (session_id, request_id),
            ).fetchone()
        return request_record_from_row(row) if row is not None else None

    def list_requests(self, session_id: str) -> list[SessionRequestRecord]:
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT * FROM session_requests
                WHERE session_id = ?
                ORDER BY started_at DESC, id DESC
                """,
                (session_id,),
            ).fetchall()
        return [request_record_from_row(row) for row in rows]

    def get_session_request_stats(
        self,
        session_ids: list[str] | None = None,
    ) -> dict[str, SessionRequestStats]:
        """Digest counts and active request ids for one or many sessions.

        ``session_ids=None`` covers every session; an empty sequence returns
        an empty map. Both values come from one aggregate query.
        """
        if session_ids is not None and not session_ids:
            return {}
        where_sql = ""
        params: list[str] = []
        if session_ids is not None:
            placeholders = ",".join("?" for _ in session_ids)
            where_sql = f"WHERE session_id IN ({placeholders})"
            params.extend(session_ids)
        with self._conn() as conn:
            rows = conn.execute(
                f"""
                SELECT session_id,
                       SUM(
                         CASE
                           WHEN status = 'succeeded' AND run_id IS NOT NULL THEN 1
                           ELSE 0
                         END
                       ) AS digest_count,
                       MAX(CASE WHEN status = 'active' THEN id END) AS active_request_id
                FROM session_requests
                {where_sql}
                GROUP BY session_id
                """,
                params,
            ).fetchall()
            scheduled = self._scheduled_digest_ids(conn, session_ids)
        return {
            row["session_id"]: SessionRequestStats(
                digest_count=int(row["digest_count"]),
                active_request_id=row["active_request_id"],
                scheduled_digest_id=scheduled.get(row["session_id"]),
            )
            for row in rows
        }

    @staticmethod
    def _scheduled_digest_ids(
        conn: sqlite3.Connection, session_ids: list[str] | None
    ) -> dict[str, int]:
        """The scheduled digest each scheduled chat was started from, by session id."""
        table = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'scheduled_chats'"
        ).fetchone()
        if table is None:
            return {}
        where_sql = ""
        params: list[str] = []
        if session_ids is not None:
            placeholders = ",".join("?" for _ in session_ids)
            where_sql = f"WHERE sc.session_id IN ({placeholders})"
            params.extend(session_ids)
        rows = conn.execute(
            f"""
            SELECT sc.session_id, MIN(d.id) AS digest_id
            FROM scheduled_chats sc
            JOIN digests d ON d.run_id = sc.run_id
            {where_sql}
            GROUP BY sc.session_id
            """,
            params,
        ).fetchall()
        return {row["session_id"]: int(row["digest_id"]) for row in rows}

    def update_request_run_id(
        self,
        session_id: str,
        request_id: str,
        run_id: int,
    ) -> None:
        with self._conn() as conn:
            conn.execute(
                """
                UPDATE session_requests
                SET run_id = ?
                WHERE session_id = ? AND id = ?
                """,
                (run_id, session_id, request_id),
            )

    def set_request_interpretation(
        self,
        session_id: str,
        request_id: str,
        interpretation: dict[str, object] | None,
    ) -> None:
        payload = json.dumps(interpretation) if interpretation is not None else None
        with self._conn() as conn:
            conn.execute(
                """
                UPDATE session_requests
                SET interpretation_json = ?
                WHERE session_id = ? AND id = ?
                """,
                (payload, session_id, request_id),
            )

    def claim_juya_confirmation(
        self,
        session_id: str,
        request_id: str,
    ) -> dict[str, object] | None:
        """Mark one pending Juya confirmation as claimed, exactly once.

        The comparison uses the stored JSON text, so two callers cannot both win.
        Returns the confirmation payload for the caller that won, otherwise None.
        """
        with self._conn() as conn:
            row = conn.execute(
                """
                SELECT interpretation_json
                FROM session_requests
                WHERE session_id = ? AND id = ?
                  AND status = 'active' AND run_id IS NULL
                """,
                (session_id, request_id),
            ).fetchone()
            if row is None or row["interpretation_json"] is None:
                return None
            raw = row["interpretation_json"]
            interpretation = json.loads(raw)
            if not isinstance(interpretation, dict):
                return None
            if interpretation.get("juya_confirmation_claimed"):
                return None
            payload = interpretation.get("juya_confirmation")
            if not isinstance(payload, dict):
                return None
            claimed = dict(interpretation)
            claimed["juya_confirmation_claimed"] = True
            cur = conn.execute(
                """
                UPDATE session_requests
                SET interpretation_json = ?
                WHERE session_id = ? AND id = ?
                  AND status = 'active' AND run_id IS NULL
                  AND interpretation_json = ?
                """,
                (json.dumps(claimed), session_id, request_id, raw),
            )
            if int(cur.rowcount) != 1:
                return None
            return payload

    def link_active_request_run(self, session_id: str, run_id: int) -> None:
        """Associate a persisted run with the session's active request."""
        with self._conn() as conn:
            conn.execute(
                """
                UPDATE session_requests
                SET run_id = ?
                WHERE session_id = ? AND status = 'active'
                """,
                (run_id, session_id),
            )

    def mark_terminal(
        self,
        session_id: str,
        request_id: str,
        *,
        status: str,
        assistant_message_id: int | None = None,
        error_code: str | None = None,
        error_message: str | None = None,
    ) -> None:
        if status not in _TERMINAL_REQUEST_STATUSES:
            raise ValueError(f"status must be a terminal request status, got {status!r}")
        completed_at = utcnow().isoformat()
        with self._conn() as conn:
            conn.execute(
                """
                UPDATE session_requests
                SET status = ?,
                    assistant_message_id = ?,
                    error_code = ?,
                    error_message = ?,
                    completed_at = ?
                WHERE session_id = ? AND id = ?
                """,
                (
                    status,
                    assistant_message_id,
                    error_code,
                    error_message,
                    completed_at,
                    session_id,
                    request_id,
                ),
            )

    def mark_terminal_if_active(
        self,
        session_id: str,
        request_id: str,
        *,
        status: str,
        assistant_message_id: int | None = None,
        error_code: str | None = None,
        error_message: str | None = None,
    ) -> bool:
        """Mark a request terminal only while it is still active."""
        if status not in _TERMINAL_REQUEST_STATUSES:
            raise ValueError(f"status must be a terminal request status, got {status!r}")
        completed_at = utcnow().isoformat()
        with self._conn() as conn:
            cur = conn.execute(
                """
                UPDATE session_requests
                SET status = ?,
                    assistant_message_id = ?,
                    error_code = ?,
                    error_message = ?,
                    completed_at = ?
                WHERE session_id = ?
                  AND id = ?
                  AND status = 'active'
                """,
                (
                    status,
                    assistant_message_id,
                    error_code,
                    error_message,
                    completed_at,
                    session_id,
                    request_id,
                ),
            )
            return int(cur.rowcount) == 1

    def set_assistant_message_if_active(
        self,
        session_id: str,
        request_id: str,
        *,
        assistant_message_id: int,
    ) -> bool:
        """Link an assistant message to an active request without completing it."""
        with self._conn() as conn:
            cur = conn.execute(
                """
                UPDATE session_requests
                SET assistant_message_id = ?
                WHERE session_id = ?
                  AND id = ?
                  AND status = 'active'
                """,
                (assistant_message_id, session_id, request_id),
            )
            return int(cur.rowcount) == 1

    def mark_cancelled_if_active(
        self,
        session_id: str,
        request_id: str,
        *,
        assistant_message_id: int,
    ) -> bool:
        """Cancel an active pre-persistence request; False when the race is lost.

        The conditional ``WHERE`` makes the cancel check atomic with persistence:
        a digest bundle that already linked ``run_id`` (or a request already
        terminal) is left untouched.
        """
        completed_at = utcnow().isoformat()
        with self._conn() as conn:
            cur = conn.execute(
                """
                UPDATE session_requests
                SET status = 'cancelled',
                    assistant_message_id = ?,
                    error_code = 'cancelled',
                    error_message = NULL,
                    completed_at = ?
                WHERE session_id = ?
                  AND id = ?
                  AND status = 'active'
                  AND run_id IS NULL
                """,
                (
                    assistant_message_id,
                    completed_at,
                    session_id,
                    request_id,
                ),
            )
            return int(cur.rowcount) == 1

    def interrupt_active_requests(self) -> int:
        completed_at = utcnow().isoformat()
        with self._conn() as conn:
            cur = conn.execute(
                """
                UPDATE session_requests
                SET status = 'interrupted', completed_at = ?
                WHERE status = 'active'
                """,
                (completed_at,),
            )
            return int(cur.rowcount)
