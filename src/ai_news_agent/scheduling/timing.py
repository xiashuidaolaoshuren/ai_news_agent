"""Pure due-time rules for the scheduled digest (T2).

Every instant returned by this module is timezone-aware UTC, and every public
function that accepts ``now`` rejects naive datetimes. Local dates and times
are always interpreted in the schedule's saved IANA timezone, never the host
(Windows) local timezone.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

from ai_news_agent.scheduling.models import DigestSchedule, ScheduledRun

# Statuses that end a date: it must never run (or run again) on that date.
_TERMINAL_STATUSES = frozenset({"generated", "quiet", "missed"})
# Statuses that leave no future digest slot on that date for next_due.
_BLOCKING_STATUSES = _TERMINAL_STATUSES | {"generating"}


@dataclass(frozen=True)
class DueTarget:
    """A date whose digest is due now, with the instant it was originally due."""

    scheduled_date: date
    scheduled_for: datetime


@dataclass(frozen=True)
class ScheduleEditResult:
    """Result of editing a schedule: its new activation floor and any owed date."""

    active_from: datetime | None
    owed_date: date | None
    owed_scheduled_for: datetime | None


def _require_aware(value: datetime, name: str = "now") -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{name} must be timezone-aware")
    return value.astimezone(UTC)


def _active_from(schedule: DigestSchedule) -> datetime | None:
    if schedule.active_from is None:
        return None
    return _require_aware(schedule.active_from, "active_from")


def _run_scheduled_for(run: ScheduledRun) -> datetime | None:
    if run.scheduled_for is None:
        return None
    return _require_aware(run.scheduled_for, "scheduled_for")


def _effective_or_stored(
    schedule: DigestSchedule, run: ScheduledRun | None, local_date: date
) -> datetime:
    """Use the run's stored due instant when present, else recompute from the schedule."""
    if run is not None:
        stored = _run_scheduled_for(run)
        if stored is not None:
            return stored
    return effective_due_instant(schedule, local_date)


def _blocks_future_slot(run: ScheduledRun | None) -> bool:
    if run is None:
        return False
    if run.delivery_closed_at is not None or run.status in _BLOCKING_STATUSES:
        return True
    return run.status == "failed" and run.generation_attempts >= 2


def _is_uncompleted_obligation(run: ScheduledRun) -> bool:
    if run.delivery_closed_at is not None:
        return False
    if run.status == "pending":
        return True
    return run.status == "failed" and run.generation_attempts < 2


def _is_superseded(
    schedule: DigestSchedule,
    run: ScheduledRun | None,
    local_date: date,
    active_from: datetime | None,
) -> bool:
    """True when an uncompleted row predates the activation floor.

    Disabling a schedule or activating it again cancels earlier owed work, so
    such a row must not make its date due or missed under the new activation.
    """
    if active_from is None or run is None or not _is_uncompleted_obligation(run):
        return False
    return _effective_or_stored(schedule, run, local_date) < active_from


def effective_due_instant(schedule: DigestSchedule, local_date: date) -> datetime:
    """Return the UTC instant a digest for ``local_date`` becomes due.

    The wall time is ``schedule.time_of_day`` in ``schedule.timezone``. During a
    fall-back repeat the first occurrence is used (``fold=0``). During a
    spring-forward gap the wall time does not exist, so the first valid instant
    after the gap is returned (for example 03:00 EDT rather than 03:30 EDT).
    """
    tz = ZoneInfo(schedule.timezone)
    naive = datetime.combine(local_date, schedule.time_of_day)
    first = naive.replace(tzinfo=tz, fold=0)
    first_utc = first.astimezone(UTC)
    round_trip = first_utc.astimezone(tz).replace(tzinfo=None)
    if round_trip == naive:
        return first_utc
    # Nonexistent wall time (spring-forward gap, or a skipped local date):
    # find the earliest UTC second whose local wall clock is at or past the
    # requested wall time. ``first_utc`` lies after the gap (round_trip > naive)
    # and one day earlier is before it, so the transition is bracketed.
    lo = int((first_utc - timedelta(hours=24)).timestamp())
    hi = int(first_utc.timestamp())
    while lo < hi:
        mid = (lo + hi) // 2
        wall = datetime.fromtimestamp(mid, tz=UTC).astimezone(tz).replace(tzinfo=None)
        if wall >= naive:
            hi = mid
        else:
            lo = mid + 1
    return datetime.fromtimestamp(lo, tz=UTC)


