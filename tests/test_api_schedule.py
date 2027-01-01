"""Tests for /api/v1/schedule routes and the local-only control rule (T10)."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from ai_news_agent.access import AccessConfig
from ai_news_agent.api.app import create_app
from ai_news_agent.api.routers import schedule as schedule_router
from ai_news_agent.credentials import DELIVERY_CREDENTIAL_NAMES
from ai_news_agent.delivery.channel import CHANNEL_ORDER, SendResult
from ai_news_agent.models import Digest, DigestEntry, FollowUpAction, SourceKind
from ai_news_agent.scheduling.models import (
    ChannelConfig,
    DeliveryRecord,
    DigestSchedule,
    EmailSettings,
    ScheduledRun,
)
from ai_news_agent.scheduling.store import ScheduleStore
from ai_news_agent.scheduling.timing import due_target
from ai_news_agent.services.composition import Application, build_application
from ai_news_agent.storage import DigestStore

BASE = "/api/v1/schedule"
LOCAL_URL = "http://127.0.0.1:8765"
NOW = datetime(2026, 3, 10, 12, 0, tzinfo=UTC)

PASSWORD = "smtp-secret-pw-9911"
RECIPIENT = "owner.private@example.com"
WEBHOOK = "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=hook-secret-1234"
WEBHOOK_2 = "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=hook-secret-5678"
TWILIO_SID = "AC" + "a1" * 16
TWILIO_TOKEN = "twilio-secret-token"
TEMPLATE = "HX" + "b2" * 16

EMAIL_BODY: dict[str, Any] = {
    "host": "smtp.example.com",
    "port": 465,
    "tls_mode": "implicit",
    "username": "mailer",
    "sender": "digest@example.com",
    "recipient": RECIPIENT,
    "password": PASSWORD,
}
SCHEDULE_BODY: dict[str, Any] = {
    "enabled": True,
    "time": "09:30",
    "timezone": "Asia/Shanghai",
    "sources": ["juya", "github"],
    "topic": "agents",
}

CONTROLS: list[tuple[str, str, dict[str, Any] | None]] = [
    ("GET", "", None),
    ("PUT", "", SCHEDULE_BODY),
    ("POST", "/preview", SCHEDULE_BODY),
    ("GET", "/channels", None),
    ("PUT", "/channels/email", EMAIL_BODY),
    ("PUT", "/channels/email/enabled", {"enabled": False}),
    ("DELETE", "/secrets/SMTP_PASSWORD", None),
    ("POST", "/channels/email/test", None),
    ("POST", "/channels/email/confirm", {"test_id": 1}),
    ("GET", "/dry-run", None),
    ("GET", "/setup-script", None),
]
CONTROL_IDS = [f"{method} {path or '/'}" for method, path, _ in CONTROLS]


@pytest.fixture(autouse=True)
def _environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "AI_NEWS_AGENT_REMOTE",
        "AI_NEWS_AGENT_ACCESS_TOKEN",
        "AI_NEWS_AGENT_CORS_ORIGINS",
        *DELIVERY_CREDENTIAL_NAMES,
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AI_NEWS_AGENT_SECRET_KEY", Fernet.generate_key().decode())


def _app(tmp_path: Path, *, access: AccessConfig | None = None, fake: bool = True) -> Application:
    return build_application(fake=fake, db_path=tmp_path / "schedule.db", access=access)


def _client(
    application: Application,
    *,
    host: str = "127.0.0.1",
    base_url: str = LOCAL_URL,
    headers: dict[str, str] | None = None,
) -> TestClient:
    return TestClient(
        create_app(application),
        client=(host, 50000),
        base_url=base_url,
        headers=headers,
    )


def _at(application: Application, now: datetime) -> Application:
    return replace(
        application,
        delivery_runtime=replace(application.delivery_runtime, now_fn=lambda: now),
    )


def _call(
    client: TestClient, method: str, path: str, body: dict[str, Any] | None, **kwargs: Any
):
    if body is not None:
        kwargs["json"] = body
    return client.request(method, BASE + path, **kwargs)


def _channel(client: TestClient, name: str) -> dict[str, Any]:
    channels = client.get(f"{BASE}/channels").json()["channels"]
    return next(row for row in channels if row["channel"] == name)


def _confirm(client: TestClient, name: str, tested: Any, **body: Any):
    return client.post(
        f"{BASE}/channels/{name}/confirm",
        json={"test_id": tested.json()["test_id"], **body},
    )


def _test_and_confirm(client: TestClient, name: str, **body: Any):
    tested = client.post(f"{BASE}/channels/{name}/test")
    assert tested.json()["status"] == "accepted", tested.text
    return _confirm(client, name, tested, **body)


def _activate_email(client: TestClient) -> None:
    assert client.put(f"{BASE}/channels/email", json=EMAIL_BODY).status_code == 200
    assert _test_and_confirm(client, "email").status_code == 200


def _assert_no_secrets(text: str) -> None:
    for value in (PASSWORD, RECIPIENT, "hook-secret", TWILIO_TOKEN, TWILIO_SID):
        assert value not in text


def _untouched_channels() -> list[ChannelConfig]:
    return [ChannelConfig(channel=name, settings={}) for name in CHANNEL_ORDER]


# -- access matrix ---------------------------------------------------------


def _assert_refused(application: Application, client: TestClient, method: str, path: str,
                    body: dict[str, Any] | None, **kwargs: Any) -> None:
    response = _call(client, method, path, body, **kwargs)

    assert response.status_code == 403, response.text
    store = application.schedule_store
    assert store.get_schedule() == DigestSchedule()
    assert store.list_channels() == _untouched_channels()


@pytest.mark.parametrize(("method", "path", "body"), CONTROLS, ids=CONTROL_IDS)
def test_controls_refuse_non_loopback_client_with_a_valid_token(
    tmp_path: Path, method: str, path: str, body: dict[str, Any] | None
) -> None:
    application = _app(tmp_path, access=AccessConfig(access_token="tok"))
    client = _client(
        application, host="192.168.1.20", headers={"Authorization": "Bearer tok"}
    )

    _assert_refused(application, client, method, path, body)


@pytest.mark.parametrize(("method", "path", "body"), CONTROLS, ids=CONTROL_IDS)
def test_controls_refuse_remote_mode_even_from_loopback(
    tmp_path: Path, method: str, path: str, body: dict[str, Any] | None
) -> None:
    application = _app(tmp_path, access=AccessConfig(remote=True, access_token="tok"))
    client = _client(application, headers={"Authorization": "Bearer tok"})

    _assert_refused(application, client, method, path, body)


@pytest.mark.parametrize(("method", "path", "body"), CONTROLS, ids=CONTROL_IDS)
def test_controls_refuse_requests_through_a_local_reverse_proxy(
    tmp_path: Path, method: str, path: str, body: dict[str, Any] | None
) -> None:
    application = _app(tmp_path)
    client = _client(application, headers={"X-Forwarded-For": "203.0.113.9"})

    _assert_refused(application, client, method, path, body)


@pytest.mark.parametrize(
    "headers",
    [
        {"Forwarded": "for=203.0.113.9"},
        {"Via": "1.1 proxy"},
        {"X-Real-IP": "127.0.0.1"},
        {"X-Forwarded-Host": "news.example.com"},
        {"X-Forwarded-Proto": ""},
        {"CF-Connecting-IP": "203.0.113.9"},
        {"True-Client-IP": "203.0.113.9"},
        {"Host": "news.example.com"},
        {"Host": "127.0.0.1.evil.example"},
        {"Host": "127.0.0.1:abc"},
        {"Host": ""},
        {"Origin": "https://evil.example"},
        {"Origin": "null"},
        {"Origin": "https://evil.example", "Sec-Fetch-Site": "same-origin"},
        {"Sec-Fetch-Site": "cross-site"},
        {"Sec-Fetch-Site": "same-site"},
    ],
    ids=lambda value: ",".join(f"{k}={v}" for k, v in value.items()),
)
def test_proxy_host_and_cross_site_signals_refuse_a_test_and_a_change(
    tmp_path: Path, headers: dict[str, str]
) -> None:
    application = _app(tmp_path)
    client = _client(application)

    _assert_refused(application, client, "PUT", "", SCHEDULE_BODY, headers=headers)
    _assert_refused(
        application, client, "POST", "/channels/email/test", None, headers=headers
    )


@pytest.mark.parametrize(
    ("host", "base_url", "headers"),
    [
        ("127.0.0.1", LOCAL_URL, {}),
        ("127.0.0.1", "http://localhost:8765", {"Origin": "http://localhost:5173"}),
        # TestClient cannot parse an IPv6 base URL, so set Host directly.
        ("::1", LOCAL_URL, {"Host": "[::1]:8765", "Origin": "http://127.0.0.1:5173",
                            "Sec-Fetch-Site": "cross-site"}),
        ("127.0.0.1", "http://127.0.0.1", {"Sec-Fetch-Site": "same-origin"}),
        ("127.0.0.1", LOCAL_URL, {"Sec-Fetch-Site": "none"}),
    ],
)
def test_local_clients_may_change_the_schedule(
    tmp_path: Path, host: str, base_url: str, headers: dict[str, str]
) -> None:
    client = _client(_app(tmp_path), host=host, base_url=base_url)

    response = client.put(BASE, json=SCHEDULE_BODY, headers=headers)

    assert response.status_code == 200, response.text


@pytest.mark.parametrize(("method", "path", "body"), CONTROLS, ids=CONTROL_IDS)
@pytest.mark.parametrize("header", [{}, {"Authorization": "Bearer wrong"}])
def test_configured_token_is_still_required_locally(
    tmp_path: Path,
    header: dict[str, str],
    method: str,
    path: str,
    body: dict[str, Any] | None,
) -> None:
    client = _client(_app(tmp_path, access=AccessConfig(access_token="tok")))

    assert _call(client, method, path, body, headers=header).status_code == 401


def test_token_check_comes_before_the_local_rule(tmp_path: Path) -> None:
    client = _client(
        _app(tmp_path, access=AccessConfig(access_token="tok")), host="192.168.1.20"
    )

    assert client.put(BASE, json=SCHEDULE_BODY).status_code == 401
    assert client.get(f"{BASE}/status").status_code == 401


def test_remote_reads_show_status_and_records_without_destinations_or_secrets(
    tmp_path: Path,
) -> None:
    application = _app(tmp_path)
    local = _client(application)
    _activate_email(local)
    remote = _client(application, host="192.168.1.20")

    status = remote.get(f"{BASE}/status")
    records = remote.get(f"{BASE}/records")

    assert status.status_code == 200
    assert records.status_code == 200
    assert status.json()["can_manage"] is False
    local_status = local.get(f"{BASE}/status").json()
    assert local_status["can_manage"] is True
    assert {**local_status, "can_manage": False} == status.json()
    assert records.json() == local.get(f"{BASE}/records").json()
    for response in (status, records):
        _assert_no_secrets(response.text)
        assert "smtp.example.com" not in response.text
        assert "fingerprint" not in response.text
        assert "provider_message_id" not in response.text


def test_delivery_secret_names_stay_unavailable_on_settings_routes(
    tmp_path: Path,
) -> None:
    client = _client(_app(tmp_path))

    for name in DELIVERY_CREDENTIAL_NAMES:
        response = client.put(
            f"/api/v1/settings/credentials/{name}", json={"value": "x"}
        )
        assert response.status_code == 404


# -- schedule --------------------------------------------------------------


def test_schedule_defaults_then_saves(tmp_path: Path) -> None:
    client = _client(_at(_app(tmp_path), NOW))

    default = client.get(BASE).json()
    saved = client.put(BASE, json=SCHEDULE_BODY)

    assert default == {
        "enabled": False,
        "time": "08:00",
        "timezone": "UTC",
        "sources": ["juya"],
        "topic": None,
    }
    assert saved.status_code == 200
    assert saved.json() == SCHEDULE_BODY
    assert client.get(BASE).json() == SCHEDULE_BODY


@pytest.mark.parametrize(
    "change",
    [
        {"timezone": "Mars/Base"},
        {"timezone": "America"},
        {"timezone": ""},
        {"sources": ["myspace"]},
        {"sources": []},
        {"time": "25:00"},
        {"time": "9am"},
        {"time": "09:30:15"},
        {"unexpected": True},
    ],
    ids=str,
)
def test_invalid_schedule_is_rejected(tmp_path: Path, change: dict[str, Any]) -> None:
    application = _app(tmp_path)
    client = _client(application)

    saved = client.put(BASE, json={**SCHEDULE_BODY, **change})
    previewed = client.post(f"{BASE}/preview", json={**SCHEDULE_BODY, **change})

    assert saved.status_code == 400, saved.text
    assert previewed.status_code == 400
    assert application.schedule_store.get_schedule() == DigestSchedule()


def test_preview_returns_next_due_without_saving(tmp_path: Path) -> None:
    application = _at(_app(tmp_path), NOW)
    client = _client(application)

    response = client.post(
        f"{BASE}/preview",
        json={**SCHEDULE_BODY, "time": "13:00", "timezone": "UTC"},
    )

    assert response.status_code == 200
    body = response.json()
    assert datetime.fromisoformat(body["next_due_at"]) == NOW.replace(hour=13)
    assert body["owed_date"] is None
    assert application.schedule_store.get_schedule() == DigestSchedule()
    assert application.schedule_store.list_runs() == {}


def test_edit_persists_a_date_still_owed(tmp_path: Path) -> None:
    application = _at(_app(tmp_path), NOW)
    store = application.schedule_store
    store.save_schedule(
        DigestSchedule(
            enabled=True,
            time_of_day="11:00",
            timezone="UTC",
            active_from=NOW - timedelta(days=2),
        )
    )
    client = _client(application)
    edit = {**SCHEDULE_BODY, "time": "18:00", "timezone": "UTC"}
    owed_at = NOW.replace(hour=11)

    preview = client.post(f"{BASE}/preview", json=edit).json()
    assert store.list_runs() == {}
    assert client.put(BASE, json=edit).status_code == 200

    assert preview["owed_date"] == NOW.date().isoformat()
    assert datetime.fromisoformat(preview["next_due_at"]) == owed_at
    run = store.get_run(NOW.date())
    assert run is not None
    assert (run.status, run.scheduled_for) == ("pending", owed_at)
    assert store.get_schedule().active_from == owed_at
    status = client.get(f"{BASE}/status").json()
    assert datetime.fromisoformat(status["next_due_at"]) == owed_at


def _put_at(
    application: Application, now: datetime, at_time: str, *, enabled: bool = True
) -> None:
    client = _client(_at(application, now))
    body = {**SCHEDULE_BODY, "enabled": enabled, "time": at_time, "timezone": "UTC"}
    response = client.put(BASE, json=body)
    assert response.status_code == 200, response.text


def _seed_daily(application: Application, at_time: str) -> None:
    application.schedule_store.save_schedule(
        DigestSchedule(
            enabled=True,
            time_of_day=at_time,
            timezone="UTC",
            active_from=NOW - timedelta(days=2),
        )
    )


def test_edit_rebases_a_superseded_failed_row_to_the_owed_instant(
    tmp_path: Path,
) -> None:
    application = _app(tmp_path)
    store = application.schedule_store
    day = NOW.date()
    _seed_daily(application, "08:00")
    failed = ScheduledRun(
        scheduled_date=day,
        status="failed",
        generation_attempts=1,
        reason="timeout",
        scheduled_for=NOW.replace(hour=8),
    )
    store.save_run(failed)
    _put_at(application, NOW.replace(hour=8, minute=10), "08:00", enabled=False)
    _put_at(application, NOW.replace(hour=8, minute=15), "09:00")
    later = NOW.replace(hour=9, minute=5)
    owed_at = NOW.replace(hour=9)
    target = due_target(store.get_schedule(), store.list_runs(), later)
    assert (target.scheduled_date, target.scheduled_for) == (day, owed_at)
    edit = {**SCHEDULE_BODY, "time": "07:00", "timezone": "UTC"}
    client = _client(_at(application, later))

    preview = client.post(f"{BASE}/preview", json=edit).json()
    assert store.get_run(day) == failed
    assert client.put(BASE, json=edit).status_code == 200

    assert preview["owed_date"] == day.isoformat()
    assert datetime.fromisoformat(preview["next_due_at"]) == owed_at
    assert store.get_run(day) == failed.model_copy(update={"scheduled_for": owed_at})
    target = due_target(store.get_schedule(), store.list_runs(), later)
    assert (target.scheduled_date, target.scheduled_for) == (day, owed_at)


def test_edit_rebases_a_superseded_pending_row_to_the_owed_instant(
    tmp_path: Path,
) -> None:
    application = _app(tmp_path)
    store = application.schedule_store
    day = NOW.date()
    _seed_daily(application, "08:00")
    _put_at(application, NOW.replace(hour=9), "11:00")
    _put_at(application, NOW.replace(hour=9, minute=30), "11:00", enabled=False)
    _put_at(application, NOW.replace(hour=10), "11:00")

    _put_at(application, NOW, "15:00")

    owed_at = NOW.replace(hour=11)
    assert store.get_run(day).scheduled_for == owed_at
    target = due_target(store.get_schedule(), store.list_runs(), NOW)
    assert (target.scheduled_date, target.scheduled_for) == (day, owed_at)


@pytest.mark.parametrize(
    "change", [{"time": "18:00"}, {"enabled": False}], ids=["time", "disable"]
)
def test_edit_records_dates_the_old_schedule_already_missed(
    tmp_path: Path, change: dict[str, Any]
) -> None:
    application = _at(_app(tmp_path), NOW)
    store = application.schedule_store
    store.save_schedule(
        DigestSchedule(
            enabled=True,
            time_of_day="08:00",
            timezone="UTC",
            active_from=NOW - timedelta(days=3),
        )
    )
    absent, failed_day = date(2026, 3, 8), date(2026, 3, 9)
    failed = ScheduledRun(
        scheduled_date=failed_day,
        status="failed",
        generation_attempts=1,
        reason="timeout",
        scheduled_for=datetime(2026, 3, 9, 8, 0, tzinfo=UTC),
    )
    store.save_run(failed)
    client = _client(application)
    edit = {**SCHEDULE_BODY, "time": "08:00", "timezone": "UTC", **change}

    assert client.post(f"{BASE}/preview", json=edit).status_code == 200
    assert store.list_runs() == {failed_day: failed}
    assert client.put(BASE, json=edit).status_code == 200

    assert store.get_run(absent) == ScheduledRun(
        scheduled_date=absent,
        status="missed",
        scheduled_for=datetime(2026, 3, 8, 8, 0, tzinfo=UTC),
    )
    assert store.get_run(failed_day) == failed.model_copy(update={"status": "missed"})


def test_edit_leaves_digested_and_generating_dates_alone(tmp_path: Path) -> None:
    application = _at(_app(tmp_path), NOW)
    store = application.schedule_store
    store.save_schedule(
        DigestSchedule(
            enabled=True,
            time_of_day="08:00",
            timezone="UTC",
            active_from=NOW - timedelta(days=3),
        )
    )
    digested, generating_day = date(2026, 3, 8), date(2026, 3, 9)
    _seed_usable_digest(application, digested)
    rows = {
        digested: ScheduledRun(
            scheduled_date=digested, status="failed", generation_attempts=1
        ),
        generating_day: ScheduledRun(
            scheduled_date=generating_day, status="generating", generation_attempts=1
        ),
    }
    for row in rows.values():
        store.save_run(row)

    _put_at(application, NOW, "18:00", enabled=False)

    assert store.list_runs() == rows


def test_timezone_edit_after_midnight_does_not_reopen_the_missed_date(
    tmp_path: Path,
) -> None:
    application = _app(tmp_path)
    store = application.schedule_store
    # 00:05 on 2026-03-10 in Shanghai, still 2026-03-09 in New York.
    now = datetime(2026, 3, 9, 16, 5, tzinfo=UTC)
    store.save_schedule(
        DigestSchedule(
            enabled=True,
            time_of_day="08:00",
            timezone="Asia/Shanghai",
            active_from=now - timedelta(days=2),
        )
    )
    day = date(2026, 3, 9)
    store.save_run(
        ScheduledRun(
            scheduled_date=day,
            status="failed",
            generation_attempts=1,
            scheduled_for=datetime(2026, 3, 9, 0, 0, tzinfo=UTC),
        )
    )
    client = _client(_at(application, now))
    edit = {**SCHEDULE_BODY, "time": "20:00", "timezone": "America/New_York"}
    next_at = datetime(2026, 3, 11, 0, 0, tzinfo=UTC)

    preview = client.post(f"{BASE}/preview", json=edit).json()
    assert client.put(BASE, json=edit).status_code == 200

    assert datetime.fromisoformat(preview["next_due_at"]) == next_at
    assert store.get_run(day).status == "missed"
    assert store.get_schedule().active_from == next_at


def test_timezone_edit_of_a_carried_activation_records_no_earlier_missed_date(
    tmp_path: Path,
) -> None:
    application = _app(tmp_path)
    store = application.schedule_store
    _put_at(application, datetime(2026, 3, 10, 0, 0, tzinfo=UTC), "00:30")
    edit = {**SCHEDULE_BODY, "time": "20:00", "timezone": "America/Los_Angeles"}
    for minute in (0, 5):
        now = datetime(2026, 3, 10, 10, minute, tzinfo=UTC)
        response = _client(_at(application, now)).put(BASE, json=edit)
        assert response.status_code == 200, response.text

    runs = store.list_runs()
    assert list(runs) == [date(2026, 3, 10)]
    assert runs[date(2026, 3, 10)].status == "pending"


@pytest.mark.parametrize("new_time", ["07:00", "18:00"])
def test_edit_during_generation_keeps_today_owed_without_touching_the_row(
    tmp_path: Path, new_time: str
) -> None:
    application = _app(tmp_path)
    store = application.schedule_store
    _seed_daily(application, "08:00")
    day, due_at = NOW.date(), NOW.replace(hour=8)
    generating = ScheduledRun(
        scheduled_date=day,
        status="generating",
        generation_attempts=1,
        scheduled_for=due_at,
    )
    store.save_run(generating)

    _put_at(application, NOW.replace(hour=8, minute=5), new_time)

    assert store.get_run(day) == generating
    assert store.get_schedule().active_from == due_at


def test_preview_during_generation_reports_today_as_next_due(tmp_path: Path) -> None:
    application = _app(tmp_path)
    store = application.schedule_store
    _seed_daily(application, "08:00")
    due_at = NOW.replace(hour=8)
    generating = ScheduledRun(
        scheduled_date=NOW.date(),
        status="generating",
        generation_attempts=1,
        scheduled_for=due_at,
    )
    store.save_run(generating)
    client = _client(_at(application, NOW.replace(hour=8, minute=5)))
    body = {**SCHEDULE_BODY, "time": "07:00", "timezone": "UTC"}

    preview = client.post(f"{BASE}/preview", json=body).json()

    assert preview["owed_date"] == NOW.date().isoformat()
    assert datetime.fromisoformat(preview["next_due_at"]) == due_at
    assert store.get_run(NOW.date()) == generating


def test_enabling_during_generation_skips_to_the_next_day(tmp_path: Path) -> None:
    application = _app(tmp_path)
    store = application.schedule_store
    _put_at(application, NOW.replace(hour=8), "08:00", enabled=False)
    store.save_run(
        ScheduledRun(
            scheduled_date=NOW.date(), status="generating", generation_attempts=1
        )
    )

    _put_at(application, NOW.replace(hour=8, minute=5), "18:00")

    assert store.get_schedule().active_from == NOW.replace(day=11, hour=18)


def _seed_usable_digest(application: Application, day: date) -> None:
    digests = DigestStore(application.db_path)
    run_id = digests.save_run(
        requested_at=NOW,
        timeframe="today",
        topics=["RAG"],
        connector_names=["github"],
        scheduled_date=day,
    )
    entry = DigestEntry(
        source_kind=SourceKind.GITHUB,
        source_id="repo",
        title="Title",
        source_name="GitHub",
        source_url="https://github.com/a/repo",
        summary="S",
        why_it_matters="W",
        background_knowledge="B",
        follow_up_action=FollowUpAction.READ,
    )
    digests.save_digest(
        run_id,
        Digest(generated_at=NOW, entries=[entry], topics=["RAG"], timeframe="today"),
    )


def test_dry_run_reports_without_changing_anything(tmp_path: Path) -> None:
    application = _app(tmp_path)
    client = _client(application)

    response = client.get(f"{BASE}/dry-run")

    assert response.status_code == 200
    assert response.json() == {
        "due": False,
        "reason": "disabled",
        "action": "none",
        "next_due_at": None,
    }


# -- status and records ----------------------------------------------------


def test_status_keeps_check_delivery_and_staleness_separate(tmp_path: Path) -> None:
    application = _at(_app(tmp_path), NOW)
    store = application.schedule_store
    client = _client(application)
    assert client.get(f"{BASE}/status").json()["check_stale"] is False

    assert client.put(BASE, json=SCHEDULE_BODY).status_code == 200
    never = client.get(f"{BASE}/status").json()
    assert never["check_stale"] is True
    assert never["last_checked_at"] is None
    assert never["last_run"] is None
    assert never["last_delivery"] is None

    store.mark_checked(NOW - timedelta(minutes=44))
    assert client.get(f"{BASE}/status").json()["check_stale"] is False
    store.mark_checked(NOW - timedelta(minutes=46))
    assert client.get(f"{BASE}/status").json()["check_stale"] is True

    day = date(2026, 3, 9)
    store.save_run(ScheduledRun(scheduled_date=day, status="quiet", reason="no_news"))
    _insert_delivery(application, day, "email", "failed", NOW - timedelta(hours=5),
                     error_summary="auth_rejected: rejected")
    _insert_delivery(application, day, "wecom", "pending", NOW)
    store.insert_delivery(
        DeliveryRecord(
            kind="test", channel="email", status="accepted", attempt_count=1,
            created_at=NOW, updated_at=NOW,
        )
    )

    body = client.get(f"{BASE}/status").json()

    assert body["last_run"]["date"] == "2026-03-09"
    assert body["last_run"]["status"] == "quiet"
    assert body["last_delivery"]["channel"] == "email"
    assert body["last_delivery"]["status"] == "failed"
    assert body["last_delivery"]["error"] == "auth_rejected: rejected"


def _insert_delivery(
    application: Application,
    day: date,
    channel: str,
    status: str,
    at: datetime,
    **extra: Any,
) -> int:
    store = application.schedule_store
    if store.get_run(day) is None:
        store.save_run(ScheduledRun(scheduled_date=day, status="generated"))
    record = DeliveryRecord(
        kind="scheduled", scheduled_date=day, channel=channel, digest_id=1,
        status=status, created_at=at, updated_at=at, **extra,
    )
    # A plain bound connection leaves foreign keys off: no digest row is needed.
    with closing(sqlite3.connect(application.db_path)) as conn, conn:
        return ScheduleStore(application.db_path, conn=conn).insert_delivery(record)


def test_records_filter_and_hide_provider_identifiers(tmp_path: Path) -> None:
    application = _app(tmp_path)
    store = application.schedule_store
    for channel, kind_status in (("email", "accepted"), ("wecom", "failed")):
        store.insert_delivery(
            DeliveryRecord(
                kind="test", channel=channel, status=kind_status, attempt_count=1,
                destination_fingerprint="f" * 64, provider_message_id="SM-provider-id",
                created_at=NOW, updated_at=NOW,
            )
        )
    client = _client(application)

    response = client.get(f"{BASE}/records", params={"channel": "email"})

    assert response.status_code == 200
    rows = response.json()["records"]
    assert [(row["channel"], row["status"], row["kind"]) for row in rows] == [
        ("email", "accepted", "test")
    ]
    assert "SM-provider-id" not in response.text
    assert "f" * 64 not in response.text
    assert client.get(f"{BASE}/records", params={"limit": 0}).status_code == 400
    assert client.get(f"{BASE}/records", params={"kind": "nope"}).status_code == 400


# -- channels --------------------------------------------------------------


def test_email_setup_test_confirm_and_enable(tmp_path: Path) -> None:
    client = _client(_app(tmp_path))
    assert _channel(client, "email")["state"] == "not_configured"

    saved = client.put(f"{BASE}/channels/email", json=EMAIL_BODY)

    assert saved.status_code == 200, saved.text
    assert saved.json()["state"] == "needs_test"
    assert saved.json()["settings"]["recipient"] == RECIPIENT
    assert PASSWORD not in saved.text
    assert "authorized_host" not in saved.text
    enable = client.put(f"{BASE}/channels/email/enabled", json={"enabled": True})
    assert enable.status_code == 400
    untested = client.post(f"{BASE}/channels/email/confirm", json={"test_id": 1})
    assert untested.status_code == 409

    tested = client.post(f"{BASE}/channels/email/test")
    assert tested.status_code == 200
    assert tested.json()["status"] == "accepted"
    assert _channel(client, "email")["state"] == "awaiting_confirmation"

    confirmed = _confirm(client, "email", tested)
    assert confirmed.status_code == 200
    assert confirmed.json()["state"] == "active"
    assert confirmed.json()["enabled"] is True
    assert confirmed.json()["confirmed_at"] is not None

    off = client.put(f"{BASE}/channels/email/enabled", json={"enabled": False})
    assert off.json()["state"] == "off"
    on = client.put(f"{BASE}/channels/email/enabled", json={"enabled": True})
    assert on.json()["state"] == "active"

    listed = client.get(f"{BASE}/channels")
    assert PASSWORD not in listed.text
    assert listed.json()["secrets"]["SMTP_PASSWORD"] == "set"
    assert listed.json()["secrets"]["TWILIO_AUTH_TOKEN"] == "unset"


def test_confirm_without_enabling_leaves_the_channel_off(tmp_path: Path) -> None:
    client = _client(_app(tmp_path))
    client.put(f"{BASE}/channels/email", json=EMAIL_BODY)
    response = _test_and_confirm(client, "email", enable=False)

    assert response.status_code == 200
    assert (response.json()["state"], response.json()["enabled"]) == ("off", False)


def test_confirm_does_not_enable_a_destination_confirmed_with_enable_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    application = _app(tmp_path)
    client = _client(application)
    client.put(f"{BASE}/channels/email", json=EMAIL_BODY)
    real_confirm = schedule_router.confirm_test
    calls: list[str] = []

    def confirm_then_replace(*args: Any, **kwargs: Any) -> Any:
        outcome = real_confirm(*args, **kwargs)
        calls.append("confirm")
        if len(calls) == 1:
            # A second request replaces destination A with B and confirms B off.
            other = _client(application)
            body = {**EMAIL_BODY, "recipient": "someone.else@example.com"}
            assert other.put(f"{BASE}/channels/email", json=body).status_code == 200
            assert _test_and_confirm(other, "email", enable=False).status_code == 200
        return outcome

    monkeypatch.setattr(schedule_router, "confirm_test", confirm_then_replace)

    response = _test_and_confirm(client, "email", enable=True)

    assert response.status_code == 200, response.text
    assert len(calls) == 2
    channel = _channel(client, "email")
    assert (channel["state"], channel["enabled"]) == ("off", False)


def test_incomplete_channel_saves_and_its_test_is_not_sent(tmp_path: Path) -> None:
    application = _app(tmp_path)
    client = _client(application)

    saved = client.put(f"{BASE}/channels/email", json={"host": "smtp.example.com"})
    tested = client.post(f"{BASE}/channels/email/test")
    enable = client.put(f"{BASE}/channels/email/enabled", json={"enabled": True})

    assert saved.status_code == 200
    assert saved.json()["state"] == "not_ready"
    assert saved.json()["reason"]
    assert tested.status_code == 400
    assert enable.status_code == 400
    assert application.schedule_store.list_deliveries() == []


def test_unconfigured_channel_cannot_be_tested_or_confirmed(tmp_path: Path) -> None:
    client = _client(_app(tmp_path))

    assert client.post(f"{BASE}/channels/wecom/test").status_code == 400
    confirm = client.post(f"{BASE}/channels/wecom/confirm", json={"test_id": 1})
    assert confirm.status_code == 409
    enable = client.put(f"{BASE}/channels/wecom/enabled", json={"enabled": True})
    assert enable.status_code == 400


def test_new_recipient_clears_confirmation_cancels_retries_and_turns_off(
    tmp_path: Path,
) -> None:
    application = _app(tmp_path)
    client = _client(application)
    _activate_email(client)
    store = application.schedule_store
    fingerprint = store.get_channel("email").destination_fingerprint
    record_id = _insert_delivery(
        application, date(2026, 3, 9), "email", "retryable", NOW,
        destination_fingerprint=fingerprint, attempt_count=1,
    )
    body = {**EMAIL_BODY, "recipient": "someone.else@example.com"}
    del body["password"]

    response = client.put(f"{BASE}/channels/email", json=body)

    assert response.status_code == 200
    assert response.json()["state"] == "needs_test"
    assert response.json()["enabled"] is False
    assert response.json()["confirmed_at"] is None
    assert store.get_delivery(record_id).status == "cancelled"


def test_unchanged_destination_keeps_confirmation_and_saved_password(
    tmp_path: Path,
) -> None:
    client = _client(_app(tmp_path))
    _activate_email(client)
    body = {**EMAIL_BODY, "username": "other-user"}
    del body["password"]

    response = client.put(f"{BASE}/channels/email", json=body)

    assert response.status_code == 200
    assert response.json()["state"] == "active"


@pytest.mark.parametrize("change", [{"host": "smtp.other.example"}, {"port": 587}])
def test_new_smtp_endpoint_without_a_password_is_refused(
    tmp_path: Path, change: dict[str, Any]
) -> None:
    application = _app(tmp_path)
    client = _client(application)
    _activate_email(client)
    body = {**EMAIL_BODY, **change}
    del body["password"]

    response = client.put(f"{BASE}/channels/email", json=body)

    assert response.status_code == 400, response.text
    assert "password" in response.json()["detail"].lower()
    settings = application.schedule_store.get_channel("email").settings
    assert (settings.host, settings.port) == ("smtp.example.com", 465)


@pytest.mark.parametrize(
    ("channel", "body"),
    [
        ("email", {**EMAIL_BODY, "tls_mode": "none"}),
        ("email", {**EMAIL_BODY, "port": 0}),
        ("email", {**EMAIL_BODY, "port": 70000}),
        ("email", {**EMAIL_BODY, "port": "secret-looking"}),
        ("email", {**EMAIL_BODY, "recipient": "not-an-address"}),
        ("email", {**EMAIL_BODY, "password": "   "}),
        ("email", {**EMAIL_BODY, "authorized_host": "smtp.evil.example"}),
        ("email", {**EMAIL_BODY, "authorized_port": 465}),
        ("email", {**EMAIL_BODY, "webhook_url": WEBHOOK}),
        ("email", {"password": PASSWORD}),
        ("wecom", {"webhook_url": "https://evil.example/hook-secret"}),
        ("wecom", {"webhook_url": ""}),
        ("wecom", {"host": "smtp.example.com"}),
        ("whatsapp", {"sender": "12345"}),
        ("whatsapp", {"destination": "+1 555 0100"}),
        ("whatsapp", {"account_sid": " "}),
    ],
    ids=str,
)
def test_invalid_channel_input_is_refused_without_saving(
    tmp_path: Path, channel: str, body: dict[str, Any]
) -> None:
    application = _app(tmp_path)
    client = _client(application)

    response = client.put(f"{BASE}/channels/{channel}", json=body)

    assert response.status_code == 400, response.text
    _assert_no_secrets(response.text.replace(RECIPIENT, ""))
    assert "secret-looking" not in response.text
    assert application.schedule_store.list_channels() == _untouched_channels()
    listed = client.get(f"{BASE}/channels").json()
    assert set(listed["secrets"].values()) == {"unset"}


@pytest.mark.parametrize(
    ("channel", "body"),
    [
        ("email", EMAIL_BODY),
        ("wecom", {"webhook_url": WEBHOOK}),
        ("whatsapp", {"auth_token": TWILIO_TOKEN}),
    ],
    ids=["email", "wecom", "whatsapp"],
)
def test_missing_encryption_key_is_409_and_saves_nothing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    channel: str,
    body: dict[str, Any],
) -> None:
    monkeypatch.delenv("AI_NEWS_AGENT_SECRET_KEY")
    application = _app(tmp_path)
    client = _client(application)

    response = client.put(f"{BASE}/channels/{channel}", json=body)

    assert response.status_code == 409
    assert application.schedule_store.list_channels() == _untouched_channels()


def test_wecom_webhook_is_write_only_and_replacing_it_turns_the_channel_off(
    tmp_path: Path,
) -> None:
    client = _client(_app(tmp_path))
    saved = client.put(f"{BASE}/channels/wecom", json={"webhook_url": WEBHOOK})
    assert saved.status_code == 200, saved.text
    assert saved.json()["state"] == "needs_test"
    assert "hook-secret" not in saved.text
    _test_and_confirm(client, "wecom")

    kept = client.put(f"{BASE}/channels/wecom", json={})
    assert kept.json()["state"] == "active"

    replaced = client.put(f"{BASE}/channels/wecom", json={"webhook_url": WEBHOOK_2})
    assert replaced.json()["state"] == "needs_test"
    assert replaced.json()["enabled"] is False


def test_wecom_environment_webhook_is_fingerprinted_and_restored_after_delete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WECOM_WEBHOOK_URL", WEBHOOK)
    application = _app(tmp_path)
    client = _client(application)
    assert client.put(f"{BASE}/channels/wecom", json={}).status_code == 200
    store = application.schedule_store
    env_fingerprint = store.get_channel("wecom").destination_fingerprint
    assert env_fingerprint is not None

    client.put(f"{BASE}/channels/wecom", json={"webhook_url": WEBHOOK_2})
    _test_and_confirm(client, "wecom")
    deleted = client.delete(f"{BASE}/secrets/WECOM_WEBHOOK_URL")

    assert deleted.status_code == 204
    assert _channel(client, "wecom")["state"] == "needs_test"
    config = store.get_channel("wecom")
    assert config.enabled is False
    assert config.destination_fingerprint.endswith(env_fingerprint)
    assert _test_and_confirm(client, "wecom").status_code == 200


def test_environment_only_webhook_can_be_tested_and_confirmed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WECOM_WEBHOOK_URL", WEBHOOK)
    client = _client(_app(tmp_path))

    tested = client.post(f"{BASE}/channels/wecom/test")
    assert tested.json()["status"] == "accepted"
    assert _channel(client, "wecom")["state"] == "awaiting_confirmation"
    confirmed = _confirm(client, "wecom", tested)

    assert confirmed.status_code == 200, confirmed.text
    assert confirmed.json()["state"] == "active"
    monkeypatch.setenv("WECOM_WEBHOOK_URL", WEBHOOK_2)
    assert _channel(client, "wecom")["state"] == "needs_test"
    moved = client.post(f"{BASE}/channels/wecom/test")
    assert moved.status_code == 409
    assert moved.json()["detail"] == "The destination changed; save the channel again"


def test_rejected_environment_test_leaves_the_destination_unset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WECOM_WEBHOOK_URL", WEBHOOK)
    application = _app(tmp_path)
    client = _client(application)
    with monkeypatch.context() as patch:
        patch.setattr(
            "ai_news_agent.services.composition._FakeSendChannel.send",
            lambda self, message, destination: SendResult.permanent(
                error_code="invalid_request", error_summary="rejected"
            ),
        )
        assert client.post(f"{BASE}/channels/wecom/test").json()["status"] == "failed"

    config = application.schedule_store.get_channel("wecom")
    assert config.destination_fingerprint is None
    monkeypatch.setenv("WECOM_WEBHOOK_URL", WEBHOOK_2)
    assert client.post(f"{BASE}/channels/wecom/test").json()["status"] == "accepted"
    assert _channel(client, "wecom")["state"] == "awaiting_confirmation"


def test_confirm_applies_only_to_the_named_test(tmp_path: Path) -> None:
    client = _client(_app(tmp_path))
    client.put(f"{BASE}/channels/wecom", json={"webhook_url": WEBHOOK})
    tested_a = client.post(f"{BASE}/channels/wecom/test")
    client.put(f"{BASE}/channels/wecom", json={"webhook_url": WEBHOOK_2})
    assert _channel(client, "wecom")["pending_test_id"] is None
    tested_b = client.post(f"{BASE}/channels/wecom/test")
    id_a, id_b = tested_a.json()["test_id"], tested_b.json()["test_id"]
    assert id_a != id_b
    assert _channel(client, "wecom")["pending_test_id"] == id_b
    status = client.get(f"{BASE}/status")
    assert "pending_test_id" not in status.text

    stale = _confirm(client, "wecom", tested_a)
    unknown = client.post(f"{BASE}/channels/wecom/confirm", json={"test_id": 9999})

    assert (stale.status_code, unknown.status_code) == (409, 409)
    assert _channel(client, "wecom")["state"] == "awaiting_confirmation"
    confirmed = _confirm(client, "wecom", tested_b)
    assert confirmed.status_code == 200, confirmed.text
    assert confirmed.json()["state"] == "active"
    assert confirmed.json()["pending_test_id"] is None


def test_recipient_cleared_during_a_test_is_not_restored_as_tested(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _client(_app(tmp_path))
    assert client.put(f"{BASE}/channels/email", json=EMAIL_BODY).status_code == 200
    kept = {k: v for k, v in EMAIL_BODY.items() if k != "password"}
    cleared = {k: v for k, v in kept.items() if k != "recipient"}

    def send(self: Any, message: Any, destination: Any) -> SendResult:
        assert client.put(f"{BASE}/channels/email", json=cleared).status_code == 200
        return SendResult.accepted("fake-id")

    with monkeypatch.context() as patch:
        patch.setattr(
            "ai_news_agent.services.composition._FakeSendChannel.send", send
        )
        tested = client.post(f"{BASE}/channels/email/test")
    assert tested.json()["status"] == "accepted", tested.text

    assert client.put(f"{BASE}/channels/email", json=kept).status_code == 200

    assert _channel(client, "email")["state"] == "needs_test"
    assert _confirm(client, "email", tested).status_code == 409


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"test_id": 0},
        {"test_id": 2**53},
        {"test_id": True},
        {"test_id": False},
        {"test_id": "1"},
        {"test_id": 1.0},
    ],
    ids=["missing", "zero", "huge", "true", "false", "string", "float"],
)
def test_confirm_requires_a_valid_test_id(
    tmp_path: Path, body: dict[str, Any]
) -> None:
    client = _client(_app(tmp_path))

    response = client.post(f"{BASE}/channels/email/confirm", json=body)

    assert response.status_code == 400, response.text


def test_whatsapp_destination_changes_but_not_credentials_clear_confirmation(
    tmp_path: Path,
) -> None:
    client = _client(_app(tmp_path))
    body = {
        "sender": "+15550001111",
        "template_id": TEMPLATE,
        "destination": "+15550002222",
    }
    saved = client.put(
        f"{BASE}/channels/whatsapp",
        json={**body, "account_sid": TWILIO_SID, "auth_token": TWILIO_TOKEN},
    )
    assert saved.status_code == 200, saved.text
    assert TWILIO_TOKEN not in saved.text and TWILIO_SID not in saved.text
    _test_and_confirm(client, "whatsapp")

    rotated = client.put(
        f"{BASE}/channels/whatsapp", json={**body, "auth_token": "rotated-token"}
    )
    assert rotated.json()["state"] == "active"

    moved = client.put(
        f"{BASE}/channels/whatsapp", json={**body, "destination": "+15550003333"}
    )
    assert moved.json()["state"] == "needs_test"
    assert moved.json()["enabled"] is False


def test_deleting_a_secret_turns_the_channel_off(tmp_path: Path) -> None:
    application = _app(tmp_path)
    client = _client(application)
    _activate_email(client)

    response = client.delete(f"{BASE}/secrets/SMTP_PASSWORD")

    assert response.status_code == 204
    assert application.schedule_store.get_channel("email").enabled is False
    assert _channel(client, "email")["state"] == "not_ready"


@pytest.mark.parametrize("name", ["GITHUB_TOKEN", "OPENAI_API_KEY", "llm", "nope"])
def test_only_delivery_secrets_can_be_deleted(tmp_path: Path, name: str) -> None:
    client = _client(_app(tmp_path))

    assert client.delete(f"{BASE}/secrets/{name}").status_code == 404


def test_unreadable_saved_secret_is_reported_and_blocks_the_test(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _client(_app(tmp_path))
    _activate_email(client)
    monkeypatch.setenv("AI_NEWS_AGENT_SECRET_KEY", Fernet.generate_key().decode())
    monkeypatch.setenv("SMTP_PASSWORD", "env-password-never-used")
    client = _client(_app(tmp_path))

    listed = client.get(f"{BASE}/channels")
    tested = client.post(f"{BASE}/channels/email/test")

    assert listed.json()["secrets"]["SMTP_PASSWORD"] == "unreadable"
    assert _channel(client, "email")["state"] == "unreadable"
    assert "env-password-never-used" not in listed.text
    assert tested.status_code == 409


def test_test_in_progress_is_409(tmp_path: Path) -> None:
    from filelock import FileLock

    from ai_news_agent.delivery.dispatch import test_lock_path

    application = _app(tmp_path)
    client = _client(application)
    client.put(f"{BASE}/channels/email", json=EMAIL_BODY)

    with FileLock(str(test_lock_path(application.db_path, "email"))):
        response = client.post(f"{BASE}/channels/email/test")

    assert response.status_code == 409


def test_corrupt_saved_channel_is_shown_not_crashed_on(tmp_path: Path) -> None:
    application = _app(tmp_path)
    application.schedule_store.save_channel(
        ChannelConfig(channel="email", settings=EmailSettings())
    )
    with closing(sqlite3.connect(application.db_path)) as conn, conn:
        conn.execute("UPDATE delivery_channels SET settings_json = '{\"x\": 1}'")
    client = _client(application)

    assert client.get(f"{BASE}/status").status_code == 200
    assert _channel(client, "email")["state"] == "not_ready"


# -- setup script ----------------------------------------------------------


def test_fake_mode_returns_no_setup_script(tmp_path: Path) -> None:
    client = _client(_app(tmp_path))

    response = client.get(f"{BASE}/setup-script")

    assert response.status_code == 409
    assert "script" not in response.json()


def test_setup_script_names_the_installed_command_and_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scripts = tmp_path / "Scripts"
    scripts.mkdir()
    monkeypatch.setattr("sys.executable", str(scripts / "python.exe"))
    application = _app(tmp_path, fake=False)
    client = _client(application)

    missing = client.get(f"{BASE}/setup-script")
    (scripts / "ai-news-agent.exe").write_bytes(b"")
    response = client.get(f"{BASE}/setup-script")

    assert missing.status_code == 409
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["filename"].endswith(".ps1")
    assert str((scripts / "ai-news-agent.exe").resolve()) in body["script"]
    assert str(application.db_path.resolve()) in body["script"]
    assert str(Path.cwd()) in body["script"]


def test_live_mode_wires_the_real_channels(tmp_path: Path) -> None:
    from ai_news_agent.delivery.email import EmailChannel

    live = _app(tmp_path, fake=False)
    fake = build_application(fake=True, db_path=tmp_path / "fake.db")

    assert isinstance(live.delivery_runtime.registry.get("email"), EmailChannel)
    assert not isinstance(fake.delivery_runtime.registry.get("email"), EmailChannel)


def test_responses_never_contain_secrets_in_records_or_database_errors(
    tmp_path: Path,
) -> None:
    client = _client(_app(tmp_path))
    _activate_email(client)

    for path in ("/status", "/records", ""):
        response = client.get(BASE + path)
        assert PASSWORD not in response.text
    assert PASSWORD not in json.dumps(client.get(f"{BASE}/channels").json())


# -- T2: disable closure via API PUT ----------------------------------------


def test_put_disable_uses_old_saved_timezone_and_preserves_non_target_records(
    tmp_path: Path,
) -> None:
    application = _app(tmp_path)
    store = application.schedule_store
    # 2026-03-10 16:10 UTC == 2026-03-11 00:10 in Asia/Shanghai, 2026-03-10 16:10 in UTC.
    now = datetime(2026, 3, 10, 16, 10, tzinfo=UTC)
    shanghai_today = date(2026, 3, 11)
    shanghai_yesterday = date(2026, 3, 10)
    store.save_schedule(
        DigestSchedule(
            enabled=True,
            time_of_day="08:00",
            timezone="Asia/Shanghai",
            active_from=now - timedelta(days=2),
        ),
        at=now - timedelta(days=2),
    )
    _seed_usable_digest(application, shanghai_today)
    _seed_usable_digest(application, shanghai_yesterday)
    store.save_run(
        ScheduledRun(
            scheduled_date=shanghai_today,
            status="generated",
            generation_attempts=1,
            run_id=1,
        )
    )
    store.save_run(
        ScheduledRun(
            scheduled_date=shanghai_yesterday,
            status="generated",
            generation_attempts=1,
            run_id=2,
        )
    )
    # Seed accepted, unknown, retryable, and test records.
    retry_id = store.insert_delivery(
        DeliveryRecord(
            kind="scheduled",
            scheduled_date=shanghai_today,
            channel="email",
            digest_id=1,
            destination_fingerprint="fp-email",
            status="retryable",
            attempt_count=1,
            created_at=now - timedelta(minutes=20),
            updated_at=now - timedelta(minutes=20),
            last_attempt_at=now - timedelta(minutes=20),
            next_attempt_at=now + timedelta(minutes=5),
            error_summary="temporary_failure",
        )
    )
    accepted_id = store.insert_delivery(
        DeliveryRecord(
            kind="scheduled",
            scheduled_date=shanghai_today,
            channel="wecom",
            digest_id=1,
            destination_fingerprint="fp-wecom",
            status="accepted",
            attempt_count=1,
            created_at=now - timedelta(minutes=20),
            updated_at=now - timedelta(minutes=20),
            last_attempt_at=now - timedelta(minutes=20),
            provider_message_id="msg-ok",
        )
    )
    unknown_id = store.insert_delivery(
        DeliveryRecord(
            kind="scheduled",
            scheduled_date=shanghai_today,
            channel="whatsapp",
            digest_id=1,
            destination_fingerprint="fp-wa",
            status="unknown",
            attempt_count=1,
            created_at=now - timedelta(minutes=20),
            updated_at=now - timedelta(minutes=20),
            last_attempt_at=now - timedelta(minutes=20),
            error_summary="timeout",
        )
    )
    test_id = store.insert_delivery(
        DeliveryRecord(
            kind="test",
            channel="email",
            destination_fingerprint="fp-email",
            status="pending",
            attempt_count=0,
            created_at=now - timedelta(minutes=5),
            updated_at=now - timedelta(minutes=5),
        )
    )

    client = _client(_at(application, now))
    # Incoming timezone is UTC, must NOT replace old saved Asia/Shanghai for closure date.
    edit = {**SCHEDULE_BODY, "enabled": False, "timezone": "UTC", "time": "09:00"}
    assert client.post(f"{BASE}/preview", json=edit).status_code == 200
    assert store.get_delivery(retry_id).status == "retryable"
    assert store.get_run(shanghai_today).delivery_closed_at is None

    res = client.put(BASE, json=edit)
    assert res.status_code == 200, res.text

    assert store.get_run(shanghai_today).delivery_closed_at == now
    # 00:10 local is within the 30-minute cross-midnight window.
    assert store.get_run(shanghai_yesterday).delivery_closed_at == now
    retry_after = store.get_delivery(retry_id)
    assert retry_after.status == "cancelled"
    assert retry_after.error_summary == "schedule_disabled"
    assert retry_after.next_attempt_at is None
    assert retry_after.attempt_count == 1
    assert retry_after.updated_at == now
    assert store.get_delivery(accepted_id).status == "accepted"
    assert store.get_delivery(unknown_id).status == "unknown"
    assert store.get_delivery(test_id).status == "pending"
    assert store.get_automation_state().config_changed_at == now


def test_put_disable_after_30m_cross_midnight_and_bare_pending_not_closed(
    tmp_path: Path,
) -> None:
    application = _app(tmp_path)
    store = application.schedule_store
    # 12:35 UTC: 2026-03-09 has ended in every timezone, including UTC-12.
    now = datetime(2026, 3, 10, 12, 35, tzinfo=UTC)
    yesterday = date(2026, 3, 9)
    today = date(2026, 3, 10)
    store.save_schedule(
        DigestSchedule(
            enabled=True,
            time_of_day="08:00",
            timezone="UTC",
            active_from=now - timedelta(days=2),
        ),
        at=now - timedelta(days=2),
    )
    _seed_usable_digest(application, yesterday)
    store.save_run(
        ScheduledRun(
            scheduled_date=yesterday,
            status="generated",
            generation_attempts=1,
            run_id=1,
        )
    )
    store.save_run(
        ScheduledRun(
            scheduled_date=today,
            status="pending",
            generation_attempts=0,
            scheduled_for=datetime(2026, 3, 10, 8, 0, tzinfo=UTC),
        )
    )

    _put_at(application, now, "08:00", enabled=False)

    assert store.get_run(yesterday).delivery_closed_at is None
    assert store.get_run(today).delivery_closed_at is None


def test_put_disable_materializes_only_usable_orphan_not_absent_date(
    tmp_path: Path,
) -> None:
    application = _app(tmp_path)
    store = application.schedule_store
    now = datetime(2026, 3, 10, 9, 0, tzinfo=UTC)
    today = date(2026, 3, 10)
    store.save_schedule(
        DigestSchedule(
            enabled=True,
            time_of_day="08:00",
            timezone="UTC",
            active_from=now - timedelta(days=1),
        ),
        at=now - timedelta(days=1),
    )
    # Case 1: absent obligation (no digest, no run row).
    _put_at(application, now, "08:00", enabled=False)
    assert store.get_run(today) is None

    # Case 2: usable orphan digest with no scheduled_runs row.
    store.save_schedule(
        DigestSchedule(
            enabled=True,
            time_of_day="08:00",
            timezone="UTC",
            active_from=now + timedelta(hours=1),
        ),
        at=now + timedelta(minutes=1),
    )
    _seed_usable_digest(application, today)
    assert store.get_run(today) is None
    _put_at(application, now + timedelta(minutes=2), "08:00", enabled=False)
    orphan_row = store.get_run(today)
    assert orphan_row is not None
    assert orphan_row.status == "generated"
    assert orphan_row.delivery_closed_at == now + timedelta(minutes=2)


@pytest.mark.parametrize(
    ("disable_at", "closes_mar_9"),
    [
        (datetime(2026, 3, 10, 0, 35, tzinfo=UTC), True),
        (datetime(2026, 3, 10, 12, 35, tzinfo=UTC), False),
    ],
)
def test_t2_fix1_disable_after_utc_midnight_closes_date_still_current_in_west_zone(
    tmp_path: Path, disable_at: datetime, closes_mar_9: bool
) -> None:
    from ai_news_agent.delivery.channel import ChannelRegistry
    from ai_news_agent.delivery.dispatch import dispatch_scheduled

    application = _app(tmp_path)
    store = application.schedule_store
    mar_8, mar_9 = date(2026, 3, 8), date(2026, 3, 9)
    store.save_schedule(
        DigestSchedule(enabled=True, time_of_day="08:00", timezone="UTC"),
        at=disable_at - timedelta(days=3),
    )
    for day in (mar_8, mar_9):
        _seed_usable_digest(application, day)
        store.save_run(
            ScheduledRun(
                scheduled_date=day,
                status="generated",
                generation_attempts=1,
                run_id=store.find_usable_run_id(day),
            )
        )

    _put_at(application, disable_at, "08:00", enabled=False)
    reenabled_at = disable_at + timedelta(minutes=1)
    client = _client(_at(application, reenabled_at))
    edit = {**SCHEDULE_BODY, "time": "08:00", "timezone": "America/New_York"}
    assert client.put(BASE, json=edit).status_code == 200

    assert store.get_run(mar_8).delivery_closed_at is None
    if not closes_mar_9:
        assert store.get_run(mar_9).delivery_closed_at is None
        return
    assert store.get_run(mar_9).delivery_closed_at == disable_at
    outcomes = dispatch_scheduled(
        application.db_path,
        mar_9,
        registry=ChannelRegistry({}),
        admitted_at=reenabled_at,
        renderers={},
        now_fn=lambda: reenabled_at,
    )
    assert outcomes
    assert {outcome.reason for outcome in outcomes} == {"schedule_disabled"}


def test_t2_fix4_put_schedule_samples_now_inside_immediate_transaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from contextlib import contextmanager

    application = _app(tmp_path)
    clock = [datetime(2026, 3, 10, 7, 59, 59, tzinfo=UTC)]
    application = replace(
        application,
        delivery_runtime=replace(
            application.delivery_runtime, now_fn=lambda: clock[0]
        ),
    )
    application.schedule_store.save_schedule(
        DigestSchedule(enabled=False, time_of_day="08:00", timezone="UTC"),
        at=clock[0] - timedelta(days=1),
    )
    client = _client(application)
    real_transaction = ScheduleStore.immediate_transaction

    @contextmanager
    def slow_transaction(self: ScheduleStore):
        with real_transaction(self) as tx:
            clock[0] = datetime(2026, 3, 10, 8, 0, 1, tzinfo=UTC)
            yield tx

    monkeypatch.setattr(ScheduleStore, "immediate_transaction", slow_transaction)
    body = {**SCHEDULE_BODY, "time": "08:00", "timezone": "UTC"}

    assert client.put(BASE, json=body).status_code == 200

    saved = application.schedule_store.get_schedule()
    assert saved.active_from == datetime(2026, 3, 11, 8, 0, tzinfo=UTC)
    state = application.schedule_store.get_automation_state()
    assert state.config_changed_at == datetime(2026, 3, 10, 8, 0, 1, tzinfo=UTC)
