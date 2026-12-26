"""SQLite store for scheduled digest records (T1)."""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, Iterator

from ai_news_agent.scheduling.models import (
    ChannelConfig,
    ChannelName,
    DeliveryKind,
    DeliveryRecord,
    DigestSchedule,
    ScheduledRun,
)

_CHANNEL_ORDER_SQL = (
    "CASE channel WHEN 'email' THEN 0 WHEN 'wecom' THEN 1 "
    "WHEN 'whatsapp' THEN 2 ELSE 3 END"
)


def _as_date(value: date | str) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        return date.fromisoformat(value)
    raise TypeError(f"expected a date, got {type(value).__name__}")


def _format_day(value: date | None) -> str | None:
    if value is None:
        return None
    return _as_date(value).isoformat()


def _format_instant(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("datetime values must be timezone-aware")
    return value.astimezone(UTC).isoformat()


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (name,),
    ).fetchone()
    return row is not None


def _runs_has_scheduled_date(conn: sqlite3.Connection) -> bool:
    if not _table_exists(conn, "runs"):
        return False
    return any(
        row[1] == "scheduled_date"
        for row in conn.execute("PRAGMA table_info(runs)").fetchall()
    )


class ScheduleStore:
    """SQLite persistence for schedule configuration and scheduled-run records.

    The store never migrates the database. A bound connection belongs to its
    caller: this store never commits, rolls back, or closes it.
    """

    def __init__(
        self,
        db_path: str | Path,
        *,
        conn: sqlite3.Connection | None = None,
        timeout: float | None = None,
    ) -> None:
        self.db_path = Path(db_path)
        self._bound_conn = conn
        self._timeout = timeout

    @contextmanager
    def _conn(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        if self._bound_conn is not None:
            yield self._bound_conn
            return

        if self._timeout is None:
            conn = sqlite3.connect(self.db_path)
        else:
            conn = sqlite3.connect(self.db_path, timeout=self._timeout)
        conn.row_factory = sqlite3.Row
        if write:
            conn.execute("PRAGMA foreign_keys = ON")
        try:
            yield conn
            if write:
                conn.commit()
        except Exception:
            if write:
                conn.rollback()
            raise
        finally:
            conn.close()

    # -- schedule ---------------------------------------------------------

    def get_schedule(self) -> DigestSchedule | None:
        with self._conn() as conn:
            if not _table_exists(conn, "digest_schedule"):
                return None
            row = conn.execute(
                "SELECT * FROM digest_schedule WHERE id = 1"
            ).fetchone()
        if row is None:
            return None
        return DigestSchedule.from_row(row)

    def save_schedule(self, schedule: DigestSchedule) -> None:
        with self._conn(write=True) as conn:
            conn.execute(
                """
                INSERT INTO digest_schedule (
                  id, enabled, time_of_day, timezone, sources_json, topic, active_from
                ) VALUES (1, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                  enabled = excluded.enabled,
                  time_of_day = excluded.time_of_day,
                  timezone = excluded.timezone,
                  sources_json = excluded.sources_json,
                  topic = excluded.topic,
                  active_from = excluded.active_from
                """,
                (
                    int(schedule.enabled),
                    schedule.time_of_day.strftime("%H:%M"),
                    schedule.timezone,
                    json.dumps([source.value for source in schedule.sources]),
                    schedule.topic,
                    _format_instant(schedule.active_from),
                ),
            )

    def mark_checked(self, at: datetime) -> None:
        if at.tzinfo is None or at.utcoffset() is None:
            raise ValueError("last_checked_at must be timezone-aware")
        with self._conn(write=True) as conn:
            conn.execute(
                "UPDATE digest_schedule SET last_checked_at = ? WHERE id = 1",
                (_format_instant(at),),
            )

    # -- scheduled runs ---------------------------------------------------

    def get_run(self, day: date | str) -> ScheduledRun | None:
        day_value = _as_date(day)
        with self._conn() as conn:
            if not _table_exists(conn, "scheduled_runs"):
                return None
            row = conn.execute(
                "SELECT * FROM scheduled_runs WHERE scheduled_date = ?",
                (day_value.isoformat(),),
            ).fetchone()
        if row is None:
            return None
        return ScheduledRun.from_row(row)

    def list_runs(self) -> dict[date, ScheduledRun]:
        with self._conn() as conn:
            if not _table_exists(conn, "scheduled_runs"):
                return {}
            rows = conn.execute(
                "SELECT * FROM scheduled_runs ORDER BY scheduled_date ASC"
            ).fetchall()
        return {
            _as_date(row["scheduled_date"]): ScheduledRun.from_row(row)
            for row in rows
        }

    def save_run(self, run: ScheduledRun) -> None:
        with self._conn(write=True) as conn:
            conn.execute(
                """
                INSERT INTO scheduled_runs (
                  scheduled_date, status, generation_attempts, run_id,
                  scheduled_for, collected_at, failed_sources_json,
                  juya_omitted_count, reason
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(scheduled_date) DO UPDATE SET
                  status = excluded.status,
                  generation_attempts = excluded.generation_attempts,
                  run_id = excluded.run_id,
                  scheduled_for = excluded.scheduled_for,
                  collected_at = excluded.collected_at,
                  failed_sources_json = excluded.failed_sources_json,
                  juya_omitted_count = excluded.juya_omitted_count,
                  reason = excluded.reason
                """,
                (
                    run.scheduled_date.isoformat(),
                    run.status,
                    run.generation_attempts,
                    run.run_id,
                    _format_instant(run.scheduled_for),
                    _format_instant(run.collected_at),
                    json.dumps([source.value for source in run.failed_sources]),
                    run.juya_omitted_count,
                    run.reason,
                ),
            )

    # -- delivery channels ------------------------------------------------

    def get_channel(self, name: ChannelName) -> ChannelConfig | None:
        with self._conn() as conn:
            if not _table_exists(conn, "delivery_channels"):
                return None
            row = conn.execute(
                "SELECT * FROM delivery_channels WHERE channel = ?",
                (name,),
            ).fetchone()
        if row is None:
            return None
        return ChannelConfig.from_row(row)

    def list_channels(self) -> list[ChannelConfig]:
        with self._conn() as conn:
            if not _table_exists(conn, "delivery_channels"):
                return []
            rows = conn.execute(
                f"SELECT * FROM delivery_channels ORDER BY {_CHANNEL_ORDER_SQL}"
            ).fetchall()
        return [ChannelConfig.from_row(row) for row in rows]

    def save_channel(self, config: ChannelConfig) -> None:
        with self._conn(write=True) as conn:
            conn.execute(
                """
                INSERT INTO delivery_channels (
                  channel, enabled, settings_json, destination_fingerprint, confirmed_at
                ) VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(channel) DO UPDATE SET
                  enabled = excluded.enabled,
                  settings_json = excluded.settings_json,
                  destination_fingerprint = excluded.destination_fingerprint,
                  confirmed_at = excluded.confirmed_at
                """,
                (
                    config.channel,
                    int(config.enabled),
                    config.settings.model_dump_json(exclude_none=True),
                    config.destination_fingerprint,
                    _format_instant(config.confirmed_at),
                ),
            )

    # -- delivery records -------------------------------------------------

    def get_scheduled_delivery(
        self, day: date | str, channel: ChannelName
    ) -> DeliveryRecord | None:
        day_value = _as_date(day)
        with self._conn() as conn:
            if not _table_exists(conn, "delivery_records"):
                return None
            row = conn.execute(
                """
                SELECT * FROM delivery_records
                WHERE kind = 'scheduled' AND scheduled_date = ? AND channel = ?
                """,
                (day_value.isoformat(), channel),
            ).fetchone()
        if row is None:
            return None
        return DeliveryRecord.from_row(row)

    def insert_delivery(self, record: DeliveryRecord) -> int:
        values = (
            record.kind,
            _format_day(record.scheduled_date),
            record.channel,
            record.digest_id,
            record.destination_fingerprint,
            record.status,
            record.attempt_count,
            _format_instant(record.created_at),
            _format_instant(record.updated_at),
            _format_instant(record.last_attempt_at),
            _format_instant(record.next_attempt_at),
            record.provider_message_id,
            record.error_summary,
        )
        columns = (
            "kind, scheduled_date, channel, digest_id, destination_fingerprint, "
            "status, attempt_count, created_at, updated_at, last_attempt_at, "
            "next_attempt_at, provider_message_id, error_summary"
        )
        with self._conn(write=True) as conn:
            if record.id is None:
                cur = conn.execute(
                    f"INSERT INTO delivery_records ({columns}) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    values,
                )
                if cur.lastrowid is None:
                    raise RuntimeError("delivery record insert produced no id")
                return int(cur.lastrowid)
            conn.execute(
                f"INSERT INTO delivery_records (id, {columns}) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (record.id, *values),
            )
            return int(record.id)

    def update_delivery(self, record: DeliveryRecord) -> None:
        if record.id is None:
            raise ValueError("delivery record id is required for update")
        with self._conn(write=True) as conn:
            cur = conn.execute(
                """
                UPDATE delivery_records SET
                  kind = ?, scheduled_date = ?, channel = ?, digest_id = ?,
                  destination_fingerprint = ?, status = ?, attempt_count = ?,
                  created_at = ?, updated_at = ?, last_attempt_at = ?,
                  next_attempt_at = ?, provider_message_id = ?, error_summary = ?
                WHERE id = ?
                """,
                (
                    record.kind,
                    _format_day(record.scheduled_date),
                    record.channel,
                    record.digest_id,
                    record.destination_fingerprint,
                    record.status,
                    record.attempt_count,
                    _format_instant(record.created_at),
                    _format_instant(record.updated_at),
                    _format_instant(record.last_attempt_at),
                    _format_instant(record.next_attempt_at),
                    record.provider_message_id,
                    record.error_summary,
                    record.id,
                ),
            )
            if cur.rowcount == 0:
                raise ValueError(f"delivery record {record.id} not found")

    def list_deliveries(
        self,
        *,
        kind: DeliveryKind | None = None,
        channel: ChannelName | None = None,
        limit: int = 50,
    ) -> list[DeliveryRecord]:
        with self._conn() as conn:
            if not _table_exists(conn, "delivery_records"):
                return []
            clauses: list[str] = []
            params: list[Any] = []
            if kind is not None:
                clauses.append("kind = ?")
                params.append(kind)
            if channel is not None:
                clauses.append("channel = ?")
                params.append(channel)
            where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
            params.append(max(int(limit), 0))
            rows = conn.execute(
                f"""
                SELECT * FROM delivery_records
                {where_sql}
                ORDER BY updated_at DESC, id DESC
                LIMIT ?
                """,
                params,
            ).fetchall()
        return [DeliveryRecord.from_row(row) for row in rows]

    # -- scheduled chats --------------------------------------------------

    def get_chat(self, run_id: int) -> str | None:
        with self._conn() as conn:
            if not _table_exists(conn, "scheduled_chats"):
                return None
            row = conn.execute(
                "SELECT session_id FROM scheduled_chats WHERE run_id = ?",
                (run_id,),
            ).fetchone()
        if row is None:
            return None
        return str(row["session_id"])

    def link_chat(self, run_id: int, session_id: str) -> None:
        with self._conn(write=True) as conn:
            conn.execute(
                "INSERT INTO scheduled_chats (run_id, session_id) VALUES (?, ?)",
                (run_id, session_id),
            )

    # -- usable scheduled digest lookup ----------------------------------

    def find_usable_run_id(self, day: date | str) -> int | None:
        day_value = _as_date(day)
        with self._conn() as conn:
            if not _runs_has_scheduled_date(conn):
                return None
            row = conn.execute(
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
                (day_value.isoformat(),),
            ).fetchone()
        return int(row["id"]) if row is not None else None


__all__ = ["ScheduleStore"]
