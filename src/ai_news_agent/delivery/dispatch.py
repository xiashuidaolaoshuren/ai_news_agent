"""Scheduled and test delivery dispatch rules (scheduled digest delivery T5)."""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo

from filelock import FileLock, Timeout

from ai_news_agent.delivery.channel import (
    CHANNEL_ORDER,
    ChannelRegistry,
    Destination,
    HealthObserver,
    NotReady,
    Readiness,
    Ready,
    SendResult,
    Unreadable,
    destination_identity,
)
from ai_news_agent.models import Digest
from ai_news_agent.scheduling.models import (
    ChannelName,
    DeliveryKind,
    DeliveryRecord,
    ScheduledRun,
)
from ai_news_agent.scheduling.store import ScheduleStore
from ai_news_agent.scheduling.timing import can_start
from ai_news_agent.storage import DigestStore

DeliveryOutcomeStatus = Literal[
    "accepted", "retryable", "failed", "unknown", "cancelled", "skipped"
]

Renderer = Callable[[Digest, ScheduledRun], Any]
SampleRenderer = Callable[[ChannelName], Any]

_TERMINAL_STATUSES = frozenset(
    {"accepted", "failed", "unknown", "cancelled", "skipped"}
)


@dataclass(frozen=True)
class DispatchOutcome:
    channel: ChannelName
    kind: DeliveryKind
    status: DeliveryOutcomeStatus
    scheduled_date: date | None = None
    record_id: int | None = None
    attempt_count: int = 0
    reason: str | None = None
    detail: str | None = None
    next_attempt_at: datetime | None = None
    recovered: bool = False


@dataclass(frozen=True)
class ConfirmOutcome:
    confirmed: bool
    reason: str | None = None
    confirmed_at: datetime | None = None


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _require_aware(value: Any, name: str = "now") -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{name} must be timezone-aware")
    return value.astimezone(UTC)


def _monotonic(monotonic_fn: Callable[[], float] | None) -> Callable[[], float]:
    return time.monotonic if monotonic_fn is None else monotonic_fn


def _deadline_passed(
    deadline: float | None, monotonic_fn: Callable[[], float] | None
) -> bool:
    if deadline is None:
        return False
    return _monotonic(monotonic_fn)() >= deadline


_BOUNDED_DB_TIMEOUT_SECONDS = 5.0


def _bounded_schedule_store(
    db_path: str | Path,
    deadline: float | None,
    monotonic_fn: Callable[[], float] | None,
) -> ScheduleStore | None:
    """Open a store whose SQLite busy wait cannot outlive ``deadline``."""
    if deadline is None:
        return ScheduleStore(db_path)
    remaining = deadline - _monotonic(monotonic_fn)()
    if remaining <= 0:
        return None
    return ScheduleStore(
        db_path, timeout=min(_BOUNDED_DB_TIMEOUT_SECONDS, remaining)
    )


def _skip(
    channel: ChannelName,
    reason: str,
    *,
    kind: DeliveryKind = "scheduled",
    day: date | None = None,
    detail: str | None = None,
    record_id: int | None = None,
    attempt_count: int = 0,
) -> DispatchOutcome:
    return DispatchOutcome(
        channel=channel,
        kind=kind,
        status="skipped",
        scheduled_date=day,
        record_id=record_id,
        attempt_count=attempt_count,
        reason=reason,
        detail=detail,
    )


def _invalid_config_outcome(
    channel: ChannelName,
    *,
    kind: DeliveryKind = "scheduled",
    day: date | None = None,
) -> DispatchOutcome:
    return DispatchOutcome(
        channel=channel,
        kind=kind,
        status="failed",
        scheduled_date=day,
        reason="invalid_config",
        detail="invalid_config",
    )


def _cancelled_outcome(
    channel: ChannelName,
    day: date,
    record: DeliveryRecord | None,
    *,
    attempt_count: int = 0,
    reason: str = "destination_changed",
) -> DispatchOutcome:
    return DispatchOutcome(
        channel=channel,
        kind="scheduled",
        status="cancelled",
        scheduled_date=day,
        record_id=record.id if record is not None else None,
        attempt_count=(
            record.attempt_count if record is not None else attempt_count
        ),
        reason=reason,
        detail=reason,
    )


def _cancel_slot(
    store: ScheduleStore, record_id: int, at: datetime
) -> DeliveryRecord | None:
    with store.immediate_transaction() as tx:
        current = tx.get_delivery(record_id)
        if (
            current is None
            or current.id is None
            or current.status not in ("pending", "retryable")
        ):
            tx.commit()
            return current
        updated = current.model_copy(
            update={
                "status": "cancelled",
                "provider_message_id": None,
                "next_attempt_at": None,
                "error_summary": "destination_changed",
                "updated_at": at,
            }
        )
        tx.update_delivery(updated)
        tx.commit()
        return updated


def _cancel_claim_tx(
    tx: ScheduleStore,
    record_id: int,
    claimed_attempt: int,
    previous: DeliveryRecord | None,
    at: datetime,
    *,
    reason: str = "destination_changed",
) -> DeliveryRecord | None:
    current = tx.get_delivery(record_id)
    if (
        current is None
        or current.id is None
        or current.status != "submitting"
        or current.attempt_count != claimed_attempt
    ):
        return current
    base = previous if previous is not None else current
    update: dict[str, Any] = {
        "status": "cancelled",
        "provider_message_id": None,
        "next_attempt_at": None,
        "error_summary": reason,
        "updated_at": at,
    }
    if previous is None:
        update["attempt_count"] = 0
        update["last_attempt_at"] = None
    updated = base.model_copy(update=update)
    tx.update_delivery(updated)
    return updated


def _cancel_claim(
    store: ScheduleStore,
    record_id: int,
    claimed_attempt: int,
    previous: DeliveryRecord | None,
    at: datetime,
    *,
    reason: str = "destination_changed",
) -> DeliveryRecord | None:
    """Turn an unsubmitted claim into a terminal cancelled slot."""
    with store.immediate_transaction() as tx:
        record = _cancel_claim_tx(
            tx, record_id, claimed_attempt, previous, at, reason=reason
        )
        tx.commit()
        return record


def _fail_claim_tx(
    tx: ScheduleStore,
    record_id: int,
    claimed_attempt: int,
    previous: DeliveryRecord | None,
    at: datetime,
    reason: str,
) -> DeliveryRecord | None:
    current = tx.get_delivery(record_id)
    if (
        current is None
        or current.id is None
        or current.status != "submitting"
        or current.attempt_count != claimed_attempt
    ):
        return current
    base = previous if previous is not None else current
    summary = (
        previous.error_summary
        if previous is not None and previous.error_summary
        else reason
    )
    update: dict[str, Any] = {
        "status": "failed",
        "provider_message_id": None,
        "next_attempt_at": None,
        "error_summary": summary,
        "updated_at": at,
    }
    if previous is None:
        update["attempt_count"] = 0
        update["last_attempt_at"] = None
    updated = base.model_copy(update=update)
    tx.update_delivery(updated)
    return updated


def _fail_claim(
    store: ScheduleStore,
    record_id: int,
    claimed_attempt: int,
    previous: DeliveryRecord | None,
    at: datetime,
    reason: str,
) -> DeliveryRecord | None:
    """Fail an unsubmitted claim without consuming the attempt."""
    with store.immediate_transaction() as tx:
        record = _fail_claim_tx(
            tx, record_id, claimed_attempt, previous, at, reason
        )
        tx.commit()
        return record


def _load_usable_digest(
    db_path: str | Path, day: date, store: ScheduleStore
) -> tuple[int, Digest, ScheduledRun] | None:
    run = store.get_run(day)
    if run is None or run.status != "generated" or run.run_id is None:
        return None
    usable = store.find_usable_run_id(day)
    if usable is None or usable != run.run_id:
        return None
    digest_store = DigestStore(db_path)
    digest_id = digest_store.get_digest_id_for_run(run.run_id)
    digest = digest_store.get_digest_by_run_id(run.run_id)
    if digest_id is None or digest is None:
        return None
    return digest_id, digest, run


