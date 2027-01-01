"""Due-time rules for the scheduled digest (scheduled digest delivery T2)."""

from __future__ import annotations

import os
import subprocess
import sys
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import pytest

from ai_news_agent.scheduling import (
    DigestSchedule,
    DueTarget,
    ScheduleEditResult,
    ScheduledRun,
    apply_schedule_edit,
    can_start,
    due_target,
    effective_due_instant,
    is_due,
    missed_dates,
    next_due,
)

SHANGHAI = "Asia/Shanghai"
NEW_YORK = "America/New_York"
LONDON = "Europe/London"
TOKYO = "Asia/Tokyo"
LA = "America/Los_Angeles"
KOLKATA = "Asia/Kolkata"


def _schedule(**overrides: object) -> DigestSchedule:
    values: dict[str, object] = {
        "enabled": True,
        "time_of_day": time(8, 0),
        "timezone": SHANGHAI,
    }
    values.update(overrides)
    return DigestSchedule(**values)


def _run(day: date, **overrides: object) -> ScheduledRun:
    values: dict[str, object] = {"scheduled_date": day, "status": "pending"}
    values.update(overrides)
    return ScheduledRun(**values)


def _with_active(schedule: DigestSchedule, active_from: datetime | None) -> DigestSchedule:
    return schedule.model_copy(update={"active_from": active_from})


# --- effective_due_instant ---


def test_effective_due_instant_asia_shanghai_has_no_dst() -> None:
    schedule = _schedule(time_of_day=time(8, 0), timezone=SHANGHAI)
    assert effective_due_instant(schedule, date(2026, 6, 15)) == datetime(
        2026, 6, 15, 0, 0, tzinfo=UTC
    )
    assert effective_due_instant(schedule, date(2026, 12, 15)) == datetime(
        2026, 12, 15, 0, 0, tzinfo=UTC
    )


def test_effective_due_instant_spring_forward_gap_uses_first_valid_instant_after_gap() -> None:
    schedule = _schedule(time_of_day=time(2, 30), timezone=NEW_YORK)
    due = effective_due_instant(schedule, date(2026, 3, 8))
    # 02:30 does not exist in New York on 2026-03-08; the first valid instant
    # after the gap is 03:00 EDT = 07:00 UTC, not 03:30 EDT.
    assert due == datetime(2026, 3, 8, 7, 0, tzinfo=UTC)
    assert due.astimezone(ZoneInfo(NEW_YORK)) == datetime(
        2026, 3, 8, 3, 0, tzinfo=ZoneInfo(NEW_YORK)
    )
    assert due.utcoffset() is not None


def test_effective_due_instant_fall_back_repeat_uses_first_occurrence() -> None:
    schedule = _schedule(time_of_day=time(1, 30), timezone=NEW_YORK)
    due = effective_due_instant(schedule, date(2026, 11, 1))
    # 01:30 happens twice; the first occurrence is 01:30 EDT = 05:30 UTC.
    assert due == datetime(2026, 11, 1, 5, 30, tzinfo=UTC)
    assert due.astimezone(ZoneInfo(NEW_YORK)) == datetime(
        2026, 11, 1, 1, 30, tzinfo=ZoneInfo(NEW_YORK), fold=0
    )


def test_effective_due_instant_europe_london_gap_and_repeat() -> None:
    gap_schedule = _schedule(time_of_day=time(1, 30), timezone=LONDON)
    # 2026-03-29 01:00 GMT jumps to 02:00 BST; first valid instant after gap.
    assert effective_due_instant(gap_schedule, date(2026, 3, 29)) == datetime(
        2026, 3, 29, 1, 0, tzinfo=UTC
    )
    # 2026-10-25 02:00 BST falls back to 01:00 GMT; first 01:30 is BST.
    assert effective_due_instant(gap_schedule, date(2026, 10, 25)) == datetime(
        2026, 10, 25, 0, 30, tzinfo=UTC
    )
    # Normal winter/summer offsets.
    assert effective_due_instant(gap_schedule, date(2026, 1, 15)) == datetime(
        2026, 1, 15, 1, 30, tzinfo=UTC
    )
    assert effective_due_instant(gap_schedule, date(2026, 7, 15)) == datetime(
        2026, 7, 15, 0, 30, tzinfo=UTC
    )


def test_effective_due_instant_rejects_unknown_timezone() -> None:
    schedule = _schedule(timezone="Not/A_Real_Zone")
    with pytest.raises(ZoneInfoNotFoundError):
        effective_due_instant(schedule, date(2026, 6, 15))


# --- naive datetime rejection ---


@pytest.mark.parametrize(
    "call",
    [
        lambda schedule, naive: can_start(schedule, date(2026, 6, 15), naive),
        lambda schedule, naive: due_target(schedule, {}, naive),
        lambda schedule, naive: is_due(schedule, {}, naive),
        lambda schedule, naive: next_due(schedule, {}, naive),
        lambda schedule, naive: missed_dates(schedule, {}, naive),
        lambda schedule, naive: apply_schedule_edit(schedule, schedule, {}, naive),
        lambda schedule, naive: apply_schedule_edit(None, schedule, {}, naive),
    ],
    ids=[
        "can_start",
        "due_target",
        "is_due",
        "next_due",
        "missed_dates",
        "apply_edit_enabled",
        "apply_edit_new",
    ],
)
def test_naive_now_is_rejected(call) -> None:
    schedule = _schedule()
    naive = datetime(2026, 6, 15, 1, 0)
    with pytest.raises(ValueError):
        call(schedule, naive)


# --- can_start ---


def test_can_start_requires_enabled_and_scheduled_date_in_saved_timezone() -> None:
    schedule = _schedule(time_of_day=time(8, 0), timezone=SHANGHAI)
    day = date(2026, 6, 15)
    # Shanghai date 2026-06-15 runs from 2026-06-14 16:00 UTC to 2026-06-15 16:00 UTC.
    assert not can_start(schedule, day, datetime(2026, 6, 14, 15, 59, tzinfo=UTC))
    assert can_start(schedule, day, datetime(2026, 6, 14, 16, 0, tzinfo=UTC))
    assert can_start(schedule, day, datetime(2026, 6, 15, 1, 0, tzinfo=UTC))
    assert can_start(schedule, day, datetime(2026, 6, 15, 15, 59, 59, tzinfo=UTC))
    # After midnight in the saved timezone no work may start for the old date.
    assert not can_start(schedule, day, datetime(2026, 6, 15, 16, 0, tzinfo=UTC))
    assert can_start(schedule, day + timedelta(days=1), datetime(2026, 6, 15, 16, 0, tzinfo=UTC))
    # Disabling stops work even during the scheduled date.
    disabled = _schedule(enabled=False, timezone=SHANGHAI)
    assert not can_start(disabled, day, datetime(2026, 6, 15, 1, 0, tzinfo=UTC))