def can_start(schedule: DigestSchedule, scheduled_date: date, now: datetime) -> bool:
    """True iff work for ``scheduled_date`` may start at ``now``.

    Requires the schedule to be enabled and ``now`` to still fall on
    ``scheduled_date`` in the schedule's saved timezone: no work starts before
    the scheduled date or after its midnight.
    """
    now_utc = _require_aware(now)
    if not schedule.enabled:
        return False
    tz = ZoneInfo(schedule.timezone)
    return now_utc.astimezone(tz).date() == scheduled_date


def due_target(
    schedule: DigestSchedule,
    runs: Mapping[date, ScheduledRun],
    now: datetime,
) -> DueTarget | None:
    """Return today's owed digest when one is due at ``now``.

    Only the current local date in the saved timezone can be due; obligations
    left unfinished on earlier dates are past midnight and never start.
    ``active_from`` is the activation floor for every uncompleted obligation
    (``pending``, retryable ``failed``, and absent rows): a row whose due
    instant predates ``active_from`` was superseded by disabling or a newer
    activation and falls through to today's effective slot.
    """
    now_utc = _require_aware(now)
    if not schedule.enabled:
        return None
    tz = ZoneInfo(schedule.timezone)
    today = now_utc.astimezone(tz).date()
    active_from = _active_from(schedule)
    run = runs.get(today)
    if run is not None:
        if _blocks_future_slot(run):
            return None
        run_due = _effective_or_stored(schedule, run, today)
        if not _is_superseded(schedule, run, today, active_from):
            if run.status == "failed":
                return DueTarget(today, run_due)
            # pending: a carried obligation for today, due at its stored instant
            # (or today's effective time when no instant was stored).
            if now_utc >= run_due:
                return DueTarget(today, run_due)
            return None
    due_at = effective_due_instant(schedule, today)
    if active_from is not None and due_at < active_from:
        return None
    if now_utc >= due_at:
        return DueTarget(today, due_at)
    return None


def is_due(
    schedule: DigestSchedule,
    runs: Mapping[date, ScheduledRun],
    now: datetime,
) -> bool:
    """True when the current local date has a digest to produce at ``now``."""
    return due_target(schedule, runs, now) is not None


def next_due(
    schedule: DigestSchedule,
    runs: Mapping[date, ScheduledRun],
    now: datetime,
) -> datetime | None:
    """Return the UTC instant of the next digest, or None when disabled.

    When a digest is owed right now, its original ``scheduled_for`` is
    returned (reflecting an already-owed date even if today's edited time is
    later). Otherwise the earliest future due instant is returned.
    """
    now_utc = _require_aware(now)
    if not schedule.enabled:
        return None
    target = due_target(schedule, runs, now_utc)
    if target is not None:
        return target.scheduled_for
    tz = ZoneInfo(schedule.timezone)
    today = now_utc.astimezone(tz).date()
    active_from = _active_from(schedule)
    start = today
    if active_from is not None and active_from > now_utc:
        active_date = active_from.astimezone(tz).date()
        if active_date > start:
            start = active_date
    candidate = start
    while True:
        run = runs.get(candidate)
        if not _blocks_future_slot(run):
            if _is_superseded(schedule, run, candidate, active_from):
                due_at = effective_due_instant(schedule, candidate)
            else:
                due_at = _effective_or_stored(schedule, run, candidate)
            if due_at > now_utc and (active_from is None or due_at >= active_from):
                return due_at
        candidate += timedelta(days=1)


def missed_dates(
    schedule: DigestSchedule,
    runs: Mapping[date, ScheduledRun],
    now: datetime,
) -> tuple[date, ...]:
    """Return earlier local dates whose owed digest was never completed.

    A date is missed when its midnight in the saved timezone passed while an
    obligation remained uncompleted:

    - a stored ``pending`` row, or a ``failed`` row with attempts left (< 2),
      unless its due instant predates ``active_from`` (superseded);
    - a date at or after ``active_from`` with no run row at all, or whose only
      row is a superseded pre-activation obligation (the replacement slot was
      never checked before midnight).

    Terminal rows (``generated``, ``quiet``, ``missed``, exhausted ``failed``
    with 2 attempts, and in-flight ``generating`` rows which the runner
    reconciles) are not reported. Disabling the schedule stops owed work, so a
    disabled schedule reports nothing.
    """
    now_utc = _require_aware(now)
    if not schedule.enabled:
        return ()
    tz = ZoneInfo(schedule.timezone)
    today = now_utc.astimezone(tz).date()
    active_from = _active_from(schedule)
    missed: set[date] = set()
    for run_date, run in runs.items():
        if run_date >= today:
            continue
        if _is_uncompleted_obligation(run) and not _is_superseded(
            schedule, run, run_date, active_from
        ):
            missed.add(run_date)
    if active_from is not None:
        candidate = active_from.astimezone(tz).date() - timedelta(days=1)
        # A timezone edit can carry ``active_from`` as the instant owed for a
        # later date than it falls on in the new zone; earlier dates were
        # never owed.
        carried_floor = max(
            (
                day
                for day, run in runs.items()
                if _run_scheduled_for(run) == active_from
            ),
            default=candidate,
        )
        candidate = max(candidate, carried_floor)
        while candidate < today:
            run = runs.get(candidate)
            superseded_only = run is None or _is_superseded(
                schedule, run, candidate, active_from
            )
            if superseded_only and (
                effective_due_instant(schedule, candidate) >= active_from
            ):
                missed.add(candidate)
            candidate += timedelta(days=1)
    return tuple(sorted(missed))