def test_lock_path(db_path: str | Path, channel: ChannelName) -> Path:
    path = Path(db_path).resolve()
    return path.with_name(f"{path.name}.test-{channel}.lock")


@contextmanager
def _test_lock(
    db_path: str | Path, channel: ChannelName
) -> Iterator[bool]:
    lock = FileLock(str(test_lock_path(db_path, channel)))
    try:
        lock.acquire(blocking=False, timeout=0)
    except Timeout:
        yield False
        return
    try:
        yield True
    finally:
        lock.release()


def _undo_test_claim(store: ScheduleStore, record_id: int) -> None:
    with store.immediate_transaction() as tx:
        current = tx.get_delivery(record_id)
        if (
            current is not None
            and current.status == "submitting"
            and current.attempt_count == 1
            and current.kind == "test"
        ):
            tx.delete_delivery(record_id)
        tx.commit()


def reconcile_interrupted_deliveries(
    db_path: str | Path,
    *,
    now_fn: Callable[[], datetime] = _utc_now,
    deadline: float | None = None,
    monotonic_fn: Callable[[], float] | None = None,
) -> list[DispatchOutcome]:
    """Recover leftover ``submitting`` records as ``unknown`` (never resent)."""
    now = _require_aware(now_fn(), "now_fn()")
    if _deadline_passed(deadline, monotonic_fn):
        return []
    store = _bounded_schedule_store(db_path, deadline, monotonic_fn)
    if store is None:
        return []
    outcomes: list[DispatchOutcome] = []
    if _deadline_passed(deadline, monotonic_fn):
        return outcomes
    pending = store.list_submitting_deliveries(kind="scheduled")
    if pending:
        if _deadline_passed(deadline, monotonic_fn):
            return outcomes
        with store.immediate_transaction() as tx:
            for old in pending:
                if old.id is None:
                    continue
                current = tx.get_delivery(old.id)
                if (
                    current is None
                    or current.id is None
                    or current.kind != "scheduled"
                    or current.status != "submitting"
                ):
                    continue
                updated = current.model_copy(
                    update={
                        "status": "unknown",
                        "next_attempt_at": None,
                        "error_summary": "interrupted_submission",
                        "updated_at": now,
                    }
                )
                tx.update_delivery(updated)
                outcomes.append(
                    DispatchOutcome(
                        channel=updated.channel,
                        kind="scheduled",
                        status="unknown",
                        scheduled_date=updated.scheduled_date,
                        record_id=updated.id,
                        attempt_count=updated.attempt_count,
                        reason="interrupted_submission",
                        detail="interrupted_submission",
                        recovered=True,
                    )
                )
            tx.commit()

    if _deadline_passed(deadline, monotonic_fn):
        return outcomes
    test_pending = store.list_submitting_deliveries(kind="test")
    if test_pending:
        grouped: dict[ChannelName, list[DeliveryRecord]] = {}
        for record in test_pending:
            if record.id is None:
                continue
            grouped.setdefault(record.channel, []).append(record)
        for channel_name in CHANNEL_ORDER:
            if _deadline_passed(deadline, monotonic_fn):
                return outcomes
            rows = grouped.get(channel_name)
            if not rows:
                continue
            with _test_lock(db_path, channel_name) as acquired:
                if not acquired:
                    continue
                with store.immediate_transaction() as tx:
                    for old in rows:
                        if old.id is None:
                            continue
                        current = tx.get_delivery(old.id)
                        if (
                            current is None
                            or current.id is None
                            or current.kind != "test"
                            or current.status != "submitting"
                        ):
                            continue
                        updated = current.model_copy(
                            update={
                                "status": "unknown",
                                "next_attempt_at": None,
                                "error_summary": "interrupted_submission",
                                "updated_at": now,
                            }
                        )
                        tx.update_delivery(updated)
                        outcomes.append(
                            DispatchOutcome(
                                channel=updated.channel,
                                kind="test",
                                status="unknown",
                                scheduled_date=None,
                                record_id=updated.id,
                                attempt_count=updated.attempt_count,
                                reason="interrupted_submission",
                                detail="interrupted_submission",
                                recovered=True,
                            )
                        )
                    tx.commit()

    retry_store = _bounded_schedule_store(db_path, deadline, monotonic_fn)
    if retry_store is None:
        return outcomes
    retryables = retry_store.list_retryable_deliveries(kind="scheduled")
    if not retryables:
        return outcomes
    sched_store = _bounded_schedule_store(db_path, deadline, monotonic_fn)
    if sched_store is None:
        return outcomes
    schedule = sched_store.get_schedule()
    if schedule is not None:
        tz = ZoneInfo(schedule.timezone)
        local_today = now.astimezone(tz).date()
        expired: list[DeliveryRecord] = []
        for record in retryables:
            if record.scheduled_date is None:
                continue
            if record.next_attempt_at is None:
                expired.append(record)
                continue
            if local_today > record.scheduled_date:
                expired.append(record)
                continue
            if record.next_attempt_at.astimezone(tz).date() > record.scheduled_date:
                expired.append(record)
        if expired:
            tx_store = _bounded_schedule_store(db_path, deadline, monotonic_fn)
            if tx_store is None:
                return outcomes
            with tx_store.immediate_transaction() as tx:
                for old in expired:
                    if old.id is None:
                        continue
                    current = tx.get_delivery(old.id)
                    if (
                        current is None
                        or current.id is None
                        or current.kind != "scheduled"
                        or current.status != "retryable"
                    ):
                        continue
                    updated = current.model_copy(
                        update={
                            "status": "failed",
                            "next_attempt_at": None,
                            "updated_at": now,
                            "error_summary": current.error_summary
                            or "retry_window_closed",
                        }
                    )
                    tx.update_delivery(updated)
                    outcomes.append(
                        DispatchOutcome(
                            channel=updated.channel,
                            kind="scheduled",
                            status="failed",
                            scheduled_date=updated.scheduled_date,
                            record_id=updated.id,
                            attempt_count=updated.attempt_count,
                            reason="retry_window_closed",
                            detail=updated.error_summary,
                            recovered=True,
                        )
                    )
                tx.commit()
    return outcomes


def _window_closed_outcome(
    name: ChannelName,
    scheduled_date: date,
    claimed_id: int,
    claimed_attempt: int,
    failed_record: DeliveryRecord | None,
) -> DispatchOutcome:
    return DispatchOutcome(
        channel=name,
        kind="scheduled",
        status="failed",
        scheduled_date=scheduled_date,
        record_id=claimed_id,
        attempt_count=(
            failed_record.attempt_count
            if failed_record is not None
            else claimed_attempt
        ),
        reason="retry_window_closed",
        detail=failed_record.error_summary if failed_record is not None else None,
    )


