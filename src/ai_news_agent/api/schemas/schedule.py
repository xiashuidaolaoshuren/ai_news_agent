"""Schedule API DTOs (T10). Secrets appear only on input."""

from __future__ import annotations

from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, StrictInt

from ai_news_agent.scheduling.models import (
    ChannelName,
    DeliveryKind,
    DeliveryStatus,
    ScheduledRunStatus,
)
from ai_news_agent.scheduling.preview import DryRunAction, DryRunReason

ChannelState = Literal[
    "not_configured",
    "not_ready",
    "unreadable",
    "needs_test",
    "awaiting_confirmation",
    "active",
    "off",
]
SecretState = Literal["set", "unset", "unreadable"]


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ScheduleIn(_Model):
    enabled: bool
    time: str = Field(description="Local time as HH:MM")
    timezone: str = Field(description="IANA timezone name")
    sources: list[str]
    topic: str | None = None


class ScheduleOut(_Model):
    enabled: bool
    time: str
    timezone: str
    sources: list[str]
    topic: str | None


class SchedulePreviewOut(_Model):
    next_due_at: datetime | None
    owed_date: date | None


class LastRunOut(_Model):
    date: date
    status: ScheduledRunStatus
    reason: str | None
    scheduled_for: datetime | None
    collected_at: datetime | None


class LastDeliveryOut(_Model):
    date: date | None
    channel: ChannelName
    status: DeliveryStatus
    updated_at: datetime
    error: str | None


class ChannelStatusOut(_Model):
    channel: ChannelName
    state: ChannelState
    enabled: bool
    confirmed_at: datetime | None
    reason: str | None


class ScheduleStatusOut(_Model):
    can_manage: bool
    enabled: bool
    time: str
    timezone: str
    next_due_at: datetime | None
    last_checked_at: datetime | None
    check_stale: bool
    last_run: LastRunOut | None
    last_delivery: LastDeliveryOut | None
    channels: list[ChannelStatusOut]


class DeliveryRecordOut(_Model):
    id: int
    kind: DeliveryKind
    date: date | None
    channel: ChannelName
    status: DeliveryStatus
    attempts: int
    created_at: datetime
    updated_at: datetime
    last_attempt_at: datetime | None
    next_attempt_at: datetime | None
    error: str | None


class DeliveryRecordListOut(_Model):
    records: list[DeliveryRecordOut]


class ChannelSettingsOut(_Model):
    """Non-secret settings; only the fields of this channel are filled."""

    host: str | None = None
    port: int | None = None
    tls_mode: str | None = None
    username: str | None = None
    sender: str | None = None
    recipient: str | None = None
    template_id: str | None = None
    destination: str | None = None


class ChannelOut(ChannelStatusOut):
    settings: ChannelSettingsOut
    pending_test_id: int | None = None


class ChannelListOut(_Model):
    secret_key_configured: bool
    secrets: dict[str, SecretState]
    channels: list[ChannelOut]


class ChannelUpdateIn(_Model):
    """Replace a channel's settings; an omitted secret keeps the saved one."""

    host: str | None = None
    port: int | None = None
    tls_mode: str | None = None
    username: str | None = None
    sender: str | None = None
    recipient: str | None = None
    template_id: str | None = None
    destination: str | None = None
    password: str | None = Field(default=None, json_schema_extra={"writeOnly": True})
    webhook_url: str | None = Field(
        default=None, json_schema_extra={"writeOnly": True}
    )
    account_sid: str | None = Field(
        default=None, json_schema_extra={"writeOnly": True}
    )
    auth_token: str | None = Field(default=None, json_schema_extra={"writeOnly": True})


class ChannelEnabledIn(_Model):
    enabled: bool


class ChannelConfirmIn(_Model):
    test_id: StrictInt = Field(ge=1, le=2**53 - 1)
    enable: bool = True


class ChannelTestOut(_Model):
    channel: ChannelName
    status: DeliveryStatus
    error: str | None
    test_id: int


class DryRunOut(_Model):
    due: bool
    reason: DryRunReason
    action: DryRunAction
    next_due_at: datetime | None


class SetupScriptOut(_Model):
    script: str
    filename: str