def test_can_start_uses_new_york_date_boundary() -> None:
    schedule = _schedule(time_of_day=time(8, 0), timezone=NEW_YORK)
    day = date(2026, 6, 15)
    # New York 2026-06-15 is 2026-06-15 04:00 UTC through 2026-06-16 04:00 UTC (EDT).
    assert not can_start(schedule, day, datetime(2026, 6, 15, 3, 59, tzinfo=UTC))
    assert can_start(schedule, day, datetime(2026, 6, 15, 4, 0, tzinfo=UTC))
    assert can_start(schedule, day, datetime(2026, 6, 15, 23, 50, tzinfo=UTC))
    assert can_start(schedule, day, datetime(2026, 6, 16, 3, 59, tzinfo=UTC))
    assert not can_start(schedule, day, datetime(2026, 6, 16, 4, 0, tzinfo=UTC))


# --- due_target / is_due ---


def test_not_due_before_time_and_due_at_time_in_saved_timezone() -> None:
    schedule = _schedule(time_of_day=time(8, 0), timezone=SHANGHAI)
    before = datetime(2026, 6, 14, 23, 59, tzinfo=UTC)  # 07:59 Shanghai, Jun 15
    at = datetime(2026, 6, 15, 0, 0, tzinfo=UTC)  # 08:00 Shanghai, Jun 15
    assert due_target(schedule, {}, before) is None
    assert not is_due(schedule, {}, before)
    assert due_target(schedule, {}, at) == DueTarget(
        scheduled_date=date(2026, 6, 15),
        scheduled_for=datetime(2026, 6, 15, 0, 0, tzinfo=UTC),
    )
    assert is_due(schedule, {}, at)


def test_disabled_schedule_is_never_due() -> None:
    schedule = _schedule(enabled=False, time_of_day=time(8, 0), timezone=SHANGHAI)
    now = datetime(2026, 6, 15, 1, 0, tzinfo=UTC)
    runs = {date(2026, 6, 15): _run(date(2026, 6, 15), scheduled_for=datetime(2026, 6, 15, 0, 0, tzinfo=UTC))}
    assert due_target(schedule, runs, now) is None
    assert not is_due(schedule, runs, now)
    assert next_due(schedule, runs, now) is None
    assert missed_dates(schedule, {date(2026, 6, 14): _run(date(2026, 6, 14))}, now) == ()


def test_active_from_gates_newly_enabled_schedule() -> None:
    active = datetime(2026, 6, 16, 0, 0, tzinfo=UTC)  # 08:00 Shanghai Jun 16
    schedule = _schedule(time_of_day=time(8, 0), timezone=SHANGHAI, active_from=active)
    # Jun 15 09:00 Shanghai: today's 08:00 already passed but predates active_from.
    now = datetime(2026, 6, 15, 1, 0, tzinfo=UTC)
    assert due_target(schedule, {}, now) is None
    assert not is_due(schedule, {}, now)
    assert next_due(schedule, {}, now) == active
    assert missed_dates(schedule, {}, now) == ()
    # At the activation instant the schedule becomes due.
    assert is_due(schedule, {}, active)
    assert due_target(schedule, {}, active) == DueTarget(date(2026, 6, 16), active)
    assert can_start(schedule, date(2026, 6, 16), active)


@pytest.mark.parametrize("status", ["generated", "quiet", "missed", "generating"])
def test_terminal_or_in_flight_today_never_runs_twice(status: str) -> None:
    schedule = _schedule(time_of_day=time(8, 0), timezone=SHANGHAI)
    today = date(2026, 6, 15)
    runs = {
        today: _run(
            today,
            status=status,
            scheduled_for=datetime(2026, 6, 15, 0, 0, tzinfo=UTC),
        )
    }
    now = datetime(2026, 6, 15, 1, 0, tzinfo=UTC)
    assert due_target(schedule, runs, now) is None
    assert not is_due(schedule, runs, now)
    assert next_due(schedule, runs, now) == datetime(2026, 6, 16, 0, 0, tzinfo=UTC)


def test_pending_run_is_due_only_once_its_time_arrives_and_keeps_stored_scheduled_for() -> None:
    schedule = _schedule(time_of_day=time(18, 0), timezone=SHANGHAI)
    today = date(2026, 6, 15)
    stored = datetime(2026, 6, 15, 0, 0, tzinfo=UTC)
    runs = {today: _run(today, status="pending", scheduled_for=stored)}
    early = datetime(2026, 6, 14, 23, 30, tzinfo=UTC)
    now = datetime(2026, 6, 15, 1, 0, tzinfo=UTC)  # 09:00 Shanghai
    # Even though the schedule now says 18:00, the carried pending row keeps
    # its original scheduled_for and is due now.
    assert due_target(schedule, runs, now) == DueTarget(today, stored)
    assert is_due(schedule, runs, now)
    assert next_due(schedule, runs, now) == stored
    assert due_target(schedule, runs, early) is None
    assert next_due(schedule, runs, early) == stored


def test_pending_run_without_scheduled_for_uses_effective_due_instant() -> None:
    schedule = _schedule(time_of_day=time(8, 0), timezone=SHANGHAI)
    today = date(2026, 6, 15)
    runs = {today: _run(today, status="pending")}
    before = datetime(2026, 6, 14, 23, 59, tzinfo=UTC)
    at = datetime(2026, 6, 15, 0, 0, tzinfo=UTC)
    assert due_target(schedule, runs, before) is None
    assert due_target(schedule, runs, at) == DueTarget(today, at)


def test_pending_run_with_future_scheduled_for_is_not_due_yet() -> None:
    schedule = _schedule(time_of_day=time(8, 0), timezone=SHANGHAI)
    today = date(2026, 6, 15)
    future = datetime(2026, 6, 15, 5, 0, tzinfo=UTC)
    runs = {today: _run(today, status="pending", scheduled_for=future)}
    now = datetime(2026, 6, 15, 1, 0, tzinfo=UTC)
    assert due_target(schedule, runs, now) is None
    assert next_due(schedule, runs, now) == future


@pytest.mark.parametrize("attempts", [0, 1])
def test_failed_run_with_attempts_left_is_due_for_retry(attempts: int) -> None:
    schedule = _schedule(time_of_day=time(8, 0), timezone=SHANGHAI)
    today = date(2026, 6, 15)
    stored = datetime(2026, 6, 15, 0, 0, tzinfo=UTC)
    runs = {
        today: _run(
            today,
            status="failed",
            generation_attempts=attempts,
            scheduled_for=stored,
        )
    }
    now = datetime(2026, 6, 15, 1, 0, tzinfo=UTC)
    assert due_target(schedule, runs, now) == DueTarget(today, stored)
    assert is_due(schedule, runs, now)
    assert can_start(schedule, today, now)