def _final_send_gate(
    store: ScheduleStore,
    *,
    name: ChannelName,
    scheduled_date: date,
    claimed_id: int,
    claimed_attempt: int,
    previous: DeliveryRecord | None,
    claimed_fingerprint: str,
    destination_fingerprint: str,
    is_retry: bool,
    admitted: datetime,
    now_fn: Callable[[], datetime],
    deadline: float | None,
    monotonic_fn: Callable[[], float] | None,
) -> DispatchOutcome | None:
    """Re-admit a claim under the write lock, immediately before sending.

    Returns None when the send may proceed, otherwise the outcome of the claim
    that was released. The transaction ends before any provider I/O.

    A retry is judged against the clock read after the lock is held, because the
    wait for it can cross midnight. A first attempt keeps ``admitted``.
    ``now_fn`` runs inside the write transaction, so it must not write to the
    database.
    """
    with store.immediate_transaction() as tx:
        current = tx.get_delivery(claimed_id)
        if (
            current is None
            or current.status != "submitting"
            or current.attempt_count != claimed_attempt
        ):
            return _skip(name, "not_eligible", day=scheduled_date)
        gate_now = _require_aware(now_fn(), "now_fn()")

        def undo(outcome: DispatchOutcome) -> DispatchOutcome:
            _undo_claim_tx(tx, claimed_id, claimed_attempt, previous)
            tx.commit()
            return outcome

        def cancel(reason: str) -> DispatchOutcome:
            record = _cancel_claim_tx(
                tx, claimed_id, claimed_attempt, previous, gate_now, reason=reason
            )
            tx.commit()
            return _cancelled_outcome(
                name,
                scheduled_date,
                record,
                attempt_count=claimed_attempt,
                reason=reason,
            )

        run = tx.get_run(scheduled_date)
        if run is not None and run.delivery_closed_at is not None:
            if previous is None:
                return undo(_skip(name, "schedule_disabled", day=scheduled_date))
            return cancel("schedule_disabled")
        schedule = tx.get_schedule()
        if schedule is None:
            return undo(_skip(name, "no_schedule", day=scheduled_date))
        if not schedule.enabled:
            return undo(_skip(name, "disabled", day=scheduled_date))
        try:
            config = tx.get_channel(name)
            moved = (
                config is None
                or config.destination_fingerprint is None
                or config.destination_fingerprint != claimed_fingerprint
                or destination_identity(config.destination_fingerprint)
                != destination_fingerprint
            )
        except (ValueError, TypeError):
            return undo(_invalid_config_outcome(name, day=scheduled_date))
        if moved:
            return cancel("destination_changed")
        assert config is not None
        if not config.enabled:
            return undo(_skip(name, "disabled", day=scheduled_date))
        if config.confirmed_at is None:
            return undo(_skip(name, "unconfirmed", day=scheduled_date))
        if is_retry:
            if not can_start(schedule, scheduled_date, gate_now):
                failed_record = _fail_claim_tx(
                    tx,
                    claimed_id,
                    claimed_attempt,
                    previous,
                    gate_now,
                    "retry_window_closed",
                )
                tx.commit()
                return _window_closed_outcome(
                    name, scheduled_date, claimed_id, claimed_attempt, failed_record
                )
            if (
                previous is not None
                and previous.next_attempt_at is not None
                and gate_now < previous.next_attempt_at
            ):
                return undo(_skip(name, "retry_wait", day=scheduled_date))
        elif not can_start(schedule, scheduled_date, admitted):
            return undo(_skip(name, "not_startable", day=scheduled_date))
        if _deadline_passed(deadline, monotonic_fn):
            return undo(_skip(name, "deadline", day=scheduled_date))
    return None


