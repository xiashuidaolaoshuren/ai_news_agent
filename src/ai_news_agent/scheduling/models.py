"""Typed records stored by the scheduled digest feature (T1)."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, time
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from ai_news_agent.models import SourceKind

ChannelName = Literal["email", "wecom", "whatsapp"]
ScheduledRunStatus = Literal["pending", "generating", "failed", "quiet", "generated", "missed"]
DeliveryKind = Literal["scheduled", "test"]
DeliveryStatus = Literal[
    "pending",
    "submitting",
    "accepted",
    "retryable",
    "failed",
    "unknown",
    "cancelled",
    "skipped",
]
TlsMode = Literal["implicit", "starttls"]
CheckExecutionStatus = Literal[
    "pending",
    "running",
    "completed",
    "already_running",
    "failed",
    "interrupted",
]


class _Record(BaseModel):
    model_config = ConfigDict(extra="forbid")

    @field_validator("*", mode="after", check_fields=False)
    @classmethod
    def _normalize_instants(cls, value: Any) -> Any:
        if isinstance(value, datetime):
            if value.tzinfo is None or value.utcoffset() is None:
                raise ValueError("datetime values must be timezone-aware")
            return value.astimezone(UTC)
        return value


class EmailSettings(_Record):
    """Allowlisted non-secret SMTP settings; every field is optional for drafts."""

    host: str | None = None
    port: int | None = Field(default=None, ge=1, le=65535)
    tls_mode: TlsMode | None = None
    username: str | None = None
    sender: str | None = None
    recipient: str | None = None
    authorized_host: str | None = None
    authorized_port: int | None = Field(default=None, ge=1, le=65535)


class WeComSettings(_Record):
    """WeCom has no non-secret settings; the webhook URL is never stored here."""


class WhatsAppSettings(_Record):
    """Allowlisted non-secret Twilio WhatsApp settings."""

    sender: str | None = None
    template_id: str | None = None
    destination: str | None = None


ChannelSettings = EmailSettings | WeComSettings | WhatsAppSettings

_SETTINGS_MODELS: dict[str, type[BaseModel]] = {
    "email": EmailSettings,
    "wecom": WeComSettings,
    "whatsapp": WhatsAppSettings,
}


class DigestSchedule(_Record):
    enabled: bool = False
    time_of_day: time = time(8, 0)
    timezone: str = "UTC"
    sources: tuple[SourceKind, ...] = (SourceKind.JUYA,)
    topic: str | None = None
    active_from: datetime | None = None
    last_checked_at: datetime | None = None

    @field_validator("time_of_day")
    @classmethod
    def _validate_time_of_day(cls, value: time) -> time:
        if value.tzinfo is not None:
            raise ValueError("time_of_day must be a naive local time")
        if value.second != 0 or value.microsecond != 0:
            raise ValueError("time_of_day must use HH:MM")
        return value

    @field_validator("timezone")
    @classmethod
    def _validate_timezone(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("timezone must not be empty")
        return value

    @field_validator("sources")
    @classmethod
    def _validate_sources(cls, value: tuple[SourceKind, ...]) -> tuple[SourceKind, ...]:
        if not value:
            raise ValueError("sources must not be empty")
        return value

    @classmethod
    def from_row(cls, row: Any) -> "DigestSchedule":
        return cls(
            enabled=bool(row["enabled"]),
            time_of_day=row["time_of_day"],
            timezone=row["timezone"],
            sources=tuple(
                SourceKind(item) for item in json.loads(row["sources_json"])
            ),
            topic=row["topic"],
            active_from=row["active_from"],
            last_checked_at=row["last_checked_at"],
        )


class ChannelConfig(_Record):
    channel: ChannelName
    enabled: bool = False
    settings: ChannelSettings = Field(default_factory=WeComSettings)
    destination_fingerprint: str | None = None
    confirmed_at: datetime | None = None

    @model_validator(mode="before")
    @classmethod
    def _bind_settings_to_channel(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        channel = data.get("channel")
        if not isinstance(channel, str) or channel not in _SETTINGS_MODELS:
            return data
        model_cls = _SETTINGS_MODELS[channel]
        settings = data.get("settings")
        if settings is None:
            settings = model_cls()
        elif isinstance(settings, BaseModel):
            if not isinstance(settings, model_cls):
                raise ValueError(
                    f"settings for channel {channel!r} must be {model_cls.__name__}"
                )
        elif isinstance(settings, dict):
            settings = model_cls.model_validate(settings)
        else:
            raise ValueError("settings must be a mapping or a settings model")
        return {**data, "settings": settings}

    @model_validator(mode="after")
    def _validate_confirmation(self) -> "ChannelConfig":
        if self.confirmed_at is not None and self.destination_fingerprint is None:
            raise ValueError("confirmed_at requires destination_fingerprint")
        return self

    @classmethod
    def from_row(cls, row: Any) -> "ChannelConfig":
        return cls(
            channel=row["channel"],
            enabled=bool(row["enabled"]),
            settings=json.loads(row["settings_json"]),
            destination_fingerprint=row["destination_fingerprint"],
            confirmed_at=row["confirmed_at"],
        )


class ScheduledRun(_Record):
    scheduled_date: date
    status: ScheduledRunStatus
    generation_attempts: int = Field(default=0, ge=0, le=2)
    run_id: int | None = None
    scheduled_for: datetime | None = None
    collected_at: datetime | None = None
    failed_sources: tuple[SourceKind, ...] = ()
    juya_omitted_count: int = Field(default=0, ge=0)
    reason: str | None = None
    delivery_closed_at: datetime | None = None

    @classmethod
    def from_row(cls, row: Any) -> "ScheduledRun":
        keys = row.keys()
        return cls(
            scheduled_date=row["scheduled_date"],
            status=row["status"],
            generation_attempts=row["generation_attempts"],
            run_id=row["run_id"],
            scheduled_for=row["scheduled_for"],
            collected_at=row["collected_at"],
            failed_sources=tuple(
                SourceKind(item) for item in json.loads(row["failed_sources_json"])
            ),
            juya_omitted_count=row["juya_omitted_count"],
            reason=row["reason"],
            delivery_closed_at=(
                row["delivery_closed_at"] if "delivery_closed_at" in keys else None
            ),
        )


class DeliveryRecord(_Record):
    id: int | None = None
    kind: DeliveryKind
    scheduled_date: date | None = None
    channel: ChannelName
    digest_id: int | None = None
    destination_fingerprint: str | None = None
    status: DeliveryStatus
    attempt_count: int = Field(default=0, ge=0, le=3)
    created_at: datetime
    updated_at: datetime
    last_attempt_at: datetime | None = None
    next_attempt_at: datetime | None = None
    provider_message_id: str | None = None
    error_summary: str | None = None

    @model_validator(mode="after")
    def _validate_kind_shape(self) -> "DeliveryRecord":
        if self.kind == "scheduled":
            if self.scheduled_date is None or self.digest_id is None:
                raise ValueError(
                    "scheduled delivery requires scheduled_date and digest_id"
                )
        else:
            if self.scheduled_date is not None or self.digest_id is not None:
                raise ValueError(
                    "test delivery must not set scheduled_date or digest_id"
                )
            if self.attempt_count > 1:
                raise ValueError("test delivery allows at most one attempt")
        return self

    @classmethod
    def from_row(cls, row: Any) -> "DeliveryRecord":
        return cls(
            id=row["id"],
            kind=row["kind"],
            scheduled_date=row["scheduled_date"],
            channel=row["channel"],
            digest_id=row["digest_id"],
            destination_fingerprint=row["destination_fingerprint"],
            status=row["status"],
            attempt_count=row["attempt_count"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            last_attempt_at=row["last_attempt_at"],
            next_attempt_at=row["next_attempt_at"],
            provider_message_id=row["provider_message_id"],
            error_summary=row["error_summary"],
        )


class AutomationState(_Record):
    last_background_check_at: datetime | None = None
    last_manual_check_at: datetime | None = None
    background_outcome: str | None = None
    background_reason: str | None = None
    background_duration_ms: int | None = Field(default=None, ge=0)
    blocker: str | None = None
    blocker_at: datetime | None = None
    automation_id: str | None = None
    config_changed_at: datetime | None = None

    @classmethod
    def from_row(cls, row: Any) -> "AutomationState":
        return cls(
            last_background_check_at=row["last_background_check_at"],
            last_manual_check_at=row["last_manual_check_at"],
            background_outcome=row["background_outcome"],
            background_reason=row["background_reason"],
            background_duration_ms=row["background_duration_ms"],
            blocker=row["blocker"],
            blocker_at=row["blocker_at"],
            automation_id=row["automation_id"],
            config_changed_at=row["config_changed_at"],
        )


class CheckExecution(_Record):
    execution_id: str
    requested_at: datetime
    started_at: datetime | None = None
    finished_at: datetime | None = None
    status: CheckExecutionStatus
    outcome: str | None = None
    reason: str | None = None

    @classmethod
    def from_row(cls, row: Any) -> "CheckExecution":
        return cls(
            execution_id=row["execution_id"],
            requested_at=row["requested_at"],
            started_at=row["started_at"],
            finished_at=row["finished_at"],
            status=row["status"],
            outcome=row["outcome"],
            reason=row["reason"],
        )


__all__ = [
    "AutomationState",
    "ChannelConfig",
    "ChannelName",
    "ChannelSettings",
    "CheckExecution",
    "CheckExecutionStatus",
    "DeliveryKind",
    "DeliveryRecord",
    "DeliveryStatus",
    "DigestSchedule",
    "EmailSettings",
    "ScheduledRun",
    "ScheduledRunStatus",
    "TlsMode",
    "WeComSettings",
    "WhatsAppSettings",
]
