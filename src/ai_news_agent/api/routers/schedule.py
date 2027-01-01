"""Schedule, delivery channel, and setup script routes (T10).

Every route here except ``GET /status`` and ``GET /records`` is restricted to
direct local requests by ``OwnerAccessMiddleware``. Handlers are plain ``def``
so blocking provider sends run in the threadpool. Error details are fixed
strings: they never echo input or provider text.
"""

from __future__ import annotations

import re
import sys
from collections.abc import Mapping
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any, NoReturn, get_args
from zoneinfo import ZoneInfo, available_timezones

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status

from ai_news_agent.api.auth import local_control_denial
from ai_news_agent.api.deps import get_application, get_schedule_store
from ai_news_agent.api.schemas.schedule import (
    ChannelConfirmIn,
    ChannelEnabledIn,
    ChannelListOut,
    ChannelOut,
    ChannelTestOut,
    ChannelUpdateIn,
    DeliveryRecordListOut,
    DryRunOut,
    ScheduleIn,
    ScheduleOut,
    SchedulePreviewOut,
    ScheduleStatusOut,
    SetupScriptOut,
)
from ai_news_agent.credentials import DELIVERY_CREDENTIAL_NAMES, MissingSecretKeyError
from ai_news_agent.delivery.channel import (
    CHANNEL_ORDER,
    NotReady,
    Readiness,
    Ready,
    Unreadable,
    destination_identity,
)
from ai_news_agent.delivery.dispatch import confirm_test, send_test
from ai_news_agent.delivery.email import email_destination_fingerprint
from ai_news_agent.delivery.render import sample_message
from ai_news_agent.delivery.wecom import (
    WEBHOOK_CREDENTIAL_NAME,
    wecom_destination_fingerprint,
)
from ai_news_agent.delivery.whatsapp import (
    normalize_whatsapp_number,
    whatsapp_destination_fingerprint,
)
from ai_news_agent.models import SourceKind, utcnow
from ai_news_agent.scheduling.models import (
    ChannelConfig,
    ChannelName,
    DeliveryKind,
    DeliveryStatus,
    DigestSchedule,
    EmailSettings,
    ScheduledRun,
    TlsMode,
    WhatsAppSettings,
)
from ai_news_agent.scheduling.preview import dry_run, evaluate_schedule
from ai_news_agent.scheduling.setup_script import generate_setup_script
from ai_news_agent.scheduling.store import ScheduleStore
from ai_news_agent.scheduling.timing import (
    ScheduleEditResult,
    apply_schedule_edit,
    missed_run_rows,
    next_due,
)
from ai_news_agent.services.composition import Application

router = APIRouter(prefix="/schedule", tags=["schedule"])

_CHECK_STALE_AFTER = timedelta(minutes=45)
_TIME_RE = re.compile(r"([01][0-9]|2[0-3]):[0-5][0-9]")
_SETUP_SCRIPT_FILENAME = "setup-scheduled-digest.ps1"
_EXECUTABLE_NAME = "ai-news-agent.exe"

_SECRET_FIELDS: dict[str, str] = {
    "password": "SMTP_PASSWORD",
    "webhook_url": WEBHOOK_CREDENTIAL_NAME,
    "account_sid": "TWILIO_ACCOUNT_SID",
    "auth_token": "TWILIO_AUTH_TOKEN",
}
_CHANNEL_FIELDS: dict[str, frozenset[str]] = {
    "email": frozenset(
        {"host", "port", "tls_mode", "username", "sender", "recipient", "password"}
    ),
    "wecom": frozenset({"webhook_url"}),
    "whatsapp": frozenset(
        {"sender", "template_id", "destination", "account_sid", "auth_token"}
    ),
}
_SECRET_CHANNELS: dict[str, ChannelName] = {
    "SMTP_PASSWORD": "email",
    "WECOM_WEBHOOK_URL": "wecom",
    "TWILIO_ACCOUNT_SID": "whatsapp",
    "TWILIO_AUTH_TOKEN": "whatsapp",
}
# Reasons a test was not sent that the owner fixes by editing the channel.
_TEST_BAD_REQUEST: dict[str, str] = {
    "not_ready": "Channel is not ready",
    "unconfigured": "Channel is not configured",
    "channel_unavailable": "Channel is not available",
}
_TEST_CONFLICT: dict[str, str] = {
    "unreadable": "A saved secret cannot be read",
    "test_in_progress": "A test for this channel is already in progress",
    "destination_changed": "The destination changed; save the channel again",
}
_CONFIRM_CONFLICT: dict[str, str] = {
    "unconfigured": "Channel is not configured",
    "destination_unset": "Channel has no destination; save it again",
    "destination_changed": "The destination changed; send a new test",
    "test_not_accepted": "No accepted test for this destination",
    "not_ready": "Channel is not ready",
    "unreadable": "A saved secret cannot be read",
}