def test_failed_run_without_stored_time_uses_effective_due_instant() -> None:
    schedule = _schedule(time_of_day=time(8, 0), timezone=SHANGHAI)
    today = date(2026, 6, 15)
    runs = {today: _run(today, status="failed", generation_attempts=1)}
    now = datetime(2026, 6, 15, 1, 0, tzinfo=UTC)
    assert due_target(schedule, runs, now) == DueTarget(
        today, datetime(2026, 6, 15, 0, 0, tzinfo=UTC)
    )


def test_failed_run_with_two_attempts_is_exhausted_for_the_date() -> None:
    schedule = _schedule(time_of_day=time(8, 0), timezone=SHANGHAI)
    today = date(2026, 6, 15)
    runs = {
        today: _run(today, status="failed", generation_attempts=2)
    }
    now = datetime(2026, 6, 15, 1, 0, tzinfo=UTC)
    assert due_target(schedule, runs, now) is None
    assert not is_due(schedule, runs, now)
    assert next_due(schedule, runs, now) == datetime(2026, 6, 16, 0, 0, tzinfo=UTC)


# --- next_due ---


def test_next_due_returns_today_or_tomorrow_based_on_time() -> None:
    schedule = _schedule(time_of_day=time(8, 0), timezone=SHANGHAI)
    before = datetime(2026, 6, 14, 23, 0, tzinfo=UTC)  # 07:00 Shanghai Jun 15
    assert next_due(schedule, {}, before) == datetime(2026, 6, 15, 0, 0, tzinfo=UTC)
    # Once today's digest exists, next due is tomorrow at the same local time.
    today = date(2026, 6, 15)
    runs = {
        today: _run(
            today,
            status="generated",
            scheduled_for=datetime(2026, 6, 15, 0, 0, tzinfo=UTC),
        )
    }
    assert next_due(schedule, runs, datetime(2026, 6, 15, 1, 0, tzinfo=UTC)) == datetime(
        2026, 6, 16, 0, 0, tzinfo=UTC
    )


def test_next_due_reports_owed_instant_after_due_time_not_tomorrow() -> None:
    schedule = _schedule(time_of_day=time(8, 0), timezone=SHANGHAI)
    now = datetime(2026, 6, 15, 1, 0, tzinfo=UTC)  # 09:00 Shanghai, unpaid today
    assert next_due(schedule, {}, now) == datetime(2026, 6, 15, 0, 0, tzinfo=UTC)


def test_next_due_skips_dates_with_completed_runs() -> None:
    schedule = _schedule(time_of_day=time(8, 0), timezone=SHANGHAI)
    now = datetime(2026, 6, 15, 1, 0, tzinfo=UTC)  # 09:00 Shanghai Jun 15
    runs = {
        date(2026, 6, 15): _run(
            date(2026, 6, 15),
            status="generated",
            scheduled_for=datetime(2026, 6, 15, 0, 0, tzinfo=UTC),
        ),
        date(2026, 6, 16): _run(
            date(2026, 6, 16),
            status="quiet",
            scheduled_for=datetime(2026, 6, 16, 0, 0, tzinfo=UTC),
        ),
    }
    assert next_due(schedule, runs, now) == datetime(2026, 6, 17, 0, 0, tzinfo=UTC)


def test_next_due_respects_dst_transitions() -> None:
    schedule = _schedule(time_of_day=time(2, 30), timezone=NEW_YORK)
    # Evening of 2026-03-07 in New York with that date already finished;
    # next due skips into the gap at the first valid instant after it.
    now = datetime(2026, 3, 8, 3, 0, tzinfo=UTC)  # 22:00 EST Mar 7
    runs_mar7 = {date(2026, 3, 7): _run(date(2026, 3, 7), status="generated")}
    assert next_due(schedule, runs_mar7, now) == datetime(2026, 3, 8, 7, 0, tzinfo=UTC)
    # Without that completed run, Mar 7's 02:30 is still owed before midnight.
    assert next_due(schedule, {}, now) == datetime(2026, 3, 7, 7, 30, tzinfo=UTC)
    # After fall-back day's digest is spent, the next day is EST (UTC-5) 02:30.
    nov1 = date(2026, 11, 1)
    runs = {
        nov1: _run(
            nov1,
            status="generated",
            scheduled_for=datetime(2026, 11, 1, 7, 30, tzinfo=UTC),
        )
    }
    after = datetime(2026, 11, 1, 6, 30, tzinfo=UTC)  # second 01:30 local
    assert next_due(schedule, runs, after) == datetime(2026, 11, 2, 7, 30, tzinfo=UTC)


# --- DST due behaviour ---


def test_spring_forward_gap_becomes_due_at_first_valid_instant_after_gap() -> None:
    schedule = _schedule(time_of_day=time(2, 30), timezone=NEW_YORK)
    day = date(2026, 3, 8)
    just_before = datetime(2026, 3, 8, 6, 59, tzinfo=UTC)  # 01:59 EST
    at_gap_end = datetime(2026, 3, 8, 7, 0, tzinfo=UTC)  # 03:00 EDT
    assert not is_due(schedule, {}, just_before)
    assert next_due(schedule, {}, just_before) == at_gap_end
    assert is_due(schedule, {}, at_gap_end)
    assert due_target(schedule, {}, at_gap_end) == DueTarget(day, at_gap_end)
    assert can_start(schedule, day, at_gap_end)


def test_fall_back_repeat_uses_first_occurrence_and_never_runs_twice() -> None:
    schedule = _schedule(time_of_day=time(1, 30), timezone=NEW_YORK)
    day = date(2026, 11, 1)
    first = datetime(2026, 11, 1, 5, 30, tzinfo=UTC)  # 01:30 EDT
    second = datetime(2026, 11, 1, 6, 30, tzinfo=UTC)  # 01:30 EST
    assert not is_due(schedule, {}, first - timedelta(minutes=1))
    assert is_due(schedule, {}, first)
    assert is_due(schedule, {}, second)
    assert due_target(schedule, {}, second) == DueTarget(day, first)
    assert can_start(schedule, day, second)
    runs = {day: _run(day, status="generated", scheduled_for=first)}
    assert not is_due(schedule, runs, second)
    assert not is_due(schedule, runs, first)
    assert next_due(schedule, runs, second) == datetime(2026, 11, 2, 6, 30, tzinfo=UTC)


# --- midnight / missed ---


def test_date_with_no_check_before_midnight_becomes_missed() -> None:
    active = datetime(2026, 6, 15, 0, 0, tzinfo=UTC)  # 08:00 Shanghai Jun 15
    schedule = _schedule(time_of_day=time(8, 0), timezone=SHANGHAI, active_from=active)
    # 08:00:01 Shanghai on Jun 16: Jun 15 was never checked.
    now = datetime(2026, 6, 16, 0, 0, 1, tzinfo=UTC)
    assert missed_dates(schedule, {}, now) == (date(2026, 6, 15),)
    assert not can_start(schedule, date(2026, 6, 15), now)
    assert can_start(schedule, date(2026, 6, 16), now)
    assert due_target(schedule, {}, now) == DueTarget(date(2026, 6, 16), now.replace(second=0))