def missed_run_rows(
    schedule: DigestSchedule,
    runs: Mapping[date, ScheduledRun],
    now: datetime,
) -> dict[date, ScheduledRun]:
    """Return the rows to write so that every missed date is recorded.

    Only changed rows are returned; ``generating`` rows are left for the runner
    to reconcile.
    """
    rows: dict[date, ScheduledRun] = {}
    for day in missed_dates(schedule, runs, now):
        existing = runs.get(day)
        if existing is None:
            rows[day] = ScheduledRun(
                scheduled_date=day,
                status="missed",
                generation_attempts=0,
                scheduled_for=effective_due_instant(schedule, day),
            )
        elif existing.status not in ("missed", "generating"):
            rows[day] = existing.model_copy(update={"status": "missed"})
    return rows


def _first_future_due(
    schedule: DigestSchedule,
    runs: Mapping[date, ScheduledRun],
    now_utc: datetime,
    *,
    not_before: date,
) -> datetime:
    """Return the first future slot under ``schedule``.

    Any pre-existing uncompleted row is superseded by the new activation, so
    its stale stored instant is ignored and the date's effective slot under
    ``schedule`` is used instead. Blocking (terminal or exhausted) dates are
    always skipped.
    """
    candidate = not_before
    while True:
        if not _blocks_future_slot(runs.get(candidate)):
            due_at = effective_due_instant(schedule, candidate)
            if due_at > now_utc:
                return due_at
        candidate += timedelta(days=1)


def apply_schedule_edit(
    old: DigestSchedule | None,
    new: DigestSchedule,
    runs: Mapping[date, ScheduledRun],
    now: datetime,
) -> ScheduleEditResult:
    """Return the activation floor and any carried owed date for a schedule edit.

    - Disabling stops owed work: everything is cleared.
    - Enabling (new or from disabled) never makes an already-past time due:
      ``active_from`` is the first future due instant, skipping dates that
      already have a blocking (terminal or in-flight) run. Unfinished rows from
      before the disable are superseded, so they never revive old work.
    - Editing metadata with the same time and timezone preserves
      ``active_from`` and any owed date.
    - Changing the time or timezone never creates a new owed date. If a date was
      already owed before the edit and is still today in the new timezone, that
      date stays owed with its original ``scheduled_for`` and ``active_from``
      becomes that owed instant, so a materialized ``pending`` or retryable
      ``failed`` row still satisfies the activation floor and stays immediately
      due. Once it completes (``generated``, ``quiet``, or exhausted
      ``failed``), today is blocked and the next digest is tomorrow at the new
      time. If the edit crosses midnight so the owed date is no longer today in
      the new timezone, it is not carried.
    """
    now_utc = _require_aware(now)
    if not new.enabled:
        return ScheduleEditResult(
            active_from=None, owed_date=None, owed_scheduled_for=None
        )
    tz_new = ZoneInfo(new.timezone)
    today_new = now_utc.astimezone(tz_new).date()

    if old is None or not old.enabled:
        active_from = _first_future_due(new, runs, now_utc, not_before=today_new)
        return ScheduleEditResult(
            active_from=active_from, owed_date=None, owed_scheduled_for=None
        )

    if old.time_of_day == new.time_of_day and old.timezone == new.timezone:
        active_from = _active_from(old)
        target = due_target(old, runs, now_utc)
        if target is None:
            return ScheduleEditResult(
                active_from=active_from, owed_date=None, owed_scheduled_for=None
            )
        return ScheduleEditResult(
            active_from=active_from,
            owed_date=target.scheduled_date,
            owed_scheduled_for=target.scheduled_for,
        )

    target = due_target(old, runs, now_utc)
    if target is not None and can_start(new, target.scheduled_date, now_utc):
        return ScheduleEditResult(
            active_from=target.scheduled_for,
            owed_date=target.scheduled_date,
            owed_scheduled_for=target.scheduled_for,
        )

    active_from = _first_future_due(new, runs, now_utc, not_before=today_new)
    return ScheduleEditResult(
        active_from=active_from, owed_date=None, owed_scheduled_for=None
    )