def dispatch_scheduled(
    db_path: str | Path,
    scheduled_date: date,
    *,
    registry: ChannelRegistry,
    admitted_at: datetime,
    renderers: Mapping[ChannelName, Renderer],
    now_fn: Callable[[], datetime] = _utc_now,
    deadline: float | None = None,
    monotonic_fn: Callable[[], float] | None = None,
    health_observer: HealthObserver | None = None,
) -> list[DispatchOutcome]:
    admitted = _require_aware(admitted_at, "admitted_at")
    if _deadline_passed(deadline, monotonic_fn):
        return [
            _skip(name, "deadline", day=scheduled_date)
            for name in CHANNEL_ORDER
        ]
    now = _require_aware(now_fn(), "now_fn()")
    store = _bounded_schedule_store(db_path, deadline, monotonic_fn)
    if store is None:
        return [
            _skip(name, "deadline", day=scheduled_date)
            for name in CHANNEL_ORDER
        ]
    outcomes: list[DispatchOutcome] = reconcile_interrupted_deliveries(
        db_path, now_fn=now_fn, deadline=deadline, monotonic_fn=monotonic_fn
    )
    if _deadline_passed(deadline, monotonic_fn):
        outcomes.extend(
            _skip(name, "deadline", day=scheduled_date)
            for name in CHANNEL_ORDER
        )
        return outcomes
    schedule = store.get_schedule()
    if schedule is None:
        outcomes.extend(
            _skip(name, "no_schedule", day=scheduled_date)
            for name in CHANNEL_ORDER
        )
        return outcomes
    if not schedule.enabled:
        outcomes.extend(
            _skip(name, "disabled", day=scheduled_date)
            for name in CHANNEL_ORDER
        )
        return outcomes
    first_allowed = can_start(schedule, scheduled_date, admitted)
    if _deadline_passed(deadline, monotonic_fn):
        outcomes.extend(
            _skip(name, "deadline", day=scheduled_date)
            for name in CHANNEL_ORDER
        )
        return outcomes
    loaded = _load_usable_digest(db_path, scheduled_date, store)
    if loaded is None:
        outcomes.extend(
            _skip(name, "no_digest", day=scheduled_date)
            for name in CHANNEL_ORDER
        )
        return outcomes
    digest_id, digest, run = loaded
    if run.delivery_closed_at is not None:
        outcomes.extend(
            _skip(name, "schedule_disabled", day=scheduled_date)
            for name in CHANNEL_ORDER
        )
        return outcomes

    for name in CHANNEL_ORDER:
        if _deadline_passed(deadline, monotonic_fn):
            outcomes.append(_skip(name, "deadline", day=scheduled_date))
            continue
        now = _require_aware(now_fn(), "now_fn()")
        impl = registry.get(name)
        if impl is None:
            outcomes.append(_skip(name, "channel_unavailable", day=scheduled_date))
            continue
        try:
            config = store.get_channel(name)
        except (ValueError, TypeError):
            outcomes.append(_invalid_config_outcome(name, day=scheduled_date))
            continue
        if config is None:
            outcomes.append(_skip(name, "unconfigured", day=scheduled_date))
            continue
        if not config.enabled:
            outcomes.append(_skip(name, "disabled", day=scheduled_date))
            continue
        if config.confirmed_at is None or config.destination_fingerprint is None:
            outcomes.append(_skip(name, "unconfirmed", day=scheduled_date))
            continue
        try:
            readiness = impl.readiness(config)
        except Exception:
            outcomes.append(_skip(name, "unreadable", day=scheduled_date))
            continue
        if isinstance(readiness, NotReady):
            outcomes.append(
                _skip(name, "not_ready", day=scheduled_date, detail=readiness.reason)
            )
            continue
        if isinstance(readiness, Unreadable):
            outcomes.append(_skip(name, "unreadable", day=scheduled_date))
            continue
        if not isinstance(readiness, Ready):
            outcomes.append(_skip(name, "unreadable", day=scheduled_date))
            continue
        destination = readiness.destination
        try:
            stored_identity = destination_identity(config.destination_fingerprint)
        except ValueError:
            outcomes.append(_invalid_config_outcome(name, day=scheduled_date))
            continue
        if stored_identity != destination.fingerprint:
            slot = store.get_scheduled_delivery(scheduled_date, name)
            if (
                slot is not None
                and slot.id is not None
                and slot.status in ("pending", "retryable")
            ):
                cancelled = _cancel_slot(store, slot.id, now)
                outcomes.append(_cancelled_outcome(name, scheduled_date, cancelled))
            elif slot is not None and slot.status in _TERMINAL_STATUSES:
                outcomes.append(
                    _skip(
                        name,
                        "terminal",
                        day=scheduled_date,
                        detail=slot.status,
                        record_id=slot.id,
                        attempt_count=slot.attempt_count,
                    )
                )
            else:
                outcomes.append(
                    _skip(name, "destination_changed", day=scheduled_date)
                )
            continue

        existing = store.get_scheduled_delivery(scheduled_date, name)
        is_retry = False
        if existing is not None:
            if existing.status in _TERMINAL_STATUSES:
                outcomes.append(
                    _skip(
                        name,
                        "terminal",
                        day=scheduled_date,
                        detail=existing.status,
                        record_id=existing.id,
                        attempt_count=existing.attempt_count,
                    )
                )
                continue
            if existing.status == "submitting":
                outcomes.append(
                    _skip(
                        name,
                        "in_progress",
                        day=scheduled_date,
                        record_id=existing.id,
                        attempt_count=existing.attempt_count,
                    )
                )
                continue
            if existing.status == "retryable":
                if existing.attempt_count >= 3:
                    outcomes.append(
                        _skip(
                            name,
                            "attempts_exhausted",
                            day=scheduled_date,
                            record_id=existing.id,
                            attempt_count=existing.attempt_count,
                        )
                    )
                    continue
                if existing.next_attempt_at is None or existing.next_attempt_at > now:
                    outcomes.append(
                        _skip(
                            name,
                            "retry_wait",
                            day=scheduled_date,
                            record_id=existing.id,
                            attempt_count=existing.attempt_count,
                        )
                    )
                    continue
                if not can_start(schedule, scheduled_date, now):
                    outcomes.append(
                        _skip(
                            name,
                            "not_startable",
                            day=scheduled_date,
                            record_id=existing.id,
                            attempt_count=existing.attempt_count,
                        )
                    )
                    continue
                if (
                    existing.destination_fingerprint
                    != config.destination_fingerprint
                ):
                    cancelled = (
                        _cancel_slot(store, existing.id, now)
                        if existing.id is not None
                        else existing
                    )
                    outcomes.append(
                        _cancelled_outcome(name, scheduled_date, cancelled)
                    )
                    continue
                if existing.digest_id != digest_id:
                    outcomes.append(
                        _skip(
                            name,
                            "digest_changed",
                            day=scheduled_date,
                            record_id=existing.id,
                            attempt_count=existing.attempt_count,
                        )
                    )
                    continue
                is_retry = True
            elif existing.status == "pending" and existing.attempt_count == 0:
                if (
                    existing.destination_fingerprint is not None
                    and existing.destination_fingerprint
                    != config.destination_fingerprint
                ):
                    cancelled = (
                        _cancel_slot(store, existing.id, now)
                        if existing.id is not None
                        else existing
                    )
                    outcomes.append(
                        _cancelled_outcome(name, scheduled_date, cancelled)
                    )
                    continue
                if not first_allowed:
                    outcomes.append(
                        _skip(name, "not_startable", day=scheduled_date)
                    )
                    continue
            else:
                outcomes.append(
                    _skip(
                        name,
                        "not_eligible",
                        day=scheduled_date,
                        detail=existing.status,
                        record_id=existing.id,
                        attempt_count=existing.attempt_count,
                    )
                )
                continue
        elif not first_allowed:
            outcomes.append(_skip(name, "not_startable", day=scheduled_date))
            continue

        renderer = renderers.get(name)
        if renderer is None:
            outcomes.append(
                _skip(name, "renderer_unavailable", day=scheduled_date)
            )
            continue
        if _deadline_passed(deadline, monotonic_fn):
            outcomes.append(_skip(name, "deadline", day=scheduled_date))
            continue
        try:
            message = renderer(digest, run)
        except Exception:
            outcomes.append(
                DispatchOutcome(
                    channel=name,
                    kind="scheduled",
                    status="failed",
                    scheduled_date=scheduled_date,
                    reason="render_failed",
                )
            )
            continue

        now_claim = _require_aware(now_fn(), "now_fn()")
        claim: tuple[int, int, datetime, DeliveryRecord | None, str] | None = None
        abort_outcome: DispatchOutcome | None = None
        with store.immediate_transaction() as tx:
            tx_schedule = tx.get_schedule()
            if tx_schedule is None:
                abort_outcome = _skip(name, "no_schedule", day=scheduled_date)
            elif not tx_schedule.enabled:
                abort_outcome = _skip(name, "disabled", day=scheduled_date)
            elif is_retry:
                if not can_start(tx_schedule, scheduled_date, now_claim):
                    abort_outcome = _skip(
                        name, "not_startable", day=scheduled_date
                    )
            elif not can_start(tx_schedule, scheduled_date, admitted):
                abort_outcome = _skip(name, "not_startable", day=scheduled_date)
            if abort_outcome is None and _deadline_passed(deadline, monotonic_fn):
                abort_outcome = _skip(name, "deadline", day=scheduled_date)
            if abort_outcome is None:
                tx_run = tx.get_run(scheduled_date)
                if tx_run is not None and tx_run.delivery_closed_at is not None:
                    slot = tx.get_scheduled_delivery(scheduled_date, name)
                    if (
                        slot is not None
                        and slot.id is not None
                        and slot.status in ("pending", "retryable")
                    ):
                        cancelled = slot.model_copy(
                            update={
                                "status": "cancelled",
                                "provider_message_id": None,
                                "next_attempt_at": None,
                                "error_summary": "schedule_disabled",
                                "updated_at": now_claim,
                            }
                        )
                        tx.update_delivery(cancelled)
                        tx.commit()
                        abort_outcome = _cancelled_outcome(
                            name,
                            scheduled_date,
                            cancelled,
                            reason="schedule_disabled",
                        )
                    else:
                        abort_outcome = _skip(
                            name, "schedule_disabled", day=scheduled_date
                        )
            tx_config = None
            if abort_outcome is None:
                try:
                    tx_config = tx.get_channel(name)
                except (ValueError, TypeError):
                    abort_outcome = _invalid_config_outcome(
                        name, day=scheduled_date
                    )
            if abort_outcome is None:
                if tx_config is None:
                    abort_outcome = _skip(name, "unconfigured", day=scheduled_date)
                elif not tx_config.enabled:
                    abort_outcome = _skip(name, "disabled", day=scheduled_date)
                elif (
                    tx_config.confirmed_at is None
                    or tx_config.destination_fingerprint is None
                ):
                    slot = tx.get_scheduled_delivery(scheduled_date, name)
                    if (
                        slot is not None
                        and slot.id is not None
                        and slot.status in ("pending", "retryable")
                    ):
                        cancelled = slot.model_copy(
                            update={
                                "status": "cancelled",
                                "provider_message_id": None,
                                "next_attempt_at": None,
                                "error_summary": "destination_changed",
                                "updated_at": now_claim,
                            }
                        )
                        tx.update_delivery(cancelled)
                        tx.commit()
                        abort_outcome = _cancelled_outcome(
                            name, scheduled_date, cancelled
                        )
                    else:
                        abort_outcome = _skip(
                            name, "unconfirmed", day=scheduled_date
                        )
                elif (
                    tx_config.destination_fingerprint != config.destination_fingerprint
                    or destination_identity(tx_config.destination_fingerprint)
                    != destination.fingerprint
                ):
                    slot = tx.get_scheduled_delivery(scheduled_date, name)
                    if (
                        slot is not None
                        and slot.id is not None
                        and slot.status in ("pending", "retryable")
                    ):
                        cancelled = slot.model_copy(
                            update={
                                "status": "cancelled",
                                "provider_message_id": None,
                                "next_attempt_at": None,
                                "error_summary": "destination_changed",
                                "updated_at": now_claim,
                            }
                        )
                        tx.update_delivery(cancelled)
                        tx.commit()
                        abort_outcome = _cancelled_outcome(
                            name, scheduled_date, cancelled
                        )
                    else:
                        abort_outcome = _skip(
                            name, "destination_changed", day=scheduled_date
                        )
            tx_existing = (
                tx.get_scheduled_delivery(scheduled_date, name)
                if abort_outcome is None
                else None
            )
            if abort_outcome is None:
                if is_retry:
                    if (
                        tx_existing is None
                        or tx_existing.id is None
                        or existing is None
                        or tx_existing.id != existing.id
                    ):
                        abort_outcome = _skip(
                            name, "not_eligible", day=scheduled_date
                        )
                    elif tx_existing.status in _TERMINAL_STATUSES:
                        abort_outcome = _skip(
                            name,
                            "terminal",
                            day=scheduled_date,
                            detail=tx_existing.status,
                            record_id=tx_existing.id,
                            attempt_count=tx_existing.attempt_count,
                        )
                    elif (
                        tx_existing.status != "retryable"
                        or tx_existing.attempt_count != existing.attempt_count
                        or tx_existing.attempt_count >= 3
                    ):
                        abort_outcome = _skip(
                            name,
                            "not_eligible",
                            day=scheduled_date,
                            detail=tx_existing.status,
                            record_id=tx_existing.id,
                            attempt_count=tx_existing.attempt_count,
                        )
                    elif (
                        tx_existing.next_attempt_at is None
                        or tx_existing.next_attempt_at > now_claim
                    ):
                        abort_outcome = _skip(
                            name,
                            "retry_wait",
                            day=scheduled_date,
                            record_id=tx_existing.id,
                            attempt_count=tx_existing.attempt_count,
                        )
                    elif (
                        tx_existing.destination_fingerprint
                        != tx_config.destination_fingerprint
                    ):
                        cancelled = tx_existing.model_copy(
                            update={
                                "status": "cancelled",
                                "provider_message_id": None,
                                "next_attempt_at": None,
                                "error_summary": "destination_changed",
                                "updated_at": now_claim,
                            }
                        )
                        tx.update_delivery(cancelled)
                        tx.commit()
                        abort_outcome = _cancelled_outcome(
                            name, scheduled_date, cancelled
                        )
                    elif tx_existing.digest_id != digest_id:
                        abort_outcome = _skip(
                            name,
                            "digest_changed",
                            day=scheduled_date,
                            record_id=tx_existing.id,
                            attempt_count=tx_existing.attempt_count,
                        )
                elif tx_existing is not None and (
                    tx_existing.status != "pending"
                    or tx_existing.attempt_count != 0
                ):
                    abort_outcome = _skip(
                        name,
                        "terminal"
                        if tx_existing.status in _TERMINAL_STATUSES
                        else "not_eligible",
                        day=scheduled_date,
                        detail=tx_existing.status,
                        record_id=tx_existing.id,
                        attempt_count=tx_existing.attempt_count,
                    )
                elif (
                    tx_existing is not None
                    and tx_existing.destination_fingerprint is not None
                    and tx_existing.destination_fingerprint
                    != tx_config.destination_fingerprint
                ):
                    cancelled = tx_existing.model_copy(
                        update={
                            "status": "cancelled",
                            "provider_message_id": None,
                            "next_attempt_at": None,
                            "error_summary": "destination_changed",
                            "updated_at": now_claim,
                        }
                    )
                    tx.update_delivery(cancelled)
                    tx.commit()
                    abort_outcome = _cancelled_outcome(
                        name, scheduled_date, cancelled
                    )
            if abort_outcome is None:
                if tx_existing is None:
                    new_record = DeliveryRecord(
                        kind="scheduled",
                        scheduled_date=scheduled_date,
                        channel=name,
                        digest_id=digest_id,
                        destination_fingerprint=tx_config.destination_fingerprint,
                        status="submitting",
                        attempt_count=1,
                        created_at=now_claim,
                        updated_at=now_claim,
                        last_attempt_at=now_claim,
                        next_attempt_at=None,
                    )
                    claimed_id = tx.insert_delivery(new_record)
                    claimed_attempt = 1
                    previous = None
                else:
                    previous = tx_existing
                    claimed_attempt = tx_existing.attempt_count + 1
                    claimed_id = _update_existing_claim(
                        tx,
                        tx_existing,
                        digest_id=digest_id,
                        fingerprint=tx_config.destination_fingerprint,
                        now_claim=now_claim,
                    )
                claim = (
                    claimed_id,
                    claimed_attempt,
                    now_claim,
                    previous,
                    tx_config.destination_fingerprint,
                )
                tx.commit()
        if abort_outcome is not None or claim is None:
            outcomes.append(
                abort_outcome
                or _skip(name, "not_eligible", day=scheduled_date)
            )
            continue

        (
            claimed_id,
            claimed_attempt,
            claim_time,
            previous,
            claimed_fingerprint,
        ) = claim
        if _deadline_passed(deadline, monotonic_fn):
            _undo_claim(store, claimed_id, claimed_attempt, previous)
            outcomes.append(_skip(name, "deadline", day=scheduled_date))
            continue

        now_boundary = _require_aware(now_fn(), "now_fn()")
        try:
            fresh_config = store.get_channel(name)
        except (ValueError, TypeError):
            _undo_claim(store, claimed_id, claimed_attempt, previous)
            outcomes.append(_invalid_config_outcome(name, day=scheduled_date))
            continue
        if (
            fresh_config is None
            or fresh_config.destination_fingerprint is None
            or fresh_config.destination_fingerprint != claimed_fingerprint
        ):
            cancelled_record = _cancel_claim(
                store, claimed_id, claimed_attempt, previous, now_boundary
            )
            outcomes.append(
                _cancelled_outcome(
                    name,
                    scheduled_date,
                    cancelled_record,
                    attempt_count=claimed_attempt,
                )
            )
            continue
        if destination_identity(fresh_config.destination_fingerprint) != destination.fingerprint:
            cancelled_record = _cancel_claim(
                store, claimed_id, claimed_attempt, previous, now_boundary
            )
            outcomes.append(
                _cancelled_outcome(
                    name,
                    scheduled_date,
                    cancelled_record,
                    attempt_count=claimed_attempt,
                )
            )
            continue
        if not fresh_config.enabled:
            _undo_claim(store, claimed_id, claimed_attempt, previous)
            outcomes.append(_skip(name, "disabled", day=scheduled_date))
            continue
        if fresh_config.confirmed_at is None:
            _undo_claim(store, claimed_id, claimed_attempt, previous)
            outcomes.append(_skip(name, "unconfirmed", day=scheduled_date))
            continue
        try:
            boundary_readiness = impl.readiness(fresh_config)
        except Exception:
            boundary_readiness = Unreadable()
        if isinstance(boundary_readiness, NotReady):
            _undo_claim(store, claimed_id, claimed_attempt, previous)
            outcomes.append(
                _skip(
                    name,
                    "not_ready",
                    day=scheduled_date,
                    detail=boundary_readiness.reason,
                )
            )
            continue
        if not isinstance(boundary_readiness, Ready):
            _undo_claim(store, claimed_id, claimed_attempt, previous)
            outcomes.append(_skip(name, "unreadable", day=scheduled_date))
            continue
        boundary_destination = boundary_readiness.destination
        if (
            destination_identity(fresh_config.destination_fingerprint)
            != boundary_destination.fingerprint
            or boundary_destination.fingerprint
            != destination_identity(claimed_fingerprint)
        ):
            cancelled_record = _cancel_claim(
                store, claimed_id, claimed_attempt, previous, now_boundary
            )
            outcomes.append(
                _cancelled_outcome(
                    name,
                    scheduled_date,
                    cancelled_record,
                    attempt_count=claimed_attempt,
                )
            )
            continue
        destination = boundary_destination
        fresh_schedule = store.get_schedule()
        try:
            post_config = store.get_channel(name)
        except (ValueError, TypeError):
            _undo_claim(store, claimed_id, claimed_attempt, previous)
            outcomes.append(_invalid_config_outcome(name, day=scheduled_date))
            continue
        now_boundary = _require_aware(now_fn(), "now_fn()")
        if post_config is not None and post_config.destination_fingerprint is not None:
            try:
                post_identity = destination_identity(post_config.destination_fingerprint)
            except ValueError:
                _undo_claim(store, claimed_id, claimed_attempt, previous)
                outcomes.append(_invalid_config_outcome(name, day=scheduled_date))
                continue
        else:
            post_identity = None
        if (
            post_config is None
            or post_config.destination_fingerprint is None
            or post_config.destination_fingerprint != claimed_fingerprint
            or post_identity != destination.fingerprint
        ):
            cancelled_record = _cancel_claim(
                store, claimed_id, claimed_attempt, previous, now_boundary
            )
            outcomes.append(
                _cancelled_outcome(
                    name,
                    scheduled_date,
                    cancelled_record,
                    attempt_count=claimed_attempt,
                )
            )
            continue
        if not post_config.enabled:
            _undo_claim(store, claimed_id, claimed_attempt, previous)
            outcomes.append(_skip(name, "disabled", day=scheduled_date))
            continue
        if post_config.confirmed_at is None:
            _undo_claim(store, claimed_id, claimed_attempt, previous)
            outcomes.append(_skip(name, "unconfirmed", day=scheduled_date))
            continue
        if fresh_schedule is None:
            _undo_claim(store, claimed_id, claimed_attempt, previous)
            outcomes.append(_skip(name, "no_schedule", day=scheduled_date))
            continue
        # A disabled schedule falls through to the final gate, which checks
        # the date's closure before anything else.
        if fresh_schedule.enabled:
            if is_retry:
                if not can_start(fresh_schedule, scheduled_date, now_boundary):
                    failed_record = _fail_claim(
                        store,
                        claimed_id,
                        claimed_attempt,
                        previous,
                        now_boundary,
                        "retry_window_closed",
                    )
                    outcomes.append(
                        _window_closed_outcome(
                            name,
                            scheduled_date,
                            claimed_id,
                            claimed_attempt,
                            failed_record,
                        )
                    )
                    continue
                if (
                    previous is not None
                    and previous.next_attempt_at is not None
                    and now_boundary < previous.next_attempt_at
                ):
                    _undo_claim(store, claimed_id, claimed_attempt, previous)
                    outcomes.append(_skip(name, "retry_wait", day=scheduled_date))
                    continue
            elif not can_start(fresh_schedule, scheduled_date, admitted):
                _undo_claim(store, claimed_id, claimed_attempt, previous)
                outcomes.append(_skip(name, "not_startable", day=scheduled_date))
                continue
        if _deadline_passed(deadline, monotonic_fn):
            _undo_claim(store, claimed_id, claimed_attempt, previous)
            outcomes.append(_skip(name, "deadline", day=scheduled_date))
            continue

        gate_store = _bounded_schedule_store(db_path, deadline, monotonic_fn)
        if gate_store is None:
            _undo_claim(store, claimed_id, claimed_attempt, previous)
            outcomes.append(_skip(name, "deadline", day=scheduled_date))
            continue
        try:
            blocked = _final_send_gate(
                gate_store,
                name=name,
                scheduled_date=scheduled_date,
                claimed_id=claimed_id,
                claimed_attempt=claimed_attempt,
                previous=previous,
                claimed_fingerprint=claimed_fingerprint,
                destination_fingerprint=destination.fingerprint,
                is_retry=is_retry,
                admitted=admitted,
                now_fn=now_fn,
                deadline=deadline,
                monotonic_fn=monotonic_fn,
            )
        except sqlite3.OperationalError:
            # Nothing was sent, so do not leave the claim to become "unknown".
            _undo_claim(store, claimed_id, claimed_attempt, previous)
            raise
        if blocked is not None:
            outcomes.append(blocked)
            continue

        try:
            result = impl.send(message, destination)
        except Exception:
            result = SendResult.unknown(
                error_code="channel_exception",
                error_summary="channel raised an exception",
            )
        response_now = _require_aware(now_fn(), "now_fn()")
        final_status, record, finalized = _finalize_scheduled(
            db_path,
            claimed_id=claimed_id,
            claimed_attempt=claimed_attempt,
            claim_time=claim_time,
            result=result,
            response_now=response_now,
            deadline=deadline,
            monotonic_fn=monotonic_fn,
        )
        if finalized:
            if health_observer is not None:
                observation: tuple[Any, ...] | None = None
                if result.kind == "accepted":
                    observation = (
                        name,
                        "connector",
                        destination.credential_version,
                        True,
                        False,
                    )
                elif result.kind == "permanent" and result.auth_rejected:
                    observation = (
                        name,
                        "connector",
                        destination.credential_version,
                        False,
                        True,
                    )
                if observation is not None:
                    try:
                        health_observer(*observation)
                    except Exception:
                        pass
            reason: str | None = None
            if result.kind == "retryable" and final_status == "failed":
                reason = (
                    "attempts_exhausted"
                    if claimed_attempt >= 3
                    else "retry_window_closed"
                )
            elif result.kind == "retryable" and final_status == "cancelled":
                reason = (
                    record.error_summary
                    if record is not None
                    and record.error_summary
                    in ("schedule_disabled", "destination_changed")
                    else "destination_changed"
                )
            outcomes.append(
                DispatchOutcome(
                    channel=name,
                    kind="scheduled",
                    status=final_status,  # type: ignore[arg-type]
                    scheduled_date=scheduled_date,
                    record_id=record.id,
                    attempt_count=record.attempt_count if record else claimed_attempt,
                    reason=reason,
                    detail=record.error_summary if record else None,
                    next_attempt_at=record.next_attempt_at if record else None,
                )
            )
        else:
            status = (
                record.status
                if record is not None
                and record.status
                in {"accepted", "retryable", "failed", "unknown", "cancelled", "skipped"}
                else "unknown"
            )
            outcomes.append(
                DispatchOutcome(
                    channel=name,
                    kind="scheduled",
                    status=status,  # type: ignore[arg-type]
                    scheduled_date=scheduled_date,
                    record_id=claimed_id,
                    attempt_count=record.attempt_count if record else claimed_attempt,
                    detail=record.error_summary if record else None,
                )
            )
    return outcomes


