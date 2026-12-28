"""Local scheduled digest storage and scheduling support."""

from __future__ import annotations

from ai_news_agent.scheduling.models import (
    ChannelConfig,
    DeliveryRecord,
    DigestSchedule,
    EmailSettings,
    ScheduledRun,
    WeComSettings,
    WhatsAppSettings,
)
from ai_news_agent.scheduling.lock import acquire_run_lock
from ai_news_agent.scheduling.preview import DryRunResult, dry_run
from ai_news_agent.scheduling.request import build_scheduled_request
from ai_news_agent.scheduling.runner import CheckOutcome, run_scheduled_check
from ai_news_agent.scheduling.setup_script import generate_setup_script
from ai_news_agent.scheduling.store import ScheduleStore
from ai_news_agent.scheduling.timing import (
    DueTarget,
    ScheduleEditResult,
    apply_schedule_edit,
    can_start,
    due_target,
    effective_due_instant,
    is_due,
    missed_dates,
    next_due,
)

__all__ = [
    "ChannelConfig",
    "CheckOutcome",
    "DeliveryRecord",
    "DigestSchedule",
    "DryRunResult",
    "DueTarget",
    "EmailSettings",
    "ScheduleEditResult",
    "ScheduleStore",
    "ScheduledRun",
    "WeComSettings",
    "WhatsAppSettings",
    "acquire_run_lock",
    "apply_schedule_edit",
    "build_scheduled_request",
    "can_start",
    "due_target",
    "generate_setup_script",
    "run_scheduled_check",
    "dry_run",
    "effective_due_instant",
    "is_due",
    "missed_dates",
    "next_due",
]