def _bad_request(detail: str) -> NoReturn:
    raise HTTPException(status.HTTP_400_BAD_REQUEST, detail=detail)


def _conflict(detail: str) -> NoReturn:
    raise HTTPException(status.HTTP_409_CONFLICT, detail=detail)


def _now(application: Application) -> datetime:
    return (application.delivery_runtime.now_fn or utcnow)()


# -- channel views ---------------------------------------------------------


def _load_channel(store: ScheduleStore, name: ChannelName) -> ChannelConfig | None:
    try:
        return store.get_channel(name)
    except (ValueError, TypeError):
        _conflict("Saved channel settings are invalid")


def _readiness(application: Application, config: ChannelConfig) -> Readiness:
    channel = application.delivery_runtime.registry.get(config.channel)
    try:
        return channel.readiness(config)
    except Exception:
        return Unreadable()


def _destination_matches(config: ChannelConfig, readiness: Ready) -> bool:
    fingerprint = config.destination_fingerprint
    return (
        fingerprint is not None
        and destination_identity(fingerprint) == readiness.destination.fingerprint
    )


def _is_untouched(application: Application, config: ChannelConfig) -> bool:
    """True when nothing has been set up: schema setup seeds an empty row."""
    if any(value is not None for value in config.settings.model_dump().values()):
        return False
    if config.channel != "wecom":
        return True
    resolved = application.credentials_service.resolve(WEBHOOK_CREDENTIAL_NAME)
    return resolved.status == "unset"


def _channel_view(application: Application, name: ChannelName) -> dict[str, Any]:
    view: dict[str, Any] = {
        "channel": name,
        "state": "not_configured",
        "enabled": False,
        "confirmed_at": None,
        "reason": None,
        "settings": {},
        "pending_test_id": None,
    }
    store = application.schedule_store
    try:
        config = store.get_channel(name)
    except (ValueError, TypeError):
        view.update(state="not_ready", reason="Saved settings are invalid")
        return view
    if config is None or _is_untouched(application, config):
        return view
    view.update(
        enabled=config.enabled,
        confirmed_at=config.confirmed_at,
        settings=config.settings.model_dump(
            exclude={"authorized_host", "authorized_port"}
        ),
    )
    readiness = _readiness(application, config)
    if isinstance(readiness, NotReady):
        view.update(state="not_ready", reason=readiness.reason)
    elif not isinstance(readiness, Ready):
        view["state"] = "unreadable"
    elif not _destination_matches(config, readiness):
        view["state"] = "needs_test"
    elif config.confirmed_at is not None:
        view["state"] = "active" if config.enabled else "off"
    elif test := store.find_accepted_test_delivery(
        name, config.destination_fingerprint
    ):
        view.update(state="awaiting_confirmation", pending_test_id=test.id)
    else:
        view["state"] = "needs_test"
    return view


def _set_enabled(
    store: ScheduleStore, expected: ChannelConfig, *, enabled: bool
) -> bool:
    """Flip ``enabled`` unless the destination or confirmation moved meanwhile."""
    with store.immediate_transaction() as tx:
        current = tx.get_channel(expected.channel)
        if current is None or (
            enabled
            and (
                current.destination_fingerprint != expected.destination_fingerprint
                or current.confirmed_at is None
            )
        ):
            return False
        tx.save_channel(current.model_copy(update={"enabled": enabled}))
        tx.commit()
    return True