def _update_existing_claim(
    tx: ScheduleStore,
    existing: DeliveryRecord,
    *,
    digest_id: int,
    fingerprint: str,
    now_claim: datetime,
) -> int:
    updated = existing.model_copy(
        update={
            "status": "submitting",
            "attempt_count": existing.attempt_count + 1,
            "digest_id": digest_id,
            "destination_fingerprint": fingerprint,
            "updated_at": now_claim,
            "last_attempt_at": now_claim,
            "next_attempt_at": None,
            "provider_message_id": None,
            "error_summary": None,
        }
    )
    tx.update_delivery(updated)
    assert updated.id is not None
    return updated.id


def _undo_claim_tx(
    tx: ScheduleStore,
    record_id: int,
    claimed_attempt: int,
    previous: DeliveryRecord | None,
) -> None:
    current = tx.get_delivery(record_id)
    if current is None or current.status != "submitting":
        return
    if current.attempt_count != claimed_attempt:
        return
    if previous is None:
        tx.delete_delivery(record_id)
    elif (
        current.kind == "scheduled"
        and current.scheduled_date is not None
        and (run := tx.get_run(current.scheduled_date)) is not None
        and run.delivery_closed_at is not None
        and previous.status in ("pending", "retryable")
    ):
        tx.update_delivery(
            previous.model_copy(
                update={
                    "status": "cancelled",
                    "provider_message_id": None,
                    "next_attempt_at": None,
                    "error_summary": "schedule_disabled",
                    "updated_at": current.updated_at,
                }
            )
        )
    else:
        tx.update_delivery(previous)


