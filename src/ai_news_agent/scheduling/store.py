"""SQLite store for scheduled digest records (T1)."""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Any, Iterator
from zoneinfo import ZoneInfo

from ai_news_agent.scheduling.models import (
    AutomationState,
    ChannelConfig,
    ChannelName,
    CheckExecution,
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


_DESTINATION_VERSION_KEY_PREFIX = "delivery_channel_destination_version:"


def _destination_version_key(channel: str) -> str:
    return f"{_DESTINATION_VERSION_KEY_PREFIX}{channel}"


def _read_destination_version(
    conn: sqlite3.Connection, channel: str
) -> int | None:
    if not _table_exists(conn, "app_settings"):
        return None
    row = conn.execute(
        "SELECT value FROM app_settings WHERE key = ?",
        (_destination_version_key(channel),),
    ).fetchone()
    if row is None:
        return None
    value = row["value"] if isinstance(row, sqlite3.Row) else row[0]
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def _write_destination_version(
    conn: sqlite3.Connection, channel: str, version: int
) -> None:
    if not _table_exists(conn, "app_settings"):
        return
    conn.execute(
        """
        INSERT INTO app_settings (key, value)
        VALUES (?, ?)
        ON CONFLICT(key) DO UPDATE SET value = excluded.value
        """,
        (_destination_version_key(channel), str(int(version))),
    )


_CROSS_MIDNIGHT_WINDOW = timedelta(minutes=30)


def _affected_disable_dates(old_timezone: str, at_utc: datetime) -> tuple[date, ...]:
    """Return local dates in ``old_timezone`` whose work may still be running at ``at_utc``."""
    tz = ZoneInfo(old_timezone)
    local_now = at_utc.astimezone(tz)
    today = local_now.date()
    dates = [today]
    midnight_utc = datetime.combine(today, time(0, 0)).replace(
        tzinfo=tz, fold=0
    ).astimezone(UTC)
    if at_utc - midnight_utc <= _CROSS_MIDNIGHT_WINDOW:
        dates.append(today - timedelta(days=1))
    return tuple(dates)


def _find_usable_run_id_on_conn(conn: sqlite3.Connection, day: date) -> int | None:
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
        (day.isoformat(),),
    ).fetchone()
    return int(row[0]) if row is not None else None