def _enable_if_allowed(application: Application, name: ChannelName) -> bool:
    config = _load_channel(application.schedule_store, name)
    if config is None or config.confirmed_at is None:
        return False
    readiness = _readiness(application, config)
    if not isinstance(readiness, Ready) or not _destination_matches(config, readiness):
        return False
    return _set_enabled(application.schedule_store, config, enabled=True)


def _disable_if_unusable(application: Application, name: ChannelName) -> None:
    try:
        config = application.schedule_store.get_channel(name)
    except (ValueError, TypeError):
        return
    if config is None or not config.enabled:
        return
    if config.confirmed_at is None or isinstance(
        _readiness(application, config), NotReady
    ):
        _set_enabled(application.schedule_store, config, enabled=False)


# -- status and records ----------------------------------------------------


def _last_run(runs: Mapping[date, ScheduledRun]) -> dict[str, Any] | None:
    if not runs:
        return None
    run = runs[max(runs)]
    return {
        "date": run.scheduled_date,
        "status": run.status,
        "reason": run.reason,
        "scheduled_for": run.scheduled_for,
        "collected_at": run.collected_at,
    }


def _last_delivery(store: ScheduleStore) -> dict[str, Any] | None:
    finished = [
        value
        for value in get_args(DeliveryStatus)
        if value not in ("pending", "submitting")
    ]
    records = store.list_deliveries_by_status(finished, kind="scheduled")
    if not records:
        return None
    record = max(records, key=lambda item: (item.updated_at, item.id or 0))
    return {
        "date": record.scheduled_date,
        "channel": record.channel,
        "status": record.status,
        "updated_at": record.updated_at,
        "error": record.error_summary,
    }


@router.get("/status", response_model=ScheduleStatusOut)
def get_status(
    request: Request, application: Application = Depends(get_application)
) -> dict[str, Any]:
    store = application.schedule_store
    now = _now(application)
    schedule = store.get_schedule() or DigestSchedule()
    checked = schedule.last_checked_at
    channels = []
    for name in CHANNEL_ORDER:
        view = _channel_view(application, name)
        del view["settings"], view["pending_test_id"]
        channels.append(view)
    return {
        "can_manage": local_control_denial(request.scope, application.access) is None,
        "enabled": schedule.enabled,
        "time": schedule.time_of_day.strftime("%H:%M"),
        "timezone": schedule.timezone,
        "next_due_at": evaluate_schedule(store, now).next_due_at,
        "last_checked_at": checked,
        "check_stale": schedule.enabled
        and (checked is None or now - checked > _CHECK_STALE_AFTER),
        "last_run": _last_run(store.list_runs()),
        "last_delivery": _last_delivery(store),
        "channels": channels,
    }


@router.get("/records", response_model=DeliveryRecordListOut)
def list_records(
    kind: DeliveryKind | None = None,
    channel: ChannelName | None = None,
    limit: int = Query(default=50, ge=1, le=200),
    store: ScheduleStore = Depends(get_schedule_store),
) -> dict[str, Any]:
    return {
        "records": [
            {
                "id": record.id,
                "kind": record.kind,
                "date": record.scheduled_date,
                "channel": record.channel,
                "status": record.status,
                "attempts": record.attempt_count,
                "created_at": record.created_at,
                "updated_at": record.updated_at,
                "last_attempt_at": record.last_attempt_at,
                "next_attempt_at": record.next_attempt_at,
                "error": record.error_summary,
            }
            for record in store.list_deliveries(
                kind=kind, channel=channel, limit=limit
            )
        ]
    }


# -- schedule --------------------------------------------------------------


def _schedule_from(body: ScheduleIn) -> DigestSchedule:
    if not _TIME_RE.fullmatch(body.time):
        _bad_request("Time must use HH:MM")
    # ZoneInfo() alone is not a safe check: on Windows a region name such as
    # "America" raises PermissionError.
    if body.timezone not in available_timezones():
        _bad_request("Unknown timezone")
    known = {source.value for source in SourceKind}
    if not body.sources or not set(body.sources) <= known:
        _bad_request("Choose at least one known source")
    return DigestSchedule(
        enabled=body.enabled,
        time_of_day=time.fromisoformat(body.time),
        timezone=body.timezone,
        sources=tuple(SourceKind(name) for name in dict.fromkeys(body.sources)),
        topic=(body.topic or "").strip() or None,
    )