def _undo_claim(
    store: ScheduleStore,
    record_id: int,
    claimed_attempt: int,
    previous: DeliveryRecord | None,
) -> None:
    with store.immediate_transaction() as tx:
        _undo_claim_tx(tx, record_id, claimed_attempt, previous)
        tx.commit()


def _finalize_scheduled(
    db_path: str | Path,
    *,
    claimed_id: int,
    claimed_attempt: int,
    claim_time: datetime,
    result: SendResult,
    response_now: datetime,
    deadline: float | None = None,
    monotonic_fn: Callable[[], float] | None = None,
) -> tuple[str, DeliveryRecord | None, bool]:
    if deadline is not None:
        clock = monotonic_fn if monotonic_fn is not None else time.monotonic
        remaining = deadline - clock()
        store = ScheduleStore(db_path, timeout=max(0.05, min(5.0, remaining)))
    else:
        store = ScheduleStore(db_path)
    with store.immediate_transaction() as tx:
        current = tx.get_delivery(claimed_id)
        if (
            current is None
            or current.status != "submitting"
            or current.attempt_count != claimed_attempt
        ):
            tx.commit()
            return (current.status if current is not None else "unknown"), current, False
        if result.kind == "accepted":
            updated = current.model_copy(
                update={
                    "status": "accepted",
                    "provider_message_id": result.message_id,
                    "error_summary": None,
                    "next_attempt_at": None,
                    "updated_at": response_now,
                }
            )
        elif result.kind == "unknown":
            updated = current.model_copy(
                update={
                    "status": "unknown",
                    "provider_message_id": None,
                    "error_summary": result.redacted_error or "unknown_outcome",
                    "next_attempt_at": None,
                    "updated_at": response_now,
                }
            )
        elif result.kind == "retryable":
            error_text = result.redacted_error or "temporary_failure"
            attempt = current.attempt_count
            schedule_now = tx.get_schedule()
            invalid_config = False
            try:
                config_now = tx.get_channel(current.channel)
            except (ValueError, TypeError):
                config_now = None
                invalid_config = True
            destination_changed = (
                not invalid_config
                and (
                    config_now is None
                    or config_now.destination_fingerprint is None
                    or config_now.destination_fingerprint
                    != current.destination_fingerprint
                )
            )
            run_now = (
                tx.get_run(current.scheduled_date)
                if current.scheduled_date is not None
                else None
            )
            date_closed = run_now is not None and run_now.delivery_closed_at is not None
            next_at: datetime | None = None
            status = "failed"
            summary = error_text
            if invalid_config:
                status = "failed"
                summary = "invalid_config"
            elif destination_changed:
                status = "cancelled"
                summary = "destination_changed"
            elif date_closed:
                status = "cancelled"
                summary = "schedule_disabled"
            elif attempt < 3:
                floor = (
                    timedelta(minutes=15)
                    if attempt == 1
                    else timedelta(minutes=60)
                )
                delay = max(floor, result.retry_after or timedelta(0))
                candidate: datetime | None = None
                can_retry = False
                try:
                    candidate = response_now + delay
                    can_retry = (
                        schedule_now is not None
                        and current.scheduled_date is not None
                        and can_start(schedule_now, current.scheduled_date, candidate)
                    )
                except (OverflowError, ValueError):
                    candidate = None
                    can_retry = False
                if candidate is not None and can_retry:
                    next_at = candidate
                    status = "retryable"
            updated = current.model_copy(
                update={
                    "status": status,
                    "provider_message_id": None,
                    "error_summary": summary,
                    "next_attempt_at": next_at,
                    "updated_at": response_now,
                }
            )
        else:
            updated = current.model_copy(
                update={
                    "status": "failed",
                    "provider_message_id": None,
                    "error_summary": result.redacted_error or result.kind,
                    "next_attempt_at": None,
                    "updated_at": response_now,
                }
            )
        tx.update_delivery(updated)
        tx.commit()
        return updated.status, updated, True


