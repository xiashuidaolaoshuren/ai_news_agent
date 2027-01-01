"""Delivery channel contract and dispatch tests (scheduled digest delivery T5)."""

from __future__ import annotations

import sqlite3
from datetime import UTC, date, datetime, time as dt_time, timedelta
from pathlib import Path
from typing import Any

import pytest

from ai_news_agent.models import Digest, DigestEntry, FollowUpAction, SourceKind
from ai_news_agent.scheduling.models import (
    ChannelConfig,
    ChannelName,
    DeliveryRecord,
    DigestSchedule,
    EmailSettings,
    ScheduledRun,
    WeComSettings,
    WhatsAppSettings,
)
from ai_news_agent.scheduling.store import ScheduleStore
from ai_news_agent.storage import DigestStore

DAY = date(2026, 12, 26)


class FakeClock:
    def __init__(self, now: datetime) -> None:
        assert now.tzinfo is not None
        self._now = now.astimezone(UTC)
        self._monotonic = 10_000.0

    def now(self) -> datetime:
        return self._now

    def monotonic(self) -> float:
        return self._monotonic

    def advance(self, delta: timedelta) -> None:
        self._now = self._now + delta
        self._monotonic += delta.total_seconds()

    def set(self, now: datetime) -> None:
        delta = now.astimezone(UTC) - self._now
        self._now = now.astimezone(UTC)
        self._monotonic += delta.total_seconds()


class FakeChannel:
    def __init__(
        self,
        *,
        identity: str = "fp-email",
        credential_version: str | None = "cred-v1",
        results: list[Any] | None = None,
        readiness_results: list[Any] | None = None,
        routing: dict[str, object] | None = None,
    ) -> None:
        self.identity = identity
        self.credential_version = credential_version
        self.results = list(results or [])
        self.readiness_results = list(readiness_results or [])
        self.routing: dict[str, object] = dict(routing or {"to": "owner@example.com"})
        self.readiness_calls = 0
        self.sent: list[tuple[Any, Any]] = []
        self.on_send: Any = None
        self.on_readiness: Any = None

    def readiness(self, config: ChannelConfig) -> Any:
        from ai_news_agent.delivery.channel import Destination, Ready

        self.readiness_calls += 1
        if self.on_readiness is not None:
            self.on_readiness(self, config, self.readiness_calls)
        if self.readiness_results:
            result = self.readiness_results.pop(0)
            return result(config) if callable(result) else result
        return Ready(
            Destination(
                fingerprint=self.identity,
                credential_version=self.credential_version,
                routing=self.routing,
            )
        )

    def send(self, message: Any, destination: Any) -> Any:
        self.sent.append((message, destination))
        if self.on_send is not None:
            self.on_send(self, message, destination)
        if self.results:
            result = self.results.pop(0)
        else:
            from ai_news_agent.delivery.channel import SendResult

            result = SendResult.accepted("msg-default")
        if isinstance(result, BaseException):
            raise result
        return result


def init_db(db_path: Path) -> DigestStore:
    store = DigestStore(db_path)
    store.init_schema()
    return store


def seed_schedule(
    store: ScheduleStore,
    *,
    enabled: bool = True,
    tz: str = "UTC",
    time_of_day: dt_time = dt_time(8, 0),
    active_from: datetime | None = None,
) -> DigestSchedule:
    schedule = DigestSchedule(
        enabled=enabled,
        time_of_day=time_of_day,
        timezone=tz,
        active_from=active_from,
    )
    store.save_schedule(schedule)
    return schedule


def seed_digest(
    db_path: Path,
    day: date = DAY,
    *,
    title: str = "Headline",
    entries: int = 1,
    generated_at: datetime | None = None,
) -> tuple[int, int, Digest, ScheduledRun]:
    digest_store = DigestStore(db_path)
    ts = generated_at or datetime(day.year, day.month, day.day, 8, 0, tzinfo=UTC)
    run_id = digest_store.save_run(
        requested_at=ts,
        timeframe="today",
        topics=["RAG"],
        connector_names=["github"],
        scheduled_date=day,
    )
    digest = Digest(
        generated_at=ts,
        entries=[
            DigestEntry(
                source_kind=SourceKind.GITHUB,
                source_id=f"repo-{index}",
                title=f"{title} {index}",
                source_name="GitHub",
                source_url=f"https://github.com/a/repo{index}",
                summary="S",
                why_it_matters="W",
                background_knowledge="B",
                follow_up_action=FollowUpAction.READ,
            )
            for index in range(entries)
        ],
        topics=["RAG"],
        timeframe="today",
    )
    digest_id = digest_store.save_digest(run_id, digest)
    run = ScheduledRun(
        scheduled_date=day,
        status="generated",
        generation_attempts=1,
        run_id=run_id,
        scheduled_for=ts,
        collected_at=ts,
    )
    ScheduleStore(db_path).save_run(run)
    return run_id, digest_id, digest, run


def channel_config(
    channel: ChannelName = "email",
    *,
    fingerprint: str | None = "fp-email",
    confirmed_at: datetime | None = None,
    enabled: bool = True,
) -> ChannelConfig:
    if channel == "email":
        settings: Any = EmailSettings(
            host="smtp.example.com",
            port=587,
            tls_mode="starttls",
            username="news",
            sender="news@example.com",
            recipient="owner@example.com",
            authorized_host="smtp.example.com",
            authorized_port=587,
        )
    elif channel == "wecom":
        settings = WeComSettings()
    else:
        settings = WhatsAppSettings(
            sender="+14155238886",
            template_id="HX123",
            destination="+15551234567",
        )
    return ChannelConfig(
        channel=channel,
        enabled=enabled,
        settings=settings,
        destination_fingerprint=fingerprint,
        confirmed_at=confirmed_at,
    )


def make_renderers(
    message_factory: Any = None,
) -> tuple[dict[ChannelName, Any], list[tuple[Digest, ScheduledRun]]]:
    calls: list[tuple[Digest, ScheduledRun]] = []

    def render(digest: Digest, run: ScheduledRun) -> Any:
        calls.append((digest, run))
        if message_factory is not None:
            return message_factory(digest, run)
        titles = [entry.title for entry in digest.entries]
        return {"titles": titles, "date": run.scheduled_date.isoformat()}

    return {"email": render, "wecom": render, "whatsapp": render}, calls


def sheet(db_path: Path, *, day: date = DAY, channel: ChannelName = "email") -> dict[str, Any] | None:
    con = sqlite3.connect(db_path)
    con.row_factory = sqlite3.Row
    try:
        row = con.execute(
            """
            SELECT * FROM delivery_records
            WHERE kind = 'scheduled' AND scheduled_date = ? AND channel = ?
            """,
            (day.isoformat(), channel),
        ).fetchone()
    finally:
        con.close()
    return dict(row) if row is not None else None


def scheduled_outcomes(outcomes: list[Any], channel: ChannelName = "email") -> list[Any]:
    return [
        outcome
        for outcome in outcomes
        if outcome.kind == "scheduled" and outcome.channel == channel
    ]


# --- t5-b1: accepted idempotency + durable submitting claim ---


def test_t5_b1_accepted_delivery_is_idempotent_and_claims_before_send(
    tmp_path: Path,
) -> None:
    from ai_news_agent.delivery.channel import ChannelRegistry, SendResult
    from ai_news_agent.delivery.dispatch import dispatch_scheduled

    db_path = tmp_path / "dispatch.db"
    init_db(db_path)
    store = ScheduleStore(db_path)
    clock = FakeClock(datetime(2026, 12, 26, 8, 0, tzinfo=UTC))
    seed_schedule(store)
    store.save_channel(channel_config("email", confirmed_at=clock.now()))
    run_id, digest_id, digest, run = seed_digest(db_path)

    channel = FakeChannel(
        identity="fp-email",
        credential_version="cred-v1",
        results=[SendResult.accepted("prov-1")],
    )
    channel.routing = {"to": "owner@example.com", "secret": "secret-canary"}
    observed: dict[str, Any] = {}

    def on_send(ch: Any, message: Any, destination: Any) -> None:
        observed["row"] = sheet(db_path)
        observed["message"] = message
        observed["destination_fingerprint"] = destination.fingerprint
        observed["credential_version"] = destination.credential_version
        observed["routing"] = dict(destination.routing)
        observed["secret_in_repr"] = "secret-canary" in repr(destination)

    channel.on_send = on_send
    registry = ChannelRegistry({"email": channel})
    renderers, renders = make_renderers()

    outcomes = dispatch_scheduled(
        db_path,
        DAY,
        registry=registry,
        admitted_at=clock.now(),
        renderers=renderers,
        now_fn=clock.now,
        deadline=clock.monotonic() + 1800,
        monotonic_fn=clock.monotonic,
    )

    assert observed["row"] is not None
    assert observed["row"]["status"] == "submitting"
    assert observed["row"]["attempt_count"] == 1
    assert observed["row"]["last_attempt_at"] is not None
    assert observed["row"]["next_attempt_at"] is None
    assert observed["row"]["digest_id"] == digest_id
    assert observed["row"]["destination_fingerprint"] == "fp-email"
    assert observed["secret_in_repr"] is False
    assert observed["destination_fingerprint"] == "fp-email"
    assert observed["credential_version"] == "cred-v1"
    assert observed["routing"] == {"to": "owner@example.com", "secret": "secret-canary"}
    assert len(renders) == 1
    assert renders[0][0].entries[0].title == digest.entries[0].title
    assert renders[0][1].scheduled_date == DAY
    assert observed["message"] == {
        "titles": [entry.title for entry in digest.entries],
        "date": DAY.isoformat(),
    }

    email_out = scheduled_outcomes(outcomes)
    assert len(email_out) == 1
    assert email_out[0].status == "accepted"
    assert email_out[0].attempt_count == 1
    assert email_out[0].record_id is not None
    assert email_out[0].scheduled_date == DAY

    record = store.get_scheduled_delivery(DAY, "email")
    assert record is not None
    assert record.status == "accepted"
    assert record.provider_message_id == "prov-1"
    assert record.attempt_count == 1
    assert record.error_summary is None
    assert record.destination_fingerprint == "fp-email"
    assert record.created_at == clock.now()
    assert record.last_attempt_at == clock.now()
    assert record.next_attempt_at is None
    assert len(channel.sent) == 1

    # A later check never resends an accepted message or re-renders it.
    clock.advance(timedelta(minutes=15))
    channel.on_send = None
    outcomes_again = dispatch_scheduled(
        db_path,
        DAY,
        registry=registry,
        admitted_at=clock.now(),
        renderers=renderers,
        now_fn=clock.now,
        deadline=clock.monotonic() + 1800,
        monotonic_fn=clock.monotonic,
    )

    assert len(channel.sent) == 1
    assert len(renders) == 1
    assert store.get_scheduled_delivery(DAY, "email") == record
    again_out = scheduled_outcomes(outcomes_again)
    assert len(again_out) == 1
    assert again_out[0].status == "skipped"
    assert again_out[0].reason == "terminal"


# --- t5-b2: restart recovery (submitting -> unknown) and no resends ---


def _insert_record(
    store: ScheduleStore,
    *,
    kind: str = "scheduled",
    day: date | None = DAY,
    channel: ChannelName = "email",
    status: str = "submitting",
    attempt_count: int = 1,
    digest_id: int | None = None,
    fingerprint: str | None = "fp-email",
    at: datetime | None = None,
) -> int:
    ts = at or datetime(2026, 12, 26, 8, 0, tzinfo=UTC)
    record = DeliveryRecord(
        kind=kind,
        scheduled_date=day if kind == "scheduled" else None,
        channel=channel,
        digest_id=digest_id if kind == "scheduled" else None,
        destination_fingerprint=fingerprint,
        status=status,
        attempt_count=attempt_count,
        created_at=ts,
        updated_at=ts,
        last_attempt_at=ts if attempt_count else None,
    )
    return store.insert_delivery(record)


def test_t5_b2_leftover_submitting_becomes_unknown_and_is_never_resent(
    tmp_path: Path,
) -> None:
    from ai_news_agent.delivery.channel import ChannelRegistry
    from ai_news_agent.delivery.dispatch import (
        dispatch_scheduled,
        reconcile_interrupted_deliveries,
    )

    db_path = tmp_path / "recovery.db"
    init_db(db_path)
    store = ScheduleStore(db_path)
    clock = FakeClock(datetime(2026, 12, 26, 8, 15, tzinfo=UTC))
    seed_schedule(store)
    store.save_channel(channel_config("email", confirmed_at=clock.now()))
    run_id, digest_id, digest, run = seed_digest(db_path)
    store.save_run(ScheduledRun(scheduled_date=date(2026, 12, 25), status="pending"))

    orphan_id = _insert_record(
        store, day=DAY, channel="email", status="submitting",
        attempt_count=2, digest_id=digest_id, at=clock.now() - timedelta(minutes=1),
    )
    accepted_id = _insert_record(
        store, day=date(2026, 12, 25), channel="email", status="accepted",
        attempt_count=1, digest_id=digest_id, at=clock.now() - timedelta(days=1),
    )

    channel = FakeChannel(identity="fp-email")
    registry = ChannelRegistry({"email": channel})
    renderers, renders = make_renderers()

    outcomes = dispatch_scheduled(
        db_path,
        DAY,
        registry=registry,
        admitted_at=clock.now(),
        renderers=renderers,
        now_fn=clock.now,
        deadline=clock.monotonic() + 1800,
        monotonic_fn=clock.monotonic,
    )

    assert channel.sent == []
    assert renders == []
    orphan = store.get_delivery(orphan_id)
    assert orphan is not None
    assert orphan.status == "unknown"
    assert orphan.attempt_count == 2
    assert orphan.provider_message_id is None
    assert orphan.next_attempt_at is None
    assert orphan.error_summary == "interrupted_submission"
    assert orphan.updated_at == clock.now()

    recovered = [o for o in outcomes if o.recovered]
    assert len(recovered) == 1
    assert recovered[0].channel == "email"
    assert recovered[0].kind == "scheduled"
    assert recovered[0].status == "unknown"
    assert recovered[0].record_id == orphan_id
    assert recovered[0].attempt_count == 2
    assert recovered[0].scheduled_date == DAY

    # The unknown channel stays terminal and is not retried on the next check.
    clock.advance(timedelta(minutes=15))
    outcomes_again = dispatch_scheduled(
        db_path,
        DAY,
        registry=registry,
        admitted_at=clock.now(),
        renderers=renderers,
        now_fn=clock.now,
        deadline=clock.monotonic() + 1800,
        monotonic_fn=clock.monotonic,
    )
    assert channel.sent == []
    assert [o for o in outcomes_again if o.recovered] == []
    email_out = scheduled_outcomes(outcomes_again)
    assert len(email_out) == 1
    assert email_out[0].status == "skipped"
    assert email_out[0].reason == "terminal"
    assert email_out[0].detail == "unknown"
    assert store.get_delivery(orphan_id) == orphan

    # An accepted record is never mutated by reconciliation.
    kept = store.get_delivery(accepted_id)
    assert kept is not None and kept.status == "accepted"


def test_t5_b2_reconciles_before_readiness_even_when_disabled_and_uncapped(
    tmp_path: Path,
) -> None:
    from ai_news_agent.delivery.channel import ChannelRegistry
    from ai_news_agent.delivery.dispatch import (
        dispatch_scheduled,
        reconcile_interrupted_deliveries,
    )

    db_path = tmp_path / "recovery-many.db"
    init_db(db_path)
    store = ScheduleStore(db_path)
    clock = FakeClock(datetime(2026, 12, 26, 12, 0, tzinfo=UTC))
    seed_schedule(store, enabled=False)
    store.save_channel(channel_config("email", confirmed_at=clock.now()))
    base_day = date(2026, 1, 1)
    _, seeded_digest_id, _, _ = seed_digest(db_path, base_day)

    # More than the default 50-record page, across many dates and channels.
    orphan_ids: list[int] = []
    for index in range(55):
        orphan_day = base_day + timedelta(days=index)
        if index > 0:
            store.save_run(ScheduledRun(scheduled_date=orphan_day, status="pending"))
        channel_name: ChannelName = "email" if index % 2 == 0 else "wecom"
        orphan_ids.append(
            _insert_record(
                store,
                day=orphan_day,
                channel=channel_name,
                status="submitting",
                attempt_count=1,
                digest_id=seeded_digest_id,
                fingerprint=f"fp-{channel_name}",
                at=clock.now() - timedelta(minutes=1),
            )
        )

    recovered = reconcile_interrupted_deliveries(db_path, now_fn=clock.now)
    assert len(recovered) == 55
    assert {outcome.record_id for outcome in recovered} == set(orphan_ids)
    assert all(outcome.status == "unknown" for outcome in recovered)
    for record_id in orphan_ids:
        record = store.get_delivery(record_id)
        assert record is not None
        assert record.status == "unknown"
        assert record.attempt_count == 1
    assert store.list_submitting_deliveries() == []

    # dispatch reconciles even when disabled/not due, before any readiness call.
    store.save_run(ScheduledRun(scheduled_date=DAY, status="pending"))
    day_orphan = _insert_record(
        store, day=DAY, channel="email", status="submitting",
        attempt_count=1, digest_id=seeded_digest_id, at=clock.now(),
    )
    channel = FakeChannel(identity="fp-email")

    def forbid_readiness(ch: Any, config: Any, count: int) -> None:
        raise AssertionError("readiness must not run before reconciliation")

    channel.on_readiness = forbid_readiness
    registry = ChannelRegistry({"email": channel})
    renderers, _ = make_renderers()
    outcomes = dispatch_scheduled(
        db_path,
        DAY,
        registry=registry,
        admitted_at=clock.now(),
        renderers=renderers,
        now_fn=clock.now,
    )
    assert channel.readiness_calls == 0
    assert channel.sent == []
    recovered_day = [o for o in outcomes if o.record_id == day_orphan]
    assert len(recovered_day) == 1
    assert recovered_day[0].status == "unknown"
    assert recovered_day[0].recovered is True
    record = store.get_delivery(day_orphan)
    assert record is not None and record.status == "unknown"
    assert any(o.reason == "disabled" for o in outcomes)


# --- t5-b3: timeout / ambiguous send isolated to one channel ---