def _schedule_out(schedule: DigestSchedule) -> dict[str, Any]:
    return {
        "enabled": schedule.enabled,
        "time": schedule.time_of_day.strftime("%H:%M"),
        "timezone": schedule.timezone,
        "sources": [source.value for source in schedule.sources],
        "topic": schedule.topic,
    }


def _with_retryable_generation(
    old: DigestSchedule, runs: Mapping[date, ScheduledRun], now: datetime
) -> dict[date, ScheduledRun]:
    """Return a planning view in which today's unfinished generation is retryable.

    A ``generating`` row may belong to a crashed attempt that the runner will
    turn into a retry, so an edit must not move the activation floor past it.
    """
    view = dict(runs)
    today = now.astimezone(ZoneInfo(old.timezone)).date()
    run = view.get(today)
    if run is not None and run.status == "generating" and run.generation_attempts < 2:
        view[today] = run.model_copy(update={"status": "failed"})
    return view


def _plan_edit(
    store: ScheduleStore, new: DigestSchedule, now: datetime
) -> tuple[
    DigestSchedule,
    ScheduleEditResult,
    dict[date, ScheduledRun],
    dict[date, ScheduledRun],
]:
    """Return the schedule to save, edit result, rows to write and planning rows.

    The planning rows are for reading only; they are never written.
    """
    old = store.get_schedule()
    runs = store.list_runs()
    changed: dict[date, ScheduledRun] = {}
    if old is not None:
        # Record what the old schedule already missed before it is replaced.
        changed = {
            day: row
            for day, row in missed_run_rows(old, runs, now).items()
            if store.find_usable_run_id(day) is None
        }
        runs.update(changed)
    planning = runs
    if old is not None and old.enabled and new.enabled:
        planning = _with_retryable_generation(old, runs, now)
    result = apply_schedule_edit(old, new, planning, now)
    if result.owed_date is not None:
        run = runs.get(result.owed_date)
        if run is None:
            changed[result.owed_date] = ScheduledRun(
                scheduled_date=result.owed_date,
                status="pending",
                scheduled_for=result.owed_scheduled_for,
            )
        elif (
            run.status != "generating"  # only the runner writes these rows
            and run.scheduled_for != result.owed_scheduled_for
        ):
            # Only the instant moves; status and attempts keep their limits.
            changed[result.owed_date] = run.model_copy(
                update={"scheduled_for": result.owed_scheduled_for}
            )
    saved = new.model_copy(update={"active_from": result.active_from})
    return saved, result, changed, {**planning, **changed}


@router.get("", response_model=ScheduleOut)
def get_schedule(
    store: ScheduleStore = Depends(get_schedule_store),
) -> dict[str, Any]:
    return _schedule_out(store.get_schedule() or DigestSchedule())


@router.put("", response_model=ScheduleOut)
def save_schedule(
    body: ScheduleIn, application: Application = Depends(get_application)
) -> dict[str, Any]:
    new = _schedule_from(body)
    with application.schedule_store.immediate_transaction() as tx:
        # Sampled under the write lock: waiting for it may cross a due time.
        now = _now(application)
        saved, _result, changed, _planning = _plan_edit(tx, new, now)
        tx.save_schedule(saved, at=now)
        for row in changed.values():
            tx.save_run(row)
        tx.commit()
    return _schedule_out(saved)


@router.post("/preview", response_model=SchedulePreviewOut)
def preview_schedule(
    body: ScheduleIn, application: Application = Depends(get_application)
) -> dict[str, Any]:
    store = application.schedule_store
    now = _now(application)
    saved, result, _changed, runs = _plan_edit(store, _schedule_from(body), now)
    return {
        "next_due_at": next_due(saved, runs, now),
        "owed_date": result.owed_date,
    }


@router.get("/dry-run", response_model=DryRunOut)
def get_dry_run(
    application: Application = Depends(get_application),
) -> dict[str, Any]:
    result = dry_run(application.db_path, now=_now(application))
    return {
        "due": result.due,
        "reason": result.reason,
        "action": result.action,
        "next_due_at": result.next_due_at,
    }