def send_test(
    channel: ChannelName,
    db_path: str | Path,
    *,
    registry: ChannelRegistry,
    sample_message: SampleRenderer,
    now_fn: Callable[[], datetime] = _utc_now,
    deadline: float | None = None,
    monotonic_fn: Callable[[], float] | None = None,
    health_observer: HealthObserver | None = None,
) -> DispatchOutcome:
    """Send a fixed sample once, with its own test record and channel lock."""
    store = ScheduleStore(db_path)
    impl = registry.get(channel)
    if impl is None:
        return _skip(channel, "channel_unavailable", kind="test")
    try:
        config = store.get_channel(channel)
    except (ValueError, TypeError):
        return _invalid_config_outcome(channel, kind="test")
    if config is None:
        return _skip(channel, "unconfigured", kind="test")
    with _test_lock(db_path, channel) as acquired:
        if not acquired:
            return _skip(channel, "test_in_progress", kind="test")
        try:
            readiness = impl.readiness(config)
        except Exception:
            return _skip(channel, "unreadable", kind="test")
        if isinstance(readiness, NotReady):
            return _skip(
                channel, "not_ready", kind="test", detail=readiness.reason
            )
        if not isinstance(readiness, Ready):
            return _skip(channel, "unreadable", kind="test")
        destination = readiness.destination
        initial_fp = config.destination_fingerprint
        if (
            initial_fp is not None
            and destination_identity(initial_fp) != destination.fingerprint
        ):
            return _skip(channel, "destination_changed", kind="test")
        if _deadline_passed(deadline, monotonic_fn):
            return _skip(channel, "deadline", kind="test")
        try:
            message = sample_message(channel)
        except Exception:
            return DispatchOutcome(
                channel=channel,
                kind="test",
                status="failed",
                reason="render_failed",
            )

        now_claim = _require_aware(now_fn(), "now_fn()")
        claimed_id: int | None = None
        record_fp: str | None = None
        claim_abort: DispatchOutcome | None = None
        with store.immediate_transaction() as tx:
            try:
                tx_config = tx.get_channel(channel)
            except (ValueError, TypeError):
                tx_config = None
                claim_abort = _invalid_config_outcome(channel, kind="test")
            if claim_abort is not None:
                pass
            elif tx_config is None:
                claim_abort = _skip(channel, "unconfigured", kind="test")
            elif (
                initial_fp is not None
                and tx_config.destination_fingerprint != initial_fp
            ):
                claim_abort = _skip(channel, "destination_changed", kind="test")
            elif (
                tx_config.destination_fingerprint is not None
                and destination_identity(tx_config.destination_fingerprint)
                != destination.fingerprint
            ):
                claim_abort = _skip(channel, "destination_changed", kind="test")
            elif _deadline_passed(deadline, monotonic_fn):
                claim_abort = _skip(channel, "deadline", kind="test")
            if claim_abort is None:
                record_fp = (
                    tx_config.destination_fingerprint or destination.fingerprint
                )
                # Adoption is only valid if nothing moves the destination
                # between this claim and the provider's answer.
                adopt_if_unset = tx_config.destination_fingerprint is None
                claim_dest_version = tx.get_destination_version(channel)
                for stale in tx.list_submitting_deliveries(
                    kind="test", channel=channel
                ):
                    if stale.id is None:
                        continue
                    current = tx.get_delivery(stale.id)
                    if (
                        current is None
                        or current.status != "submitting"
                        or current.kind != "test"
                    ):
                        continue
                    tx.update_delivery(
                        current.model_copy(
                            update={
                                "status": "unknown",
                                "next_attempt_at": None,
                                "error_summary": "interrupted_submission",
                                "updated_at": now_claim,
                            }
                        )
                    )
                claimed_id = tx.insert_delivery(
                    DeliveryRecord(
                        kind="test",
                        channel=channel,
                        destination_fingerprint=record_fp,
                        status="submitting",
                        attempt_count=1,
                        created_at=now_claim,
                        updated_at=now_claim,
                        last_attempt_at=now_claim,
                        next_attempt_at=None,
                    )
                )
                tx.commit()
        if claim_abort is not None or claimed_id is None:
            return claim_abort or _skip(channel, "not_eligible", kind="test")
        if _deadline_passed(deadline, monotonic_fn):
            _undo_test_claim(store, claimed_id)
            return _skip(channel, "deadline", kind="test")

        now_boundary = _require_aware(now_fn(), "now_fn()")
        try:
            fresh_config = store.get_channel(channel)
        except (ValueError, TypeError):
            _undo_test_claim(store, claimed_id)
            return _invalid_config_outcome(channel, kind="test")
        if fresh_config is None:
            _undo_test_claim(store, claimed_id)
            return _skip(channel, "unconfigured", kind="test")
        if (
            initial_fp is not None
            and fresh_config.destination_fingerprint != initial_fp
        ):
            _undo_test_claim(store, claimed_id)
            return _skip(channel, "destination_changed", kind="test")
        if (
            fresh_config.destination_fingerprint is not None
            and destination_identity(fresh_config.destination_fingerprint)
            != destination.fingerprint
        ):
            _undo_test_claim(store, claimed_id)
            return _skip(channel, "destination_changed", kind="test")
        try:
            boundary_readiness = impl.readiness(fresh_config)
        except Exception:
            boundary_readiness = Unreadable()
        if isinstance(boundary_readiness, NotReady):
            _undo_test_claim(store, claimed_id)
            return _skip(
                channel,
                "not_ready",
                kind="test",
                detail=boundary_readiness.reason,
            )
        if not isinstance(boundary_readiness, Ready):
            _undo_test_claim(store, claimed_id)
            return _skip(channel, "unreadable", kind="test")
        boundary_destination = boundary_readiness.destination
        if boundary_destination.fingerprint != destination.fingerprint:
            _undo_test_claim(store, claimed_id)
            return _skip(channel, "destination_changed", kind="test")
        destination = boundary_destination
        try:
            post_config = store.get_channel(channel)
        except (ValueError, TypeError):
            _undo_test_claim(store, claimed_id)
            return _invalid_config_outcome(channel, kind="test")
        if post_config is None:
            _undo_test_claim(store, claimed_id)
            return _skip(channel, "unconfigured", kind="test")
        if (
            initial_fp is not None
            and post_config.destination_fingerprint != initial_fp
        ):
            _undo_test_claim(store, claimed_id)
            return _skip(channel, "destination_changed", kind="test")
        if (
            post_config.destination_fingerprint is not None
            and destination_identity(post_config.destination_fingerprint)
            != destination.fingerprint
        ):
            _undo_test_claim(store, claimed_id)
            return _skip(channel, "destination_changed", kind="test")
        if _deadline_passed(deadline, monotonic_fn):
            _undo_test_claim(store, claimed_id)
            return _skip(channel, "deadline", kind="test")

        try:
            result = impl.send(message, destination)
        except Exception:
            result = SendResult.unknown(
                error_code="channel_exception",
                error_summary="channel raised an exception",
            )
        response_now = _require_aware(now_fn(), "now_fn()")
        final_status, record, finalized = _finalize_test(
            db_path,
            claimed_id=claimed_id,
            result=result,
            response_now=response_now,
            adopt_if_unset=adopt_if_unset,
            claim_dest_version=claim_dest_version,
        )
        if finalized and health_observer is not None:
            observation: tuple[Any, ...] | None = None
            if result.kind == "accepted":
                observation = (
                    channel,
                    "test",
                    destination.credential_version,
                    True,
                    False,
                )
            elif result.kind == "permanent" and result.auth_rejected:
                observation = (
                    channel,
                    "test",
                    destination.credential_version,
                    False,
                    True,
                )
            if observation is not None:
                try:
                    health_observer(*observation)
                except Exception:
                    pass
        reason: str | None = None
        if result.kind == "retryable" and final_status == "failed":
            reason = "retryable_not_retried"
        outcome_status = (
            final_status
            if final_status
            in {"accepted", "retryable", "failed", "unknown", "cancelled", "skipped"}
            else "unknown"
        )
        return DispatchOutcome(
            channel=channel,
            kind="test",
            status=outcome_status,  # type: ignore[arg-type]
            scheduled_date=None,
            record_id=claimed_id,
            attempt_count=record.attempt_count if record is not None else 1,
            reason=reason,
            detail=record.error_summary if record is not None else None,
        )