def test_past_midnight_pending_and_retryable_failed_dates_are_missed_not_due() -> None:
    active = datetime(2026, 6, 10, 0, 0, tzinfo=UTC)
    schedule = _schedule(time_of_day=time(8, 0), timezone=SHANGHAI, active_from=active)
    runs = {
        date(2026, 6, 10): _run(date(2026, 6, 10), status="quiet"),
        date(2026, 6, 11): _run(date(2026, 6, 11), status="missed"),
        date(2026, 6, 12): _run(date(2026, 6, 12), status="generated"),
        date(2026, 6, 13): _run(date(2026, 6, 13), status="failed", generation_attempts=2),
        date(2026, 6, 14): _run(date(2026, 6, 14), status="failed", generation_attempts=1),
        date(2026, 6, 15): _run(date(2026, 6, 15), status="pending"),
        date(2026, 6, 16): _run(date(2026, 6, 16), status="pending"),
    }
    now = datetime(2026, 6, 17, 1, 0, tzinfo=UTC)  # 09:00 Shanghai Jun 17
    assert missed_dates(schedule, runs, now) == (
        date(2026, 6, 14),
        date(2026, 6, 15),
        date(2026, 6, 16),
    )
    # Yesterday's pending row is not due today; today's own obligation is.
    assert due_target(schedule, runs, now) == DueTarget(
        date(2026, 6, 17), datetime(2026, 6, 17, 0, 0, tzinfo=UTC)
    )
    assert not can_start(schedule, date(2026, 6, 16), now)


def test_missed_dates_between_active_from_and_today_without_rows() -> None:
    active = datetime(2026, 6, 16, 0, 0, tzinfo=UTC)  # 08:00 Shanghai Jun 16
    schedule = _schedule(time_of_day=time(8, 0), timezone=SHANGHAI, active_from=active)
    now = datetime(2026, 6, 18, 1, 0, tzinfo=UTC)  # 09:00 Shanghai Jun 18
    assert missed_dates(schedule, {}, now) == (date(2026, 6, 16), date(2026, 6, 17))


def test_carried_activation_instant_never_backfills_dates_before_its_own() -> None:
    # Owed for 2026-03-10 at 00:30 UTC, which is still 2026-03-09 17:30 in LA.
    active = datetime(2026, 3, 10, 0, 30, tzinfo=UTC)
    schedule = _schedule(time_of_day=time(20, 0), timezone=LA, active_from=active)
    day = date(2026, 3, 10)
    pending = {day: _run(day, scheduled_for=active)}

    assert missed_dates(schedule, pending, datetime(2026, 3, 10, 10, 0, tzinfo=UTC)) == ()
    # Never checked: the carried date itself is missed the next day.
    assert missed_dates(
        schedule, pending, datetime(2026, 3, 11, 10, 0, tzinfo=UTC)
    ) == (day,)
    ran = {day: _run(day, status="generated", scheduled_for=active)}
    assert missed_dates(schedule, ran, datetime(2026, 3, 12, 10, 0, tzinfo=UTC)) == (
        date(2026, 3, 11),
    )


def test_missed_dates_without_active_from_reports_only_existing_owed_rows() -> None:
    schedule = _schedule(time_of_day=time(8, 0), timezone=SHANGHAI)
    runs = {date(2026, 6, 14): _run(date(2026, 6, 14), status="pending")}
    now = datetime(2026, 6, 17, 1, 0, tzinfo=UTC)
    assert missed_dates(schedule, runs, now) == (date(2026, 6, 14),)


def test_missed_dates_ignores_stale_generating_rows() -> None:
    schedule = _schedule(time_of_day=time(8, 0), timezone=SHANGHAI)
    runs = {date(2026, 6, 14): _run(date(2026, 6, 14), status="generating")}
    now = datetime(2026, 6, 17, 1, 0, tzinfo=UTC)
    assert missed_dates(schedule, runs, now) == ()


def test_missed_run_rows_returns_only_the_rows_that_change() -> None:
    from ai_news_agent.scheduling.timing import missed_run_rows

    active = datetime(2026, 6, 14, 0, 0, tzinfo=UTC)  # 08:00 Shanghai Jun 14
    schedule = _schedule(time_of_day=time(8, 0), timezone=SHANGHAI, active_from=active)
    failed = _run(
        date(2026, 6, 15), status="failed", generation_attempts=1, reason="timeout"
    )
    runs = {
        date(2026, 6, 15): failed,
        date(2026, 6, 16): _run(date(2026, 6, 16), status="generating"),
    }
    now = datetime(2026, 6, 17, 1, 0, tzinfo=UTC)  # 09:00 Shanghai Jun 17

    assert missed_run_rows(schedule, runs, now) == {
        date(2026, 6, 14): _run(
            date(2026, 6, 14), status="missed", scheduled_for=active
        ),
        date(2026, 6, 15): failed.model_copy(update={"status": "missed"}),
    }


# --- apply_schedule_edit ---


def test_enabling_schedule_before_time_activates_at_todays_time() -> None:
    new = _schedule(time_of_day=time(8, 0), timezone=SHANGHAI)
    now = datetime(2026, 6, 14, 23, 0, tzinfo=UTC)  # 07:00 Shanghai Jun 15
    result = apply_schedule_edit(None, new, {}, now)
    assert result == ScheduleEditResult(
        active_from=datetime(2026, 6, 15, 0, 0, tzinfo=UTC),
        owed_date=None,
        owed_scheduled_for=None,
    )
    enabled = _with_active(new, result.active_from)
    assert not is_due(enabled, {}, now)
    assert next_due(enabled, {}, now) == result.active_from
    assert is_due(enabled, {}, result.active_from)


def test_enabling_schedule_after_time_never_makes_past_time_due() -> None:
    new = _schedule(time_of_day=time(8, 0), timezone=SHANGHAI)
    now = datetime(2026, 6, 15, 1, 0, tzinfo=UTC)  # 09:00 Shanghai Jun 15
    result = apply_schedule_edit(None, new, {}, now)
    assert result.active_from == datetime(2026, 6, 16, 0, 0, tzinfo=UTC)
    assert result.owed_date is None
    assert result.owed_scheduled_for is None
    enabled = _with_active(new, result.active_from)
    assert not is_due(enabled, {}, now)
    assert due_target(enabled, {}, now) is None
    assert next_due(enabled, {}, now) == datetime(2026, 6, 16, 0, 0, tzinfo=UTC)
    assert is_due(enabled, {}, datetime(2026, 6, 16, 0, 0, tzinfo=UTC))