@router.get("/setup-script", response_model=SetupScriptOut)
def get_setup_script(
    application: Application = Depends(get_application),
) -> dict[str, str]:
    if application.fake:
        _conflict("Fake mode uses a temporary database; no setup script")
    executable = Path(sys.executable).absolute().parent / _EXECUTABLE_NAME
    if not executable.is_file():
        _conflict(f"{_EXECUTABLE_NAME} was not found; install the project first")
    try:
        script = generate_setup_script(
            executable, Path.cwd(), application.db_path.resolve()
        )
    except ValueError:
        _conflict("Cannot generate a setup script from these file paths")
    return {"script": script, "filename": _SETUP_SCRIPT_FILENAME}


# -- channels --------------------------------------------------------------


def _text(value: str | None) -> str | None:
    return value if value is not None and value.strip() else None


def _email_config(body: ChannelUpdateIn, base: ChannelConfig) -> ChannelConfig:
    if body.port is not None and not 1 <= body.port <= 65535:
        _bad_request("SMTP port must be from 1 to 65535")
    if body.tls_mode is not None and body.tls_mode not in get_args(TlsMode):
        _bad_request("SMTP TLS mode must be implicit or starttls")
    if body.password is not None and (_text(body.host) is None or body.port is None):
        _bad_request("SMTP host and port are required to save a password")
    recipient = _text(body.recipient)
    fingerprint = None
    if recipient is not None:
        try:
            fingerprint = email_destination_fingerprint(recipient)
        except ValueError:
            _bad_request("Recipient must be one email address")
    settings = EmailSettings(
        host=_text(body.host),
        port=body.port,
        tls_mode=body.tls_mode,
        username=_text(body.username),
        sender=_text(body.sender),
        recipient=recipient,
    )
    return _with_destination(base, settings, fingerprint)


def _whatsapp_config(body: ChannelUpdateIn, base: ChannelConfig) -> ChannelConfig:
    sender = _text(body.sender)
    template_id = _text(body.template_id)
    destination = _text(body.destination)
    fingerprint = None
    try:
        for number in (sender, destination):
            if number is not None:
                normalize_whatsapp_number(number)
        if sender and template_id and destination:
            fingerprint = whatsapp_destination_fingerprint(
                sender, template_id, destination
            )
    except ValueError:
        _bad_request("Use E.164 numbers and a full HX template identifier")
    settings = WhatsAppSettings(
        sender=sender, template_id=template_id, destination=destination
    )
    return _with_destination(base, settings, fingerprint)


def _with_destination(
    base: ChannelConfig,
    settings: EmailSettings | WhatsAppSettings,
    fingerprint: str | None,
) -> ChannelConfig:
    # The store clears confirmation and cancels retries when the identity moves.
    return base.model_copy(
        update={
            "settings": settings,
            "destination_fingerprint": fingerprint,
            "confirmed_at": base.confirmed_at if fingerprint else None,
        }
    )


def _refresh_wecom_destination(application: Application) -> None:
    """Fingerprint whichever webhook now resolves (saved or environment)."""
    config = _load_channel(application.schedule_store, "wecom")
    if config is None:
        return
    resolved = application.credentials_service.resolve(WEBHOOK_CREDENTIAL_NAME)
    if resolved.status not in ("ui", "env") or not resolved.value:
        return
    try:
        fingerprint = wecom_destination_fingerprint(resolved.value)
    except ValueError:
        return
    application.schedule_store.save_channel(
        config.model_copy(update={"destination_fingerprint": fingerprint})
    )


@router.get("/channels", response_model=ChannelListOut)
def list_channels(
    application: Application = Depends(get_application),
) -> dict[str, Any]:
    provider = application.credentials_service
    return {
        "secret_key_configured": provider.has_secret_key(),
        "secrets": {row.name: row.status for row in provider.delivery_statuses()},
        "channels": [_channel_view(application, name) for name in CHANNEL_ORDER],
    }