def test_t5_b3_unknown_sends_are_isolated_and_never_retried(tmp_path: Path) -> None:
    from ai_news_agent.delivery.channel import ChannelRegistry, SendResult
    from ai_news_agent.delivery.dispatch import dispatch_scheduled

    db_path = tmp_path / "unknown.db"
    init_db(db_path)
    store = ScheduleStore(db_path)
    clock = FakeClock(datetime(2026, 12, 26, 8, 0, tzinfo=UTC))
    seed_schedule(store)
    store.save_channel(channel_config("email", fingerprint="fp-email", confirmed_at=clock.now()))
    store.save_channel(channel_config("wecom", fingerprint="fp-wecom", confirmed_at=clock.now()))
    store.save_channel(
        channel_config("whatsapp", fingerprint="fp-whatsapp", confirmed_at=clock.now())
    )
    seed_digest(db_path)

    email = FakeChannel(
        identity="fp-email",
        results=[
            SendResult.unknown(
                error_code="timeout",
                error_summary="provider timed out after submit",
            )
        ],
    )
    wecom = FakeChannel(
        identity="fp-wecom",
        results=[TimeoutError("socket timeout with secret-canary")],
    )
    whatsapp = FakeChannel(
        identity="fp-whatsapp",
        results=[SendResult.accepted("wa-1")],
    )
    registry = ChannelRegistry(
        {"email": email, "wecom": wecom, "whatsapp": whatsapp}
    )
    renderers, _ = make_renderers()

    outcomes = dispatch_scheduled(
        db_path,
        DAY,
        registry=registry,
        admitted_at=clock.now(),
        renderers=renderers,
        now_fn=clock.now,
        deadline=clock.monotonic() + 1800,
        monotonic_fn=clock.monotonic,
    )

    by_channel = {o.channel: o for o in scheduled_outcomes_all(outcomes)}
    assert by_channel["email"].status == "unknown"
    assert by_channel["wecom"].status == "unknown"
    assert by_channel["whatsapp"].status == "accepted"

    email_record = store.get_scheduled_delivery(DAY, "email")
    assert email_record is not None
    assert email_record.status == "unknown"
    assert email_record.attempt_count == 1
    assert email_record.next_attempt_at is None
    assert email_record.provider_message_id is None
    assert email_record.error_summary == "timeout: provider timed out after submit"

    wecom_record = store.get_scheduled_delivery(DAY, "wecom")
    assert wecom_record is not None
    assert wecom_record.status == "unknown"
    assert wecom_record.attempt_count == 1
    assert wecom_record.next_attempt_at is None
    assert wecom_record.provider_message_id is None
    assert wecom_record.error_summary is not None
    assert "channel_exception" in wecom_record.error_summary
    assert "secret-canary" not in wecom_record.error_summary
    assert "socket timeout" not in wecom_record.error_summary

    wa_record = store.get_scheduled_delivery(DAY, "whatsapp")
    assert wa_record is not None
    assert wa_record.status == "accepted"
    assert wa_record.provider_message_id == "wa-1"
    assert len(email.sent) == len(wecom.sent) == len(whatsapp.sent) == 1

    # Later checks never resend or retry unknown channels.
    clock.advance(timedelta(hours=1))
    later = dispatch_scheduled(
        db_path,
        DAY,
        registry=registry,
        admitted_at=clock.now(),
        renderers=renderers,
        now_fn=clock.now,
        deadline=clock.monotonic() + 1800,
        monotonic_fn=clock.monotonic,
    )
    assert len(email.sent) == len(wecom.sent) == len(whatsapp.sent) == 1
    for name in ("email", "wecom", "whatsapp"):
        out = scheduled_outcomes(later, name)
        assert len(out) == 1
        assert out[0].status == "skipped"
        assert out[0].reason == "terminal"
    assert store.get_scheduled_delivery(DAY, "email") == email_record
    assert store.get_scheduled_delivery(DAY, "wecom") == wecom_record
    assert store.get_scheduled_delivery(DAY, "whatsapp") == wa_record


def scheduled_outcomes_all(outcomes: list[Any]) -> list[Any]:
    return [outcome for outcome in outcomes if outcome.kind == "scheduled"]


# --- t5-b4: permanent failure + version-pinned auth health observer ---


def test_t5_b4_permanent_failure_notifies_observer_for_auth_rejection_only(
    tmp_path: Path,
) -> None:
    from ai_news_agent.delivery.channel import ChannelRegistry, SendResult
    from ai_news_agent.delivery.dispatch import dispatch_scheduled

    db_path = tmp_path / "auth-health.db"
    init_db(db_path)
    store = ScheduleStore(db_path)
    clock = FakeClock(datetime(2026, 12, 26, 8, 0, tzinfo=UTC))
    seed_schedule(store)
    store.save_channel(channel_config("email", fingerprint="fp-email", confirmed_at=clock.now()))
    store.save_channel(channel_config("wecom", fingerprint="fp-wecom", confirmed_at=clock.now()))
    seed_digest(db_path)

    email = FakeChannel(
        identity="fp-email",
        credential_version="cred-v9",
        results=[
            SendResult.permanent(
                error_code="auth_rejected",
                error_summary="provider rejected credentials",
                auth_rejected=True,
            )
        ],
    )
    wecom = FakeChannel(
        identity="fp-wecom",
        credential_version="cred-w2",
        results=[SendResult.unknown(error_code="timeout", error_summary="timed out")],
    )
    observations: list[tuple[Any, ...]] = []
    committed_states: list[tuple[str | None, str | None]] = []

    def observer(*args: Any) -> None:
        observations.append(args)
        con = sqlite3.connect(db_path)
        con.row_factory = sqlite3.Row
        try:
            row = con.execute(
                "SELECT status, provider_message_id FROM delivery_records "
                "WHERE kind='scheduled' AND scheduled_date=? AND channel=?",
                (DAY.isoformat(), args[0]),
            ).fetchone()
        finally:
            con.close()
        committed_states.append(
            (row["status"], row["provider_message_id"]) if row is not None else (None, None)
        )

    registry = ChannelRegistry({"email": email, "wecom": wecom})
    renderers, _ = make_renderers()
    outcomes = dispatch_scheduled(
        db_path,
        DAY,
        registry=registry,
        admitted_at=clock.now(),
        renderers=renderers,
        now_fn=clock.now,
        deadline=clock.monotonic() + 1800,
        monotonic_fn=clock.monotonic,
        health_observer=observer,
    )

    by_channel = {o.channel: o for o in scheduled_outcomes_all(outcomes)}
    assert by_channel["email"].status == "failed"
    assert by_channel["wecom"].status == "unknown"

    email_record = store.get_scheduled_delivery(DAY, "email")
    assert email_record is not None
    assert email_record.status == "failed"
    assert email_record.attempt_count == 1
    assert email_record.next_attempt_at is None
    assert email_record.provider_message_id is None
    assert email_record.error_summary == "auth_rejected: provider rejected credentials"

    # Only the decisive auth rejection is observed, pinned to the pre-send version,
    # and only after the outcome was committed.
    assert observations == [("email", "connector", "cred-v9", False, True)]
    assert committed_states == [("failed", None)]

    # Permanent failure is terminal and never retried or re-observed.
    clock.advance(timedelta(hours=1))
    later = dispatch_scheduled(
        db_path,
        DAY,
        registry=registry,
        admitted_at=clock.now(),
        renderers=renderers,
        now_fn=clock.now,
        deadline=clock.monotonic() + 1800,
        monotonic_fn=clock.monotonic,
        health_observer=observer,
    )
    assert len(email.sent) == 1
    assert observations == [("email", "connector", "cred-v9", False, True)]
    assert scheduled_outcomes(later, "email")[0].status == "skipped"
    assert store.get_scheduled_delivery(DAY, "email") == email_record


def test_t5_b4_accepted_observer_failure_never_changes_delivery_state(
    tmp_path: Path,
) -> None:
    from ai_news_agent.delivery.channel import ChannelRegistry, SendResult
    from ai_news_agent.delivery.dispatch import dispatch_scheduled

    db_path = tmp_path / "observer-fails.db"
    init_db(db_path)
    store = ScheduleStore(db_path)
    clock = FakeClock(datetime(2026, 12, 26, 8, 0, tzinfo=UTC))
    seed_schedule(store)
    store.save_channel(channel_config("email", confirmed_at=clock.now()))
    seed_digest(db_path)

    channel = FakeChannel(
        identity="fp-email",
        credential_version="cred-v3",
        results=[SendResult.accepted("prov-9")],
    )
    observations: list[tuple[Any, ...]] = []

    def observer(*args: Any) -> None:
        observations.append(args)
        raise RuntimeError("health store unavailable")

    outcomes = dispatch_scheduled(
        db_path,
        DAY,
        registry=ChannelRegistry({"email": channel}),
        admitted_at=clock.now(),
        renderers=make_renderers()[0],
        now_fn=clock.now,
        deadline=clock.monotonic() + 1800,
        monotonic_fn=clock.monotonic,
        health_observer=observer,
    )

    email_out = scheduled_outcomes(outcomes)
    assert len(email_out) == 1
    assert email_out[0].status == "accepted"
    record = store.get_scheduled_delivery(DAY, "email")
    assert record is not None
    assert record.status == "accepted"
    assert record.provider_message_id == "prov-9"
    assert record.error_summary is None
    assert observations == [("email", "connector", "cred-v3", True, False)]


def test_t5_b4_channel_contract_validates_redacts_and_locks_destinations() -> None:
    import json
    import pickle

    from ai_news_agent.delivery.channel import (
        ChannelRegistry,
        DeliveryChannel,
        Destination,
        NotReady,
        Ready,
        SendResult,
        Unreadable,
        destination_identity,
        next_destination_fingerprint,
    )

    accepted = SendResult.accepted("prov-1")
    assert accepted.kind == "accepted" and accepted.message_id == "prov-1"
    retryable = SendResult.retryable(
        timedelta(minutes=5), error_code="rate_limited", error_summary="slow down"
    )
    assert retryable.kind == "retryable"
    assert retryable.retry_after == timedelta(minutes=5)
    assert retryable.redacted_error == "rate_limited: slow down"
    permanent = SendResult.permanent(
        error_code="auth_rejected", error_summary="bad login", auth_rejected=True
    )
    assert permanent.auth_rejected is True
    unknown = SendResult.unknown(error_code="timeout")
    assert unknown.kind == "unknown" and unknown.redacted_error == "timeout"

    with pytest.raises(ValueError):
        SendResult.permanent(error_code="raw provider body")
    with pytest.raises(ValueError):
        SendResult.permanent(error_code="timeout", error_summary="line\nbreak")
    with pytest.raises(ValueError):
        SendResult.permanent(error_summary="x" * 201)
    with pytest.raises(ValueError):
        SendResult.retryable(timedelta(seconds=-1), error_code="rate_limited")
    with pytest.raises(ValueError):
        SendResult.retryable(error_code="timeout", auth_rejected=True)  # not rejected? allowed
    with pytest.raises(ValueError):
        SendResult(kind="accepted", message_id="m", auth_rejected=True)
    with pytest.raises(ValueError):
        SendResult(kind="accepted", message_id="m", error_code="timeout")
    with pytest.raises(ValueError):
        SendResult(kind="unknown", auth_rejected=True)
    with pytest.raises(ValueError):
        SendResult(kind="bogus")  # type: ignore[arg-type]

    destination = Destination(
        fingerprint="fp-email",
        credential_version="cred-v1",
        routing={"to": "owner@example.com", "secret": "secret-canary", "nested": {"b": [1, 2]}},
    )
    assert destination.fingerprint == "fp-email"
    assert destination.credential_version == "cred-v1"
    assert destination.routing["nested"] == {"b": (1, 2)}
    assert "secret-canary" not in repr(destination)
    assert "secret-canary" not in str(destination)
    with pytest.raises(AttributeError):
        destination.fingerprint = "other"  # type: ignore[misc]
    with pytest.raises(TypeError):
        destination.routing["to"] = "x"  # type: ignore[index]
    with pytest.raises(TypeError):
        pickle.dumps(destination)
    with pytest.raises(TypeError):
        json.dumps(destination)
    with pytest.raises(ValueError):
        Destination(fingerprint="", routing={})
    with pytest.raises(ValueError):
        Destination(fingerprint="fp", routing={}, credential_version="")

    assert Ready(destination).state == "ready"
    assert NotReady("template missing").state == "not_ready"
    assert Unreadable().state == "unreadable"
    with pytest.raises(ValueError):
        NotReady("  ")
    with pytest.raises(ValueError):
        NotReady("bad\nreason")

    fake = FakeChannel()
    assert isinstance(fake, DeliveryChannel)
    registry = ChannelRegistry({"email": fake})
    assert registry.names() == ("email",)
    assert "email" in registry and "wecom" not in registry
    assert registry.get("email") is fake and registry.get("wecom") is None
    assert len(registry) == 1 and list(registry) == ["email"]
    with pytest.raises(ValueError):
        registry.register("email", fake)
    with pytest.raises(ValueError):
        registry.register("sms", fake)  # type: ignore[arg-type]

    assert destination_identity("fp-email") == "fp-email"
    assert destination_identity("v2:fp-email") == "fp-email"
    assert next_destination_fingerprint("fp-a", previous=None) == "fp-a"
    assert next_destination_fingerprint("fp-a", previous="fp-a") == "fp-a"
    assert next_destination_fingerprint("fp-b", previous="fp-a") == "v1:fp-b"
    assert next_destination_fingerprint("fp-a", previous="v1:fp-b") == "v2:fp-a"


# --- t5-b5: temporary retry spacing/ceiling and saved-digest reuse ---


def test_t5_b5_retry_spacing_honors_provider_wait_and_reuses_saved_digest(
    tmp_path: Path,
) -> None:
    from ai_news_agent.delivery.channel import ChannelRegistry, SendResult
    from ai_news_agent.delivery.dispatch import dispatch_scheduled

    db_path = tmp_path / "retry.db"
    init_db(db_path)
    store = ScheduleStore(db_path)
    clock = FakeClock(datetime(2026, 12, 26, 8, 0, tzinfo=UTC))
    seed_schedule(store)
    store.save_channel(channel_config("email", confirmed_at=clock.now()))
    run_id, digest_id, digest, run = seed_digest(db_path, title="Saved headline")

    channel = FakeChannel(
        identity="fp-email",
        results=[
            SendResult.retryable(
                timedelta(minutes=20),
                error_code="rate_limited",
                error_summary="slow down",
            ),
            SendResult.accepted("prov-2"),
        ],
    )
    registry = ChannelRegistry({"email": channel})
    renderers, renders = make_renderers()

    def call() -> list[Any]:
        return dispatch_scheduled(
            db_path,
            DAY,
            registry=registry,
            admitted_at=clock.now(),
            renderers=renderers,
            now_fn=clock.now,
            deadline=clock.monotonic() + 1800,
            monotonic_fn=clock.monotonic,
        )

    first = scheduled_outcomes(call())[0]
    assert first.status == "retryable"
    assert first.attempt_count == 1
    assert first.next_attempt_at == datetime(2026, 12, 26, 8, 20, tzinfo=UTC)
    record = store.get_scheduled_delivery(DAY, "email")
    assert record is not None
    assert record.status == "retryable"
    assert record.attempt_count == 1
    assert record.next_attempt_at == datetime(2026, 12, 26, 8, 20, tzinfo=UTC)
    assert record.last_attempt_at == datetime(2026, 12, 26, 8, 0, tzinfo=UTC)
    assert record.updated_at == datetime(2026, 12, 26, 8, 0, tzinfo=UTC)
    assert record.error_summary == "rate_limited: slow down"
    assert len(channel.sent) == 1 and len(renders) == 1

    # Not due before the 20 minute provider wait (which exceeds the 15m floor).
    clock.set(datetime(2026, 12, 26, 8, 19, tzinfo=UTC))
    waiting = scheduled_outcomes(call())[0]
    assert waiting.status == "skipped"
    assert waiting.reason == "retry_wait"
    assert len(channel.sent) == 1 and len(renders) == 1
    assert store.get_scheduled_delivery(DAY, "email") == record

    clock.set(datetime(2026, 12, 26, 8, 20, tzinfo=UTC))
    second = scheduled_outcomes(call())[0]
    assert second.status == "accepted"
    assert second.attempt_count == 2
    record2 = store.get_scheduled_delivery(DAY, "email")
    assert record2 is not None
    assert record2.status == "accepted"
    assert record2.attempt_count == 2
    assert record2.provider_message_id == "prov-2"
    assert record2.error_summary is None
    assert record2.next_attempt_at is None
    assert len(channel.sent) == 2
    assert len(renders) == 2
    assert [render[0].entries[0].title for render in renders] == [
        "Saved headline 0",
        "Saved headline 0",
    ]
    assert [render[1].scheduled_date for render in renders] == [DAY, DAY]
    con = sqlite3.connect(db_path)
    try:
        assert con.execute("SELECT COUNT(*) FROM digests").fetchone()[0] == 1
        assert con.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 1
        assert con.execute("SELECT COUNT(*) FROM delivery_records").fetchone()[0] == 1
    finally:
        con.close()


def test_t5_b5_retry_ceiling_exhausts_after_third_rejection(tmp_path: Path) -> None:
    from ai_news_agent.delivery.channel import ChannelRegistry, SendResult
    from ai_news_agent.delivery.dispatch import dispatch_scheduled

    db_path = tmp_path / "exhaust.db"
    init_db(db_path)
    store = ScheduleStore(db_path)
    clock = FakeClock(datetime(2026, 12, 26, 8, 0, tzinfo=UTC))
    seed_schedule(store)
    store.save_channel(channel_config("email", confirmed_at=clock.now()))
    seed_digest(db_path)

    channel = FakeChannel(
        identity="fp-email",
        results=[
            SendResult.retryable(error_code="rate_limited", error_summary="one"),
            SendResult.retryable(error_code="rate_limited", error_summary="two"),
            SendResult.retryable(error_code="rate_limited", error_summary="three"),
            SendResult.accepted("must-not-send"),
        ],
    )
    registry = ChannelRegistry({"email": channel})
    renderers, _ = make_renderers()

    def call() -> list[Any]:
        return scheduled_outcomes(
            dispatch_scheduled(
                db_path,
                DAY,
                registry=registry,
                admitted_at=clock.now(),
                renderers=renderers,
                now_fn=clock.now,
                deadline=clock.monotonic() + 1800,
                monotonic_fn=clock.monotonic,
            )
        )

    first = call()[0]
    assert first.status == "retryable"
    assert first.next_attempt_at == clock.now() + timedelta(minutes=15)
    clock.advance(timedelta(minutes=15))
    second = call()[0]
    assert second.status == "retryable"
    assert second.attempt_count == 2
    assert second.next_attempt_at == clock.now() + timedelta(minutes=60)
    clock.advance(timedelta(minutes=60))
    third = call()[0]
    assert third.status == "failed"
    assert third.attempt_count == 3
    assert third.reason == "attempts_exhausted"
    assert third.next_attempt_at is None
    record = store.get_scheduled_delivery(DAY, "email")
    assert record is not None
    assert record.status == "failed"
    assert record.attempt_count == 3
    assert record.next_attempt_at is None
    assert record.error_summary == "rate_limited: three"
    assert len(channel.sent) == 3

    clock.advance(timedelta(hours=2))
    later = call()[0]
    assert later.status == "skipped"
    assert later.reason == "terminal"
    assert len(channel.sent) == 3


def test_t5_b5_no_remaining_same_day_window_fails_instead_of_retrying(
    tmp_path: Path,
) -> None:
    from ai_news_agent.delivery.channel import ChannelRegistry, SendResult
    from ai_news_agent.delivery.dispatch import dispatch_scheduled

    db_path = tmp_path / "midnight-window.db"
    init_db(db_path)
    store = ScheduleStore(db_path)
    clock = FakeClock(datetime(2026, 12, 26, 23, 0, tzinfo=UTC))
    seed_schedule(store, time_of_day=dt_time(8, 0))
    store.save_channel(channel_config("email", confirmed_at=clock.now()))
    seed_digest(db_path)

    channel = FakeChannel(
        identity="fp-email",
        results=[
            SendResult.retryable(error_code="rate_limited", error_summary="one"),
            SendResult.retryable(error_code="rate_limited", error_summary="two"),
        ],
    )
    registry = ChannelRegistry({"email": channel})
    renderers, _ = make_renderers()

    def call() -> list[Any]:
        return scheduled_outcomes(
            dispatch_scheduled(
                db_path,
                DAY,
                registry=registry,
                admitted_at=clock.now(),
                renderers=renderers,
                now_fn=clock.now,
                deadline=clock.monotonic() + 1800,
                monotonic_fn=clock.monotonic,
            )
        )

    first = call()[0]
    assert first.status == "retryable"
    assert first.next_attempt_at == datetime(2026, 12, 26, 23, 15, tzinfo=UTC)
    clock.set(datetime(2026, 12, 26, 23, 15, tzinfo=UTC))
    second = call()[0]
    assert second.status == "failed"
    assert second.attempt_count == 2
    assert second.reason == "retry_window_closed"
    assert second.next_attempt_at is None
    record = store.get_scheduled_delivery(DAY, "email")
    assert record is not None
    assert record.status == "failed"
    assert record.attempt_count == 2
    assert record.next_attempt_at is None
    assert record.error_summary == "rate_limited: two"
    assert len(channel.sent) == 2