def test_enabling_schedule_that_was_disabled_behaves_like_new_enable() -> None:
    old = _schedule(enabled=False, time_of_day=time(8, 0), timezone=SHANGHAI)
    new = _schedule(enabled=True, time_of_day=time(8, 0), timezone=SHANGHAI)
    now = datetime(2026, 6, 15, 1, 0, tzinfo=UTC)
    result = apply_schedule_edit(old, new, {}, now)
    assert result == ScheduleEditResult(
        active_from=datetime(2026, 6, 16, 0, 0, tzinfo=UTC),
        owed_date=None,
        owed_scheduled_for=None,
    )


def test_enabling_uses_new_timezone_date_and_skips_completed_dates() -> None:
    new = _schedule(time_of_day=time(8, 0), timezone=NEW_YORK)
    # 2026-06-15 02:00 UTC is 22:00 EDT on Jun 14: New York's Jun 14 08:00 is long past.
    now = datetime(2026, 6, 15, 2, 0, tzinfo=UTC)
    result = apply_schedule_edit(None, new, {}, now)
    assert result.active_from == datetime(2026, 6, 15, 12, 0, tzinfo=UTC)
    assert result.owed_date is None
    # If the next candidate date already has a completed digest, skip it.
    runs = {date(2026, 6, 15): _run(date(2026, 6, 15), status="generated")}
    skipped = apply_schedule_edit(None, new, runs, now)
    assert skipped.active_from == datetime(2026, 6, 16, 12, 0, tzinfo=UTC)
    assert skipped.owed_date is None


def test_same_time_and_timezone_preserves_active_from_and_owed_date() -> None:
    active = datetime(2026, 6, 15, 0, 0, tzinfo=UTC)
    old = _schedule(
        time_of_day=time(8, 0),
        timezone=SHANGHAI,
        active_from=active,
        topic="old",
    )
    new = old.model_copy(update={"topic": "new"})
    now = datetime(2026, 6, 15, 1, 0, tzinfo=UTC)  # 09:00 Shanghai, owed today
    result = apply_schedule_edit(old, new, {}, now)
    assert result == ScheduleEditResult(
        active_from=active,
        owed_date=date(2026, 6, 15),
        owed_scheduled_for=datetime(2026, 6, 15, 0, 0, tzinfo=UTC),
    )


def test_same_time_and_timezone_when_not_owed_clears_owed_fields() -> None:
    active = datetime(2026, 6, 15, 0, 0, tzinfo=UTC)
    old = _schedule(time_of_day=time(8, 0), timezone=SHANGHAI, active_from=active)
    new = old.model_copy(update={"topic": "new"})
    today = date(2026, 6, 15)
    runs = {today: _run(today, status="generated", scheduled_for=active)}
    now = datetime(2026, 6, 15, 1, 0, tzinfo=UTC)
    result = apply_schedule_edit(old, new, runs, now)
    assert result == ScheduleEditResult(
        active_from=active,
        owed_date=None,
        owed_scheduled_for=None,
    )


def test_same_time_and_timezone_preserves_none_active_from() -> None:
    old = _schedule(time_of_day=time(8, 0), timezone=SHANGHAI)
    new = old.model_copy(update={"topic": "new"})
    before = datetime(2026, 6, 14, 23, 0, tzinfo=UTC)
    result = apply_schedule_edit(old, new, {}, before)
    assert result == ScheduleEditResult(
        active_from=None, owed_date=None, owed_scheduled_for=None
    )


def test_same_time_and_timezone_keeps_owed_retryable_failed_date() -> None:
    active = datetime(2026, 6, 15, 0, 0, tzinfo=UTC)
    old = _schedule(time_of_day=time(8, 0), timezone=SHANGHAI, active_from=active)
    new = old.model_copy(update={"topic": "new"})
    today = date(2026, 6, 15)
    stored = datetime(2026, 6, 15, 0, 0, tzinfo=UTC)
    runs = {today: _run(today, status="failed", generation_attempts=1, scheduled_for=stored)}
    now = datetime(2026, 6, 15, 1, 0, tzinfo=UTC)
    result = apply_schedule_edit(old, new, runs, now)
    assert result == ScheduleEditResult(active, today, stored)


def test_time_change_when_not_owed_chooses_next_future_time() -> None:
    old = _schedule(time_of_day=time(8, 0), timezone=SHANGHAI)
    now = datetime(2026, 6, 14, 23, 0, tzinfo=UTC)  # 07:00 Shanghai Jun 15
    # New 06:00 already passed today in Shanghai -> activate tomorrow 06:00 = 22:00 UTC.
    earlier = old.model_copy(update={"time_of_day": time(6, 0)})
    result = apply_schedule_edit(old, earlier, {}, now)
    assert result == ScheduleEditResult(
        active_from=datetime(2026, 6, 15, 22, 0, tzinfo=UTC),
        owed_date=None,
        owed_scheduled_for=None,
    )
    assert not is_due(_with_active(earlier, result.active_from), {}, now)
    assert next_due(_with_active(earlier, result.active_from), {}, now) == result.active_from


def test_time_change_when_not_owed_skips_completed_today() -> None:
    old = _schedule(time_of_day=time(8, 0), timezone=SHANGHAI)
    today = date(2026, 6, 15)
    runs = {today: _run(today, status="generated")}
    now = datetime(2026, 6, 15, 1, 0, tzinfo=UTC)  # 09:00 Shanghai, today's done
    later = old.model_copy(update={"time_of_day": time(10, 0)})
    result = apply_schedule_edit(old, later, runs, now)
    # Today already has a completed digest, so it is skipped and activation is
    # tomorrow at the new 10:00 (Jun 16 02:00 UTC).
    assert result == ScheduleEditResult(
        active_from=datetime(2026, 6, 16, 2, 0, tzinfo=UTC),
        owed_date=None,
        owed_scheduled_for=None,
    )
    edited = _with_active(later, result.active_from)
    assert not is_due(edited, runs, now)
    assert next_due(edited, runs, now) == datetime(2026, 6, 16, 2, 0, tzinfo=UTC)