def _close_dates_for_disable(
    conn: sqlite3.Connection, old_timezone: str, when: datetime
) -> None:
    """Cancel pending/retryable slots and durably close active dates on disable.

    The saved timezone may have been edited after work was created, so the
    floor also covers the date still current in the westernmost (UTC-12) zone.
    """
    min_date = min(
        min(_affected_disable_dates(old_timezone, when)),
        (when - timedelta(hours=12)).date(),
    )
    min_text = min_date.isoformat()
    when_text = _format_instant(when)
    has_deliveries = _table_exists(conn, "delivery_records")

    if has_deliveries:
        conn.execute(
            """
            UPDATE delivery_records SET
              status = 'cancelled',
              next_attempt_at = NULL,
              updated_at = ?,
              error_summary = 'schedule_disabled'
            WHERE kind = 'scheduled'
              AND status IN ('pending', 'retryable')
              AND scheduled_date >= ?
            """,
            (when_text, min_text),
        )

    if not _table_exists(conn, "scheduled_runs"):
        return

    day_texts = {
        str(row[0])
        for row in conn.execute(
            """
            SELECT scheduled_date FROM scheduled_runs
            WHERE scheduled_date >= ? AND status IN ('generated', 'generating')
            """,
            (min_text,),
        )
    }
    if has_deliveries:
        day_texts.update(
            str(row[0])
            for row in conn.execute(
                """
                SELECT scheduled_date FROM delivery_records
                WHERE kind = 'scheduled'
                  AND scheduled_date >= ?
                  AND status IN ('pending', 'retryable', 'submitting', 'accepted', 'unknown', 'cancelled')
                """,
                (min_text,),
            )
        )
    if _runs_has_scheduled_date(conn):
        day_texts.update(
            str(row[0])
            for row in conn.execute(
                """
                SELECT r.scheduled_date
                FROM runs r
                JOIN digests d ON d.run_id = r.id
                WHERE r.scheduled_date >= ?
                  AND EXISTS (
                    SELECT 1 FROM digest_entries de WHERE de.digest_id = d.id
                  )
                """,
                (min_text,),
            )
        )

    for day_text in sorted(day_texts):
        run_row = conn.execute(
            "SELECT 1 FROM scheduled_runs WHERE scheduled_date = ?",
            (day_text,),
        ).fetchone()
        if run_row is not None:
            conn.execute(
                """
                UPDATE scheduled_runs
                SET delivery_closed_at = COALESCE(delivery_closed_at, ?)
                WHERE scheduled_date = ?
                """,
                (when_text, day_text),
            )
            continue
        marker_run_id = _find_usable_run_id_on_conn(conn, _as_date(day_text))
        if marker_run_id is not None:
            conn.execute(
                """
                INSERT INTO scheduled_runs (
                  scheduled_date, status, generation_attempts, run_id,
                  scheduled_for, collected_at, failed_sources_json,
                  juya_omitted_count, reason, delivery_closed_at
                ) VALUES (?, 'generated', 1, ?, NULL, NULL, '[]', 0, NULL, ?)
                """,
                (day_text, marker_run_id, when_text),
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

    @contextmanager
    def immediate_transaction(self) -> Iterator["ScheduleStore"]:
        """Yield a bound store inside a short ``BEGIN IMMEDIATE`` transaction.

        The yielded store owns the connection; the caller commits explicitly
        with ``commit()`` (or ``rollback()``). If the block exits without
        committing, the open transaction is rolled back. Never hold this
        transaction across provider I/O.
        """
        if self._bound_conn is not None:
            raise RuntimeError("immediate_transaction needs an unbound store")
        timeout = self._timeout if self._timeout is not None else 30.0
        conn = sqlite3.connect(self.db_path, timeout=timeout)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        try:
            conn.execute("BEGIN IMMEDIATE")
            bound = ScheduleStore(self.db_path, conn=conn, timeout=self._timeout)
            try:
                yield bound
            except BaseException:
                conn.rollback()
                raise
            else:
                if conn.in_transaction:
                    conn.rollback()
        finally:
            conn.close()

    def commit(self) -> None:
        """Commit the bound connection's transaction (caller-owned)."""
        if self._bound_conn is None:
            raise RuntimeError("commit requires a bound connection")
        self._bound_conn.commit()

    def rollback(self) -> None:
        """Roll back the bound connection's transaction (caller-owned)."""
        if self._bound_conn is None:
            raise RuntimeError("rollback requires a bound connection")
        self._bound_conn.rollback()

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

    def save_schedule(
        self, schedule: DigestSchedule, *, at: datetime | None = None
    ) -> None:
        when = datetime.now(UTC) if at is None else at
        if when.tzinfo is None or when.utcoffset() is None:
            raise ValueError("at must be timezone-aware")
        when = when.astimezone(UTC)
        if self._bound_conn is None:
            with self.immediate_transaction() as tx:
                tx.save_schedule(schedule, at=when)
                tx.commit()
            return
        with self._conn(write=True) as conn:
            old_row = conn.execute(
                "SELECT enabled, time_of_day, timezone FROM digest_schedule WHERE id = 1"
            ).fetchone()
            was_enabled = bool(old_row[0]) if old_row is not None else False
            old_timezone = str(old_row[2]) if old_row is not None else schedule.timezone
            new_time_text = schedule.time_of_day.strftime("%H:%M")
            config_changed = (
                old_row is None
                or bool(old_row[0]) != schedule.enabled
                or str(old_row[1]) != new_time_text
                or str(old_row[2]) != schedule.timezone
            )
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
                    new_time_text,
                    schedule.timezone,
                    json.dumps([source.value for source in schedule.sources]),
                    schedule.topic,
                    _format_instant(schedule.active_from),
                ),
            )
            if old_row is not None and (
                (was_enabled and not schedule.enabled)
                or (not was_enabled and schedule.enabled)
            ):
                _close_dates_for_disable(conn, old_timezone, when)
            if config_changed and _table_exists(conn, "automation_state"):
                conn.execute(
                    """
                    INSERT INTO automation_state (id, config_changed_at)
                    VALUES (1, ?)
                    ON CONFLICT(id) DO UPDATE SET
                      config_changed_at = excluded.config_changed_at
                    """,
                    (_format_instant(when),),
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
                  juya_omitted_count, reason, delivery_closed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(scheduled_date) DO UPDATE SET
                  status = excluded.status,
                  generation_attempts = excluded.generation_attempts,
                  run_id = excluded.run_id,
                  scheduled_for = excluded.scheduled_for,
                  collected_at = excluded.collected_at,
                  failed_sources_json = excluded.failed_sources_json,
                  juya_omitted_count = excluded.juya_omitted_count,
                  reason = excluded.reason,
                  delivery_closed_at = COALESCE(
                    scheduled_runs.delivery_closed_at,
                    excluded.delivery_closed_at
                  )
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
                    _format_instant(run.delivery_closed_at),
                ),
            )

    def restore_unstarted_generating_run(
        self, day: date | str, previous: ScheduledRun | None
    ) -> None:
        """Undo the ``generating`` row of a worker that never started.

        ``previous`` is restored verbatim (without it, the first-attempt row is
        deleted), so a disable that raced admission leaves no closure behind.
        Nothing changes once a usable digest or a delivery record exists.
        """
        day_value = _as_date(day)
        with self.immediate_transaction() as tx:
            current = tx.get_run(day_value)
            if (
                current is None
                or current.status != "generating"
                or tx.find_usable_run_id(day_value) is not None
                or tx._has_scheduled_deliveries(day_value)
                or (previous is None and current.generation_attempts != 1)
            ):
                return
            with tx._conn(write=True) as conn:
                conn.execute(
                    "DELETE FROM scheduled_runs WHERE scheduled_date = ?",
                    (day_value.isoformat(),),
                )
            if previous is not None:
                tx.save_run(previous)
            tx.commit()

    def finalize_failed_generating_run(
        self, day: date | str, updated: ScheduledRun
    ) -> bool:
        """Save the outcome of a generation that produced no digest.

        Returns False without writing when a usable digest exists, so the caller
        can reconcile it. A ``generating`` row ending ``failed`` or ``missed``
        with nothing to deliver also drops its closure, so a later activation
        may still generate for that date.
        """
        day_value = _as_date(day)
        with self.immediate_transaction() as tx:
            if tx.find_usable_run_id(day_value) is not None:
                return False
            current = tx.get_run(day_value)
            reopen = (
                current is not None
                and current.status == "generating"
                and updated.status in ("failed", "missed")
                and updated.run_id is None
                and not tx._has_scheduled_deliveries(day_value)
            )
            tx.save_run(updated)
            if reopen:
                with tx._conn(write=True) as conn:
                    conn.execute(
                        "UPDATE scheduled_runs SET delivery_closed_at = NULL "
                        "WHERE scheduled_date = ?",
                        (day_value.isoformat(),),
                    )
            tx.commit()
        return True

    def _has_scheduled_deliveries(self, day: date) -> bool:
        with self._conn() as conn:
            if not _table_exists(conn, "delivery_records"):
                return False
            row = conn.execute(
                "SELECT 1 FROM delivery_records "
                "WHERE kind = 'scheduled' AND scheduled_date = ? LIMIT 1",
                (day.isoformat(),),
            ).fetchone()
        return row is not None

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

    def get_destination_version(self, channel: ChannelName) -> int | None:
        """Return the channel's destination version counter, if it has one."""
        with self._conn() as conn:
            return _read_destination_version(conn, channel)

    def save_channel(self, config: ChannelConfig, *, at: datetime | None = None) -> None:
        """Save a channel configuration atomically.

        A changed destination fingerprint resets prior confirmation and cancels
        pending/retryable scheduled deliveries for other destinations, across
        dates, before any first attempt. Accepted, unknown, submitting, and
        other terminal records are never mutated. Fingerprints stay opaque:
        when only the identity is supplied, a per-change version is derived so
        returning to an earlier destination cannot reuse old sample evidence.
        """
        from ai_news_agent.delivery.channel import (
            _version_number,
            destination_identity,
        )

        when = datetime.now(UTC) if at is None else at
        if when.tzinfo is None or when.utcoffset() is None:
            raise ValueError("at must be timezone-aware")
        when = when.astimezone(UTC)
        if self._bound_conn is None:
            with self.immediate_transaction() as tx:
                tx.save_channel(config, at=when)
                tx.commit()
            return
        with self._conn(write=True) as conn:
            row = conn.execute(
                """
                SELECT destination_fingerprint, confirmed_at
                FROM delivery_channels WHERE channel = ?
                """,
                (config.channel,),
            ).fetchone()
            old_fp = row["destination_fingerprint"] if row is not None else None
            old_confirmed = row["confirmed_at"] if row is not None else None
            counter = _read_destination_version(conn, config.channel)
            new_fp = config.destination_fingerprint
            new_version: int | None = counter
            if new_fp is None:
                stored_fp = None
                changed = old_fp is not None
                if old_fp is not None:
                    new_version = max(
                        counter or 0, _version_number(old_fp)
                    )
            elif old_fp is not None and (
                new_fp == old_fp
                or destination_identity(new_fp)
                == destination_identity(old_fp)
            ):
                stored_fp = old_fp
                changed = False
                if counter is not None and old_fp is not None:
                    new_version = max(counter, _version_number(old_fp))
            elif old_fp is None and counter is None:
                # Fresh channel: keep the unversioned identity and start history.
                stored_fp = new_fp
                changed = False
                new_version = _version_number(new_fp)
            else:
                next_v = (
                    max(counter or 0, _version_number(old_fp)) + 1
                )
                stored_fp = (
                    f"v{next_v}:{destination_identity(new_fp)}"
                )
                changed = True
                new_version = next_v
            if new_version is not None and new_version != counter:
                _write_destination_version(
                    conn, config.channel, new_version
                )

            if changed:
                confirmed_text = None
            elif config.confirmed_at is not None:
                confirmed_text = _format_instant(config.confirmed_at)
            elif old_fp is not None and stored_fp == old_fp:
                # An unchanged destination keeps its valid confirmation.
                confirmed_text = old_confirmed
            else:
                confirmed_text = None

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
                    stored_fp,
                    confirmed_text,
                ),
            )

            if _table_exists(conn, "delivery_records"):
                if stored_fp is None:
                    conn.execute(
                        """
                        UPDATE delivery_records SET
                          status = 'cancelled',
                          next_attempt_at = NULL,
                          updated_at = ?,
                          error_summary = COALESCE(NULLIF(error_summary, ''), 'destination_changed')
                        WHERE kind = 'scheduled' AND channel = ?
                          AND status IN ('pending', 'retryable')
                        """,
                        (_format_instant(when), config.channel),
                    )
                else:
                    conn.execute(
                        """
                        UPDATE delivery_records SET
                          status = 'cancelled',
                          next_attempt_at = NULL,
                          updated_at = ?,
                          error_summary = COALESCE(NULLIF(error_summary, ''), 'destination_changed')
                        WHERE kind = 'scheduled' AND channel = ?
                          AND status IN ('pending', 'retryable')
                          AND (
                            destination_fingerprint IS NULL
                            OR destination_fingerprint != ?
                          )
                        """,
                        (_format_instant(when), config.channel, stored_fp),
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

    def get_delivery(self, record_id: int) -> DeliveryRecord | None:
        with self._conn() as conn:
            if not _table_exists(conn, "delivery_records"):
                return None
            row = conn.execute(
                "SELECT * FROM delivery_records WHERE id = ?",
                (int(record_id),),
            ).fetchone()
        if row is None:
            return None
        return DeliveryRecord.from_row(row)

    def delete_delivery(self, record_id: int) -> None:
        with self._conn(write=True) as conn:
            conn.execute(
                "DELETE FROM delivery_records WHERE id = ?",
                (int(record_id),),
            )

    def list_deliveries_by_status(
        self,
        statuses: tuple[str, ...] | list[str],
        *,
        kind: DeliveryKind | None = None,
        channel: ChannelName | None = None,
    ) -> list[DeliveryRecord]:
        """Return every record in ``statuses`` (uncapped), oldest first."""
        status_list = tuple(statuses)
        if not status_list:
            return []
        with self._conn() as conn:
            if not _table_exists(conn, "delivery_records"):
                return []
            clauses = [f"status IN ({', '.join('?' for _ in status_list)})"]
            params: list[Any] = list(status_list)
            if kind is not None:
                clauses.append("kind = ?")
                params.append(kind)
            if channel is not None:
                clauses.append("channel = ?")
                params.append(channel)
            where_sql = " AND ".join(clauses)
            rows = conn.execute(
                f"""
                SELECT * FROM delivery_records
                WHERE {where_sql}
                ORDER BY id ASC
                """,
                params,
            ).fetchall()
        return [DeliveryRecord.from_row(row) for row in rows]

    def list_submitting_deliveries(
        self,
        *,
        kind: DeliveryKind | None = None,
        channel: ChannelName | None = None,
    ) -> list[DeliveryRecord]:
        return self.list_deliveries_by_status(
            ["submitting"], kind=kind, channel=channel
        )

    def list_retryable_deliveries(
        self,
        *,
        kind: DeliveryKind | None = None,
        channel: ChannelName | None = None,
    ) -> list[DeliveryRecord]:
        return self.list_deliveries_by_status(
            ["retryable"], kind=kind, channel=channel
        )

    def find_accepted_test_delivery(
        self, channel: ChannelName, destination_fingerprint: str
    ) -> DeliveryRecord | None:
        """Return the latest accepted test for this exact destination fingerprint."""
        with self._conn() as conn:
            if not _table_exists(conn, "delivery_records"):
                return None
            row = conn.execute(
                """
                SELECT * FROM delivery_records
                WHERE kind = 'test' AND channel = ?
                  AND destination_fingerprint = ?
                  AND status = 'accepted'
                ORDER BY id DESC
                LIMIT 1
                """,
                (channel, destination_fingerprint),
            ).fetchone()
        if row is None:
            return None
        return DeliveryRecord.from_row(row)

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

    # -- automation state & check executions ------------------------------

    def get_automation_state(self) -> AutomationState:
        with self._conn() as conn:
            if not _table_exists(conn, "automation_state"):
                return AutomationState()
            row = conn.execute(
                "SELECT * FROM automation_state WHERE id = 1"
            ).fetchone()
        if row is None:
            return AutomationState()
        return AutomationState.from_row(row)

    def save_automation_state(self, state: AutomationState) -> None:
        with self._conn(write=True) as conn:
            conn.execute(
                """
                INSERT INTO automation_state (
                  id, last_background_check_at, last_manual_check_at,
                  background_outcome, background_reason, background_duration_ms,
                  blocker, blocker_at, automation_id, config_changed_at
                ) VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                  last_background_check_at = excluded.last_background_check_at,
                  last_manual_check_at = excluded.last_manual_check_at,
                  background_outcome = excluded.background_outcome,
                  background_reason = excluded.background_reason,
                  background_duration_ms = excluded.background_duration_ms,
                  blocker = excluded.blocker,
                  blocker_at = excluded.blocker_at,
                  automation_id = excluded.automation_id,
                  config_changed_at = excluded.config_changed_at
                """,
                (
                    _format_instant(state.last_background_check_at),
                    _format_instant(state.last_manual_check_at),
                    state.background_outcome,
                    state.background_reason,
                    state.background_duration_ms,
                    state.blocker,
                    _format_instant(state.blocker_at),
                    state.automation_id,
                    _format_instant(state.config_changed_at),
                ),
            )

    def save_check_execution(self, execution: CheckExecution) -> None:
        with self._conn(write=True) as conn:
            conn.execute(
                """
                INSERT INTO check_executions (
                  execution_id, requested_at, started_at, finished_at,
                  status, outcome, reason
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(execution_id) DO UPDATE SET
                  requested_at = excluded.requested_at,
                  started_at = excluded.started_at,
                  finished_at = excluded.finished_at,
                  status = excluded.status,
                  outcome = excluded.outcome,
                  reason = excluded.reason
                """,
                (
                    execution.execution_id,
                    _format_instant(execution.requested_at),
                    _format_instant(execution.started_at),
                    _format_instant(execution.finished_at),
                    execution.status,
                    execution.outcome,
                    execution.reason,
                ),
            )

    def get_check_execution(self, execution_id: str) -> CheckExecution | None:
        with self._conn() as conn:
            if not _table_exists(conn, "check_executions"):
                return None
            row = conn.execute(
                "SELECT * FROM check_executions WHERE execution_id = ?",
                (execution_id,),
            ).fetchone()
        if row is None:
            return None
        return CheckExecution.from_row(row)

    def latest_check_execution(self) -> CheckExecution | None:
        with self._conn() as conn:
            if not _table_exists(conn, "check_executions"):
                return None
            row = conn.execute(
                """
                SELECT * FROM check_executions
                ORDER BY requested_at DESC, rowid DESC
                LIMIT 1
                """
            ).fetchone()
        if row is None:
            return None
        return CheckExecution.from_row(row)

    # -- usable scheduled digest lookup ----------------------------------

    def find_usable_run_id(self, day: date | str) -> int | None:
        day_value = _as_date(day)
        with self._conn() as conn:
            return _find_usable_run_id_on_conn(conn, day_value)


__all__ = ["ScheduleStore"]
