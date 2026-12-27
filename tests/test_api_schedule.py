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
from ai_news_agent.credentials import DELIVERY_CREDENTIAL_NAMES
from ai_news_agent.delivery.channel import CHANNEL_ORDER
from ai_news_agent.scheduling.models import (
    ChannelConfig,
    DeliveryRecord,
    DigestSchedule,
    EmailSettings,
    ScheduledRun,
)
from ai_news_agent.scheduling.store import ScheduleStore
from ai_news_agent.services.composition import Application, build_application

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
    ("POST", "/channels/email/confirm", {}),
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


def _activate_email(client: TestClient) -> None:
    assert client.put(f"{BASE}/channels/email", json=EMAIL_BODY).status_code == 200
    assert client.post(f"{BASE}/channels/email/test").json()["status"] == "accepted"
    assert client.post(f"{BASE}/channels/email/confirm", json={}).status_code == 200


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
    assert client.post(f"{BASE}/channels/email/confirm", json={}).status_code == 409

    tested = client.post(f"{BASE}/channels/email/test")
    assert tested.status_code == 200
    assert tested.json()["status"] == "accepted"
    assert _channel(client, "email")["state"] == "awaiting_confirmation"

    confirmed = client.post(f"{BASE}/channels/email/confirm", json={})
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
    client.post(f"{BASE}/channels/email/test")

    response = client.post(f"{BASE}/channels/email/confirm", json={"enable": False})

    assert response.status_code == 200
    assert (response.json()["state"], response.json()["enabled"]) == ("off", False)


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
    assert client.post(f"{BASE}/channels/wecom/confirm", json={}).status_code == 409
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
    client.post(f"{BASE}/channels/wecom/test")
    client.post(f"{BASE}/channels/wecom/confirm", json={})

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
    client.post(f"{BASE}/channels/wecom/test")
    client.post(f"{BASE}/channels/wecom/confirm", json={})
    deleted = client.delete(f"{BASE}/secrets/WECOM_WEBHOOK_URL")

    assert deleted.status_code == 204
    assert _channel(client, "wecom")["state"] == "needs_test"
    config = store.get_channel("wecom")
    assert config.enabled is False
    assert config.destination_fingerprint.endswith(env_fingerprint)
    assert client.post(f"{BASE}/channels/wecom/test").json()["status"] == "accepted"
    assert client.post(f"{BASE}/channels/wecom/confirm", json={}).status_code == 200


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
    client.post(f"{BASE}/channels/whatsapp/test")
    client.post(f"{BASE}/channels/whatsapp/confirm", json={})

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