def test_time_change_to_later_while_owed_keeps_todays_owed_digest_only() -> None:
    old = _schedule(time_of_day=time(8, 0), timezone=SHANGHAI)
    now = datetime(2026, 6, 15, 1, 0, tzinfo=UTC)  # 09:00 Shanghai, owed
    later = old.model_copy(update={"time_of_day": time(18, 0)})
    result = apply_schedule_edit(old, later, {}, now)
    # The activation floor is the owed digest's own instant so a materialized
    # pending or failed(1) row still satisfies it and stays immediately due.
    assert result == ScheduleEditResult(
        active_from=datetime(2026, 6, 15, 0, 0, tzinfo=UTC),  # owed digest instant
        owed_date=date(2026, 6, 15),
        owed_scheduled_for=datetime(2026, 6, 15, 0, 0, tzinfo=UTC),
    )
    edited = _with_active(later, result.active_from)
    # With no row materialized yet, the next slot is today's new 18:00.
    assert due_target(edited, {}, now) is None
    assert next_due(edited, {}, now) == datetime(2026, 6, 15, 10, 0, tzinfo=UTC)
    # The caller records the owed date as a pending row carrying the old instant.
    owed_row = _run(
        result.owed_date,
        status="pending",
        scheduled_for=result.owed_scheduled_for,
    )
    runs = {result.owed_date: owed_row}
    assert due_target(edited, runs, now) == DueTarget(
        date(2026, 6, 15), datetime(2026, 6, 15, 0, 0, tzinfo=UTC)
    )
    assert is_due(edited, runs, now)
    assert next_due(edited, runs, now) == datetime(2026, 6, 15, 0, 0, tzinfo=UTC)
    # Once that digest completes, today is blocked and the next digest is
    # tomorrow at the new 18:00, not today's later 18:00 slot.
    at_new_time = datetime(2026, 6, 15, 10, 0, tzinfo=UTC)
    for status, attempts in (("generated", 0), ("quiet", 0), ("failed", 2)):
        done = {
            result.owed_date: _run(
                result.owed_date,
                status=status,
                generation_attempts=attempts,
                scheduled_for=result.owed_scheduled_for,
            )
        }
        assert not is_due(edited, done, at_new_time)
        assert next_due(edited, done, at_new_time) == datetime(
            2026, 6, 16, 10, 0, tzinfo=UTC
        )


def test_time_change_to_earlier_while_owed_keeps_todays_owed_digest() -> None:
    old = _schedule(time_of_day=time(8, 0), timezone=SHANGHAI)
    now = datetime(2026, 6, 15, 1, 0, tzinfo=UTC)  # 09:00 Shanghai, owed
    earlier = old.model_copy(update={"time_of_day": time(7, 0)})
    result = apply_schedule_edit(old, earlier, {}, now)
    assert result == ScheduleEditResult(
        active_from=datetime(2026, 6, 15, 0, 0, tzinfo=UTC),  # owed digest instant
        owed_date=date(2026, 6, 15),
        owed_scheduled_for=datetime(2026, 6, 15, 0, 0, tzinfo=UTC),
    )


def test_timezone_change_when_owed_same_new_local_date_carries_owed_date() -> None:
    old = _schedule(time_of_day=time(8, 0), timezone=SHANGHAI)
    now = datetime(2026, 6, 15, 1, 0, tzinfo=UTC)  # Shanghai 09:00, Tokyo 10:00 Jun 15
    new = old.model_copy(update={"timezone": TOKYO})
    result = apply_schedule_edit(old, new, {}, now)
    assert result == ScheduleEditResult(
        active_from=datetime(2026, 6, 15, 0, 0, tzinfo=UTC),  # owed digest instant
        owed_date=date(2026, 6, 15),
        owed_scheduled_for=datetime(2026, 6, 15, 0, 0, tzinfo=UTC),
    )
    edited = _with_active(new, result.active_from)
    owed_row = _run(
        result.owed_date,
        status="pending",
        scheduled_for=result.owed_scheduled_for,
    )
    assert due_target(edited, {result.owed_date: owed_row}, now) == DueTarget(
        date(2026, 6, 15), datetime(2026, 6, 15, 0, 0, tzinfo=UTC)
    )
    # Once completed, today's Tokyo 08:00 slot is blocked; next is Jun 16 08:00 JST.
    done = {
        result.owed_date: _run(
            result.owed_date,
            status="generated",
            scheduled_for=result.owed_scheduled_for,
        )
    }
    assert not is_due(edited, done, now)
    assert next_due(edited, done, now) == datetime(2026, 6, 15, 23, 0, tzinfo=UTC)


def test_timezone_change_when_owed_crosses_midnight_does_not_run_retroactively() -> None:
    old = _schedule(time_of_day=time(20, 0), timezone=LA)
    # 2026-06-15 03:05 UTC = Jun 14 20:05 PDT (owed Jun 14) = Jun 15 12:05 JST.
    now = datetime(2026, 6, 15, 3, 5, tzinfo=UTC)
    new = old.model_copy(update={"timezone": TOKYO})
    result = apply_schedule_edit(old, new, {}, now)
    assert result == ScheduleEditResult(
        active_from=datetime(2026, 6, 15, 11, 0, tzinfo=UTC),  # Jun 15 20:00 JST
        owed_date=None,
        owed_scheduled_for=None,
    )
    edited = _with_active(new, result.active_from)
    assert not is_due(edited, {}, now)
    assert next_due(edited, {}, now) == datetime(2026, 6, 15, 11, 0, tzinfo=UTC)


def test_timezone_change_when_not_owed_uses_new_zone_future_time() -> None:
    old = _schedule(time_of_day=time(8, 0), timezone=NEW_YORK)
    # 2026-06-15 11:00 UTC = 07:00 EDT, before the old 08:00 -> nothing owed.
    now = datetime(2026, 6, 15, 11, 0, tzinfo=UTC)
    to_shanghai = old.model_copy(update={"timezone": SHANGHAI})
    result = apply_schedule_edit(old, to_shanghai, {}, now)
    # Shanghai is already Jun 15 19:00; its 08:00 passed, so tomorrow 08:00.
    assert result == ScheduleEditResult(
        active_from=datetime(2026, 6, 16, 0, 0, tzinfo=UTC),
        owed_date=None,
        owed_scheduled_for=None,
    )
    to_kolkata = old.model_copy(update={"timezone": KOLKATA, "time_of_day": time(20, 0)})
    future = apply_schedule_edit(old, to_kolkata, {}, now)
    # Kolkata is Jun 15 16:30; 20:00 IST today is 14:30 UTC, still in the future.
    assert future == ScheduleEditResult(
        active_from=datetime(2026, 6, 15, 14, 30, tzinfo=UTC),
        owed_date=None,
        owed_scheduled_for=None,
    )
    assert not is_due(_with_active(to_kolkata, future.active_from), {}, now)
    assert next_due(_with_active(to_kolkata, future.active_from), {}, now) == (
        datetime(2026, 6, 15, 14, 30, tzinfo=UTC)
    )


def test_timezone_change_when_today_already_completed_skips_today() -> None:
    old = _schedule(time_of_day=time(8, 0), timezone=NEW_YORK)
    today_ny = date(2026, 6, 15)
    runs = {today_ny: _run(today_ny, status="generated")}
    now = datetime(2026, 6, 15, 13, 0, tzinfo=UTC)  # 09:00 EDT, today done
    new = old.model_copy(update={"timezone": TOKYO})
    result = apply_schedule_edit(old, new, runs, now)
    # Tokyo is Jun 15 22:00; 08:00 passed, next is Jun 16 08:00 JST = 23:00 UTC.
    assert result == ScheduleEditResult(
        active_from=datetime(2026, 6, 15, 23, 0, tzinfo=UTC),
        owed_date=None,
        owed_scheduled_for=None,
    )