def _adopt_tested_destination(
    tx: ScheduleStore,
    record: DeliveryRecord,
    at: datetime,
    *,
    adopt_if_unset: bool,
    claim_dest_version: int | None,
) -> str | None:
    """Give a channel without a destination the one an accepted test used.

    Returns the fingerprint as the store saved it (possibly versioned), or None
    when nothing was saved. A destination already set is never replaced, and
    one that was set or moved since the test was claimed is never restored.
    """
    if not adopt_if_unset:
        return None
    try:
        config = tx.get_channel(record.channel)
    except (ValueError, TypeError):
        return None
    if config is None or config.destination_fingerprint is not None:
        return None
    if tx.get_destination_version(record.channel) != claim_dest_version:
        return None
    tx.save_channel(
        config.model_copy(
            update={"destination_fingerprint": record.destination_fingerprint}
        ),
        at=at,
    )
    saved = tx.get_channel(record.channel)
    return saved.destination_fingerprint if saved is not None else None


def _finalize_test(
    db_path: str | Path,
    *,
    claimed_id: int,
    result: SendResult,
    response_now: datetime,
    adopt_if_unset: bool,
    claim_dest_version: int | None,
) -> tuple[str, DeliveryRecord | None, bool]:
    store = ScheduleStore(db_path)
    with store.immediate_transaction() as tx:
        current = tx.get_delivery(claimed_id)
        if (
            current is None
            or current.kind != "test"
            or current.status != "submitting"
            or current.attempt_count != 1
        ):
            tx.commit()
            return (current.status if current is not None else "unknown"), current, False
        if result.kind == "accepted":
            updated = current.model_copy(
                update={
                    "status": "accepted",
                    "provider_message_id": result.message_id,
                    "error_summary": None,
                    "next_attempt_at": None,
                    "updated_at": response_now,
                }
            )
            saved_fp = _adopt_tested_destination(
                tx,
                current,
                response_now,
                adopt_if_unset=adopt_if_unset,
                claim_dest_version=claim_dest_version,
            )
            if saved_fp is not None:
                updated = updated.model_copy(
                    update={"destination_fingerprint": saved_fp}
                )
        elif result.kind == "unknown":
            updated = current.model_copy(
                update={
                    "status": "unknown",
                    "provider_message_id": None,
                    "error_summary": result.redacted_error or "unknown_outcome",
                    "next_attempt_at": None,
                    "updated_at": response_now,
                }
            )
        else:
            updated = current.model_copy(
                update={
                    "status": "failed",
                    "provider_message_id": None,
                    "error_summary": (
                        result.redacted_error
                        or (
                            "temporary_failure"
                            if result.kind == "retryable"
                            else "permanent_failure"
                        )
                    ),
                    "next_attempt_at": None,
                    "updated_at": response_now,
                }
            )
        tx.update_delivery(updated)
        tx.commit()
        return updated.status, updated, True


def confirm_test(
    channel: ChannelName,
    db_path: str | Path,
    *,
    registry: ChannelRegistry,
    now_fn: Callable[[], datetime] = _utc_now,
    test_id: int | None = None,
    enable: bool = False,
) -> ConfirmOutcome:
    """Confirm the current destination after an accepted test, atomically.

    Enables the channel only when ``enable`` is set, in the same transaction,
    and never accepts a test for a different destination fingerprint. With
    ``test_id``, only that test counts.
    """
    now = _require_aware(now_fn(), "now_fn()")
    store = ScheduleStore(db_path)
    impl = registry.get(channel)
    if impl is None:
        return ConfirmOutcome(False, "channel_unavailable")
    try:
        config = store.get_channel(channel)
    except (ValueError, TypeError):
        return ConfirmOutcome(False, "invalid_config")
    if config is None:
        return ConfirmOutcome(False, "unconfigured")
    if config.destination_fingerprint is None:
        return ConfirmOutcome(False, "destination_unset")
    checked_fp = config.destination_fingerprint
    try:
        readiness = impl.readiness(config)
    except Exception:
        return ConfirmOutcome(False, "unreadable")
    if isinstance(readiness, NotReady):
        return ConfirmOutcome(False, "not_ready")
    if not isinstance(readiness, Ready):
        return ConfirmOutcome(False, "unreadable")
    if destination_identity(checked_fp) != readiness.destination.fingerprint:
        return ConfirmOutcome(False, "destination_changed")
    with store.immediate_transaction() as tx:
        try:
            current = tx.get_channel(channel)
        except (ValueError, TypeError):
            current = None
            tx.rollback()
            return ConfirmOutcome(False, "invalid_config")
        if current is None:
            tx.commit()
            return ConfirmOutcome(False, "unconfigured")
        if current.destination_fingerprint is None:
            tx.commit()
            return ConfirmOutcome(False, "destination_unset")
        if current.destination_fingerprint != checked_fp:
            tx.commit()
            return ConfirmOutcome(False, "destination_changed")
        if test_id is None:
            test = tx.find_accepted_test_delivery(channel, checked_fp)
        else:
            test = tx.get_delivery(test_id)
        if (
            test is None
            or test.kind != "test"
            or test.channel != channel
            or test.status != "accepted"
            or test.destination_fingerprint != checked_fp
        ):
            tx.commit()
            return ConfirmOutcome(False, "test_not_accepted")
        changes: dict[str, Any] = {"confirmed_at": now}
        if enable:
            changes["enabled"] = True
        updated = current.model_copy(update=changes)
        tx.save_channel(updated, at=now)
        tx.commit()
    return ConfirmOutcome(True, None, now)


__all__ = [
    "ConfirmOutcome",
    "DispatchOutcome",
    "Renderer",
    "SampleRenderer",
    "confirm_test",
    "dispatch_scheduled",
    "reconcile_interrupted_deliveries",
    "send_test",
    "test_lock_path",
]