@router.put("/channels/{channel}", response_model=ChannelOut)
def save_channel(
    channel: ChannelName,
    body: ChannelUpdateIn,
    application: Application = Depends(get_application),
) -> dict[str, Any]:
    given = body.model_dump(exclude_none=True)
    if not set(given) <= _CHANNEL_FIELDS[channel]:
        _bad_request("A field is not used by this channel")
    secrets = {
        _SECRET_FIELDS[field]: value
        for field, value in given.items()
        if field in _SECRET_FIELDS
    }
    if any(not value.strip() for value in secrets.values()):
        _bad_request("A secret must not be blank; omit it to keep the saved one")
    provider = application.credentials_service
    if secrets and not provider.has_secret_key():
        _conflict("No encryption key is configured, so secrets cannot be saved")

    store = application.schedule_store
    base = _load_channel(store, channel) or ChannelConfig(
        channel=channel,
        settings={},  # type: ignore[arg-type]
    )
    try:
        if channel == "email":
            config = _email_config(body, base)
            try:
                provider.save_smtp_config(config, password=body.password)
            except ValueError:
                _bad_request(
                    "SMTP host or port changed; re-enter the SMTP password "
                    "to authorize it"
                )
        elif channel == "whatsapp":
            store.save_channel(_whatsapp_config(body, base))
            for name, value in secrets.items():
                provider.save(name, value)
        else:
            if body.webhook_url is not None:
                try:
                    wecom_destination_fingerprint(body.webhook_url)
                except ValueError:
                    _bad_request("Enter a WeCom group-bot webhook URL")
            store.save_channel(base)
            for name, value in secrets.items():
                provider.save(name, value)
            _refresh_wecom_destination(application)
    except MissingSecretKeyError:
        _conflict("No encryption key is configured, so secrets cannot be saved")
    _disable_if_unusable(application, channel)
    return _channel_view(application, channel)


@router.put("/channels/{channel}/enabled", response_model=ChannelOut)
def set_channel_enabled(
    channel: ChannelName,
    body: ChannelEnabledIn,
    application: Application = Depends(get_application),
) -> dict[str, Any]:
    if body.enabled:
        if not _enable_if_allowed(application, channel):
            _bad_request("Test and confirm this channel before enabling it")
    else:
        config = _load_channel(application.schedule_store, channel)
        if config is not None:
            _set_enabled(application.schedule_store, config, enabled=False)
    return _channel_view(application, channel)


@router.delete("/secrets/{name}", status_code=status.HTTP_204_NO_CONTENT)
def delete_secret(
    name: str, application: Application = Depends(get_application)
) -> None:
    if name not in DELIVERY_CREDENTIAL_NAMES:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Unknown credential")
    application.credentials_service.delete(name)
    if name == WEBHOOK_CREDENTIAL_NAME:
        _refresh_wecom_destination(application)
    _disable_if_unusable(application, _SECRET_CHANNELS[name])


@router.post("/channels/{channel}/test", response_model=ChannelTestOut)
def test_channel(
    channel: ChannelName, application: Application = Depends(get_application)
) -> dict[str, Any]:
    runtime = application.delivery_runtime
    outcome = send_test(
        channel,
        application.db_path,
        registry=runtime.registry,
        sample_message=sample_message,
        now_fn=lambda: _now(application),
        health_observer=runtime.health_observer,
    )
    if outcome.record_id is None:
        reason = outcome.reason or ""
        if reason in _TEST_BAD_REQUEST:
            _bad_request(outcome.detail or _TEST_BAD_REQUEST[reason])
        _conflict(_TEST_CONFLICT.get(reason, "The test was not sent"))
    return {
        "channel": channel,
        "status": outcome.status,
        "error": outcome.detail,
        "test_id": outcome.record_id,
    }


@router.post("/channels/{channel}/confirm", response_model=ChannelOut)
def confirm_channel(
    channel: ChannelName,
    body: ChannelConfirmIn,
    application: Application = Depends(get_application),
) -> dict[str, Any]:
    outcome = confirm_test(
        channel,
        application.db_path,
        registry=application.delivery_runtime.registry,
        now_fn=lambda: _now(application),
        test_id=body.test_id,
        enable=body.enable,
    )
    if not outcome.confirmed:
        _conflict(
            _CONFIRM_CONFLICT.get(outcome.reason or "", "The test cannot be confirmed")
        )
    return _channel_view(application, channel)