def test_disabling_stops_owed_work() -> None:
    old = _schedule(time_of_day=time(8, 0), timezone=SHANGHAI)
    now = datetime(2026, 6, 15, 1, 0, tzinfo=UTC)  # 09:00 Shanghai, owed today
    today = date(2026, 6, 15)
    runs = {today: _run(today, status="pending", scheduled_for=datetime(2026, 6, 15, 0, 0, tzinfo=UTC))}
    disabled = old.model_copy(update={"enabled": False})
    result = apply_schedule_edit(old, disabled, runs, now)
    assert result == ScheduleEditResult(
        active_from=None, owed_date=None, owed_scheduled_for=None
    )
    assert due_target(disabled, runs, now) is None
    assert not is_due(disabled, runs, now)
    assert next_due(disabled, runs, now) is None
    assert not can_start(disabled, today, now)


@pytest.mark.parametrize(
    "status,attempts",
    [("failed", 1), ("pending", 0)],
    ids=["failed_retry", "pending"],
)
def test_reenabling_same_time_after_disable_does_not_revive_superseded_obligation(
    status: str, attempts: int
) -> None:
    old = _schedule(time_of_day=time(8, 0), timezone=SHANGHAI)
    today = date(2026, 6, 15)
    stored = datetime(2026, 6, 15, 0, 0, tzinfo=UTC)  # 08:00 Shanghai
    runs = {
        today: _run(
            today,
            status=status,
            generation_attempts=attempts,
            scheduled_for=stored,
        )
    }
    now = datetime(2026, 6, 15, 5, 0, tzinfo=UTC)  # 13:00 Shanghai
    disabled = old.model_copy(update={"enabled": False, "active_from": None})
    disable_result = apply_schedule_edit(old, disabled, runs, now)
    assert disable_result == ScheduleEditResult(
        active_from=None, owed_date=None, owed_scheduled_for=None
    )
    reenabled = old.model_copy(update={"enabled": True, "active_from": None})
    result = apply_schedule_edit(disabled, reenabled, runs, now)
    assert result == ScheduleEditResult(
        active_from=datetime(2026, 6, 16, 0, 0, tzinfo=UTC),  # Jun 16 08:00 Shanghai
        owed_date=None,
        owed_scheduled_for=None,
    )
    enabled = _with_active(reenabled, result.active_from)
    # Disabling cancelled the pre-activation obligation; re-enabling after 08:00
    # must not make it due now.
    assert due_target(enabled, runs, now) is None
    assert not is_due(enabled, runs, now)
    assert next_due(enabled, runs, now) == datetime(2026, 6, 16, 0, 0, tzinfo=UTC)
    # Next day the cancelled obligation is not reported as missed.
    next_day = datetime(2026, 6, 16, 0, 5, tzinfo=UTC)  # 08:05 Shanghai Jun 16
    assert missed_dates(enabled, runs, next_day) == ()
    assert due_target(enabled, runs, next_day) == DueTarget(
        date(2026, 6, 16), datetime(2026, 6, 16, 0, 0, tzinfo=UTC)
    )


def test_reenabling_at_later_time_after_disable_ignores_superseded_retry() -> None:
    old = _schedule(time_of_day=time(8, 0), timezone=SHANGHAI)
    today = date(2026, 6, 15)
    stored = datetime(2026, 6, 15, 0, 0, tzinfo=UTC)  # 08:00 Shanghai
    runs = {
        today: _run(
            today,
            status="failed",
            generation_attempts=1,
            scheduled_for=stored,
        )
    }
    now = datetime(2026, 6, 15, 5, 0, tzinfo=UTC)  # 13:00 Shanghai
    disabled = old.model_copy(update={"enabled": False, "active_from": None})
    reenabled = _schedule(time_of_day=time(18, 0), timezone=SHANGHAI)
    result = apply_schedule_edit(disabled, reenabled, runs, now)
    assert result == ScheduleEditResult(
        active_from=datetime(2026, 6, 15, 10, 0, tzinfo=UTC),  # today 18:00 Shanghai
        owed_date=None,
        owed_scheduled_for=None,
    )
    edited = _with_active(reenabled, result.active_from)
    at_1305 = datetime(2026, 6, 15, 5, 5, tzinfo=UTC)
    assert not is_due(edited, runs, at_1305)
    assert due_target(edited, runs, at_1305) is None
    assert next_due(edited, runs, at_1305) == datetime(2026, 6, 15, 10, 0, tzinfo=UTC)
    at_1800 = datetime(2026, 6, 15, 10, 0, tzinfo=UTC)
    assert is_due(edited, runs, at_1800)
    assert due_target(edited, runs, at_1800) == DueTarget(today, at_1800)
    assert next_due(edited, runs, at_1800) == at_1800


@pytest.mark.parametrize(
    "status,attempts",
    [("failed", 1), ("pending", 0)],
    ids=["failed_retry", "pending"],
)
def test_reenabling_at_later_time_reports_superseded_date_as_missed_after_midnight(
    status: str, attempts: int
) -> None:
    old = _schedule(time_of_day=time(8, 0), timezone=SHANGHAI)
    today = date(2026, 6, 15)
    stored = datetime(2026, 6, 15, 0, 0, tzinfo=UTC)  # 08:00 Shanghai
    runs = {
        today: _run(
            today,
            status=status,
            generation_attempts=attempts,
            scheduled_for=stored,
        )
    }
    now = datetime(2026, 6, 15, 5, 0, tzinfo=UTC)  # 13:00 Shanghai
    disabled = old.model_copy(update={"enabled": False, "active_from": None})
    reenabled = _schedule(time_of_day=time(18, 0), timezone=SHANGHAI)
    result = apply_schedule_edit(disabled, reenabled, runs, now)
    active_from = datetime(2026, 6, 15, 10, 0, tzinfo=UTC)  # today 18:00 Shanghai
    assert result == ScheduleEditResult(
        active_from=active_from,
        owed_date=None,
        owed_scheduled_for=None,
    )
    edited = _with_active(reenabled, result.active_from)
    # The PC slept past midnight with no check at or after 18:00: the superseded
    # 08:00 row must not hide Jun 15's replacement 18:00 slot from missed_dates.
    next_day = datetime(2026, 6, 16, 1, 0, tzinfo=UTC)  # 09:00 Shanghai Jun 16
    assert missed_dates(edited, runs, next_day) == (date(2026, 6, 15),)