def test_t5_b5_expired_retry_is_reconciled_on_next_check(tmp_path: Path) -> None:
    from ai_news_agent.delivery.channel import ChannelRegistry
    from ai_news_agent.delivery.dispatch import dispatch_scheduled

    db_path = tmp_path / "expired-retry.db"
    init_db(db_path)
    store = ScheduleStore(db_path)
    clock = FakeClock(datetime(2026, 12, 27, 0, 5, tzinfo=UTC))
    seed_schedule(store)
    store.save_channel(channel_config("email", confirmed_at=clock.now() - timedelta(days=1)))
    run_id, digest_id, _, _ = seed_digest(db_path)

    ts = datetime(2026, 12, 26, 23, 30, tzinfo=UTC)
    record = DeliveryRecord(
        kind="scheduled",
        scheduled_date=DAY,
        channel="email",
        digest_id=digest_id,
        destination_fingerprint="fp-email",
        status="retryable",
        attempt_count=1,
        created_at=ts,
        updated_at=ts,
        last_attempt_at=ts,
        next_attempt_at=datetime(2026, 12, 26, 23, 45, tzinfo=UTC),
        error_summary="rate_limited: slow",
    )
    record_id = store.insert_delivery(record)
    channel = FakeChannel(identity="fp-email")

    outcomes = dispatch_scheduled(
        db_path,
        DAY,
        registry=ChannelRegistry({"email": channel}),
        admitted_at=clock.now(),
        renderers=make_renderers()[0],
        now_fn=clock.now,
        deadline=clock.monotonic() + 1800,
        monotonic_fn=clock.monotonic,
    )

    assert channel.sent == []
    recovered = [o for o in outcomes if o.recovered]
    assert len(recovered) == 1
    assert recovered[0].record_id == record_id
    assert recovered[0].status == "failed"
    assert recovered[0].reason == "retry_window_closed"
    stored = store.get_delivery(record_id)
    assert stored is not None
    assert stored.status == "failed"
    assert stored.attempt_count == 1
    assert stored.next_attempt_at is None
    assert stored.error_summary == "rate_limited: slow"
    assert stored.updated_at == clock.now()


# --- t5-b6: midnight first attempts vs retries, and monotonic deadline ---


def test_t5_b6_invocation_admitted_on_date_finishes_first_attempts_after_midnight(
    tmp_path: Path,
) -> None:
    from ai_news_agent.delivery.channel import ChannelRegistry, SendResult
    from ai_news_agent.delivery.dispatch import dispatch_scheduled

    db_path = tmp_path / "midnight-first.db"
    init_db(db_path)
    store = ScheduleStore(db_path)
    admitted_at = datetime(2026, 12, 26, 23, 50, tzinfo=UTC)
    clock = FakeClock(datetime(2026, 12, 27, 0, 5, tzinfo=UTC))
    seed_schedule(store)
    store.save_channel(
        channel_config("email", fingerprint="fp-email", confirmed_at=admitted_at)
    )
    seed_digest(db_path)

    email = FakeChannel(identity="fp-email", results=[SendResult.accepted("late-1")])
    registry = ChannelRegistry({"email": email})
    outcomes = dispatch_scheduled(
        db_path,
        DAY,
        registry=registry,
        admitted_at=admitted_at,
        renderers=make_renderers()[0],
        now_fn=clock.now,
        deadline=clock.monotonic() + 1800,
        monotonic_fn=clock.monotonic,
    )

    email_out = scheduled_outcomes(outcomes)
    assert len(email_out) == 1
    assert email_out[0].status == "accepted"
    assert email_out[0].scheduled_date == DAY
    assert len(email.sent) == 1
    record = store.get_scheduled_delivery(DAY, "email")
    assert record is not None
    assert record.status == "accepted"
    assert record.provider_message_id == "late-1"
    assert record.scheduled_date == DAY
    assert record.last_attempt_at == datetime(2026, 12, 27, 0, 5, tzinfo=UTC)


def test_t5_b6_prior_date_without_same_day_admission_never_starts(
    tmp_path: Path,
) -> None:
    from ai_news_agent.delivery.channel import ChannelRegistry
    from ai_news_agent.delivery.dispatch import dispatch_scheduled

    db_path = tmp_path / "prior-date.db"
    init_db(db_path)
    store = ScheduleStore(db_path)
    clock = FakeClock(datetime(2026, 12, 27, 0, 5, tzinfo=UTC))
    seed_schedule(store)
    store.save_channel(
        channel_config("email", confirmed_at=datetime(2026, 12, 26, 8, 0, tzinfo=UTC))
    )
    seed_digest(db_path)

    email = FakeChannel(identity="fp-email")
    outcomes = dispatch_scheduled(
        db_path,
        DAY,
        registry=ChannelRegistry({"email": email}),
        admitted_at=clock.now(),
        renderers=make_renderers()[0],
        now_fn=clock.now,
        deadline=clock.monotonic() + 1800,
        monotonic_fn=clock.monotonic,
    )

    assert email.sent == []
    email_out = scheduled_outcomes(outcomes)
    assert len(email_out) == 1
    assert email_out[0].status == "skipped"
    assert email_out[0].reason == "not_startable"
    assert store.get_scheduled_delivery(DAY, "email") is None


def test_t5_b6_retry_requires_fresh_same_day_check_after_rendering(
    tmp_path: Path,
) -> None:
    from ai_news_agent.delivery.channel import ChannelRegistry, SendResult
    from ai_news_agent.delivery.dispatch import dispatch_scheduled

    db_path = tmp_path / "midnight-retry.db"
    init_db(db_path)
    store = ScheduleStore(db_path)
    clock = FakeClock(datetime(2026, 12, 26, 23, 55, tzinfo=UTC))
    admitted_at = clock.now()
    seed_schedule(store)
    store.save_channel(
        channel_config("email", confirmed_at=datetime(2026, 12, 26, 8, 0, tzinfo=UTC))
    )
    run_id, digest_id, _, _ = seed_digest(db_path)
    ts = datetime(2026, 12, 26, 23, 40, tzinfo=UTC)
    record_id = store.insert_delivery(
        DeliveryRecord(
            kind="scheduled",
            scheduled_date=DAY,
            channel="email",
            digest_id=digest_id,
            destination_fingerprint="fp-email",
            status="retryable",
            attempt_count=1,
            created_at=ts,
            updated_at=ts,
            last_attempt_at=ts,
            next_attempt_at=datetime(2026, 12, 26, 23, 55, tzinfo=UTC),
            error_summary="rate_limited: slow",
        )
    )
    before = store.get_delivery(record_id)

    def slow_render(digest: Digest, run: ScheduledRun) -> Any:
        clock.advance(timedelta(minutes=10))
        return {"titles": [e.title for e in digest.entries]}

    email = FakeChannel(identity="fp-email", results=[SendResult.accepted("nope")])
    outcomes = dispatch_scheduled(
        db_path,
        DAY,
        registry=ChannelRegistry({"email": email}),
        admitted_at=admitted_at,
        renderers={"email": slow_render, "wecom": slow_render, "whatsapp": slow_render},
        now_fn=clock.now,
        deadline=clock.monotonic() + 1800,
        monotonic_fn=clock.monotonic,
    )

    assert email.sent == []
    email_out = scheduled_outcomes(outcomes)
    assert len(email_out) == 1
    assert email_out[0].status == "skipped"
    assert email_out[0].reason == "not_startable"
    # The claim was never committed; the retryable record is untouched for now.
    assert store.get_delivery(record_id) == before

    # A later check after midnight reconciles the now-expired retry to failed.
    clock.set(datetime(2026, 12, 27, 0, 6, tzinfo=UTC))
    later = dispatch_scheduled(
        db_path,
        DAY,
        registry=ChannelRegistry({"email": email}),
        admitted_at=clock.now(),
        renderers=make_renderers()[0],
        now_fn=clock.now,
        deadline=clock.monotonic() + 1800,
        monotonic_fn=clock.monotonic,
    )
    assert email.sent == []
    recovered = [o for o in later if o.recovered]
    assert len(recovered) == 1
    assert recovered[0].record_id == record_id
    assert recovered[0].status == "failed"
    assert recovered[0].reason == "retry_window_closed"
    final_record = store.get_delivery(record_id)
    assert final_record is not None
    assert final_record.status == "failed"
    assert final_record.next_attempt_at is None
    assert final_record.attempt_count == 1


def test_t5_b6_deadline_blocks_send_and_undoes_unsubmitted_claim(
    tmp_path: Path,
) -> None:
    from ai_news_agent.delivery.channel import ChannelRegistry, SendResult
    from ai_news_agent.delivery.dispatch import dispatch_scheduled

    db_path = tmp_path / "deadline.db"
    init_db(db_path)
    store = ScheduleStore(db_path)
    clock = FakeClock(datetime(2026, 12, 26, 8, 0, tzinfo=UTC))
    seed_schedule(store)
    store.save_channel(channel_config("email", confirmed_at=clock.now()))
    seed_digest(db_path)

    email = FakeChannel(identity="fp-email", results=[SendResult.accepted("late")])
    registry = ChannelRegistry({"email": email})
    renderers, _ = make_renderers()

    # Already past the shared invocation budget: nothing is claimed or sent.
    outcomes = dispatch_scheduled(
        db_path,
        DAY,
        registry=registry,
        admitted_at=clock.now(),
        renderers=renderers,
        now_fn=clock.now,
        deadline=clock.monotonic() - 1,
        monotonic_fn=clock.monotonic,
    )
    assert email.sent == []
    assert scheduled_outcomes(outcomes)[0].status == "skipped"
    assert scheduled_outcomes(outcomes)[0].reason == "deadline"
    assert store.get_scheduled_delivery(DAY, "email") is None
    assert store.list_deliveries() == []

    # Deadline passes after the claim commit but before provider I/O: the known
    # unsubmitted claim is undone and nothing is sent.
    base = clock.monotonic()

    def deadline_after_claim() -> float:
        row = sheet(db_path, channel="email")
        if row is not None and row["status"] == "submitting":
            return base + 1000.0
        return clock.monotonic()

    outcomes2 = dispatch_scheduled(
        db_path,
        DAY,
        registry=registry,
        admitted_at=clock.now(),
        renderers=renderers,
        now_fn=clock.now,
        deadline=base + 60.0,
        monotonic_fn=deadline_after_claim,
    )
    assert email.sent == []
    out = scheduled_outcomes(outcomes2)
    assert len(out) == 1
    assert out[0].status == "skipped"
    assert out[0].reason == "deadline"
    assert store.get_scheduled_delivery(DAY, "email") is None
    assert store.list_deliveries() == []

    # With a valid budget the same first attempt still succeeds afterwards.
    outcomes3 = dispatch_scheduled(
        db_path,
        DAY,
        registry=registry,
        admitted_at=clock.now(),
        renderers=renderers,
        now_fn=clock.now,
        deadline=base + 1800.0,
        monotonic_fn=clock.monotonic,
    )
    assert len(email.sent) == 1
    assert scheduled_outcomes(outcomes3)[0].status == "accepted"


# --- t5-b7: readiness and confirmation skips never block or consume ---


def test_t5_b7_unconfirmed_not_ready_disabled_channels_are_skipped_without_attempts(
    tmp_path: Path,
) -> None:
    from ai_news_agent.delivery.channel import ChannelRegistry, NotReady
    from ai_news_agent.delivery.dispatch import dispatch_scheduled

    db_path = tmp_path / "skips.db"
    init_db(db_path)
    store = ScheduleStore(db_path)
    clock = FakeClock(datetime(2026, 12, 26, 8, 0, tzinfo=UTC))
    seed_schedule(store)
    store.save_channel(
        channel_config("email", fingerprint="fp-email", confirmed_at=None, enabled=False)
    )
    store.save_channel(
        channel_config("wecom", fingerprint="fp-wecom", confirmed_at=None, enabled=True)
    )
    store.save_channel(
        channel_config("whatsapp", fingerprint="fp-whatsapp", confirmed_at=clock.now())
    )
    seed_digest(db_path)

    email = FakeChannel(identity="fp-email")
    wecom = FakeChannel(identity="fp-wecom")
    whatsapp = FakeChannel(
        identity="fp-whatsapp",
        readiness_results=[NotReady("approved template missing")],
    )
    registry = ChannelRegistry(
        {"email": email, "wecom": wecom, "whatsapp": whatsapp}
    )
    outcomes = dispatch_scheduled(
        db_path,
        DAY,
        registry=registry,
        admitted_at=clock.now(),
        renderers=make_renderers()[0],
        now_fn=clock.now,
        deadline=clock.monotonic() + 1800,
        monotonic_fn=clock.monotonic,
    )

    by_channel = {o.channel: o for o in scheduled_outcomes_all(outcomes)}
    assert by_channel["email"].status == "skipped"
    assert by_channel["email"].reason == "disabled"
    assert by_channel["wecom"].status == "skipped"
    assert by_channel["wecom"].reason == "unconfirmed"
    assert by_channel["whatsapp"].status == "skipped"
    assert by_channel["whatsapp"].reason == "not_ready"
    assert by_channel["whatsapp"].detail == "approved template missing"
    assert email.readiness_calls == 0
    assert wecom.readiness_calls == 0
    assert whatsapp.readiness_calls == 1
    assert email.sent == [] and wecom.sent == [] and whatsapp.sent == []
    assert store.list_deliveries() == []
    for channel_name in ("email", "wecom", "whatsapp"):
        assert store.get_scheduled_delivery(DAY, channel_name) is None


def test_t5_b7_unreadable_and_raising_readiness_isolated_from_siblings(
    tmp_path: Path,
) -> None:
    from ai_news_agent.delivery.channel import ChannelRegistry, SendResult, Unreadable
    from ai_news_agent.delivery.dispatch import dispatch_scheduled

    db_path = tmp_path / "unreadable.db"
    init_db(db_path)
    store = ScheduleStore(db_path)
    clock = FakeClock(datetime(2026, 12, 26, 8, 0, tzinfo=UTC))
    seed_schedule(store)
    store.save_channel(channel_config("email", fingerprint="fp-email", confirmed_at=clock.now()))
    store.save_channel(channel_config("wecom", fingerprint="fp-wecom", confirmed_at=clock.now()))
    store.save_channel(
        channel_config("whatsapp", fingerprint="fp-whatsapp", confirmed_at=clock.now())
    )
    seed_digest(db_path)

    email = FakeChannel(
        identity="fp-email", readiness_results=[Unreadable()]
    )
    wecom = FakeChannel(identity="fp-wecom", results=[SendResult.accepted("wecom-ok")])

    def broken_readiness(ch: Any, config: Any, count: int) -> None:
        raise RuntimeError("secret store exploded")

    whatsapp = FakeChannel(identity="fp-whatsapp")
    whatsapp.on_readiness = broken_readiness
    registry = ChannelRegistry(
        {"email": email, "wecom": wecom, "whatsapp": whatsapp}
    )
    outcomes = dispatch_scheduled(
        db_path,
        DAY,
        registry=registry,
        admitted_at=clock.now(),
        renderers=make_renderers()[0],
        now_fn=clock.now,
        deadline=clock.monotonic() + 1800,
        monotonic_fn=clock.monotonic,
    )

    by_channel = {o.channel: o for o in scheduled_outcomes_all(outcomes)}
    assert by_channel["email"].status == "skipped"
    assert by_channel["email"].reason == "unreadable"
    assert by_channel["whatsapp"].status == "skipped"
    assert by_channel["whatsapp"].reason == "unreadable"
    assert by_channel["wecom"].status == "accepted"
    assert email.sent == [] and whatsapp.sent == []
    assert len(wecom.sent) == 1
    assert store.get_scheduled_delivery(DAY, "email") is None
    assert store.get_scheduled_delivery(DAY, "whatsapp") is None
    wecom_record = store.get_scheduled_delivery(DAY, "wecom")
    assert wecom_record is not None and wecom_record.status == "accepted"


# --- t5-b8: save_channel pending cancellation and confirmation reset ---


def test_t5_b8_destination_change_cancels_pending_retries_and_resets_confirmation(
    tmp_path: Path,
) -> None:
    from ai_news_agent.delivery.channel import next_destination_fingerprint

    db_path = tmp_path / "save-channel.db"
    init_db(db_path)
    store = ScheduleStore(db_path)
    run_id, digest_id, _, _ = seed_digest(db_path)
    t0 = datetime(2026, 12, 26, 7, 0, tzinfo=UTC)

    store.save_channel(
        channel_config("email", fingerprint="fp-a", confirmed_at=t0, enabled=True),
        at=t0,
    )
    saved = store.get_channel("email")
    assert saved is not None
    assert saved.destination_fingerprint == "fp-a"
    assert saved.confirmed_at == t0

    days = {
        "pending": DAY,
        "retryable": DAY + timedelta(days=1),
        "accepted": DAY - timedelta(days=1),
        "unknown": DAY - timedelta(days=2),
        "submitting": DAY - timedelta(days=3),
        "failed": DAY - timedelta(days=4),
    }
    for day in days.values():
        if day != DAY:
            store.save_run(ScheduledRun(scheduled_date=day, status="pending"))
    store.save_run(ScheduledRun(scheduled_date=DAY + timedelta(days=2), status="pending"))
    store.save_channel(
        channel_config("wecom", fingerprint="fp-wecom", confirmed_at=t0, enabled=True),
        at=t0,
    )
    statuses = {
        "pending": "pending",
        "retryable": "retryable",
        "accepted": "accepted",
        "unknown": "unknown",
        "submitting": "submitting",
        "failed": "failed",
    }
    email_ids: dict[str, int] = {}
    for key, status in statuses.items():
        day = days[key]
        ts = t0
        record = DeliveryRecord(
            kind="scheduled",
            scheduled_date=day,
            channel="email",
            digest_id=digest_id,
            destination_fingerprint="fp-a",
            status=status,
            attempt_count=0 if status == "pending" else 1,
            created_at=ts,
            updated_at=ts,
            last_attempt_at=None if status == "pending" else ts,
            next_attempt_at=ts + timedelta(minutes=15) if status in ("pending", "retryable") else None,
            provider_message_id="prov-a" if status == "accepted" else None,
        )
        email_ids[key] = store.insert_delivery(record)
    wecom_id = store.insert_delivery(
        DeliveryRecord(
            kind="scheduled",
            scheduled_date=DAY + timedelta(days=2),
            channel="wecom",
            digest_id=digest_id,
            destination_fingerprint="fp-wecom",
            status="retryable",
            attempt_count=1,
            created_at=t0,
            updated_at=t0,
            last_attempt_at=t0,
            next_attempt_at=t0 + timedelta(minutes=15),
        )
    )
    untouched = {
        key: store.get_delivery(email_ids[key])
        for key in ("accepted", "unknown", "submitting", "failed")
    }
    wecom_before = store.get_delivery(wecom_id)

    change_at = datetime(2026, 12, 26, 7, 30, tzinfo=UTC)
    store.save_channel(
        channel_config("email", fingerprint="fp-b", confirmed_at=change_at, enabled=True),
        at=change_at,
    )
    changed = store.get_channel("email")
    assert changed is not None
    assert changed.destination_fingerprint == next_destination_fingerprint(
        "fp-b", previous="fp-a"
    )
    assert changed.destination_fingerprint == "v1:fp-b"
    assert changed.confirmed_at is None
    assert changed.enabled is True

    for key in ("pending", "retryable"):
        record = store.get_delivery(email_ids[key])
        assert record is not None
        assert record.status == "cancelled"
        assert record.next_attempt_at is None
        assert record.error_summary == "destination_changed"
        assert record.updated_at == change_at
    for key, before in untouched.items():
        assert store.get_delivery(email_ids[key]) == before
    assert store.get_delivery(wecom_id) == wecom_before

    # An unchanged destination keeps a newer valid confirmation even when an
    # old retry record for a different fingerprint exists.
    t2 = datetime(2026, 12, 26, 8, 0, tzinfo=UTC)
    store.save_channel(
        channel_config("email", fingerprint="fp-b", confirmed_at=t2, enabled=True),
        at=t2,
    )
    confirmed_b = store.get_channel("email")
    assert confirmed_b is not None
    assert confirmed_b.destination_fingerprint == "v1:fp-b"
    assert confirmed_b.confirmed_at == t2
    store.save_run(ScheduledRun(scheduled_date=DAY + timedelta(days=3), status="pending"))
    old_retry_id = store.insert_delivery(
        DeliveryRecord(
            kind="scheduled",
            scheduled_date=DAY + timedelta(days=3),
            channel="email",
            digest_id=digest_id,
            destination_fingerprint="fp-a",
            status="retryable",
            attempt_count=1,
            created_at=t2,
            updated_at=t2,
            last_attempt_at=t2,
            next_attempt_at=t2 + timedelta(minutes=15),
        )
    )
    t3 = datetime(2026, 12, 26, 8, 5, tzinfo=UTC)
    store.save_channel(
        channel_config("email", fingerprint="fp-b", confirmed_at=None, enabled=True),
        at=t3,
    )
    still_confirmed = store.get_channel("email")
    assert still_confirmed is not None
    assert still_confirmed.destination_fingerprint == "v1:fp-b"
    assert still_confirmed.confirmed_at == t2
    old_retry = store.get_delivery(old_retry_id)
    assert old_retry is not None and old_retry.status == "cancelled"

    # Returning to A (A -> B -> A) gets a fresh version, not the old fingerprint.
    back_at = datetime(2026, 12, 26, 8, 10, tzinfo=UTC)
    store.save_channel(
        channel_config("email", fingerprint="fp-a", confirmed_at=t2, enabled=True),
        at=back_at,
    )
    back = store.get_channel("email")
    assert back is not None
    assert back.destination_fingerprint == "v2:fp-a"
    assert back.destination_fingerprint != "fp-a"
    assert back.confirmed_at is None