def test_reenabling_at_earlier_time_does_not_report_cancelled_date_as_missed() -> None:
    old = _schedule(time_of_day=time(8, 0), timezone=SHANGHAI)
    today = date(2026, 6, 15)
    stored = datetime(2026, 6, 15, 0, 0, tzinfo=UTC)  # 08:00 Shanghai
    runs = {
        today: _run(
            today,
            status="failed",
            generation_attempts=1,
            scheduled_for=stored,
        )
    }
    now = datetime(2026, 6, 15, 5, 0, tzinfo=UTC)  # 13:00 Shanghai
    disabled = old.model_copy(update={"enabled": False, "active_from": None})
    reenabled = _schedule(time_of_day=time(8, 0), timezone=SHANGHAI)
    result = apply_schedule_edit(disabled, reenabled, runs, now)
    assert result == ScheduleEditResult(
        active_from=datetime(2026, 6, 16, 0, 0, tzinfo=UTC),  # Jun 16 08:00 Shanghai
        owed_date=None,
        owed_scheduled_for=None,
    )
    edited = _with_active(reenabled, result.active_from)
    next_day = datetime(2026, 6, 16, 0, 5, tzinfo=UTC)  # 08:05 Shanghai Jun 16
    assert missed_dates(edited, runs, next_day) == ()


@pytest.mark.parametrize(
    "status,attempts",
    [("generated", 0), ("quiet", 0), ("failed", 2)],
    ids=["generated", "quiet", "failed_two_attempts"],
)
def test_time_change_while_failed_retry_owed_stays_due_and_blocks_new_slot(
    status: str, attempts: int
) -> None:
    old = _schedule(time_of_day=time(8, 0), timezone=SHANGHAI)
    today = date(2026, 6, 15)
    stored = datetime(2026, 6, 15, 0, 0, tzinfo=UTC)  # 08:00 Shanghai
    runs = {
        today: _run(
            today,
            status="failed",
            generation_attempts=1,
            scheduled_for=stored,
        )
    }
    now = datetime(2026, 6, 15, 1, 0, tzinfo=UTC)  # 09:00 Shanghai
    later = old.model_copy(update={"time_of_day": time(18, 0)})
    result = apply_schedule_edit(old, later, runs, now)
    assert result == ScheduleEditResult(
        active_from=stored,
        owed_date=today,
        owed_scheduled_for=stored,
    )
    edited = _with_active(later, result.active_from)
    at_0905 = datetime(2026, 6, 15, 1, 5, tzinfo=UTC)
    assert due_target(edited, runs, at_0905) == DueTarget(today, stored)
    assert is_due(edited, runs, at_0905)
    assert next_due(edited, runs, at_0905) == stored
    # Once the carried obligation completes, today is spent and its later
    # 18:00 slot must not run a second digest.
    done = {
        today: _run(
            today,
            status=status,
            generation_attempts=attempts,
            scheduled_for=stored,
        )
    }
    at_1800 = datetime(2026, 6, 15, 10, 0, tzinfo=UTC)
    assert not is_due(edited, done, at_1800)
    assert next_due(edited, done, at_1800) == datetime(2026, 6, 16, 10, 0, tzinfo=UTC)


# --- timezone independence ---


def test_saved_timezone_not_process_timezone_drives_due_time() -> None:
    now = datetime(2026, 6, 15, 1, 0, tzinfo=UTC)
    shanghai = _schedule(time_of_day=time(8, 0), timezone=SHANGHAI)
    los_angeles = _schedule(time_of_day=time(8, 0), timezone=LA)
    # In Shanghai it is Jun 15 09:00, so today's 08:00 is due.
    assert is_due(shanghai, {}, now)
    # In Los Angeles it is Jun 14 18:00, so the next due is Jun 14 08:00 PDT
    # (15:00 UTC) which is already past; today's target is Jun 14 itself.
    assert due_target(los_angeles, {}, now) == DueTarget(
        date(2026, 6, 14), datetime(2026, 6, 14, 15, 0, tzinfo=UTC)
    )
    assert next_due(los_angeles, {}, now) == datetime(2026, 6, 14, 15, 0, tzinfo=UTC)


def test_saved_timezone_wins_over_process_timezone_in_subprocess() -> None:
    script = "\n".join(
        [
            "from datetime import UTC, datetime, time",
            "from zoneinfo import ZoneInfo",
            "from ai_news_agent.scheduling import (",
            "    DigestSchedule,",
            "    can_start,",
            "    effective_due_instant,",
            "    is_due,",
            "    next_due,",
            ")",
            "schedule = DigestSchedule(",
            "    enabled=True, time_of_day=time(8, 0), timezone='Asia/Shanghai'",
            ")",
            "day = __import__('datetime').date(2026, 6, 15)",
            "now = datetime(2026, 6, 15, 1, 0, tzinfo=UTC)",
            "print(effective_due_instant(schedule, day).isoformat())",
            "print(is_due(schedule, {}, now))",
            "print(next_due(schedule, {}, now).isoformat())",
            "print(can_start(schedule, day, now))",
            "print(datetime(2026, 6, 15, 1, 0, tzinfo=UTC).astimezone(",
            "    ZoneInfo(schedule.timezone)).date().isoformat())",
        ]
    )
    src = str(Path(__file__).resolve().parents[1] / "src")
    expected = "\n".join(
        [
            "2026-06-15T00:00:00+00:00",
            "True",
            "2026-06-15T00:00:00+00:00",
            "True",
            "2026-06-15",
        ]
    )
    base_env = {k: v for k, v in os.environ.items() if k != "TZ"}
    base_env["PYTHONPATH"] = src + os.pathsep + base_env.get("PYTHONPATH", "")
    for process_tz in ("Pacific/Kiritimati", "America/Los_Angeles", "UTC"):
        env = {**base_env, "TZ": process_tz}
        completed = subprocess.run(
            [sys.executable, "-c", script],
            capture_output=True,
            text=True,
            env=env,
            check=True,
            timeout=60,
        )
        assert completed.stdout.strip() == expected, completed.stderr


@pytest.mark.parametrize("status", ["pending", "failed"])
def test_t2_fix5_timing_treats_delivery_closed_non_generated_row_as_blocked(
    status: str,
) -> None:
    schedule = _schedule(timezone="UTC")
    today, yesterday = date(2026, 3, 10), date(2026, 3, 9)
    closed_at = datetime(2026, 3, 10, 8, 5, tzinfo=UTC)
    now = datetime(2026, 3, 10, 9, 0, tzinfo=UTC)
    runs = {
        day: _run(
            day,
            status=status,
            generation_attempts=0 if status == "pending" else 1,
            delivery_closed_at=closed_at,
        )
        for day in (yesterday, today)
    }

    assert due_target(schedule, runs, now) is None
    assert next_due(schedule, runs, now) == datetime(2026, 3, 11, 8, 0, tzinfo=UTC)
    assert missed_dates(schedule, runs, now) == ()
    edit = apply_schedule_edit(
        schedule.model_copy(update={"enabled": False}),
        _schedule(timezone="UTC", time_of_day=time(18, 0)),
        runs,
        now,
    )
    assert edit.active_from == datetime(2026, 3, 11, 18, 0, tzinfo=UTC)