def test_t5_b8_save_channel_change_rolls_back_atomically_on_bound_connection(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "save-channel-atomic.db"
    init_db(db_path)
    store = ScheduleStore(db_path)
    _, digest_id, _, _ = seed_digest(db_path)
    t0 = datetime(2026, 12, 26, 7, 0, tzinfo=UTC)
    store.save_channel(
        channel_config("email", fingerprint="fp-a", confirmed_at=t0, enabled=True),
        at=t0,
    )
    record_id = store.insert_delivery(
        DeliveryRecord(
            kind="scheduled",
            scheduled_date=DAY,
            channel="email",
            digest_id=digest_id,
            destination_fingerprint="fp-a",
            status="retryable",
            attempt_count=1,
            created_at=t0,
            updated_at=t0,
            last_attempt_at=t0,
            next_attempt_at=t0 + timedelta(minutes=15),
        )
    )
    before_channel = store.get_channel("email")
    before_record = store.get_delivery(record_id)

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        conn.execute("BEGIN IMMEDIATE")
        bound = ScheduleStore(db_path, conn=conn)
        bound.save_channel(
            channel_config("email", fingerprint="fp-b", confirmed_at=None, enabled=True),
            at=datetime(2026, 12, 26, 7, 30, tzinfo=UTC),
        )
        assert conn.in_transaction
        assert bound.get_channel("email").destination_fingerprint == "v1:fp-b"
        assert bound.get_delivery(record_id).status == "cancelled"
        conn.rollback()
    finally:
        conn.close()

    assert store.get_channel("email") == before_channel
    assert store.get_delivery(record_id) == before_record


# --- t5-b9: live destination change before retry, at send boundary, in flight ---


def _raw_exec(db_path: Path, sql: str, params: tuple[Any, ...] = ()) -> None:
    con = sqlite3.connect(db_path)
    try:
        con.execute(sql, params)
        con.commit()
    finally:
        con.close()


def test_t5_b9_retry_destination_drift_cancels_before_sending_to_either(
    tmp_path: Path,
) -> None:
    from ai_news_agent.delivery.channel import ChannelRegistry, SendResult
    from ai_news_agent.delivery.dispatch import dispatch_scheduled

    db_path = tmp_path / "drift-before-retry.db"
    init_db(db_path)
    store = ScheduleStore(db_path)
    clock = FakeClock(datetime(2026, 12, 26, 8, 0, tzinfo=UTC))
    seed_schedule(store)
    store.save_channel(channel_config("email", fingerprint="fp-a", confirmed_at=clock.now()))
    seed_digest(db_path)

    channel = FakeChannel(
        identity="fp-a",
        results=[
            SendResult.retryable(error_code="rate_limited", error_summary="one"),
            SendResult.accepted("must-not-send"),
        ],
    )
    registry = ChannelRegistry({"email": channel})
    renderers, _ = make_renderers()

    def call() -> list[Any]:
        return dispatch_scheduled(
            db_path,
            DAY,
            registry=registry,
            admitted_at=clock.now(),
            renderers=renderers,
            now_fn=clock.now,
            deadline=clock.monotonic() + 1800,
            monotonic_fn=clock.monotonic,
        )

    first = scheduled_outcomes(call())[0]
    assert first.status == "retryable"
    assert len(channel.sent) == 1

    # A credential/destination edit outside save_channel changes the live
    # identity while the persisted row and pending retry still point at A.
    clock.set(datetime(2026, 12, 26, 8, 15, tzinfo=UTC))
    _raw_exec(
        db_path,
        "UPDATE delivery_channels SET destination_fingerprint = ? WHERE channel = 'email'",
        ("v1:fp-b",),
    )
    channel.identity = "fp-b"

    second = scheduled_outcomes(call())[0]
    assert second.status == "cancelled"
    assert second.reason == "destination_changed"
    assert second.attempt_count == 1
    assert len(channel.sent) == 1
    record = store.get_scheduled_delivery(DAY, "email")
    assert record is not None
    assert record.status == "cancelled"
    assert record.attempt_count == 1
    assert record.next_attempt_at is None
    assert record.error_summary == "destination_changed"
    assert record.updated_at == clock.now()

    # Even if the new destination later becomes confirmed, today's cancelled
    # slot stays terminal and sends to neither address.
    clock.set(datetime(2026, 12, 26, 8, 30, tzinfo=UTC))
    store.save_channel(
        channel_config("email", fingerprint="fp-b", confirmed_at=clock.now(), enabled=True),
        at=clock.now(),
    )
    third = scheduled_outcomes(call())[0]
    assert third.status == "skipped"
    assert third.reason == "terminal"
    assert len(channel.sent) == 1


def test_t5_b9_live_change_between_claim_and_send_cancels_unsubmitted_claim(
    tmp_path: Path,
) -> None:
    from ai_news_agent.delivery.channel import (
        ChannelRegistry,
        Destination,
        Ready,
        SendResult,
    )
    from ai_news_agent.delivery.dispatch import dispatch_scheduled

    db_path = tmp_path / "boundary-change.db"
    init_db(db_path)
    store = ScheduleStore(db_path)
    clock = FakeClock(datetime(2026, 12, 26, 8, 0, tzinfo=UTC))
    seed_schedule(store)
    store.save_channel(channel_config("email", fingerprint="fp-email", confirmed_at=clock.now()))
    seed_digest(db_path)

    channel = FakeChannel(
        identity="fp-email",
        results=[SendResult.accepted("must-not-send")],
    )
    channel.readiness_results = [
        lambda config: Ready(
            Destination(
                fingerprint="fp-email",
                credential_version="cred-v1",
                routing={"to": "owner@example.com"},
            )
        ),
        lambda config: Ready(
            Destination(
                fingerprint="fp-new",
                credential_version="cred-v2",
                routing={"to": "new@example.com"},
            )
        ),
    ]
    outcomes = dispatch_scheduled(
        db_path,
        DAY,
        registry=ChannelRegistry({"email": channel}),
        admitted_at=clock.now(),
        renderers=make_renderers()[0],
        now_fn=clock.now,
        deadline=clock.monotonic() + 1800,
        monotonic_fn=clock.monotonic,
    )

    assert channel.sent == []
    email_out = scheduled_outcomes(outcomes)
    assert len(email_out) == 1
    assert email_out[0].status == "cancelled"
    assert email_out[0].reason == "destination_changed"
    assert email_out[0].attempt_count == 0
    record = store.get_scheduled_delivery(DAY, "email")
    assert record is not None
    assert record.status == "cancelled"
    assert record.attempt_count == 0
    assert record.next_attempt_at is None
    assert record.error_summary == "destination_changed"
    assert record.last_attempt_at is None


def test_t5_b9_in_flight_destination_change_cancels_retry_but_keeps_accepted(
    tmp_path: Path,
) -> None:
    from ai_news_agent.delivery.channel import ChannelRegistry, SendResult
    from ai_news_agent.delivery.dispatch import dispatch_scheduled

    # Case 1: retryable rejection while the destination changed in flight.
    db_path = tmp_path / "inflight-retryable.db"
    init_db(db_path)
    store = ScheduleStore(db_path)
    clock = FakeClock(datetime(2026, 12, 26, 8, 0, tzinfo=UTC))
    seed_schedule(store)
    store.save_channel(channel_config("email", fingerprint="fp-email", confirmed_at=clock.now()))
    seed_digest(db_path)
    channel = FakeChannel(
        identity="fp-email",
        results=[
            SendResult.retryable(error_code="rate_limited", error_summary="one"),
            SendResult.retryable(error_code="rate_limited", error_summary="two"),
            SendResult.accepted("must-not-send"),
        ],
    )

    def change_destination_during_send(ch: Any, message: Any, destination: Any) -> None:
        _raw_exec(
            db_path,
            "UPDATE delivery_channels SET destination_fingerprint = ? WHERE channel = 'email'",
            ("v1:fp-new",),
        )

    registry = ChannelRegistry({"email": channel})
    renderers, _ = make_renderers()

    def call() -> list[Any]:
        return scheduled_outcomes(
            dispatch_scheduled(
                db_path,
                DAY,
                registry=registry,
                admitted_at=clock.now(),
                renderers=renderers,
                now_fn=clock.now,
                deadline=clock.monotonic() + 1800,
                monotonic_fn=clock.monotonic,
            )
        )

    first = call()[0]
    assert first.status == "retryable"
    clock.set(datetime(2026, 12, 26, 8, 15, tzinfo=UTC))
    channel.on_send = change_destination_during_send
    second = call()[0]
    assert second.status == "cancelled"
    assert second.reason == "destination_changed"
    assert len(channel.sent) == 2
    record = store.get_scheduled_delivery(DAY, "email")
    assert record is not None
    assert record.status == "cancelled"
    assert record.attempt_count == 2
    assert record.next_attempt_at is None
    assert record.error_summary == "destination_changed"
    clock.advance(timedelta(minutes=5))
    third = call()[0]
    assert third.status == "skipped"
    assert third.reason == "terminal"
    assert len(channel.sent) == 2

    # Case 2: acceptance is terminal even if the destination changed in flight.
    db_path2 = tmp_path / "inflight-accepted.db"
    init_db(db_path2)
    store2 = ScheduleStore(db_path2)
    clock2 = FakeClock(datetime(2026, 12, 26, 8, 0, tzinfo=UTC))
    seed_schedule(store2)
    store2.save_channel(
        channel_config("email", fingerprint="fp-email", confirmed_at=clock2.now())
    )
    seed_digest(db_path2)
    accepted_channel = FakeChannel(
        identity="fp-email", results=[SendResult.accepted("prov-old")]
    )

    def change_destination_during_accept(ch: Any, message: Any, destination: Any) -> None:
        _raw_exec(
            db_path2,
            "UPDATE delivery_channels SET destination_fingerprint = ? WHERE channel = 'email'",
            ("v1:fp-new",),
        )

    accepted_channel.on_send = change_destination_during_accept
    outcomes = dispatch_scheduled(
        db_path2,
        DAY,
        registry=ChannelRegistry({"email": accepted_channel}),
        admitted_at=clock2.now(),
        renderers=make_renderers()[0],
        now_fn=clock2.now,
        deadline=clock2.monotonic() + 1800,
        monotonic_fn=clock2.monotonic,
    )
    accepted_out = scheduled_outcomes(outcomes)[0]
    assert accepted_out.status == "accepted"
    record2 = store2.get_scheduled_delivery(DAY, "email")
    assert record2 is not None
    assert record2.status == "accepted"
    assert record2.provider_message_id == "prov-old"


def test_t5_b9_finalize_only_updates_same_submitting_id_and_attempt(
    tmp_path: Path,
) -> None:
    from ai_news_agent.delivery.channel import ChannelRegistry, SendResult
    from ai_news_agent.delivery.dispatch import dispatch_scheduled

    # Status changed externally while the send was in flight.
    db_path = tmp_path / "finalize-status.db"
    init_db(db_path)
    store = ScheduleStore(db_path)
    clock = FakeClock(datetime(2026, 12, 26, 8, 0, tzinfo=UTC))
    seed_schedule(store)
    store.save_channel(channel_config("email", confirmed_at=clock.now()))
    seed_digest(db_path)
    channel = FakeChannel(identity="fp-email", results=[SendResult.accepted("ours")])

    def external_status(ch: Any, message: Any, destination: Any) -> None:
        _raw_exec(
            db_path,
            """
            UPDATE delivery_records
            SET status = 'failed', error_summary = 'external', provider_message_id = 'ext'
            WHERE kind = 'scheduled' AND scheduled_date = ? AND channel = 'email'
            """,
            (DAY.isoformat(),),
        )

    channel.on_send = external_status
    outcomes = dispatch_scheduled(
        db_path,
        DAY,
        registry=ChannelRegistry({"email": channel}),
        admitted_at=clock.now(),
        renderers=make_renderers()[0],
        now_fn=clock.now,
        deadline=clock.monotonic() + 1800,
        monotonic_fn=clock.monotonic,
    )
    assert scheduled_outcomes(outcomes)[0].status == "failed"
    record = store.get_scheduled_delivery(DAY, "email")
    assert record is not None
    assert record.status == "failed"
    assert record.error_summary == "external"
    assert record.provider_message_id == "ext"

    # Same id but a different attempt count while still submitting.
    db_path2 = tmp_path / "finalize-attempt.db"
    init_db(db_path2)
    store2 = ScheduleStore(db_path2)
    clock2 = FakeClock(datetime(2026, 12, 26, 8, 0, tzinfo=UTC))
    seed_schedule(store2)
    store2.save_channel(channel_config("email", confirmed_at=clock2.now()))
    seed_digest(db_path2)
    channel2 = FakeChannel(identity="fp-email", results=[SendResult.accepted("ours")])

    def external_attempt(ch: Any, message: Any, destination: Any) -> None:
        _raw_exec(
            db_path2,
            """
            UPDATE delivery_records SET attempt_count = 2, updated_at = updated_at
            WHERE kind = 'scheduled' AND scheduled_date = ? AND channel = 'email'
            """,
            (DAY.isoformat(),),
        )

    channel2.on_send = external_attempt
    dispatch_scheduled(
        db_path2,
        DAY,
        registry=ChannelRegistry({"email": channel2}),
        admitted_at=clock2.now(),
        renderers=make_renderers()[0],
        now_fn=clock2.now,
        deadline=clock2.monotonic() + 1800,
        monotonic_fn=clock2.monotonic,
    )
    record2 = store2.get_scheduled_delivery(DAY, "email")
    assert record2 is not None
    assert record2.status == "submitting"
    assert record2.attempt_count == 2
    assert record2.provider_message_id is None
    assert record2.error_summary is None


# --- t5-b10: fixed one-shot tests isolated, incl. live vs orphan test lock ---


def test_t5_b10_send_test_uses_fixed_sample_own_record_and_never_retries(
    tmp_path: Path,
) -> None:
    from ai_news_agent.delivery.channel import ChannelRegistry, SendResult
    from ai_news_agent.delivery.dispatch import send_test

    db_path = tmp_path / "send-test.db"
    init_db(db_path)
    store = ScheduleStore(db_path)
    clock = FakeClock(datetime(2026, 12, 26, 8, 0, tzinfo=UTC))
    # Complete but inactive draft: disabled and unconfirmed may still send a sample.
    store.save_channel(
        channel_config("email", fingerprint="fp-email", confirmed_at=None, enabled=False)
    )

    channel = FakeChannel(
        identity="fp-email",
        credential_version="cred-v4",
        results=[
            SendResult.accepted("test-prov-1"),
            SendResult.retryable(error_code="rate_limited", error_summary="busy"),
            SendResult.permanent(
                error_code="auth_rejected",
                error_summary="bad login",
                auth_rejected=True,
            ),
            SendResult.unknown(error_code="timeout", error_summary="timed out"),
        ],
    )
    sample_calls: list[ChannelName] = []

    def sample(channel_name: ChannelName) -> Any:
        sample_calls.append(channel_name)
        return {"sample": True, "channel": channel_name}

    observations: list[tuple[Any, ...]] = []
    registry = ChannelRegistry({"email": channel})

    def call() -> Any:
        return send_test(
            "email",
            db_path,
            registry=registry,
            sample_message=sample,
            now_fn=clock.now,
            deadline=clock.monotonic() + 1800,
            monotonic_fn=clock.monotonic,
            health_observer=lambda *args: observations.append(args),
        )

    first = call()
    assert first.kind == "test"
    assert first.status == "accepted"
    assert first.attempt_count == 1
    assert first.record_id is not None
    assert sample_calls == ["email"]
    assert channel.sent[0][0] == {"sample": True, "channel": "email"}
    assert channel.sent[0][1].fingerprint == "fp-email"
    assert channel.sent[0][1].credential_version == "cred-v4"
    first_record = store.get_delivery(first.record_id)
    assert first_record is not None
    assert first_record.kind == "test"
    assert first_record.scheduled_date is None
    assert first_record.digest_id is None
    assert first_record.status == "accepted"
    assert first_record.attempt_count == 1
    assert first_record.provider_message_id == "test-prov-1"
    assert first_record.destination_fingerprint == "fp-email"
    assert first_record.next_attempt_at is None
    assert observations == [("email", "test", "cred-v4", True, False)]
    assert store.get_scheduled_delivery(DAY, "email") is None
    assert store.list_deliveries(kind="scheduled") == []

    # Retryable test result becomes failed and is never retried automatically.
    clock.advance(timedelta(minutes=1))
    second = call()
    assert second.status == "failed"
    assert second.attempt_count == 1
    assert second.record_id != first.record_id
    second_record = store.get_delivery(second.record_id)
    assert second_record is not None
    assert second_record.kind == "test"
    assert second_record.status == "failed"
    assert second_record.attempt_count == 1
    assert second_record.error_summary == "rate_limited: busy"
    assert second_record.next_attempt_at is None
    assert len(channel.sent) == 2
    assert len(observations) == 1

    # Auth rejection on a test is observed for the test kind with the version.
    clock.advance(timedelta(minutes=1))
    third = call()
    assert third.status == "failed"
    assert observations[-1] == ("email", "test", "cred-v4", False, True)
    third_record = store.get_delivery(third.record_id)
    assert third_record is not None
    assert third_record.status == "failed"
    assert third_record.error_summary == "auth_rejected: bad login"

    # Unknown test outcome is isolated and never observed.
    clock.advance(timedelta(minutes=1))
    before_obs = len(observations)
    fourth = call()
    assert fourth.status == "unknown"
    assert len(observations) == before_obs
    fourth_record = store.get_delivery(fourth.record_id)
    assert fourth_record is not None
    assert fourth_record.status == "unknown"
    assert fourth_record.error_summary == "timeout: timed out"
    assert len(channel.sent) == 4
    assert len(store.list_deliveries(kind="test")) == 4
    assert store.list_deliveries(kind="scheduled") == []

    # A draft without a persisted fingerprint can still test; the record pins
    # the live destination fingerprint for later confirmation.
    store.save_channel(
        channel_config("email", fingerprint=None, confirmed_at=None, enabled=False),
        at=clock.now(),
    )
    channel.results = [SendResult.accepted("test-prov-2")]
    fifth = call()
    assert fifth.status == "accepted"
    fifth_record = store.get_delivery(fifth.record_id)
    assert fifth_record is not None
    # The channel has version history, so the saved destination is versioned.
    assert fifth_record.destination_fingerprint == "v1:fp-email"


def test_accepted_test_saves_an_unset_destination_with_its_version(
    tmp_path: Path,
) -> None:
    from ai_news_agent.delivery.channel import ChannelRegistry
    from ai_news_agent.delivery.dispatch import confirm_test, send_test

    db_path = tmp_path / "send-test-unset.db"
    init_db(db_path)
    store = ScheduleStore(db_path)
    clock = FakeClock(datetime(2026, 12, 26, 8, 0, tzinfo=UTC))
    for fingerprint in ("fp-old", None):
        store.save_channel(
            channel_config("email", fingerprint=fingerprint, enabled=False),
            at=clock.now(),
        )
    registry = ChannelRegistry({"email": FakeChannel(identity="fp-email")})

    sent = send_test(
        "email",
        db_path,
        registry=registry,
        sample_message=lambda name: {"sample": name},
        now_fn=clock.now,
    )

    saved = store.get_channel("email")
    assert saved.destination_fingerprint == "v1:fp-email"
    assert store.get_delivery(sent.record_id).destination_fingerprint == "v1:fp-email"
    assert confirm_test("email", db_path, registry=registry, now_fn=clock.now).confirmed


@pytest.mark.parametrize(
    ("initial", "during_send"),
    [
        ("fp-email", (None,)),
        ("fp-email", ("fp-b", None)),
        (None, ("fp-b", None)),
    ],
    ids=["set-then-cleared", "set-moved-then-cleared", "unset-moved-then-cleared"],
)
def test_acceptance_does_not_adopt_a_destination_that_moved_during_the_test(
    tmp_path: Path, initial: str | None, during_send: tuple[str | None, ...]
) -> None:
    from ai_news_agent.delivery.channel import ChannelRegistry
    from ai_news_agent.delivery.dispatch import confirm_test, send_test

    db_path = tmp_path / "send-test-moved.db"
    init_db(db_path)
    store = ScheduleStore(db_path)

    def save(fingerprint: str | None) -> None:
        store.save_channel(
            channel_config("email", fingerprint=fingerprint, enabled=False)
        )

    def move(*args: Any) -> None:
        for fingerprint in during_send:
            save(fingerprint)

    save(initial)
    channel = FakeChannel(identity="fp-email")
    channel.on_send = move
    registry = ChannelRegistry({"email": channel})

    sent = send_test(
        "email",
        db_path,
        registry=registry,
        sample_message=lambda name: {"sample": name},
    )

    assert sent.status == "accepted"
    assert store.get_channel("email").destination_fingerprint is None
    assert store.get_delivery(sent.record_id).destination_fingerprint == "fp-email"
    save("fp-email")
    confirmed = confirm_test(
        "email", db_path, registry=registry, test_id=sent.record_id
    )
    assert not confirmed.confirmed


def test_acceptance_is_recorded_when_the_channel_row_is_invalid(
    tmp_path: Path,
) -> None:
    from ai_news_agent.delivery.channel import ChannelRegistry
    from ai_news_agent.delivery.dispatch import send_test

    db_path = tmp_path / "send-test-damaged.db"
    init_db(db_path)
    store = ScheduleStore(db_path)
    store.save_channel(channel_config("email", fingerprint=None, enabled=False))
    channel = FakeChannel(identity="fp-email")
    channel.on_send = lambda *args: _raw_exec(
        db_path,
        "UPDATE delivery_channels SET settings_json = 'x' WHERE channel = ?",
        ("email",),
    )

    sent = send_test(
        "email",
        db_path,
        registry=ChannelRegistry({"email": channel}),
        sample_message=lambda name: {"sample": name},
    )

    assert sent.status == "accepted"
    record = store.get_delivery(sent.record_id)
    assert (record.status, record.destination_fingerprint) == ("accepted", "fp-email")


def test_t5_b10_test_observer_failure_never_changes_test_state(tmp_path: Path) -> None:
    from ai_news_agent.delivery.channel import ChannelRegistry, SendResult
    from ai_news_agent.delivery.dispatch import send_test

    db_path = tmp_path / "send-test-observer.db"
    init_db(db_path)
    store = ScheduleStore(db_path)
    clock = FakeClock(datetime(2026, 12, 26, 8, 0, tzinfo=UTC))
    store.save_channel(channel_config("email", confirmed_at=None, enabled=False))
    channel = FakeChannel(
        identity="fp-email",
        credential_version="cred-v7",
        results=[
            SendResult.permanent(
                error_code="auth_rejected",
                error_summary="bad login",
                auth_rejected=True,
            )
        ],
    )
    seen: list[tuple[Any, ...]] = []

    def observer(*args: Any) -> None:
        seen.append(args)
        raise RuntimeError("health down")

    outcome = send_test(
        "email",
        db_path,
        registry=ChannelRegistry({"email": channel}),
        sample_message=lambda name: {"sample": name},
        now_fn=clock.now,
        health_observer=observer,
    )
    assert outcome.status == "failed"
    record = store.get_delivery(outcome.record_id)
    assert record is not None
    assert record.status == "failed"
    assert record.error_summary == "auth_rejected: bad login"
    assert seen == [("email", "test", "cred-v7", False, True)]


def test_t5_b10_live_test_lock_blocks_orphan_recovery_and_busy_tests(
    tmp_path: Path,
) -> None:
    from filelock import FileLock

    from ai_news_agent.delivery.channel import ChannelRegistry, SendResult
    from ai_news_agent.delivery.dispatch import (
        reconcile_interrupted_deliveries,
        send_test,
        test_lock_path,
    )

    db_path = tmp_path / "test-lock.db"
    init_db(db_path)
    store = ScheduleStore(db_path)
    clock = FakeClock(datetime(2026, 12, 26, 8, 0, tzinfo=UTC))
    store.save_channel(channel_config("email", confirmed_at=None, enabled=False))
    store.save_channel(channel_config("wecom", fingerprint="fp-wecom", confirmed_at=None, enabled=False))
    email_orphan = _insert_record(
        store, kind="test", day=None, channel="email", status="submitting",
        attempt_count=1, digest_id=None, fingerprint="fp-email", at=clock.now(),
    )
    wecom_orphan = _insert_record(
        store, kind="test", day=None, channel="wecom", status="submitting",
        attempt_count=1, digest_id=None, fingerprint="fp-wecom", at=clock.now(),
    )
    email_before = store.get_delivery(email_orphan)

    lock_path = test_lock_path(db_path, "email")
    lock = FileLock(str(lock_path))
    lock.acquire(blocking=False, timeout=0)
    try:
        # Orphan recovery skips the channel whose test lock is held, while
        # recovering the other channel's orphan.
        outcomes = reconcile_interrupted_deliveries(db_path, now_fn=clock.now)
        assert [o.record_id for o in outcomes] == [wecom_orphan]
        assert outcomes[0].kind == "test"
        assert outcomes[0].status == "unknown"
        assert outcomes[0].recovered is True
        assert outcomes[0].scheduled_date is None
        assert store.get_delivery(email_orphan) == email_before
        wecom_after = store.get_delivery(wecom_orphan)
        assert wecom_after is not None
        assert wecom_after.status == "unknown"
        assert wecom_after.error_summary == "interrupted_submission"

        # A test send for the busy channel is skipped without creating a record.
        email = FakeChannel(identity="fp-email", results=[SendResult.accepted("no")])
        busy = send_test(
            "email",
            db_path,
            registry=ChannelRegistry({"email": email}),
            sample_message=lambda name: {"sample": name},
            now_fn=clock.now,
        )
        assert busy.status == "skipped"
        assert busy.reason == "test_in_progress"
        assert email.sent == []
        assert len(store.list_deliveries(kind="test", channel="email")) == 1
    finally:
        lock.release()

    # With the lock free the orphan becomes unknown and a fresh test can run.
    recovered = reconcile_interrupted_deliveries(db_path, now_fn=clock.now)
    assert [o.record_id for o in recovered] == [email_orphan]
    email_after = store.get_delivery(email_orphan)
    assert email_after is not None and email_after.status == "unknown"
    email = FakeChannel(identity="fp-email", results=[SendResult.accepted("ok-now")])
    ok = send_test(
        "email",
        db_path,
        registry=ChannelRegistry({"email": email}),
        sample_message=lambda name: {"sample": name},
        now_fn=clock.now,
    )
    assert ok.status == "accepted"
    assert len(email.sent) == 1

    # An in-flight live send_test is never recovered as crashed: hold its lock
    # from inside the channel while a second reconciliation runs.
    db_path2 = tmp_path / "test-live-lock.db"
    init_db(db_path2)
    store2 = ScheduleStore(db_path2)
    store2.save_channel(channel_config("email", confirmed_at=None, enabled=False))
    saw_submitting: dict[str, Any] = {}
    live = FakeChannel(identity="fp-email")
    live_sentinel = FileLock(str(test_lock_path(db_path2, "email")))
    acquired_inside = {"value": False}

    def on_send(ch: Any, message: Any, destination: Any) -> None:
        # The submission lock is held during provider I/O.
        probe = FileLock(str(test_lock_path(db_path2, "email")))
        try:
            probe.acquire(blocking=False, timeout=0)
            probe.release()
            saw_submitting["lock_free_during_send"] = True
        except Exception:
            saw_submitting["lock_free_during_send"] = False
        outcomes = reconcile_interrupted_deliveries(db_path2, now_fn=clock.now)
        saw_submitting["recovered_during_send"] = [o.record_id for o in outcomes]
        rows = store2.list_submitting_deliveries(kind="test", channel="email")
        saw_submitting["in_flight_rows"] = [row.status for row in rows]
        acquired_inside["value"] = True

    live.on_send = on_send
    live.results = [SendResult.accepted("live-ok")]
    result = send_test(
        "email",
        db_path2,
        registry=ChannelRegistry({"email": live}),
        sample_message=lambda name: {"sample": name},
        now_fn=clock.now,
    )
    assert acquired_inside["value"] is True
    assert saw_submitting["lock_free_during_send"] is False
    assert saw_submitting["recovered_during_send"] == []
    assert saw_submitting["in_flight_rows"] == ["submitting"]
    assert result.status == "accepted"
    final = store2.get_delivery(result.record_id)
    assert final is not None and final.status == "accepted"


# --- t5-b11: confirmation requires an accepted test of the current destination ---


def test_t5_b11_confirm_requires_accepted_test_of_current_destination(
    tmp_path: Path,
) -> None:
    from ai_news_agent.delivery.channel import (
        ChannelRegistry,
        NotReady,
        SendResult,
        Unreadable,
    )
    from ai_news_agent.delivery.dispatch import confirm_test, send_test

    db_path = tmp_path / "confirm.db"
    init_db(db_path)
    store = ScheduleStore(db_path)
    clock = FakeClock(datetime(2026, 12, 26, 8, 0, tzinfo=UTC))
    store.save_channel(
        channel_config("email", fingerprint="fp-email", confirmed_at=None, enabled=False)
    )
    channel = FakeChannel(identity="fp-email")
    registry = ChannelRegistry({"email": channel})

    # No test yet.
    none_outcome = confirm_test(
        "email", db_path, registry=registry, now_fn=clock.now
    )
    assert none_outcome.confirmed is False
    assert none_outcome.reason == "test_not_accepted"
    assert none_outcome.confirmed_at is None
    assert store.get_channel("email").confirmed_at is None

    # A failed or unknown test for this destination is not enough.
    for status in ("failed", "unknown", "submitting", "skipped"):
        _insert_record(
            store,
            kind="test",
            day=None,
            channel="email",
            status=status,
            attempt_count=1,
            digest_id=None,
            fingerprint="fp-email",
            at=clock.now(),
        )
    assert confirm_test("email", db_path, registry=registry, now_fn=clock.now).reason == "test_not_accepted"
    # An accepted test for a different destination is not enough either.
    _insert_record(
        store,
        kind="test",
        day=None,
        channel="email",
        status="accepted",
        attempt_count=1,
        digest_id=None,
        fingerprint="v1:fp-other",
        at=clock.now(),
    )
    assert confirm_test("email", db_path, registry=registry, now_fn=clock.now).reason == "test_not_accepted"

    # Live readiness problems fail closed.
    channel.readiness_results = [NotReady("missing recipient")]
    not_ready = confirm_test("email", db_path, registry=registry, now_fn=clock.now)
    assert not_ready.confirmed is False
    assert not_ready.reason == "not_ready"
    channel.readiness_results = [Unreadable()]
    assert confirm_test("email", db_path, registry=registry, now_fn=clock.now).reason == "unreadable"
    channel.identity = "fp-drifted"
    assert confirm_test("email", db_path, registry=registry, now_fn=clock.now).reason == "destination_changed"
    channel.identity = "fp-email"

    # No persisted fingerprint cannot be confirmed.
    store.save_channel(
        channel_config("email", fingerprint=None, confirmed_at=None, enabled=False),
        at=clock.now(),
    )
    assert confirm_test("email", db_path, registry=registry, now_fn=clock.now).reason == "destination_unset"

    # Restore A, send an accepted sample for A, then confirm without enabling.
    store.save_channel(
        channel_config("email", fingerprint="fp-email", confirmed_at=None, enabled=False),
        at=clock.now(),
    )
    channel.identity = "fp-email"
    channel.results = [SendResult.accepted("test-accepted")]
    sent = send_test(
        "email",
        db_path,
        registry=registry,
        sample_message=lambda name: {"sample": name},
        now_fn=clock.now,
    )
    assert sent.status == "accepted"

    clock.advance(timedelta(minutes=2))
    confirmed = confirm_test("email", db_path, registry=registry, now_fn=clock.now)
    assert confirmed.confirmed is True
    assert confirmed.reason is None
    assert confirmed.confirmed_at == clock.now()
    loaded = store.get_channel("email")
    assert loaded is not None
    assert loaded.confirmed_at == clock.now()
    assert loaded.destination_fingerprint == "v1:fp-email"
    assert loaded.enabled is False  # never auto-enables


@pytest.mark.parametrize("enable", [True, False])
def test_confirm_enables_only_on_request_in_the_confirming_transaction(
    tmp_path: Path, enable: bool
) -> None:
    from ai_news_agent.delivery.channel import ChannelRegistry
    from ai_news_agent.delivery.dispatch import confirm_test

    db_path = tmp_path / "confirm-enable.db"
    init_db(db_path)
    store = ScheduleStore(db_path)
    clock = FakeClock(datetime(2026, 12, 26, 8, 0, tzinfo=UTC))
    store.save_channel(channel_config("email", fingerprint="fp-email", enabled=False))
    _insert_record(
        store, day=None, attempt_count=1, digest_id=None, at=clock.now(),
        kind="test", channel="email", status="accepted", fingerprint="fp-email",
    )

    outcome = confirm_test(
        "email",
        db_path,
        registry=ChannelRegistry({"email": FakeChannel(identity="fp-email")}),
        now_fn=clock.now,
        enable=enable,
    )

    assert outcome.confirmed
    saved = store.get_channel("email")
    assert (saved.confirmed_at, saved.enabled) == (clock.now(), enable)


def test_confirm_with_a_test_id_requires_that_exact_accepted_test(
    tmp_path: Path,
) -> None:
    from ai_news_agent.delivery.channel import ChannelRegistry
    from ai_news_agent.delivery.dispatch import confirm_test

    db_path = tmp_path / "confirm-id.db"
    init_db(db_path)
    store = ScheduleStore(db_path)
    clock = FakeClock(datetime(2026, 12, 26, 8, 0, tzinfo=UTC))
    store.save_channel(channel_config("email", fingerprint="fp-email", enabled=False))
    registry = ChannelRegistry({"email": FakeChannel(identity="fp-email")})

    def record(**overrides: Any) -> int:
        values: dict[str, Any] = {
            "kind": "test",
            "channel": "email",
            "status": "accepted",
            "fingerprint": "fp-email",
            **overrides,
        }
        return _insert_record(
            store, day=None, attempt_count=1, digest_id=None, at=clock.now(), **values
        )

    good = record()
    bad = [
        record(status="failed"),
        record(fingerprint="v1:fp-other"),
        record(channel="wecom"),
        9999,
    ]

    def confirm(test_id: int) -> Any:
        return confirm_test(
            "email", db_path, registry=registry, now_fn=clock.now, test_id=test_id
        )

    for test_id in bad:
        assert confirm(test_id).reason == "test_not_accepted", test_id
    assert store.get_channel("email").confirmed_at is None
    assert confirm(good).confirmed


def test_t5_b11_destination_change_resets_confirmation_and_a_b_a_requires_new_test(
    tmp_path: Path,
) -> None:
    from ai_news_agent.delivery.channel import ChannelRegistry, SendResult
    from ai_news_agent.delivery.dispatch import confirm_test, send_test

    db_path = tmp_path / "confirm-aba.db"
    init_db(db_path)
    store = ScheduleStore(db_path)
    clock = FakeClock(datetime(2026, 12, 26, 8, 0, tzinfo=UTC))
    channel = FakeChannel(identity="fp-a")
    registry = ChannelRegistry({"email": channel})

    def save(fp: str) -> None:
        store.save_channel(
            channel_config("email", fingerprint=fp, confirmed_at=None, enabled=False),
            at=clock.now(),
        )

    def test_once(result: Any) -> Any:
        channel.results = [result]
        return send_test(
            "email",
            db_path,
            registry=registry,
            sample_message=lambda name: {"sample": name},
            now_fn=clock.now,
        )

    save("fp-a")
    assert test_once(SendResult.accepted("a-1")).status == "accepted"
    clock.advance(timedelta(minutes=1))
    ok_a = confirm_test("email", db_path, registry=registry, now_fn=clock.now)
    assert ok_a.confirmed is True
    confirmed_a = store.get_channel("email")
    assert confirmed_a is not None
    assert confirmed_a.destination_fingerprint == "fp-a"
    assert confirmed_a.confirmed_at == clock.now()

    # Change to B: confirmation is cleared and B has no accepted test yet.
    clock.advance(timedelta(minutes=1))
    save("fp-b")
    channel.identity = "fp-b"
    after_b = store.get_channel("email")
    assert after_b is not None
    assert after_b.destination_fingerprint == "v1:fp-b"
    assert after_b.confirmed_at is None
    assert confirm_test("email", db_path, registry=registry, now_fn=clock.now).reason == "test_not_accepted"
    assert test_once(SendResult.accepted("b-1")).status == "accepted"
    clock.advance(timedelta(minutes=1))
    ok_b = confirm_test("email", db_path, registry=registry, now_fn=clock.now)
    assert ok_b.confirmed is True
    confirmed_b = store.get_channel("email")
    assert confirmed_b is not None
    assert confirmed_b.destination_fingerprint == "v1:fp-b"
    assert confirmed_b.confirmed_at == clock.now()

    # Return to A: fresh version resets confirmation; old A test cannot confirm.
    clock.advance(timedelta(minutes=1))
    channel.identity = "fp-a"
    save("fp-a")
    after_return = store.get_channel("email")
    assert after_return is not None
    assert after_return.destination_fingerprint == "v2:fp-a"
    assert after_return.confirmed_at is None
    stale = confirm_test("email", db_path, registry=registry, now_fn=clock.now)
    assert stale.confirmed is False
    assert stale.reason == "test_not_accepted"
    assert store.get_channel("email").confirmed_at is None

    # A fresh accepted test for the current version of A confirms.
    assert test_once(SendResult.accepted("a-2")).status == "accepted"
    clock.advance(timedelta(minutes=1))
    ok_a2 = confirm_test("email", db_path, registry=registry, now_fn=clock.now)
    assert ok_a2.confirmed is True
    final = store.get_channel("email")
    assert final is not None
    assert final.destination_fingerprint == "v2:fp-a"
    assert final.confirmed_at == clock.now()


def test_t5_b11_confirm_detects_destination_change_from_second_connection(
    tmp_path: Path,
) -> None:
    from ai_news_agent.delivery.channel import ChannelRegistry, SendResult
    from ai_news_agent.delivery.dispatch import confirm_test, send_test

    db_path = tmp_path / "confirm-race.db"
    init_db(db_path)
    store = ScheduleStore(db_path)
    clock = FakeClock(datetime(2026, 12, 26, 8, 0, tzinfo=UTC))
    store.save_channel(
        channel_config("email", fingerprint="fp-a", confirmed_at=None, enabled=False)
    )
    channel = FakeChannel(
        identity="fp-a", results=[SendResult.accepted("a-ok")]
    )
    registry = ChannelRegistry({"email": channel})
    assert send_test(
        "email",
        db_path,
        registry=registry,
        sample_message=lambda name: {"sample": name},
        now_fn=clock.now,
    ).status == "accepted"

    def edit_channel_during_readiness(ch: Any, config: Any, count: int) -> None:
        _raw_exec(
            db_path,
            "UPDATE delivery_channels SET destination_fingerprint = ?, confirmed_at = NULL WHERE channel = 'email'",
            ("v1:fp-b",),
        )

    channel.on_readiness = edit_channel_during_readiness
    raced = confirm_test("email", db_path, registry=registry, now_fn=clock.now)
    assert raced.confirmed is False
    assert raced.reason == "destination_changed"
    reloaded = store.get_channel("email")
    assert reloaded is not None
    assert reloaded.destination_fingerprint == "v1:fp-b"
    assert reloaded.confirmed_at is None
    channel.on_readiness = None
    assert confirm_test("email", db_path, registry=registry, now_fn=clock.now).reason == "destination_changed"


def test_t5_b1_zero_attempt_pending_slot_is_claimed_in_place(tmp_path: Path) -> None:
    from ai_news_agent.delivery.channel import ChannelRegistry, SendResult
    from ai_news_agent.delivery.dispatch import dispatch_scheduled

    db_path = tmp_path / "pending-slot.db"
    init_db(db_path)
    store = ScheduleStore(db_path)
    clock = FakeClock(datetime(2026, 12, 26, 8, 0, tzinfo=UTC))
    seed_schedule(store)
    store.save_channel(channel_config("email", confirmed_at=clock.now()))
    _, digest_id, _, _ = seed_digest(db_path)
    created_at = datetime(2026, 12, 26, 7, 45, tzinfo=UTC)
    record_id = store.insert_delivery(
        DeliveryRecord(
            kind="scheduled",
            scheduled_date=DAY,
            channel="email",
            digest_id=digest_id,
            destination_fingerprint="fp-email",
            status="pending",
            attempt_count=0,
            created_at=created_at,
            updated_at=created_at,
        )
    )
    channel = FakeChannel(identity="fp-email", results=[SendResult.accepted("prov-pending")])
    outcomes = dispatch_scheduled(
        db_path,
        DAY,
        registry=ChannelRegistry({"email": channel}),
        admitted_at=clock.now(),
        renderers=make_renderers()[0],
        now_fn=clock.now,
        deadline=clock.monotonic() + 1800,
        monotonic_fn=clock.monotonic,
    )
    email_out = scheduled_outcomes(outcomes)
    assert len(email_out) == 1
    assert email_out[0].status == "accepted"
    assert email_out[0].record_id == record_id
    assert len(channel.sent) == 1
    record = store.get_scheduled_delivery(DAY, "email")
    assert record is not None
    assert record.id == record_id
    assert record.created_at == created_at
    assert record.status == "accepted"
    assert record.attempt_count == 1
    assert record.provider_message_id == "prov-pending"
    assert record.last_attempt_at == clock.now()


def test_t5_b5_huge_retry_after_fails_channel_without_stranding_siblings(
    tmp_path: Path,
) -> None:
    from ai_news_agent.delivery.channel import ChannelRegistry, SendResult
    from ai_news_agent.delivery.dispatch import dispatch_scheduled

    db_path = tmp_path / "huge-retry.db"
    init_db(db_path)
    store = ScheduleStore(db_path)
    clock = FakeClock(datetime(2026, 12, 26, 8, 0, tzinfo=UTC))
    seed_schedule(store)
    store.save_channel(channel_config("email", confirmed_at=clock.now()))
    store.save_channel(
        channel_config("wecom", fingerprint="fp-wecom", confirmed_at=clock.now())
    )
    seed_digest(db_path)
    email = FakeChannel(
        identity="fp-email",
        results=[
            SendResult.retryable(
                retry_after=timedelta.max,
                error_code="rate_limited",
                error_summary="slow down",
            )
        ],
    )
    wecom = FakeChannel(
        identity="fp-wecom", results=[SendResult.accepted("wecom-ok")]
    )
    outcomes = dispatch_scheduled(
        db_path,
        DAY,
        registry=ChannelRegistry({"email": email, "wecom": wecom}),
        admitted_at=clock.now(),
        renderers=make_renderers()[0],
        now_fn=clock.now,
        deadline=clock.monotonic() + 1800,
        monotonic_fn=clock.monotonic,
    )

    email_out = scheduled_outcomes(outcomes, "email")
    assert len(email_out) == 1
    assert email_out[0].status == "failed"
    assert email_out[0].reason == "retry_window_closed"
    assert email_out[0].next_attempt_at is None
    assert len(email.sent) == 1
    record = store.get_scheduled_delivery(DAY, "email")
    assert record is not None
    assert record.status == "failed"
    assert record.next_attempt_at is None
    assert record.attempt_count == 1

    wecom_out = scheduled_outcomes(outcomes, "wecom")
    assert len(wecom_out) == 1
    assert wecom_out[0].status == "accepted"
    assert len(wecom.sent) == 1


def test_t5_b6_retry_clock_crossing_midnight_during_boundary_readiness_fails(
    tmp_path: Path,
) -> None:
    from ai_news_agent.delivery.channel import ChannelRegistry, SendResult
    from ai_news_agent.delivery.dispatch import dispatch_scheduled

    db_path = tmp_path / "midnight-boundary.db"
    init_db(db_path)
    store = ScheduleStore(db_path)
    clock = FakeClock(datetime(2026, 12, 26, 8, 0, tzinfo=UTC))
    seed_schedule(store)
    store.save_channel(channel_config("email", confirmed_at=clock.now()))
    seed_digest(db_path)
    channel = FakeChannel(
        identity="fp-email",
        results=[
            SendResult.retryable(
                timedelta(minutes=20),
                error_code="rate_limited",
                error_summary="slow down",
            ),
            SendResult.accepted("late"),
        ],
    )
    registry = ChannelRegistry({"email": channel})

    def call() -> list[Any]:
        return dispatch_scheduled(
            db_path,
            DAY,
            registry=registry,
            admitted_at=clock.now(),
            renderers=make_renderers()[0],
            now_fn=clock.now,
        )

    first = scheduled_outcomes(call())[0]
    assert first.status == "retryable"
    assert len(channel.sent) == 1

    clock.set(datetime(2026, 12, 26, 8, 20, tzinfo=UTC))
    boundary_calls = {"n": 0}

    def cross_midnight(ch: Any, config: Any, count: int) -> None:
        boundary_calls["n"] += 1
        if boundary_calls["n"] == 2:
            clock.set(datetime(2026, 12, 27, 0, 0, 1, tzinfo=UTC))

    channel.on_readiness = cross_midnight
    outcome = scheduled_outcomes(call())[0]

    assert outcome.status == "failed"
    assert outcome.reason == "retry_window_closed"
    assert outcome.next_attempt_at is None
    assert len(channel.sent) == 1
    record = store.get_scheduled_delivery(DAY, "email")
    assert record is not None
    assert record.status == "failed"
    assert record.attempt_count == 1
    assert record.next_attempt_at is None


def test_t5_b6_retry_destination_change_during_boundary_readiness_never_sends(
    tmp_path: Path,
) -> None:
    from ai_news_agent.delivery.channel import ChannelRegistry, SendResult
    from ai_news_agent.delivery.dispatch import dispatch_scheduled

    db_path = tmp_path / "dest-boundary-retry.db"
    init_db(db_path)
    store = ScheduleStore(db_path)
    clock = FakeClock(datetime(2026, 12, 26, 8, 0, tzinfo=UTC))
    seed_schedule(store)
    store.save_channel(channel_config("email", confirmed_at=clock.now()))
    seed_digest(db_path)
    channel = FakeChannel(
        identity="fp-email",
        results=[
            SendResult.retryable(
                timedelta(minutes=20),
                error_code="rate_limited",
                error_summary="slow down",
            ),
            SendResult.accepted("must-not-send"),
        ],
    )
    registry = ChannelRegistry({"email": channel})

    def call() -> list[Any]:
        return dispatch_scheduled(
            db_path,
            DAY,
            registry=registry,
            admitted_at=clock.now(),
            renderers=make_renderers()[0],
            now_fn=clock.now,
        )

    first = scheduled_outcomes(call())[0]
    assert first.status == "retryable"
    clock.set(datetime(2026, 12, 26, 8, 20, tzinfo=UTC))
    boundary_calls = {"n": 0}

    def change_destination(ch: Any, config: Any, count: int) -> None:
        boundary_calls["n"] += 1
        if boundary_calls["n"] == 2:
            ScheduleStore(db_path).save_channel(
                channel_config("email", fingerprint="fp-b", confirmed_at=clock.now()),
                at=clock.now(),
            )

    channel.on_readiness = change_destination
    outcome = scheduled_outcomes(call())[0]

    assert outcome.status == "cancelled"
    assert outcome.reason == "destination_changed"
    assert len(channel.sent) == 1
    record = store.get_scheduled_delivery(DAY, "email")
    assert record is not None
    assert record.status == "cancelled"
    assert record.attempt_count == 1


def test_t5_b10_send_test_destination_change_during_boundary_readiness_undoes_claim(
    tmp_path: Path,
) -> None:
    from ai_news_agent.delivery.channel import ChannelRegistry, SendResult
    from ai_news_agent.delivery.dispatch import send_test

    db_path = tmp_path / "send-test-race.db"
    init_db(db_path)
    store = ScheduleStore(db_path)
    clock = FakeClock(datetime(2026, 12, 26, 8, 0, tzinfo=UTC))
    store.save_channel(
        channel_config("email", fingerprint="fp-email", confirmed_at=None, enabled=False)
    )
    channel = FakeChannel(identity="fp-email", results=[SendResult.accepted("nope")])
    registry = ChannelRegistry({"email": channel})

    def change_destination(ch: Any, config: Any, count: int) -> None:
        if count >= 2:
            ScheduleStore(db_path).save_channel(
                channel_config("email", fingerprint="fp-b", confirmed_at=None, enabled=False),
                at=clock.now(),
            )

    channel.on_readiness = change_destination
    outcome = send_test(
        "email",
        db_path,
        registry=registry,
        sample_message=lambda name: {"sample": name},
        now_fn=clock.now,
    )

    assert outcome.status == "skipped"
    assert outcome.reason == "destination_changed"
    assert channel.sent == []
    assert store.list_deliveries(kind="test") == []


def test_t5_b11_clear_then_restore_a_bumps_destination_version(tmp_path: Path) -> None:
    from ai_news_agent.delivery.channel import ChannelRegistry, SendResult
    from ai_news_agent.delivery.dispatch import confirm_test, send_test

    db_path = tmp_path / "clear-restore-a.db"
    init_db(db_path)
    store = ScheduleStore(db_path)
    clock = FakeClock(datetime(2026, 12, 26, 8, 0, tzinfo=UTC))
    channel = FakeChannel(identity="fp-a")
    registry = ChannelRegistry({"email": channel})

    def save(fp: str | None) -> None:
        store.save_channel(
            channel_config(
                "email",
                fingerprint=fp,
                confirmed_at=clock.now() if fp is not None else None,
                enabled=False,
            ),
            at=clock.now(),
        )

    save("fp-a")
    assert store.get_channel("email").destination_fingerprint == "fp-a"
    channel.results = [SendResult.accepted("a-1")]
    assert send_test(
        "email",
        db_path,
        registry=registry,
        sample_message=lambda name: {"sample": name},
        now_fn=clock.now,
    ).status == "accepted"
    clock.advance(timedelta(minutes=1))
    assert confirm_test(
        "email", db_path, registry=registry, now_fn=clock.now
    ).confirmed is True

    clock.advance(timedelta(minutes=1))
    save(None)
    cleared = store.get_channel("email")
    assert cleared is not None
    assert cleared.destination_fingerprint is None
    assert cleared.confirmed_at is None

    clock.advance(timedelta(minutes=1))
    save("fp-a")
    restored = store.get_channel("email")
    assert restored is not None
    assert restored.destination_fingerprint == "v1:fp-a"
    assert restored.confirmed_at is None
    stale = confirm_test("email", db_path, registry=registry, now_fn=clock.now)
    assert stale.confirmed is False
    assert stale.reason == "test_not_accepted"

    channel.results = [SendResult.accepted("a-2")]
    assert send_test(
        "email",
        db_path,
        registry=registry,
        sample_message=lambda name: {"sample": name},
        now_fn=clock.now,
    ).status == "accepted"
    clock.advance(timedelta(minutes=1))
    fresh = confirm_test("email", db_path, registry=registry, now_fn=clock.now)
    assert fresh.confirmed is True
    final = store.get_channel("email")
    assert final is not None
    assert final.destination_fingerprint == "v1:fp-a"
    assert final.confirmed_at == clock.now()


def test_t5_b11_clear_restore_through_b_keeps_monotonic_history(
    tmp_path: Path,
) -> None:
    from ai_news_agent.delivery.channel import ChannelRegistry, SendResult
    from ai_news_agent.delivery.dispatch import confirm_test, send_test

    db_path = tmp_path / "clear-restore-aba.db"
    init_db(db_path)
    store = ScheduleStore(db_path)
    clock = FakeClock(datetime(2026, 12, 26, 8, 0, tzinfo=UTC))
    channel = FakeChannel(identity="fp-a")
    registry = ChannelRegistry({"email": channel})

    def save(fp: str | None) -> None:
        store.save_channel(
            channel_config(
                "email",
                fingerprint=fp,
                confirmed_at=clock.now() if fp is not None else None,
                enabled=False,
            ),
            at=clock.now(),
        )

    save("fp-a")
    channel.results = [SendResult.accepted("a-1")]
    assert send_test(
        "email",
        db_path,
        registry=registry,
        sample_message=lambda name: {"sample": name},
        now_fn=clock.now,
    ).status == "accepted"
    clock.advance(timedelta(minutes=1))
    assert confirm_test(
        "email", db_path, registry=registry, now_fn=clock.now
    ).confirmed is True

    clock.advance(timedelta(minutes=1))
    save(None)
    clock.advance(timedelta(minutes=1))
    channel.identity = "fp-b"
    save("fp-b")
    at_b = store.get_channel("email")
    assert at_b is not None
    assert at_b.destination_fingerprint == "v1:fp-b"
    assert at_b.confirmed_at is None

    clock.advance(timedelta(minutes=1))
    save(None)
    clock.advance(timedelta(minutes=1))
    channel.identity = "fp-a"
    save("fp-a")
    back = store.get_channel("email")
    assert back is not None
    assert back.destination_fingerprint == "v2:fp-a"
    assert back.confirmed_at is None
    stale = confirm_test("email", db_path, registry=registry, now_fn=clock.now)
    assert stale.confirmed is False
    assert stale.reason == "test_not_accepted"


@pytest.mark.parametrize(
    "settings_json", ['{"tls_mode": "plaintext"}', "{not-json"]
)
def test_t5_b7_corrupt_channel_config_is_isolated_as_invalid_config(
    tmp_path: Path, settings_json: str
) -> None:
    from ai_news_agent.delivery.channel import ChannelRegistry, SendResult
    from ai_news_agent.delivery.dispatch import (
        confirm_test,
        dispatch_scheduled,
        send_test,
    )

    db_path = tmp_path / "corrupt-channel.db"
    init_db(db_path)
    store = ScheduleStore(db_path)
    clock = FakeClock(datetime(2026, 12, 26, 8, 0, tzinfo=UTC))
    seed_schedule(store)
    store.save_channel(
        channel_config("wecom", fingerprint="fp-wecom", confirmed_at=clock.now())
    )
    seed_digest(db_path)
    con = sqlite3.connect(db_path)
    try:
        con.execute(
            "UPDATE delivery_channels SET enabled = 1, settings_json = ?, "
            "destination_fingerprint = 'fp-corrupt', confirmed_at = ? "
            "WHERE channel = 'email'",
            (settings_json, clock.now().isoformat()),
        )
        con.commit()
    finally:
        con.close()

    wecom = FakeChannel(
        identity="fp-wecom", results=[SendResult.accepted("wecom-ok")]
    )
    registry = ChannelRegistry(
        {"email": FakeChannel(identity="fp-corrupt"), "wecom": wecom}
    )
    outcomes = dispatch_scheduled(
        db_path,
        DAY,
        registry=registry,
        admitted_at=clock.now(),
        renderers=make_renderers()[0],
        now_fn=clock.now,
        deadline=clock.monotonic() + 1800,
        monotonic_fn=clock.monotonic,
    )

    email_out = scheduled_outcomes(outcomes, "email")
    assert len(email_out) == 1
    assert email_out[0].status == "failed"
    assert email_out[0].reason == "invalid_config"
    assert email_out[0].detail == "invalid_config"
    assert "plaintext" not in (email_out[0].detail or "")
    assert "tls_mode" not in (email_out[0].detail or "")
    assert "not-json" not in (email_out[0].detail or "")

    wecom_out = scheduled_outcomes(outcomes, "wecom")
    assert len(wecom_out) == 1
    assert wecom_out[0].status == "accepted"
    assert len(wecom.sent) == 1

    test_outcome = send_test(
        "email",
        db_path,
        registry=registry,
        sample_message=lambda name: {"sample": name},
        now_fn=clock.now,
    )
    assert test_outcome.status == "failed"
    assert test_outcome.reason == "invalid_config"
    assert test_outcome.detail == "invalid_config"

    confirm = confirm_test(
        "email", db_path, registry=registry, now_fn=clock.now
    )
    assert confirm.confirmed is False
    assert confirm.reason == "invalid_config"


def test_t5_b6_reconcile_past_deadline_does_no_db_work(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ai_news_agent.delivery import dispatch as dispatch_module
    from ai_news_agent.delivery.dispatch import reconcile_interrupted_deliveries

    db_path = tmp_path / "reconcile-deadline.db"
    init_db(db_path)
    store = ScheduleStore(db_path)
    clock = FakeClock(datetime(2026, 12, 26, 8, 0, tzinfo=UTC))
    _, digest_id, _, _ = seed_digest(db_path)
    record_id = store.insert_delivery(
        DeliveryRecord(
            kind="scheduled",
            scheduled_date=DAY,
            channel="email",
            digest_id=digest_id,
            destination_fingerprint="fp-email",
            status="submitting",
            attempt_count=1,
            created_at=clock.now(),
            updated_at=clock.now(),
            last_attempt_at=clock.now(),
        )
    )
    calls: list[dict[str, Any]] = []
    real_store = dispatch_module.ScheduleStore

    def spy(*args: Any, **kwargs: Any) -> Any:
        calls.append(dict(kwargs))
        return real_store(*args, **kwargs)

    monkeypatch.setattr(dispatch_module, "ScheduleStore", spy)
    outcomes = reconcile_interrupted_deliveries(
        db_path,
        now_fn=clock.now,
        deadline=clock.monotonic() - 0.5,
        monotonic_fn=clock.monotonic,
    )

    assert outcomes == []
    assert calls == []
    con = sqlite3.connect(db_path)
    try:
        status = con.execute(
            "SELECT status FROM delivery_records WHERE id = ?", (record_id,)
        ).fetchone()[0]
    finally:
        con.close()
    assert status == "submitting"


def test_t5_b6_reconcile_near_deadline_uses_bounded_sqlite_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ai_news_agent.delivery import dispatch as dispatch_module
    from ai_news_agent.delivery.dispatch import reconcile_interrupted_deliveries

    db_path = tmp_path / "reconcile-timeout.db"
    init_db(db_path)
    clock = FakeClock(datetime(2026, 12, 26, 8, 0, tzinfo=UTC))
    timeouts: list[float | None] = []
    real_store = dispatch_module.ScheduleStore

    def spy(db_arg: Any, **kwargs: Any) -> Any:
        timeouts.append(kwargs.get("timeout"))
        return real_store(db_arg, **kwargs)

    monkeypatch.setattr(dispatch_module, "ScheduleStore", spy)
    reconcile_interrupted_deliveries(
        db_path,
        now_fn=clock.now,
        deadline=clock.monotonic() + 2.5,
        monotonic_fn=clock.monotonic,
    )
    assert timeouts
    for timeout in timeouts:
        assert timeout is not None
        assert 0 < timeout <= 2.5

    timeouts.clear()
    reconcile_interrupted_deliveries(
        db_path,
        now_fn=clock.now,
        deadline=clock.monotonic() + 60.0,
        monotonic_fn=clock.monotonic,
    )
    assert timeouts
    for timeout in timeouts:
        assert timeout is not None
        assert 0 < timeout <= 5.0


def test_t5_b6_dispatch_scheduled_past_deadline_skips_db_work(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ai_news_agent.delivery import dispatch as dispatch_module
    from ai_news_agent.delivery.channel import ChannelRegistry
    from ai_news_agent.delivery.dispatch import dispatch_scheduled

    db_path = tmp_path / "dispatch-deadline.db"
    init_db(db_path)
    store = ScheduleStore(db_path)
    clock = FakeClock(datetime(2026, 12, 26, 8, 0, tzinfo=UTC))
    seed_schedule(store)
    store.save_channel(channel_config("email", confirmed_at=clock.now()))
    seed_digest(db_path)
    calls: list[dict[str, Any]] = []
    real_store = dispatch_module.ScheduleStore

    def spy(*args: Any, **kwargs: Any) -> Any:
        calls.append(dict(kwargs))
        return real_store(*args, **kwargs)

    monkeypatch.setattr(dispatch_module, "ScheduleStore", spy)
    outcomes = dispatch_scheduled(
        db_path,
        DAY,
        registry=ChannelRegistry({"email": FakeChannel()}),
        admitted_at=clock.now(),
        renderers=make_renderers()[0],
        now_fn=clock.now,
        deadline=clock.monotonic() - 1.0,
        monotonic_fn=clock.monotonic,
    )

    assert calls == []
    assert len(outcomes) == 3
    assert all(
        outcome.status == "skipped" and outcome.reason == "deadline"
        for outcome in outcomes
    )


def test_r2_retry_after_astimezone_overflow_closes_window_and_continues_siblings(
    tmp_path: Path,
) -> None:
    from ai_news_agent.delivery.channel import ChannelRegistry, SendResult
    from ai_news_agent.delivery.dispatch import dispatch_scheduled

    db_path = tmp_path / "astimezone-overflow.db"
    init_db(db_path)
    store = ScheduleStore(db_path)
    clock = FakeClock(datetime(2026, 12, 26, 8, 0, tzinfo=UTC))
    seed_schedule(store, tz="Asia/Shanghai")
    store.save_channel(channel_config("email", confirmed_at=clock.now()))
    store.save_channel(
        channel_config("wecom", fingerprint="fp-wecom", confirmed_at=clock.now())
    )
    seed_digest(db_path)

    # Fits UTC datetime addition (2026 -> 9999-12-31) but overflows Asia/Shanghai (+08:00).
    huge_but_utc_valid = datetime(9999, 12, 31, 23, 59, 59, tzinfo=UTC) - clock.now()
    email_ch = FakeChannel(
        identity="fp-email",
        results=[
            SendResult.retryable(
                retry_after=huge_but_utc_valid, error_code="rate_limited"
            )
        ],
    )
    wecom_ch = FakeChannel(
        identity="fp-wecom", results=[SendResult.accepted("wecom-ok")]
    )
    outcomes = dispatch_scheduled(
        db_path,
        DAY,
        registry=ChannelRegistry({"email": email_ch, "wecom": wecom_ch}),
        admitted_at=clock.now(),
        renderers=make_renderers()[0],
        now_fn=clock.now,
    )

    by_ch = {o.channel: o for o in outcomes}
    assert by_ch["email"].status == "failed"
    assert by_ch["wecom"].status == "accepted"
    email_rec = store.get_scheduled_delivery(DAY, "email")
    assert email_rec is not None
    assert email_rec.status == "failed"
    assert email_rec.next_attempt_at is None
    assert len(wecom_ch.sent) == 1


def test_r2_boundary_schedule_read_cannot_send_past_midnight_or_old_dest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ai_news_agent.delivery.channel import ChannelRegistry, SendResult
    from ai_news_agent.delivery.dispatch import dispatch_scheduled

    db_path = tmp_path / "boundary-schedule-read.db"
    init_db(db_path)
    store = ScheduleStore(db_path)
    clock = FakeClock(datetime(2026, 12, 26, 23, 59, 59, tzinfo=UTC))
    seed_schedule(store, tz="UTC")
    store.save_channel(channel_config("email", confirmed_at=clock.now()))
    _run_id, digest_id, _digest, _run = seed_digest(db_path)
    store.insert_delivery(
        DeliveryRecord(
            kind="scheduled",
            scheduled_date=DAY,
            channel="email",
            digest_id=digest_id,
            destination_fingerprint="fp-email",
            status="retryable",
            attempt_count=1,
            created_at=datetime(2026, 12, 26, 8, 0, tzinfo=UTC),
            updated_at=datetime(2026, 12, 26, 8, 0, tzinfo=UTC),
            last_attempt_at=datetime(2026, 12, 26, 8, 0, tzinfo=UTC),
            next_attempt_at=datetime(2026, 12, 26, 8, 15, tzinfo=UTC),
            error_summary="temporary_failure",
        )
    )

    real_get_schedule = ScheduleStore.get_schedule
    boundary_armed = False

    def arm_boundary(_ch: Any, _cfg: Any, calls: int) -> None:
        nonlocal boundary_armed
        if calls >= 2:
            boundary_armed = True

    def slow_get_schedule(self: ScheduleStore) -> Any:
        nonlocal boundary_armed
        result = real_get_schedule(self)
        # Advance clock past midnight specifically during the post-readiness schedule read.
        if boundary_armed:
            boundary_armed = False
            clock.advance(timedelta(seconds=2))
        return result

    monkeypatch.setattr(ScheduleStore, "get_schedule", slow_get_schedule)
    ch = FakeChannel(
        identity="fp-email", results=[SendResult.accepted("should-not-send")]
    )
    ch.on_readiness = arm_boundary
    outcomes = dispatch_scheduled(
        db_path,
        DAY,
        registry=ChannelRegistry({"email": ch}),
        admitted_at=datetime(2026, 12, 26, 23, 59, 59, tzinfo=UTC),
        renderers=make_renderers()[0],
        now_fn=clock.now,
    )

    assert ch.sent == []
    by_ch = {o.channel: o for o in outcomes}
    assert by_ch["email"].status == "failed"
    assert by_ch["email"].reason == "retry_window_closed"


def test_r2_boundary_schedule_read_catches_destination_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ai_news_agent.delivery.channel import ChannelRegistry, SendResult
    from ai_news_agent.delivery.dispatch import dispatch_scheduled

    db_path = tmp_path / "boundary-schedule-dest-change.db"
    init_db(db_path)
    store = ScheduleStore(db_path)
    clock = FakeClock(datetime(2026, 12, 26, 8, 20, tzinfo=UTC))
    seed_schedule(store, tz="UTC")
    store.save_channel(channel_config("email", confirmed_at=clock.now()))
    _run_id, digest_id, _digest, _run = seed_digest(db_path)
    store.insert_delivery(
        DeliveryRecord(
            kind="scheduled",
            scheduled_date=DAY,
            channel="email",
            digest_id=digest_id,
            destination_fingerprint="fp-email",
            status="retryable",
            attempt_count=1,
            created_at=datetime(2026, 12, 26, 8, 0, tzinfo=UTC),
            updated_at=datetime(2026, 12, 26, 8, 0, tzinfo=UTC),
            last_attempt_at=datetime(2026, 12, 26, 8, 0, tzinfo=UTC),
            next_attempt_at=datetime(2026, 12, 26, 8, 15, tzinfo=UTC),
            error_summary="temporary_failure",
        )
    )

    real_get_schedule = ScheduleStore.get_schedule
    boundary_armed = False

    def arm_boundary(_ch: Any, _cfg: Any, calls: int) -> None:
        nonlocal boundary_armed
        if calls >= 2:
            boundary_armed = True

    def racing_get_schedule(self: ScheduleStore) -> Any:
        nonlocal boundary_armed
        result = real_get_schedule(self)
        if boundary_armed:
            boundary_armed = False
            ScheduleStore(db_path).save_channel(
                channel_config("email", fingerprint="fp-email-new"), at=clock.now()
            )
        return result

    monkeypatch.setattr(ScheduleStore, "get_schedule", racing_get_schedule)
    ch = FakeChannel(
        identity="fp-email", results=[SendResult.accepted("should-not-send")]
    )
    ch.on_readiness = arm_boundary
    outcomes = dispatch_scheduled(
        db_path,
        DAY,
        registry=ChannelRegistry({"email": ch}),
        admitted_at=clock.now(),
        renderers=make_renderers()[0],
        now_fn=clock.now,
    )

    assert ch.sent == []
    by_ch = {o.channel: o for o in outcomes}
    assert by_ch["email"].status == "cancelled"
    assert by_ch["email"].reason == "destination_changed"


def test_r2_empty_destination_fingerprint_isolated_from_siblings(
    tmp_path: Path,
) -> None:
    from ai_news_agent.delivery.channel import ChannelRegistry, SendResult
    from ai_news_agent.delivery.dispatch import dispatch_scheduled

    db_path = tmp_path / "empty-fp.db"
    init_db(db_path)
    store = ScheduleStore(db_path)
    clock = FakeClock(datetime(2026, 12, 26, 8, 0, tzinfo=UTC))
    seed_schedule(store)
    store.save_channel(channel_config("email", confirmed_at=clock.now()))
    store.save_channel(
        channel_config("wecom", fingerprint="fp-wecom", confirmed_at=clock.now())
    )
    seed_digest(db_path)
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "UPDATE delivery_channels SET destination_fingerprint = '' WHERE channel = 'email'"
        )
        conn.commit()
    finally:
        conn.close()

    email_ch = FakeChannel(identity="fp-email", results=[SendResult.accepted("e-1")])
    wecom_ch = FakeChannel(identity="fp-wecom", results=[SendResult.accepted("w-1")])
    outcomes = dispatch_scheduled(
        db_path,
        DAY,
        registry=ChannelRegistry({"email": email_ch, "wecom": wecom_ch}),
        admitted_at=clock.now(),
        renderers=make_renderers()[0],
        now_fn=clock.now,
    )

    by_ch = {o.channel: o for o in outcomes}
    assert by_ch["email"].status == "failed"
    assert by_ch["email"].reason == "invalid_config"
    assert by_ch["wecom"].status == "accepted"
    assert email_ch.sent == []
    assert len(wecom_ch.sent) == 1


def test_r2_malformed_channel_during_retryable_send_finalizes_invalid_config(
    tmp_path: Path,
) -> None:
    from ai_news_agent.delivery.channel import ChannelRegistry, SendResult
    from ai_news_agent.delivery.dispatch import dispatch_scheduled

    db_path = tmp_path / "corrupt-mid-send.db"
    init_db(db_path)
    store = ScheduleStore(db_path)
    clock = FakeClock(datetime(2026, 12, 26, 8, 0, tzinfo=UTC))
    seed_schedule(store)
    store.save_channel(channel_config("email", confirmed_at=clock.now()))
    seed_digest(db_path)

    def corrupt_during_send(_ch: Any, _msg: Any, _dest: Any) -> None:
        conn = sqlite3.connect(db_path)
        try:
            conn.execute(
                "UPDATE delivery_channels SET settings_json = '{bad-json' WHERE channel = 'email'"
            )
            conn.commit()
        finally:
            conn.close()

    email_ch = FakeChannel(
        identity="fp-email",
        results=[SendResult.retryable(error_code="temporary_failure")],
    )
    email_ch.on_send = corrupt_during_send
    outcomes = dispatch_scheduled(
        db_path,
        DAY,
        registry=ChannelRegistry({"email": email_ch}),
        admitted_at=clock.now(),
        renderers=make_renderers()[0],
        now_fn=clock.now,
    )

    by_ch = {o.channel: o for o in outcomes}
    assert by_ch["email"].status == "failed"
    rec = store.get_scheduled_delivery(DAY, "email")
    assert rec is not None
    assert rec.status == "failed"
    assert rec.error_summary == "invalid_config"


def test_r2_standalone_save_channel_serializes_read_inside_immediate_tx(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ai_news_agent.scheduling import store as store_module

    db_path = tmp_path / "save-channel-immediate.db"
    init_db(db_path)
    store = ScheduleStore(db_path)
    t0 = datetime(2026, 12, 26, 8, 0, tzinfo=UTC)
    store.save_channel(channel_config("email", fingerprint="fp-a", confirmed_at=t0), at=t0)

    # Interleave a second writer during _read_destination_version. If standalone
    # save_channel does not hold BEGIN IMMEDIATE before reading, the second writer
    # commits fp-b and the outer save_channel overwrites it with stale unversioned fp-a.
    real_read_ver = store_module._read_destination_version
    interleaved_ran = False
    interleaved_locked = False

    def racing_read_ver(conn: sqlite3.Connection, channel: str) -> int | None:
        nonlocal interleaved_ran, interleaved_locked
        ver = real_read_ver(conn, channel)
        if not interleaved_ran:
            interleaved_ran = True
            racer = ScheduleStore(db_path, timeout=0.05)
            try:
                racer.save_channel(
                    channel_config("email", fingerprint="fp-b"), at=t0
                )
            except sqlite3.OperationalError:
                interleaved_locked = True
        return ver

    monkeypatch.setattr(store_module, "_read_destination_version", racing_read_ver)
    store.save_channel(channel_config("email", fingerprint="fp-a"), at=t0)

    assert interleaved_ran
    assert interleaved_locked, "standalone save_channel read before holding BEGIN IMMEDIATE"


def test_r2_reconcile_skips_schedule_read_when_budget_expires_mid_scan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ai_news_agent.delivery.dispatch import reconcile_interrupted_deliveries

    db_path = tmp_path / "reconcile-mid-expire.db"
    init_db(db_path)
    store = ScheduleStore(db_path)
    clock = FakeClock(datetime(2026, 12, 26, 8, 0, tzinfo=UTC))
    seed_schedule(store)
    deadline = clock.monotonic() + 0.1

    real_list_retryable = ScheduleStore.list_retryable_deliveries
    get_schedule_called: list[bool] = []

    def slow_retryable(self: ScheduleStore, **kwargs: Any) -> Any:
        result = real_list_retryable(self, **kwargs)
        clock.advance(timedelta(seconds=1))
        return result

    def forbid_schedule(self: ScheduleStore) -> Any:
        get_schedule_called.append(True)
        return None

    monkeypatch.setattr(ScheduleStore, "list_retryable_deliveries", slow_retryable)
    monkeypatch.setattr(ScheduleStore, "get_schedule", forbid_schedule)
    reconcile_interrupted_deliveries(
        db_path,
        now_fn=clock.now,
        deadline=deadline,
        monotonic_fn=clock.monotonic,
    )
    assert get_schedule_called == []


def test_t2_b1_disable_cancels_retryable_slot_and_reenable_never_resends(
    tmp_path: Path,
) -> None:
    from ai_news_agent.delivery.channel import ChannelRegistry, SendResult
    from ai_news_agent.delivery.dispatch import dispatch_scheduled

    db_path = tmp_path / "t2-b1.db"
    init_db(db_path)
    store = ScheduleStore(db_path)
    clock = FakeClock(datetime(2026, 12, 26, 8, 0, tzinfo=UTC))
    schedule = seed_schedule(store, tz="UTC")
    store.save_channel(channel_config("email", confirmed_at=clock.now()))
    seed_digest(db_path, day=DAY)

    ch = FakeChannel(
        identity="fp-email",
        results=[
            SendResult.retryable(error_code="temporary_failure"),
            SendResult.accepted("should-not-send"),
        ],
    )
    registry = ChannelRegistry({"email": ch})
    renderers = make_renderers()[0]

    first = dispatch_scheduled(
        db_path,
        DAY,
        registry=registry,
        admitted_at=clock.now(),
        renderers=renderers,
        now_fn=clock.now,
    )
    assert {o.channel: o.status for o in first}["email"] == "retryable"
    retry_slot = store.get_scheduled_delivery(DAY, "email")
    assert retry_slot is not None
    assert retry_slot.attempt_count == 1
    assert retry_slot.next_attempt_at is not None

    # Disable then re-enable the same day.
    clock.advance(timedelta(minutes=5))
    store.save_schedule(
        schedule.model_copy(update={"enabled": False, "active_from": None}),
        at=clock.now(),
    )
    clock.advance(timedelta(minutes=5))
    store.save_schedule(
        schedule.model_copy(
            update={
                "enabled": True,
                "active_from": datetime(2026, 12, 27, 8, 0, tzinfo=UTC),
            }
        ),
        at=clock.now(),
    )

    # Advance beyond the original retry deadline and dispatch again.
    clock.set(retry_slot.next_attempt_at + timedelta(minutes=1))
    second = dispatch_scheduled(
        db_path,
        DAY,
        registry=registry,
        admitted_at=clock.now(),
        renderers=renderers,
        now_fn=clock.now,
    )

    assert len(ch.sent) == 1
    assert {o.channel: o.status for o in second}["email"] == "skipped"
    final_slot = store.get_scheduled_delivery(DAY, "email")
    assert final_slot is not None
    assert final_slot.status == "cancelled"
    assert final_slot.error_summary == "schedule_disabled"
    assert final_slot.next_attempt_at is None
    assert final_slot.attempt_count == 1


def test_t2_b2_disable_with_zero_slots_closes_date_and_reenable_never_sends(
    tmp_path: Path,
) -> None:
    from ai_news_agent.delivery.channel import ChannelRegistry, SendResult
    from ai_news_agent.delivery.dispatch import dispatch_scheduled

    db_path = tmp_path / "t2-b2.db"
    init_db(db_path)
    store = ScheduleStore(db_path)
    clock = FakeClock(datetime(2026, 12, 26, 8, 0, tzinfo=UTC))
    schedule = seed_schedule(store, tz="UTC")
    seed_digest(db_path, day=DAY)

    # Disable before any delivery slot exists, then re-enable the same day.
    disable_at = clock.now() + timedelta(minutes=5)
    clock.set(disable_at)
    store.save_schedule(
        schedule.model_copy(update={"enabled": False, "active_from": None}),
        at=disable_at,
    )
    clock.advance(timedelta(minutes=5))
    store.save_schedule(
        schedule.model_copy(
            update={
                "enabled": True,
                "active_from": datetime(2026, 12, 27, 8, 0, tzinfo=UTC),
            }
        ),
        at=clock.now(),
    )

    # Now confirm a channel and attempt dispatch for the closed date.
    store.save_channel(channel_config("email", confirmed_at=clock.now()), at=clock.now())
    ch = FakeChannel(identity="fp-email", results=[SendResult.accepted("should-not-send")])
    outcomes = dispatch_scheduled(
        db_path,
        DAY,
        registry=ChannelRegistry({"email": ch}),
        admitted_at=clock.now(),
        renderers=make_renderers()[0],
        now_fn=clock.now,
    )

    assert ch.sent == []
    assert store.get_scheduled_delivery(DAY, "email") is None
    assert {o.channel: o.status for o in outcomes}["email"] == "skipped"
    run = store.get_run(DAY)
    assert run is not None
    assert run.delivery_closed_at == disable_at


# --- T2: dispatch closure race and reconciliation contracts -----------------


@pytest.mark.parametrize("mode", ["first", "retry"])
def test_t2_post_claim_disable_and_reenable_never_sends(
    tmp_path: Path, mode: str
) -> None:
    from ai_news_agent.delivery.channel import ChannelRegistry, SendResult
    from ai_news_agent.delivery.dispatch import dispatch_scheduled

    db_path = tmp_path / f"t2-post-claim-{mode}.db"
    init_db(db_path)
    store = ScheduleStore(db_path)
    clock = FakeClock(datetime(2026, 12, 26, 8, 20, tzinfo=UTC))
    schedule = seed_schedule(store, tz="UTC")
    store.save_channel(channel_config("email", confirmed_at=clock.now()))
    _run_id, digest_id, _digest, _run = seed_digest(db_path, day=DAY)

    if mode == "retry":
        store.insert_delivery(
            DeliveryRecord(
                kind="scheduled",
                scheduled_date=DAY,
                channel="email",
                digest_id=digest_id,
                destination_fingerprint="fp-email",
                status="retryable",
                attempt_count=1,
                created_at=datetime(2026, 12, 26, 8, 0, tzinfo=UTC),
                updated_at=datetime(2026, 12, 26, 8, 0, tzinfo=UTC),
                last_attempt_at=datetime(2026, 12, 26, 8, 0, tzinfo=UTC),
                next_attempt_at=datetime(2026, 12, 26, 8, 15, tzinfo=UTC),
                error_summary="temporary_failure",
            )
        )

    def disable_then_reenable(_ch: Any, _cfg: Any, calls: int) -> None:
        if calls == 2:
            racer = ScheduleStore(db_path)
            racer.save_schedule(
                schedule.model_copy(update={"enabled": False, "active_from": None}),
                at=clock.now(),
            )
            racer.save_schedule(
                schedule.model_copy(
                    update={
                        "enabled": True,
                        "active_from": datetime(2026, 12, 27, 8, 0, tzinfo=UTC),
                    }
                ),
                at=clock.now() + timedelta(seconds=1),
            )

    ch = FakeChannel(identity="fp-email", results=[SendResult.accepted("should-not-send")])
    ch.on_readiness = disable_then_reenable
    outcomes = dispatch_scheduled(
        db_path,
        DAY,
        registry=ChannelRegistry({"email": ch}),
        admitted_at=clock.now(),
        renderers=make_renderers()[0],
        now_fn=clock.now,
    )

    assert ch.sent == []
    by_ch = {o.channel: o for o in outcomes}
    slot = store.get_scheduled_delivery(DAY, "email")
    if mode == "retry":
        assert slot is not None
        assert slot.status == "cancelled"
        assert slot.error_summary == "schedule_disabled"
        assert slot.next_attempt_at is None
        assert slot.attempt_count == 1
        assert by_ch["email"].status == "cancelled"
        assert by_ch["email"].reason == "schedule_disabled"
    else:
        # Unsent first-attempt claim leaves no retryable/submitting row and charges 0 attempts.
        assert slot is None or (slot.status == "cancelled" and slot.attempt_count == 0)


@pytest.mark.parametrize(
    ("provider_result", "expected_status", "expected_error"),
    [
        ("accepted", "accepted", None),
        ("unknown", "unknown", "timeout"),
        ("permanent", "failed", "recipient_rejected"),
        ("retryable", "cancelled", "schedule_disabled"),
    ],
)
def test_t2_inflight_disable_records_real_outcome_and_blocks_retry(
    tmp_path: Path,
    provider_result: str,
    expected_status: str,
    expected_error: str | None,
) -> None:
    from ai_news_agent.delivery.channel import ChannelRegistry, SendResult
    from ai_news_agent.delivery.dispatch import dispatch_scheduled

    db_path = tmp_path / f"t2-inflight-{provider_result}.db"
    init_db(db_path)
    store = ScheduleStore(db_path)
    clock = FakeClock(datetime(2026, 12, 26, 8, 0, tzinfo=UTC))
    schedule = seed_schedule(store, tz="UTC")
    store.save_channel(channel_config("email", confirmed_at=clock.now()))
    seed_digest(db_path, day=DAY)

    result_map = {
        "accepted": SendResult.accepted("msg-123"),
        "unknown": SendResult.unknown(error_code="timeout"),
        "permanent": SendResult.permanent(error_code="recipient_rejected"),
        "retryable": SendResult.retryable(error_code="temporary_failure"),
    }

    def disable_in_flight(_ch: Any, _msg: Any, _dest: Any) -> None:
        ScheduleStore(db_path).save_schedule(
            schedule.model_copy(update={"enabled": False, "active_from": None}),
            at=clock.now(),
        )

    ch = FakeChannel(identity="fp-email", results=[result_map[provider_result]])
    ch.on_send = disable_in_flight
    outcomes = dispatch_scheduled(
        db_path,
        DAY,
        registry=ChannelRegistry({"email": ch}),
        admitted_at=clock.now(),
        renderers=make_renderers()[0],
        now_fn=clock.now,
    )

    assert len(ch.sent) == 1
    by_ch = {o.channel: o for o in outcomes}
    assert by_ch["email"].status == expected_status
    slot = store.get_scheduled_delivery(DAY, "email")
    assert slot is not None
    assert slot.status == expected_status
    assert slot.attempt_count == 1
    assert slot.next_attempt_at is None
    if expected_error is None:
        assert slot.provider_message_id == "msg-123"
    else:
        assert slot.error_summary == expected_error
    if provider_result == "retryable":
        assert by_ch["email"].reason == "schedule_disabled"


def test_t2_undo_claim_does_not_restore_retryable_on_closed_date(
    tmp_path: Path,
) -> None:
    from ai_news_agent.delivery.dispatch import _undo_claim

    db_path = tmp_path / "t2-undo-closed.db"
    init_db(db_path)
    store = ScheduleStore(db_path)
    t0 = datetime(2026, 12, 26, 8, 0, tzinfo=UTC)
    seed_schedule(store, tz="UTC")
    store.save_channel(channel_config("email", confirmed_at=t0))
    _run_id, digest_id, _digest, run = seed_digest(db_path, day=DAY)
    store.save_run(run.model_copy(update={"delivery_closed_at": t0 + timedelta(minutes=1)}))

    previous = DeliveryRecord(
        kind="scheduled",
        scheduled_date=DAY,
        channel="email",
        digest_id=digest_id,
        destination_fingerprint="fp-email",
        status="retryable",
        attempt_count=1,
        created_at=t0,
        updated_at=t0,
        last_attempt_at=t0,
        next_attempt_at=t0 + timedelta(minutes=15),
        error_summary="temporary_failure",
    )
    rec_id = store.insert_delivery(
        previous.model_copy(update={"status": "submitting", "attempt_count": 2, "next_attempt_at": None})
    )
    previous = previous.model_copy(update={"id": rec_id})

    _undo_claim(store, rec_id, 2, previous)

    slot = store.get_delivery(rec_id)
    assert slot is not None
    assert slot.status == "cancelled"
    assert slot.error_summary == "schedule_disabled"
    assert slot.next_attempt_at is None
    assert slot.attempt_count == 1


def test_t2_reconcile_still_marks_submitting_unknown_when_date_closed(
    tmp_path: Path,
) -> None:
    from ai_news_agent.delivery.dispatch import dispatch_scheduled
    from ai_news_agent.delivery.channel import ChannelRegistry

    db_path = tmp_path / "t2-reconcile-closed.db"
    init_db(db_path)
    store = ScheduleStore(db_path)
    t0 = datetime(2026, 12, 26, 8, 0, tzinfo=UTC)
    seed_schedule(store, enabled=False, tz="UTC")
    store.save_channel(channel_config("email", confirmed_at=t0))
    _run_id, digest_id, _digest, run = seed_digest(db_path, day=DAY)
    store.save_run(run.model_copy(update={"delivery_closed_at": t0 + timedelta(minutes=2)}))
    rec_id = store.insert_delivery(
        DeliveryRecord(
            kind="scheduled",
            scheduled_date=DAY,
            channel="email",
            digest_id=digest_id,
            destination_fingerprint="fp-email",
            status="submitting",
            attempt_count=1,
            created_at=t0,
            updated_at=t0,
            last_attempt_at=t0,
        )
    )

    dispatch_scheduled(
        db_path,
        DAY,
        registry=ChannelRegistry({"email": FakeChannel()}),
        admitted_at=t0 + timedelta(minutes=5),
        renderers=make_renderers()[0],
        now_fn=lambda: t0 + timedelta(minutes=5),
    )

    slot = store.get_delivery(rec_id)
    assert slot is not None
    assert slot.status == "unknown"
    assert slot.error_summary == "interrupted_submission"


def test_t2_closed_day_blocks_sibling_channel_but_allows_next_day_and_active_from_edit(
    tmp_path: Path,
) -> None:
    from ai_news_agent.delivery.channel import ChannelRegistry, SendResult
    from ai_news_agent.delivery.dispatch import dispatch_scheduled

    db_path = tmp_path / "t2-sibling-next.db"
    init_db(db_path)
    store = ScheduleStore(db_path)
    t0 = datetime(2026, 12, 26, 8, 0, tzinfo=UTC)
    schedule = seed_schedule(store, tz="UTC")
    store.save_channel(channel_config("email", confirmed_at=t0))
    _run_id, _digest_id, _digest, _run = seed_digest(db_path, day=DAY)

    email_ch = FakeChannel(identity="fp-email", results=[SendResult.accepted("e-1")])
    wecom_ch = FakeChannel(identity="fp-wecom", results=[SendResult.accepted("w-1")])
    dispatch_scheduled(
        db_path,
        DAY,
        registry=ChannelRegistry({"email": email_ch, "wecom": wecom_ch}),
        admitted_at=t0,
        renderers=make_renderers()[0],
        now_fn=lambda: t0,
    )
    assert len(email_ch.sent) == 1

    # Disable then re-enable same day; confirm sibling channel wecom.
    store.save_schedule(schedule.model_copy(update={"enabled": False, "active_from": None}), at=t0 + timedelta(minutes=5))
    store.save_schedule(
        schedule.model_copy(update={"enabled": True, "active_from": datetime(2026, 12, 27, 8, 0, tzinfo=UTC)}),
        at=t0 + timedelta(minutes=10),
    )
    store.save_channel(channel_config("wecom", fingerprint="fp-wecom", confirmed_at=t0 + timedelta(minutes=11)))

    # Sibling wecom must NOT send for closed DAY.
    dispatch_scheduled(
        db_path,
        DAY,
        registry=ChannelRegistry({"email": email_ch, "wecom": wecom_ch}),
        admitted_at=t0 + timedelta(minutes=12),
        renderers=make_renderers()[0],
        now_fn=lambda: t0 + timedelta(minutes=12),
    )
    assert wecom_ch.sent == []
    assert store.get_scheduled_delivery(DAY, "email").status == "accepted"

    # Next day with active_from moved to day+2 (ordinary time edit, NOT closed) MUST still send!
    next_day = DAY + timedelta(days=1)
    t_next = datetime(2026, 12, 27, 8, 0, tzinfo=UTC)
    store.save_schedule(
        schedule.model_copy(
            update={"enabled": True, "active_from": datetime(2026, 12, 28, 8, 0, tzinfo=UTC)}
        ),
        at=t_next,
    )
    seed_digest(db_path, day=next_day)
    outcomes_next = dispatch_scheduled(
        db_path,
        next_day,
        registry=ChannelRegistry({"email": email_ch, "wecom": wecom_ch}),
        admitted_at=t_next,
        renderers=make_renderers()[0],
        now_fn=lambda: t_next,
    )
    by_ch = {o.channel: o for o in outcomes_next}
    assert by_ch["email"].status == "accepted"
    assert by_ch["wecom"].status == "accepted"


@pytest.mark.parametrize(
    ("old_zone", "new_zone"),
    [
        ("Asia/Shanghai", "America/New_York"),
        ("UTC", "Pacific/Honolulu"),
    ],
)
@pytest.mark.parametrize("case", ["retryable_slot", "slotless_generated"])
@pytest.mark.parametrize("reenable_in_new_zone", [False, True])
def test_t2_fix1_timezone_edit_before_disable_cancels_retryable_and_slotless_and_orphan(
    tmp_path: Path,
    old_zone: str,
    new_zone: str,
    case: str,
    reenable_in_new_zone: bool,
) -> None:
    from ai_news_agent.delivery.channel import ChannelRegistry
    from ai_news_agent.delivery.dispatch import dispatch_scheduled

    db_path = tmp_path / "t2-fix1-dispatch.db"
    init_db(db_path)
    store = ScheduleStore(db_path)
    t0 = datetime(2026, 12, 26, 1, 0, tzinfo=UTC)
    base = DigestSchedule(enabled=True, time_of_day=dt_time(0, 30), timezone=old_zone)
    store.save_schedule(base, at=t0 - timedelta(days=2))
    store.save_channel(channel_config("email", confirmed_at=t0))
    _run_id, digest_id, _digest, _run = seed_digest(db_path, day=DAY)
    rec_id = None
    if case == "retryable_slot":
        rec_id = store.insert_delivery(
            DeliveryRecord(
                kind="scheduled",
                scheduled_date=DAY,
                channel="email",
                digest_id=digest_id,
                destination_fingerprint="fp-email",
                status="retryable",
                attempt_count=1,
                created_at=t0,
                updated_at=t0,
                last_attempt_at=t0,
                next_attempt_at=t0 + timedelta(minutes=15),
                error_summary="temporary_failure",
            )
        )

    edited = base.model_copy(update={"timezone": new_zone})
    store.save_schedule(edited, at=t0 + timedelta(minutes=5))
    store.save_schedule(
        edited.model_copy(update={"enabled": False}), at=t0 + timedelta(minutes=10)
    )
    if reenable_in_new_zone:
        # Wait until the new zone reaches Dec 26 as well.
        now = datetime(2026, 12, 26, 15, 0, tzinfo=UTC)
        store.save_schedule(edited, at=now)
    else:
        now = t0 + timedelta(minutes=20)
        store.save_schedule(base, at=now)

    channel = FakeChannel(identity="fp-email")
    dispatch_scheduled(
        db_path,
        DAY,
        registry=ChannelRegistry({"email": channel}),
        admitted_at=now,
        renderers=make_renderers()[0],
        now_fn=lambda: now,
    )

    assert channel.sent == []
    run = store.get_run(DAY)
    assert run is not None
    assert run.delivery_closed_at == t0 + timedelta(minutes=10)
    if rec_id is not None:
        slot = store.get_delivery(rec_id)
        assert slot is not None
        assert slot.status == "cancelled"
        assert slot.error_summary == "schedule_disabled"


# --- T2 review fix 6: a disable just before send must block it ---


@pytest.mark.parametrize("mode", ["first", "retry"])
@pytest.mark.parametrize("reenable", [False, True])
def test_t2_fix6_disable_during_now_fn_blocks_send_without_charging_attempt(
    tmp_path: Path, mode: str, reenable: bool
) -> None:
    from ai_news_agent.delivery.channel import ChannelRegistry
    from ai_news_agent.delivery.dispatch import dispatch_scheduled

    db_path = tmp_path / "t2-fix6.db"
    init_db(db_path)
    store = ScheduleStore(db_path)
    now = datetime(2026, 12, 26, 8, 20, tzinfo=UTC)
    t0 = datetime(2026, 12, 26, 8, 0, tzinfo=UTC)
    schedule = seed_schedule(store, tz="UTC")
    store.save_channel(channel_config("email", confirmed_at=t0))
    _run_id, digest_id, _digest, _run = seed_digest(db_path, day=DAY)
    rec_id = None
    if mode == "retry":
        rec_id = store.insert_delivery(
            DeliveryRecord(
                kind="scheduled",
                scheduled_date=DAY,
                channel="email",
                digest_id=digest_id,
                destination_fingerprint="fp-email",
                status="retryable",
                attempt_count=1,
                created_at=t0,
                updated_at=t0,
                last_attempt_at=t0,
                next_attempt_at=t0 + timedelta(minutes=15),
                error_summary="temporary_failure",
            )
        )
    armed = [False]

    def arm_on_boundary_readiness(_ch: Any, _cfg: Any, calls: int) -> None:
        if calls == 2:
            armed[0] = True

    def now_fn() -> datetime:
        if armed[0]:
            armed[0] = False
            store.save_schedule(
                schedule.model_copy(update={"enabled": False}), at=now
            )
            if reenable:
                store.save_schedule(schedule, at=now + timedelta(seconds=1))
        return now

    channel = FakeChannel(identity="fp-email")
    channel.on_readiness = arm_on_boundary_readiness
    dispatch_scheduled(
        db_path,
        DAY,
        registry=ChannelRegistry({"email": channel}),
        admitted_at=now,
        renderers=make_renderers()[0],
        now_fn=now_fn,
    )

    assert channel.sent == []
    slot = store.get_scheduled_delivery(DAY, "email")
    if mode == "first":
        assert slot is None
        return
    assert slot is not None
    assert slot.id == rec_id
    assert slot.status == "cancelled"
    assert slot.error_summary == "schedule_disabled"
    assert slot.attempt_count == 1
    assert slot.next_attempt_at is None


# --- T2 round 2: the final gate must judge the clock after its lock wait ---


def _advance_clock_while_gate_waits(
    monkeypatch: pytest.MonkeyPatch, clock: FakeClock, to: datetime
) -> None:
    """Move ``clock`` to ``to`` once the final send gate holds its write lock."""
    from contextlib import contextmanager

    from ai_news_agent.delivery import dispatch

    real_gate = dispatch._final_send_gate
    real_transaction = ScheduleStore.immediate_transaction
    in_gate = [False]

    @contextmanager
    def delayed_transaction(self: ScheduleStore) -> Any:
        with real_transaction(self) as tx:
            if in_gate[0]:
                clock.set(to)
            yield tx

    def gate(*args: Any, **kwargs: Any) -> Any:
        in_gate[0] = True
        try:
            return real_gate(*args, **kwargs)
        finally:
            in_gate[0] = False

    monkeypatch.setattr(ScheduleStore, "immediate_transaction", delayed_transaction)
    monkeypatch.setattr(dispatch, "_final_send_gate", gate)


def test_t2_r2_retry_crossing_midnight_during_final_send_gate_blocked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ai_news_agent.delivery.channel import ChannelRegistry
    from ai_news_agent.delivery.dispatch import dispatch_scheduled

    db_path = tmp_path / "t2-r2-midnight.db"
    init_db(db_path)
    store = ScheduleStore(db_path)
    before = datetime(2026, 12, 26, 23, 59, 59, 950_000, tzinfo=UTC)
    after = datetime(2026, 12, 27, 0, 0, 0, 50_000, tzinfo=UTC)
    t0 = datetime(2026, 12, 26, 23, 30, tzinfo=UTC)
    seed_schedule(store, tz="UTC")
    store.save_channel(channel_config("email", confirmed_at=t0))
    _run_id, digest_id, _digest, _run = seed_digest(db_path, day=DAY)
    store.insert_delivery(
        DeliveryRecord(
            kind="scheduled",
            scheduled_date=DAY,
            channel="email",
            digest_id=digest_id,
            destination_fingerprint="fp-email",
            status="retryable",
            attempt_count=1,
            created_at=t0,
            updated_at=t0,
            last_attempt_at=t0,
            next_attempt_at=t0 + timedelta(minutes=15),
            error_summary="temporary_failure",
        )
    )
    clock = FakeClock(before)
    _advance_clock_while_gate_waits(monkeypatch, clock, after)
    channel = FakeChannel(identity="fp-email")

    outcomes = dispatch_scheduled(
        db_path,
        DAY,
        registry=ChannelRegistry({"email": channel}),
        admitted_at=before,
        renderers=make_renderers()[0],
        now_fn=clock.now,
    )

    assert channel.sent == []
    (outcome,) = scheduled_outcomes(outcomes)
    assert outcome.status == "failed"
    assert outcome.reason == "retry_window_closed"
    slot = store.get_scheduled_delivery(DAY, "email")
    assert slot is not None
    assert slot.status == "failed"
    assert slot.attempt_count == 1
    assert slot.next_attempt_at is None
    assert slot.updated_at == after


def test_t2_r2_admitted_initial_send_survives_midnight_during_final_send_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ai_news_agent.delivery.channel import ChannelRegistry
    from ai_news_agent.delivery.dispatch import dispatch_scheduled

    db_path = tmp_path / "t2-r2-admitted.db"
    init_db(db_path)
    store = ScheduleStore(db_path)
    before = datetime(2026, 12, 26, 23, 59, 59, tzinfo=UTC)
    after = datetime(2026, 12, 27, 0, 0, 1, tzinfo=UTC)
    seed_schedule(store, tz="UTC")
    store.save_channel(channel_config("email", confirmed_at=before))
    seed_digest(db_path, day=DAY)
    clock = FakeClock(before)
    _advance_clock_while_gate_waits(monkeypatch, clock, after)
    channel = FakeChannel(identity="fp-email")

    dispatch_scheduled(
        db_path,
        DAY,
        registry=ChannelRegistry({"email": channel}),
        admitted_at=before,
        renderers=make_renderers()[0],
        now_fn=clock.now,
    )

    assert len(channel.sent) == 1
    slot = store.get_scheduled_delivery(DAY, "email")
    assert slot is not None
    assert slot.status == "accepted"
