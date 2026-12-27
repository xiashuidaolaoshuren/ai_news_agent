"""WhatsApp delivery channel tests (scheduled digest delivery T8c)."""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import pickle
import ssl
import threading
import time
from dataclasses import dataclass
from datetime import UTC, date, datetime, time as dt_time, timedelta
from email.utils import format_datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

import httpx
import pytest
from cryptography.fernet import Fernet

from ai_news_agent.credential_health import health_version_for_source
from ai_news_agent.credentials import CredentialsProvider, ResolvedCredential
from ai_news_agent.delivery.channel import (
    ChannelRegistry,
    DeliveryChannel,
    NotReady,
    Ready,
    SendResult,
    Unreadable,
)
from ai_news_agent.delivery.render import WhatsAppMessage
from ai_news_agent.scheduling.models import (
    ChannelConfig,
    EmailSettings,
    WhatsAppSettings,
)
from ai_news_agent.storage import DigestStore

SENDER = "+14155550101"
DESTINATION = "+15551234567"
TEMPLATE = "HX" + "a1b2c3d4e5f6a7b8c9d0e1f2a3b4c5d6"
OTHER_TEMPLATE = "HX" + "0" * 32
ACCOUNT_SID = "AC" + "0123456789abcdef0123456789abcdef"
OTHER_ACCOUNT_SID = "AC" + "fedcba9876543210fedcba9876543210"
AUTH_TOKEN = "twilio-auth-token-secret-value-123"
OTHER_AUTH_TOKEN = "twilio-auth-token-secret-value-456"
SANDBOX_SENDER = "+14155238886"
FINGERPRINT_DOMAIN = "ai_news_agent.delivery.whatsapp.destination.v1"


class SpyProvider:
    def __init__(self, inner: CredentialsProvider) -> None:
        self._inner = inner
        self.resolved: list[str] = []

    def resolve(self, name: str) -> ResolvedCredential:
        self.resolved.append(name)
        return self._inner.resolve(name)


def init_db(db_path: Path) -> None:
    DigestStore(db_path).init_schema()


def saved_provider(
    db_path: Path,
    *,
    sid: str | None = ACCOUNT_SID,
    token: str | None = AUTH_TOKEN,
    key: str | None = None,
    env: dict[str, str] | None = None,
) -> CredentialsProvider:
    init_db(db_path)
    secret_key = key if key is not None else Fernet.generate_key().decode()
    environ = {"AI_NEWS_AGENT_SECRET_KEY": secret_key}
    if env:
        environ.update(env)
    provider = CredentialsProvider(db_path, environ=environ)
    if sid is not None:
        provider.save("TWILIO_ACCOUNT_SID", sid)
    if token is not None:
        provider.save("TWILIO_AUTH_TOKEN", token)
    return provider


def make_config(
    *,
    sender: object = SENDER,
    template_id: object = TEMPLATE,
    destination: object = DESTINATION,
    enabled: bool = False,
    confirmed_at: object = None,
    fingerprint: str | None = None,
) -> ChannelConfig:
    return ChannelConfig(
        channel="whatsapp",
        enabled=enabled,
        settings=WhatsAppSettings(
            sender=sender,  # type: ignore[arg-type]
            template_id=template_id,  # type: ignore[arg-type]
            destination=destination,  # type: ignore[arg-type]
        ),
        destination_fingerprint=fingerprint,
        confirmed_at=confirmed_at,  # type: ignore[arg-type]
    )


def raising_transport() -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"readiness must not contact the network: {request.url}")

    return httpx.MockTransport(handler)


SM_SID = "SM" + "0123456789abcdef0123456789abcdef"
MM_SID = "MM" + "AbCdEf0123456789abcdef9876543210"
CONTENT_URL = f"https://content.twilio.com/v1/Content/{TEMPLATE}/ApprovalRequests"
MESSAGES_URL = (
    f"https://api.twilio.com/2010-04-01/Accounts/{ACCOUNT_SID}/Messages.json"
)


@dataclass
class RecordedRequest:
    method: str
    url: str
    headers: httpx.Headers
    body: bytes

    def form(self) -> dict[str, list[str]]:
        return parse_qs(self.body.decode("utf-8"), keep_blank_values=True)


class FakeTwilio:
    """Scripted fake Twilio HTTP server recording every request it receives."""

    def __init__(self, replies: list[Any]) -> None:
        self._replies = list(replies)
        self.requests: list[RecordedRequest] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        body = request.read()
        self.requests.append(
            RecordedRequest(
                method=request.method,
                url=str(request.url),
                headers=request.headers.copy(),
                body=body,
            )
        )
        if not self._replies:
            raise AssertionError(f"unexpected request: {request.method} {request.url}")
        reply = self._replies.pop(0)
        if callable(reply) and not isinstance(reply, (httpx.Response, BaseException)):
            reply = reply(request)
        if isinstance(reply, BaseException):
            raise reply
        return reply

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handler)


def approval_response(
    *,
    status_code: int = 200,
    sid: object = TEMPLATE,
    account_sid: object = ACCOUNT_SID,
    whatsapp: object = None,
    body: object = None,
    headers: dict[str, str] | None = None,
) -> httpx.Response:
    if body is None:
        payload: dict[str, Any] = {
            "sid": sid,
            "account_sid": account_sid,
            "whatsapp": (
                {"status": "approved", "category": "UTILITY"}
                if whatsapp is None
                else whatsapp
            ),
        }
    else:
        payload = body  # type: ignore[assignment]
    return httpx.Response(status_code, json=payload, headers=headers)


def accepted_message_response(
    sid: object = SM_SID,
    *,
    status_code: int = 201,
    status: object = "queued",
    body: object = None,
) -> httpx.Response:
    if body is None:
        payload: dict[str, Any] = {
            "sid": sid,
            "status": status,
            "account_sid": ACCOUNT_SID,
            "to": f"whatsapp:{DESTINATION}",
            "from": f"whatsapp:{SENDER}",
        }
    else:
        payload = body  # type: ignore[assignment]
    return httpx.Response(status_code, json=payload)


def error_response(
    status_code: int,
    code: object,
    *,
    message: str = "provider-secret-prose must never surface",
    headers: dict[str, str] | None = None,
) -> httpx.Response:
    return httpx.Response(
        status_code,
        json={"code": code, "message": message, "more_info": "https://example.invalid"},
        headers=headers,
    )


def basic_auth_header(sid: str = ACCOUNT_SID, token: str = AUTH_TOKEN) -> str:
    raw = base64.b64encode(f"{sid}:{token}".encode("utf-8")).decode("ascii")
    return f"Basic {raw}"


def sample_message() -> WhatsAppMessage:
    return WhatsAppMessage(
        variables={
            "1": "2026-12-26",
            "2": "Collection time: 2026-12-26T08:05:00+00:00.",
            "3": "#1 GitHub: 模型发布; #2 Juya: Open weights",
        }
    )


class TestPair1ReadinessAndSnapshot:
    def test_channel_contract_and_registry_registration(self, tmp_path: Path) -> None:
        from ai_news_agent.delivery.whatsapp import WhatsAppChannel

        provider = saved_provider(tmp_path / "contract.db")
        channel = WhatsAppChannel(provider)
        assert channel.channel == "whatsapp"
        assert isinstance(channel, DeliveryChannel)
        registry = ChannelRegistry({"whatsapp": channel})
        assert registry.get("whatsapp") is channel
        assert registry.names() == ("whatsapp",)

    def test_readiness_not_ready_without_or_with_invalid_template(
        self, tmp_path: Path
    ) -> None:
        from ai_news_agent.delivery.whatsapp import WhatsAppChannel

        provider = saved_provider(tmp_path / "template.db")
        channel = WhatsAppChannel(provider, transport=raising_transport())
        bad_templates: list[object] = [
            None,
            "",
            " ",
            "HX123",
            "hx" + "a" * 32,
            "HX" + "a" * 31,
            "HX" + "a" * 33,
            "HX" + "g" * 32,
            " HX" + "a" * 32,
            "HX" + "a" * 32 + "\n",
            "HX" + "a" * 31 + " ",
            "whatsapp:HX" + "a" * 32,
        ]
        for template_id in bad_templates:
            readiness = channel.readiness(make_config(template_id=template_id))
            assert isinstance(readiness, NotReady), template_id
            assert "template" in readiness.reason.lower()
            assert AUTH_TOKEN not in readiness.reason
            assert ACCOUNT_SID not in readiness.reason

    def test_readiness_rejects_malformed_numbers(self, tmp_path: Path) -> None:
        from ai_news_agent.delivery.whatsapp import WhatsAppChannel

        provider = saved_provider(tmp_path / "numbers.db")
        channel = WhatsAppChannel(provider, transport=raising_transport())
        bad_numbers: list[object] = [
            None,
            "",
            " ",
            "14155550101",
            "+0155500101",
            "+1",
            "+1234567890123456",
            "+1415555010a",
            "+1415555010 1",
            " +14155550101",
            "+14155550101 ",
            "+14155550101\n",
            "+14155550101\x00",
            "whatsapp:whatsapp:+14155550101",
            "WHATSAPP:+14155550101",
            "WhatsApp:+14155550101",
            "+14155550101,+15551234567",
            "+١٢٣٤٥٦٧٨٩٠",
            "tel:+14155550101",
            "+14155-5550101",
            "whatsapp:",
        ]
        for value in bad_numbers:
            sender_readiness = channel.readiness(make_config(sender=value))
            assert isinstance(sender_readiness, NotReady), ("sender", value)
            assert "sender" in sender_readiness.reason.lower()
            destination_readiness = channel.readiness(make_config(destination=value))
            assert isinstance(destination_readiness, NotReady), ("destination", value)
            assert "destination" in destination_readiness.reason.lower()

    def test_readiness_normalizes_single_whatsapp_prefix_and_is_local_only(
        self, tmp_path: Path
    ) -> None:
        from ai_news_agent.delivery.whatsapp import WhatsAppChannel

        db_path = tmp_path / "local.db"
        provider = saved_provider(db_path)
        spy = SpyProvider(provider)
        channel = WhatsAppChannel(spy, transport=raising_transport())
        before = db_path.read_bytes()
        readiness = channel.readiness(
            make_config(
                sender=f"whatsapp:{SENDER}",
                destination=f"whatsapp:{DESTINATION}",
            )
        )
        assert isinstance(readiness, Ready)
        routing = readiness.destination.routing
        assert routing["sender"] == SENDER
        assert routing["destination"] == DESTINATION
        assert routing["template_id"] == TEMPLATE
        assert spy.resolved == ["TWILIO_ACCOUNT_SID", "TWILIO_AUTH_TOKEN"]
        assert db_path.read_bytes() == before

        # Plain un-prefixed numbers are canonical too.
        plain = channel.readiness(make_config())
        assert isinstance(plain, Ready)
        assert plain.destination.routing["sender"] == SENDER
        assert plain.destination.routing["destination"] == DESTINATION

    def test_readiness_ignores_enabled_and_confirmation_and_rejects_other_channels(
        self, tmp_path: Path
    ) -> None:
        from ai_news_agent.delivery.whatsapp import WhatsAppChannel

        provider = saved_provider(tmp_path / "flags.db")
        channel = WhatsAppChannel(provider, transport=raising_transport())
        unconfirmed = channel.readiness(make_config(enabled=False, confirmed_at=None))
        assert isinstance(unconfirmed, Ready)
        confirmed = channel.readiness(
            make_config(
                enabled=True,
                fingerprint="opaque-fingerprint",
                confirmed_at="2026-12-26T08:00:00Z",
            )
        )
        assert isinstance(confirmed, Ready)

        email_config = ChannelConfig(channel="email", settings=EmailSettings())
        with pytest.raises(ValueError):
            channel.readiness(email_config)

    def test_sandbox_sender_denied_in_both_spellings(self, tmp_path: Path) -> None:
        from ai_news_agent.delivery.whatsapp import WhatsAppChannel

        provider = saved_provider(tmp_path / "sandbox.db")
        channel = WhatsAppChannel(provider, transport=raising_transport())
        for sender in (SANDBOX_SENDER, f"whatsapp:{SANDBOX_SENDER}"):
            readiness = channel.readiness(make_config(sender=sender))
            assert isinstance(readiness, NotReady), sender
            assert "sandbox" in readiness.reason.lower()
            assert AUTH_TOKEN not in readiness.reason
            assert ACCOUNT_SID not in readiness.reason

    def test_unreadable_credentials_block_channel_without_env_fallback(
        self, tmp_path: Path
    ) -> None:
        from ai_news_agent.delivery.whatsapp import WhatsAppChannel

        db_path = tmp_path / "unreadable.db"
        init_db(db_path)
        key_a = Fernet.generate_key().decode()
        key_b = Fernet.generate_key().decode()
        writer_a = CredentialsProvider(
            db_path, environ={"AI_NEWS_AGENT_SECRET_KEY": key_a}
        )
        writer_a.save("TWILIO_ACCOUNT_SID", ACCOUNT_SID)
        writer_b = CredentialsProvider(
            db_path, environ={"AI_NEWS_AGENT_SECRET_KEY": key_b}
        )
        writer_b.save("TWILIO_AUTH_TOKEN", AUTH_TOKEN)

        reader = CredentialsProvider(
            db_path,
            environ={
                "AI_NEWS_AGENT_SECRET_KEY": key_a,
                "TWILIO_AUTH_TOKEN": OTHER_AUTH_TOKEN,
            },
        )
        channel = WhatsAppChannel(reader, transport=raising_transport())
        assert channel.readiness(make_config()) == Unreadable()

        # Both unreadable under a different key.
        other = CredentialsProvider(
            db_path,
            environ={
                "AI_NEWS_AGENT_SECRET_KEY": Fernet.generate_key().decode(),
                "TWILIO_ACCOUNT_SID": ACCOUNT_SID,
                "TWILIO_AUTH_TOKEN": AUTH_TOKEN,
            },
        )
        assert WhatsAppChannel(other).readiness(make_config()) == Unreadable()

    def test_missing_or_malformed_credentials_not_ready(self, tmp_path: Path) -> None:
        from ai_news_agent.delivery.whatsapp import WhatsAppChannel

        cases: list[dict[str, str]] = [
            {},
            {"TWILIO_ACCOUNT_SID": ACCOUNT_SID},
            {"TWILIO_AUTH_TOKEN": AUTH_TOKEN},
            {"TWILIO_ACCOUNT_SID": ACCOUNT_SID, "TWILIO_AUTH_TOKEN": "   "},
            {"TWILIO_ACCOUNT_SID": ACCOUNT_SID, "TWILIO_AUTH_TOKEN": ""},
            {"TWILIO_ACCOUNT_SID": "ac" + "0" * 32, "TWILIO_AUTH_TOKEN": AUTH_TOKEN},
            {"TWILIO_ACCOUNT_SID": "AC123", "TWILIO_AUTH_TOKEN": AUTH_TOKEN},
            {
                "TWILIO_ACCOUNT_SID": ACCOUNT_SID + "\n",
                "TWILIO_AUTH_TOKEN": AUTH_TOKEN,
            },
            {"TWILIO_ACCOUNT_SID": ACCOUNT_SID, "TWILIO_AUTH_TOKEN": "  "},
        ]
        for index, env in enumerate(cases):
            db_path = tmp_path / f"env-{index}.db"
            init_db(db_path)
            provider = CredentialsProvider(db_path, environ=env)
            channel = WhatsAppChannel(provider, transport=raising_transport())
            readiness = channel.readiness(make_config())
            assert isinstance(readiness, NotReady), env
            assert "twilio" in readiness.reason.lower()
            assert AUTH_TOKEN not in readiness.reason
            assert ACCOUNT_SID not in readiness.reason

        # Saved blank token is also NotReady even with a valid environment token.
        db_path = tmp_path / "blank-saved.db"
        provider = saved_provider(db_path, token="   ", env={"TWILIO_AUTH_TOKEN": AUTH_TOKEN})
        channel = WhatsAppChannel(provider, transport=raising_transport())
        readiness = channel.readiness(make_config())
        assert isinstance(readiness, NotReady)
        assert "token" in readiness.reason.lower()

    def test_snapshot_secrets_are_opaque_and_non_repr(self, tmp_path: Path) -> None:
        from ai_news_agent.delivery.whatsapp import WhatsAppChannel

        provider = saved_provider(tmp_path / "opaque.db")
        channel = WhatsAppChannel(provider, transport=raising_transport())
        readiness = channel.readiness(make_config())
        assert isinstance(readiness, Ready)
        destination = readiness.destination
        exposed = " ".join(
            [
                repr(destination),
                str(destination),
                repr(destination.routing),
                str(destination.routing),
                repr(dict(destination.routing)),
            ]
        )
        assert AUTH_TOKEN not in exposed
        assert ACCOUNT_SID not in exposed
        sid_secret = destination.routing["account_sid"]
        token_secret = destination.routing["auth_token"]
        assert sid_secret.reveal() == ACCOUNT_SID
        assert token_secret.reveal() == AUTH_TOKEN
        assert repr(token_secret) == "<redacted>"
        assert str(sid_secret) == "<redacted>"
        with pytest.raises(TypeError):
            pickle.dumps(token_secret)
        with pytest.raises(TypeError):
            pickle.dumps(destination)

    def test_fingerprint_is_domain_separated_and_ignores_credentials(
        self, tmp_path: Path
    ) -> None:
        from ai_news_agent.delivery.channel import destination_identity
        from ai_news_agent.delivery.whatsapp import (
            WhatsAppChannel,
            whatsapp_destination_fingerprint,
        )

        payload = json.dumps(
            ["whatsapp", SENDER, TEMPLATE, DESTINATION],
            ensure_ascii=False,
            separators=(",", ":"),
        )
        expected = hashlib.sha256(
            f"{FINGERPRINT_DOMAIN}\n{payload}".encode("utf-8")
        ).hexdigest()

        provider = saved_provider(tmp_path / "fingerprint-a.db")
        channel = WhatsAppChannel(provider, transport=raising_transport())
        readiness = channel.readiness(make_config())
        assert isinstance(readiness, Ready)
        assert readiness.destination.fingerprint == expected
        assert destination_identity(expected) == expected
        assert not expected.startswith(("v0:", "v1:"))
        assert (
            whatsapp_destination_fingerprint(
                f"whatsapp:{SENDER}", TEMPLATE, f"whatsapp:{DESTINATION}"
            )
            == expected
        )

        other_provider = saved_provider(
            tmp_path / "fingerprint-b.db",
            sid=OTHER_ACCOUNT_SID,
            token=OTHER_AUTH_TOKEN,
        )
        other_channel = WhatsAppChannel(other_provider, transport=raising_transport())
        other_readiness = other_channel.readiness(
            make_config(
                sender=f"whatsapp:{SENDER}",
                destination=f"whatsapp:{DESTINATION}",
            )
        )
        assert isinstance(other_readiness, Ready)
        assert other_readiness.destination.fingerprint == expected

        for changed in (
            make_config(sender="+14155550102"),
            make_config(destination="+15551234568"),
            make_config(template_id=OTHER_TEMPLATE),
        ):
            changed_readiness = channel.readiness(changed)
            assert isinstance(changed_readiness, Ready)
            assert changed_readiness.destination.fingerprint != expected

        with pytest.raises(ValueError):
            whatsapp_destination_fingerprint("bad", TEMPLATE, DESTINATION)
        with pytest.raises(ValueError):
            whatsapp_destination_fingerprint(SENDER, "HX123", DESTINATION)
        with pytest.raises(ValueError):
            whatsapp_destination_fingerprint(SENDER, TEMPLATE, "bad")

    def test_credential_version_pins_captured_twilio_health_version(
        self, tmp_path: Path
    ) -> None:
        from ai_news_agent.delivery.whatsapp import WhatsAppChannel

        scenarios: list[tuple[str, dict[str, object]]] = [
            (
                "env",
                {
                    "sid": None,
                    "token": None,
                    "env": {
                        "TWILIO_ACCOUNT_SID": ACCOUNT_SID,
                        "TWILIO_AUTH_TOKEN": AUTH_TOKEN,
                    },
                },
            ),
            (
                "saved",
                {"sid": ACCOUNT_SID, "token": AUTH_TOKEN},
            ),
            (
                "mixed",
                {
                    "sid": ACCOUNT_SID,
                    "token": None,
                    "env": {"TWILIO_AUTH_TOKEN": AUTH_TOKEN},
                },
            ),
        ]
        for name, options in scenarios:
            db_path = tmp_path / f"version-{name}.db"
            provider = saved_provider(
                db_path,
                sid=options.get("sid"),  # type: ignore[arg-type]
                token=options.get("token"),  # type: ignore[arg-type]
                env=options.get("env"),  # type: ignore[arg-type]
            )
            spy = SpyProvider(provider)
            channel = WhatsAppChannel(spy, transport=raising_transport())
            readiness = channel.readiness(make_config())
            assert isinstance(readiness, Ready), name
            assert spy.resolved == ["TWILIO_ACCOUNT_SID", "TWILIO_AUTH_TOKEN"], name
            expected = health_version_for_source(provider, "twilio")
            assert readiness.destination.credential_version == expected, name
            if name == "env":
                assert expected == "env"


class TestPair2ApprovalGateAndAcceptedContract:
    def test_approved_template_then_exact_templated_post(
        self, tmp_path: Path
    ) -> None:
        from ai_news_agent.delivery.whatsapp import WhatsAppChannel

        provider = saved_provider(tmp_path / "accepted.db")
        fake = FakeTwilio([approval_response(), accepted_message_response()])
        channel = WhatsAppChannel(provider, transport=fake.transport())
        readiness = channel.readiness(make_config())
        assert isinstance(readiness, Ready)

        message = sample_message()
        result = channel.send(message, readiness.destination)

        assert result == SendResult.accepted(SM_SID)
        assert result.kind == "accepted"
        assert result.message_id == SM_SID
        assert result.error_code is None
        assert len(fake.requests) == 2

        approval, submit = fake.requests
        assert approval.method == "GET"
        assert approval.url == CONTENT_URL
        assert approval.headers["authorization"] == basic_auth_header()
        assert approval.body == b""

        assert submit.method == "POST"
        assert submit.url == MESSAGES_URL
        assert submit.headers["authorization"] == basic_auth_header()
        assert submit.headers["content-type"].startswith(
            "application/x-www-form-urlencoded"
        )
        form = submit.form()
        expected_variables = json.dumps(message.variables, ensure_ascii=False)
        assert form == {
            "From": [f"whatsapp:{SENDER}"],
            "To": [f"whatsapp:{DESTINATION}"],
            "ContentSid": [TEMPLATE],
            "ContentVariables": [expected_variables],
        }
        assert set(form) == {"From", "To", "ContentSid", "ContentVariables"}
        for forbidden in ("Body", "MediaUrl", "MediaUrl0", "MessagingServiceSid"):
            assert forbidden not in form
        decoded_variables = json.loads(form["ContentVariables"][0])
        assert decoded_variables == message.variables
        assert "模型发布" in decoded_variables["3"]

    @pytest.mark.parametrize("sid", [SM_SID, MM_SID])
    def test_valid_sm_or_mm_sid_is_accepted(
        self, tmp_path: Path, sid: str
    ) -> None:
        from ai_news_agent.delivery.whatsapp import WhatsAppChannel

        provider = saved_provider(tmp_path / "sids.db")
        fake = FakeTwilio(
            [approval_response(), accepted_message_response(sid=sid, status_code=200)]
        )
        channel = WhatsAppChannel(provider, transport=fake.transport())
        readiness = channel.readiness(make_config())
        assert isinstance(readiness, Ready)
        result = channel.send(sample_message(), readiness.destination)
        assert result == SendResult.accepted(sid)
        assert len(fake.requests) == 2

    def test_accepts_response_without_status_field(self, tmp_path: Path) -> None:
        from ai_news_agent.delivery.whatsapp import WhatsAppChannel

        provider = saved_provider(tmp_path / "nostatus.db")
        fake = FakeTwilio(
            [approval_response(), accepted_message_response(body={"sid": SM_SID})]
        )
        channel = WhatsAppChannel(provider, transport=fake.transport())
        readiness = channel.readiness(make_config())
        assert isinstance(readiness, Ready)
        result = channel.send(sample_message(), readiness.destination)
        assert result == SendResult.accepted(SM_SID)

    def test_send_uses_only_snapshot_and_never_re_resolves(
        self, tmp_path: Path
    ) -> None:
        from ai_news_agent.delivery.whatsapp import WhatsAppChannel

        provider = saved_provider(tmp_path / "snapshot-only.db")
        spy = SpyProvider(provider)
        fake = FakeTwilio([approval_response(), accepted_message_response()])
        channel = WhatsAppChannel(spy, transport=fake.transport())
        readiness = channel.readiness(make_config())
        assert isinstance(readiness, Ready)
        assert spy.resolved == ["TWILIO_ACCOUNT_SID", "TWILIO_AUTH_TOKEN"]

        # Remove the live credentials after the snapshot was taken.
        provider.delete("TWILIO_ACCOUNT_SID")
        provider.delete("TWILIO_AUTH_TOKEN")
        result = channel.send(sample_message(), readiness.destination)
        assert result == SendResult.accepted(SM_SID)
        assert spy.resolved == ["TWILIO_ACCOUNT_SID", "TWILIO_AUTH_TOKEN"]
        assert len(fake.requests) == 2
        assert fake.requests[0].headers["authorization"] == basic_auth_header()
        assert fake.requests[1].headers["authorization"] == basic_auth_header()
        assert fake.requests[1].url == MESSAGES_URL

    @pytest.mark.parametrize(
        "approval",
        [
            approval_response(whatsapp={"status": "pending"}),
            approval_response(whatsapp={"status": "rejected"}),
            approval_response(whatsapp={"status": "paused"}),
            approval_response(whatsapp={"status": "disabled"}),
            approval_response(whatsapp={"status": "submitted"}),
            approval_response(whatsapp={"status": "Approved"}),
            approval_response(whatsapp={"status": "approved "}),
            approval_response(whatsapp={"status": None}),
            approval_response(whatsapp={}),
            approval_response(whatsapp="approved"),
            approval_response(whatsapp=[]),
            approval_response(sid=OTHER_TEMPLATE),
            approval_response(sid=None),
            approval_response(account_sid=OTHER_ACCOUNT_SID),
            approval_response(account_sid=None),
            approval_response(body={}),
            approval_response(body=[]),
            approval_response(status_code=404),
            approval_response(status_code=204, body=None),
            approval_response(status_code=201),
            httpx.Response(200, text="approved", headers={"content-type": "text/plain"}),
            httpx.Response(200, content=b"not json", headers={"content-type": "application/json"}),
            httpx.Response(302, headers={"location": "https://evil.invalid/"}),
        ],
    )
    def test_unapproved_or_mismatched_template_blocks_messages_post(
        self, tmp_path: Path, approval: httpx.Response
    ) -> None:
        from ai_news_agent.delivery.whatsapp import WhatsAppChannel

        provider = saved_provider(tmp_path / "gate.db")
        fake = FakeTwilio([approval, accepted_message_response()])
        channel = WhatsAppChannel(provider, transport=fake.transport())
        readiness = channel.readiness(make_config())
        assert isinstance(readiness, Ready)

        result = channel.send(sample_message(), readiness.destination)

        assert result.kind == "permanent"
        assert result.error_code == "template_rejected"
        assert result.auth_rejected is False
        assert result.message_id is None
        assert result.retry_after is None
        assert len(fake.requests) == 1
        assert fake.requests[0].method == "GET"
        assert fake.requests[0].url == CONTENT_URL
        text = result.redacted_error or ""
        assert "provider-secret-prose" not in text
        assert AUTH_TOKEN not in text
        assert ACCOUNT_SID not in text

    def test_rejected_approval_never_posts_even_if_body_mentions_approved(
        self, tmp_path: Path
    ) -> None:
        from ai_news_agent.delivery.whatsapp import WhatsAppChannel

        provider = saved_provider(tmp_path / "body-spoof.db")
        fake = FakeTwilio(
            [
                httpx.Response(
                    200,
                    json={
                        "sid": TEMPLATE,
                        "account_sid": ACCOUNT_SID,
                        "whatsapp": {"status": "rejected", "reason": "approved"},
                        "approved": True,
                        "status": "approved",
                    },
                ),
                accepted_message_response(),
            ]
        )
        channel = WhatsAppChannel(provider, transport=fake.transport())
        readiness = channel.readiness(make_config())
        assert isinstance(readiness, Ready)
        result = channel.send(sample_message(), readiness.destination)
        assert result.kind == "permanent"
        assert result.error_code == "template_rejected"
        assert len(fake.requests) == 1


class TestPair3RejectionsAndRateLimit:
    def _channel_and_destination(
        self, tmp_path: Path, fake: FakeTwilio
    ) -> tuple[Any, Any]:
        from ai_news_agent.delivery.whatsapp import WhatsAppChannel

        provider = saved_provider(tmp_path / "pair3.db")
        channel = WhatsAppChannel(provider, transport=fake.transport())
        readiness = channel.readiness(make_config())
        assert isinstance(readiness, Ready)
        return channel, readiness.destination

    @pytest.mark.parametrize(
        "approval",
        [
            error_response(401, 20003),
            error_response(403, 20003),
            error_response(400, 20003),
            error_response(400, 20008),
            httpx.Response(
                401,
                text="unauthorized",
                headers={"content-type": "text/html"},
            ),
        ],
    )
    def test_approval_auth_rejection(
        self, tmp_path: Path, approval: httpx.Response
    ) -> None:
        fake = FakeTwilio([approval, accepted_message_response()])
        channel, destination = self._channel_and_destination(tmp_path, fake)
        result = channel.send(sample_message(), destination)
        assert result.kind == "permanent"
        assert result.auth_rejected is True
        assert result.error_code == "auth_rejected"
        assert result.message_id is None
        assert len(fake.requests) == 1
        text = result.redacted_error or ""
        assert "provider-secret-prose" not in text
        assert AUTH_TOKEN not in text
        assert ACCOUNT_SID not in text

    @pytest.mark.parametrize(
        "post",
        [
            error_response(401, 20003),
            error_response(403, 20403),
            error_response(400, 20003),
            error_response(400, 20008),
            error_response(401, "20003"),
            httpx.Response(403, text="forbidden"),
        ],
    )
    def test_messages_post_auth_rejection(
        self, tmp_path: Path, post: httpx.Response
    ) -> None:
        fake = FakeTwilio([approval_response(), post])
        channel, destination = self._channel_and_destination(tmp_path, fake)
        result = channel.send(sample_message(), destination)
        assert result.kind == "permanent"
        assert result.auth_rejected is True
        assert result.error_code == "auth_rejected"
        assert result.message_id is None
        assert result.retry_after is None
        assert len(fake.requests) == 2
        text = result.redacted_error or ""
        assert "provider-secret-prose" not in text
        assert AUTH_TOKEN not in text
        assert ACCOUNT_SID not in text

    @pytest.mark.parametrize(
        ("code", "status_code", "expected_code"),
        [
            (63016, 400, "template_rejected"),
            (63027, 400, "template_rejected"),
            (63040, 422, "template_rejected"),
            (63007, 400, "sender_rejected"),
            ("63016", 400, "template_rejected"),
            ("63040", 400, "template_rejected"),
            ("63007", 400, "sender_rejected"),
        ],
    )
    def test_template_and_sender_rejection_codes(
        self,
        tmp_path: Path,
        code: object,
        status_code: int,
        expected_code: str,
    ) -> None:
        fake = FakeTwilio(
            [approval_response(), error_response(status_code, code)]
        )
        channel, destination = self._channel_and_destination(tmp_path, fake)
        result = channel.send(sample_message(), destination)
        assert result.kind == "permanent"
        assert result.error_code == expected_code
        assert result.auth_rejected is False
        assert result.retry_after is None
        assert result.message_id is None
        assert len(fake.requests) == 2
        text = result.redacted_error or ""
        assert "provider-secret-prose" not in text
        assert AUTH_TOKEN not in text
        assert ACCOUNT_SID not in text

    @pytest.mark.parametrize(
        "post",
        [
            error_response(400, 21211),
            error_response(404, 20404),
            error_response(400, 63024),
            httpx.Response(422, text="unprocessable"),
            httpx.Response(405, text=""),
            httpx.Response(302, headers={"location": "https://evil.invalid/"}),
            httpx.Response(301, headers={"location": "https://evil.invalid/"}),
        ],
    )
    def test_other_definite_4xx_and_redirects_are_permanent_rejected(
        self, tmp_path: Path, post: httpx.Response
    ) -> None:
        fake = FakeTwilio([approval_response(), post])
        channel, destination = self._channel_and_destination(tmp_path, fake)
        result = channel.send(sample_message(), destination)
        assert result.kind == "permanent"
        assert result.error_code == "provider_rejected"
        assert result.auth_rejected is False
        assert result.retry_after is None
        assert result.message_id is None
        assert len(fake.requests) == 2
        assert fake.requests[1].url == MESSAGES_URL
        text = result.redacted_error or ""
        assert "provider-secret-prose" not in text
        assert AUTH_TOKEN not in text
        assert ACCOUNT_SID not in text

    @pytest.mark.parametrize(
        "approval",
        [
            error_response(400, 20404),
            error_response(422, 63016),
            httpx.Response(422, text="bad"),
        ],
    )
    def test_other_approval_4xx_is_permanent_rejected_without_post(
        self, tmp_path: Path, approval: httpx.Response
    ) -> None:
        fake = FakeTwilio([approval, accepted_message_response()])
        channel, destination = self._channel_and_destination(tmp_path, fake)
        result = channel.send(sample_message(), destination)
        assert result.kind == "permanent"
        assert result.error_code == "provider_rejected"
        assert result.auth_rejected is False
        assert len(fake.requests) == 1

    @pytest.mark.parametrize(
        ("reply", "expected_seconds"),
        [
            (error_response(429, 20429, headers={"Retry-After": "120"}), 120),
            (error_response(400, 20429, headers={"Retry-After": "60"}), 60),
            (httpx.Response(429, text="slow", headers={"Retry-After": " 90 "}), 90),
            (error_response(503, 20429, headers={"Retry-After": "30"}), 30),
            (httpx.Response(429, text="slow"), None),
            (error_response(429, 20429, headers={"Retry-After": "-5"}), None),
            (error_response(429, 20429, headers={"Retry-After": "abc"}), None),
            (error_response(429, 20429, headers={"Retry-After": "1.5"}), None),
            (
                error_response(
                    429, 20429, headers={"Retry-After": "999999999999"}
                ),
                timedelta.max,
            ),
            (
                error_response(
                    429,
                    20429,
                    headers={"Retry-After": "9" * 5000},
                ),
                timedelta.max,
            ),
            (error_response(429, 20429, headers={"Retry-After": "0"}), 0),
        ],
    )
    def test_messages_post_rate_limited_with_retry_after(
        self,
        tmp_path: Path,
        reply: httpx.Response,
        expected_seconds: int | timedelta | None,
    ) -> None:
        fake = FakeTwilio([approval_response(), reply])
        channel, destination = self._channel_and_destination(tmp_path, fake)
        result = channel.send(sample_message(), destination)
        assert result.kind == "retryable"
        assert result.error_code == "rate_limited"
        assert result.auth_rejected is False
        assert result.message_id is None
        if expected_seconds is None:
            assert result.retry_after is None
        elif isinstance(expected_seconds, timedelta):
            assert result.retry_after == expected_seconds
        else:
            assert result.retry_after == timedelta(seconds=expected_seconds)
        text = result.redacted_error or ""
        assert "provider-secret-prose" not in text
        assert AUTH_TOKEN not in text

    @pytest.mark.parametrize(
        ("reply", "expected_seconds"),
        [
            (error_response(429, 20429, headers={"Retry-After": "30"}), 30),
            (error_response(400, 20429, headers={"Retry-After": "45"}), 45),
            (httpx.Response(429, text="slow", headers={"Retry-After": "15"}), 15),
        ],
    )
    def test_approval_rate_limited_is_retryable_before_any_post(
        self,
        tmp_path: Path,
        reply: httpx.Response,
        expected_seconds: int,
    ) -> None:
        fake = FakeTwilio([reply, accepted_message_response()])
        channel, destination = self._channel_and_destination(tmp_path, fake)
        result = channel.send(sample_message(), destination)
        assert result.kind == "retryable"
        assert result.error_code == "rate_limited"
        assert result.retry_after == timedelta(seconds=expected_seconds)
        assert len(fake.requests) == 1
        assert fake.requests[0].method == "GET"

    def test_retry_after_http_date_and_never_sleeps(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from ai_news_agent.delivery.whatsapp import WhatsAppChannel

        def fail_sleep(seconds: float) -> None:
            raise AssertionError("Retry-After must never be slept on")

        monkeypatch.setattr(time, "sleep", fail_sleep)
        future = datetime.now(UTC) + timedelta(seconds=600)
        header = format_datetime(future, usegmt=True)
        fake = FakeTwilio(
            [
                approval_response(),
                error_response(429, 20429, headers={"Retry-After": header}),
            ]
        )
        channel, destination = self._channel_and_destination(tmp_path, fake)
        result = channel.send(sample_message(), destination)
        assert result.kind == "retryable"
        assert result.error_code == "rate_limited"
        assert result.retry_after is not None
        assert timedelta(seconds=540) <= result.retry_after <= timedelta(seconds=600)

        past = FakeTwilio(
            [
                approval_response(),
                httpx.Response(
                    429,
                    text="slow",
                    headers={"Retry-After": "Wed, 21 Oct 2015 07:28:00 GMT"},
                ),
            ]
        )
        provider = saved_provider(tmp_path / "past-date.db")
        past_channel = WhatsAppChannel(provider, transport=past.transport())
        past_readiness = past_channel.readiness(make_config())
        assert isinstance(past_readiness, Ready)
        past_result = past_channel.send(
            sample_message(), past_readiness.destination
        )
        assert past_result.kind == "retryable"
        assert past_result.retry_after == timedelta(0)

    def test_far_future_http_date_retry_after_clamps_to_timedelta_max(
        self, tmp_path: Path
    ) -> None:
        fake = FakeTwilio(
            [
                approval_response(),
                error_response(
                    429,
                    20429,
                    headers={"Retry-After": "Fri, 31 Dec 9999 23:59:59 GMT"},
                ),
            ]
        )
        channel, destination = self._channel_and_destination(tmp_path, fake)
        result = channel.send(sample_message(), destination)
        assert result.kind == "retryable"
        assert result.error_code == "rate_limited"
        assert result.retry_after == timedelta.max


PROVIDER_LOGGERS = (
    "httpx",
    "httpcore",
    "httpcore.connection",
    "httpcore.http11",
    "httpcore.http2",
)


def connect_error_with_cause(cause: BaseException) -> httpx.ConnectError:
    error = httpx.ConnectError("secret-exception-prose")
    error.__cause__ = cause
    return error


class RecordingLogHandler(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


class TestPair4AmbiguityAndLogRedaction:
    def _channel_and_destination(
        self, tmp_path: Path, fake: FakeTwilio, name: str = "pair4.db"
    ) -> tuple[Any, Any]:
        from ai_news_agent.delivery.whatsapp import WhatsAppChannel

        provider = saved_provider(tmp_path / name)
        channel = WhatsAppChannel(provider, transport=fake.transport())
        readiness = channel.readiness(make_config())
        assert isinstance(readiness, Ready)
        return channel, readiness.destination

    def test_approval_5xx_is_retryable_before_any_post(
        self, tmp_path: Path
    ) -> None:
        replies = [
            (error_response(500, 20500), None),
            (error_response(502, 30001), None),
            (error_response(503, 20453), None),
            (error_response(504, 20504), None),
            (httpx.Response(503, text="unavailable"), None),
            (
                error_response(503, 20453, headers={"Retry-After": "20"}),
                timedelta(seconds=20),
            ),
        ]
        for index, (reply, retry_after) in enumerate(replies):
            fake = FakeTwilio([reply, accepted_message_response()])
            channel, destination = self._channel_and_destination(
                tmp_path, fake, f"approval-5xx-{index}.db"
            )
            result = channel.send(sample_message(), destination)
            assert result.kind == "retryable", index
            assert result.error_code == "temporary_failure", index
            assert result.retry_after == retry_after, index
            assert result.message_id is None
            assert result.auth_rejected is False
            assert len(fake.requests) == 1
            assert fake.requests[0].method == "GET"
            text = result.redacted_error or ""
            assert "secret-exception-prose" not in text
            assert AUTH_TOKEN not in text

    @pytest.mark.parametrize(
        ("error", "expected_code"),
        [
            (httpx.ConnectError("secret-exception-prose"), "connection_error"),
            (httpx.ConnectTimeout("secret-exception-prose"), "timeout"),
            (httpx.PoolTimeout("secret-exception-prose"), "connection_error"),
            (httpx.ReadTimeout("secret-exception-prose"), "timeout"),
            (httpx.RemoteProtocolError("secret-exception-prose"), "connection_error"),
            (httpx.ReadError("secret-exception-prose"), "connection_error"),
        ],
    )
    def test_approval_transport_failures_are_retryable_pre_submit(
        self,
        tmp_path: Path,
        error: BaseException,
        expected_code: str,
    ) -> None:
        fake = FakeTwilio([error, accepted_message_response()])
        channel, destination = self._channel_and_destination(tmp_path, fake)
        result = channel.send(sample_message(), destination)
        assert result.kind == "retryable"
        assert result.error_code == expected_code
        assert result.retry_after is None
        assert result.message_id is None
        assert result.auth_rejected is False
        assert len(fake.requests) == 1
        text = result.redacted_error or ""
        assert "secret-exception-prose" not in text
        assert AUTH_TOKEN not in text
        assert ACCOUNT_SID not in text

    @pytest.mark.parametrize(
        ("error", "expected_code"),
        [
            (
                connect_error_with_cause(
                    ssl.SSLCertVerificationError("secret-exception-prose")
                ),
                "certificate_error",
            ),
            (ssl.SSLCertVerificationError("secret-exception-prose"), "certificate_error"),
            (
                connect_error_with_cause(ssl.SSLError("secret-exception-prose")),
                "tls_error",
            ),
            (ssl.SSLError("secret-exception-prose"), "tls_error"),
        ],
    )
    def test_tls_failures_are_permanent_in_both_phases(
        self,
        tmp_path: Path,
        error: BaseException,
        expected_code: str,
    ) -> None:
        for phase in ("approval", "submit"):
            if phase == "approval":
                fake = FakeTwilio([error, accepted_message_response()])
                expected_requests = 1
            else:
                fake = FakeTwilio([approval_response(), error])
                expected_requests = 2
            channel, destination = self._channel_and_destination(
                tmp_path, fake, f"tls-{phase}.db"
            )
            result = channel.send(sample_message(), destination)
            assert result.kind == "permanent", phase
            assert result.error_code == expected_code, phase
            assert result.auth_rejected is False
            assert result.retry_after is None
            assert result.message_id is None
            assert len(fake.requests) == expected_requests, phase
            text = result.redacted_error or ""
            assert "secret-exception-prose" not in text
            assert AUTH_TOKEN not in text
            assert ACCOUNT_SID not in text

    @pytest.mark.parametrize(
        ("error", "expected_code"),
        [
            (httpx.ConnectError("secret-exception-prose"), "connection_error"),
            (httpx.ConnectTimeout("secret-exception-prose"), "timeout"),
            (httpx.PoolTimeout("secret-exception-prose"), "connection_error"),
        ],
    )
    def test_messages_post_pre_submit_connect_errors_are_retryable(
        self,
        tmp_path: Path,
        error: BaseException,
        expected_code: str,
    ) -> None:
        fake = FakeTwilio([approval_response(), error])
        channel, destination = self._channel_and_destination(tmp_path, fake)
        result = channel.send(sample_message(), destination)
        assert result.kind == "retryable"
        assert result.error_code == expected_code
        assert result.retry_after is None
        assert result.message_id is None
        assert result.auth_rejected is False
        assert len(fake.requests) == 2
        assert fake.requests[1].method == "POST"
        text = result.redacted_error or ""
        assert "secret-exception-prose" not in text
        assert AUTH_TOKEN not in text

    @pytest.mark.parametrize(
        ("error", "expected_code"),
        [
            (httpx.ReadTimeout("secret-exception-prose"), "timeout"),
            (httpx.WriteTimeout("secret-exception-prose"), "timeout"),
            (httpx.RemoteProtocolError("secret-exception-prose"), "connection_lost"),
            (httpx.ReadError("secret-exception-prose"), "connection_lost"),
            (httpx.WriteError("secret-exception-prose"), "connection_lost"),
        ],
    )
    def test_messages_post_timeouts_and_disconnects_are_unknown_no_replay(
        self,
        tmp_path: Path,
        error: BaseException,
        expected_code: str,
    ) -> None:
        fake = FakeTwilio([approval_response(), error])
        channel, destination = self._channel_and_destination(tmp_path, fake)
        result = channel.send(sample_message(), destination)
        assert result.kind == "unknown"
        assert result.error_code == expected_code
        assert result.message_id is None
        assert result.retry_after is None
        assert result.auth_rejected is False
        assert len(fake.requests) == 2
        text = result.redacted_error or ""
        assert "secret-exception-prose" not in text
        assert AUTH_TOKEN not in text
        assert ACCOUNT_SID not in text

    @pytest.mark.parametrize(
        "post",
        [
            error_response(500, 20500),
            error_response(502, 30001),
            error_response(503, 20453),
            httpx.Response(504, text="gateway timeout"),
            httpx.Response(500, text="<html>oops</html>"),
        ],
    )
    def test_messages_post_ambiguous_5xx_is_unknown_no_replay(
        self, tmp_path: Path, post: httpx.Response
    ) -> None:
        fake = FakeTwilio([approval_response(), post])
        channel, destination = self._channel_and_destination(tmp_path, fake)
        result = channel.send(sample_message(), destination)
        assert result.kind == "unknown"
        assert result.error_code == "response_unclear"
        assert result.message_id is None
        assert result.retry_after is None
        assert result.auth_rejected is False
        assert len(fake.requests) == 2
        text = result.redacted_error or ""
        assert "provider-secret-prose" not in text
        assert AUTH_TOKEN not in text
        assert ACCOUNT_SID not in text

    @pytest.mark.parametrize(
        ("post", "expected_code"),
        [
            (httpx.Response(200, text="not json"), "invalid_response"),
            (httpx.Response(200, json=[]), "invalid_response"),
            (httpx.Response(200, json={}), "invalid_response"),
            (httpx.Response(204), "invalid_response"),
            (accepted_message_response(body={"sid": "SM123"}), "invalid_response"),
            (
                accepted_message_response(body={"sid": "XX" + "0" * 32}),
                "invalid_response",
            ),
            (
                accepted_message_response(body={"sid": "sm" + "0" * 32}),
                "invalid_response",
            ),
            (
                accepted_message_response(body={"sid": SM_SID + "0"}),
                "invalid_response",
            ),
            (accepted_message_response(body={"sid": 12345}), "invalid_response"),
            (accepted_message_response(body={"sid": None}), "invalid_response"),
            (
                accepted_message_response(status="failed"),
                "response_unclear",
            ),
            (
                accepted_message_response(status="undelivered"),
                "response_unclear",
            ),
            (
                accepted_message_response(status="canceled"),
                "response_unclear",
            ),
            (
                accepted_message_response(status=5),
                "response_unclear",
            ),
            (
                accepted_message_response(
                    body={"sid": SM_SID, "status": "queued", "error_code": 63016}
                ),
                "response_unclear",
            ),
            (
                accepted_message_response(
                    body={
                        "sid": SM_SID,
                        "status": "queued",
                        "error_message": "secret-exception-prose",
                    }
                ),
                "response_unclear",
            ),
            (
                accepted_message_response(
                    body={"sid": SM_SID, "status": "queued", "code": 20003}
                ),
                "response_unclear",
            ),
        ],
    )
    def test_malformed_or_ambiguous_2xx_is_unknown_no_replay(
        self, tmp_path: Path, post: httpx.Response, expected_code: str
    ) -> None:
        fake = FakeTwilio([approval_response(), post])
        channel, destination = self._channel_and_destination(tmp_path, fake)
        result = channel.send(sample_message(), destination)
        assert result.kind == "unknown"
        assert result.error_code == expected_code
        assert result.message_id is None
        assert result.retry_after is None
        assert result.auth_rejected is False
        assert len(fake.requests) == 2
        text = result.redacted_error or ""
        assert "secret-exception-prose" not in text
        assert AUTH_TOKEN not in text
        assert ACCOUNT_SID not in text

    def test_provider_logs_are_dropped_during_request_and_restored_after(
        self, tmp_path: Path
    ) -> None:
        root = logging.getLogger()
        old_level = root.level
        handler = RecordingLogHandler()
        root.addHandler(handler)
        root.setLevel(logging.DEBUG)
        try:
            def noisy_reply(request: httpx.Request) -> httpx.Response:
                logging.getLogger("httpx").warning(
                    f"httpx-noise {ACCOUNT_SID} {AUTH_TOKEN}"
                )
                logging.getLogger("httpcore").debug(f"httpcore-noise {AUTH_TOKEN}")
                logging.getLogger("httpcore.connection").debug(
                    f"conn-noise {ACCOUNT_SID}"
                )
                logging.getLogger("httpcore.http11").debug(
                    f"http11-noise {AUTH_TOKEN}"
                )
                logging.getLogger("httpcore.http2").debug(f"http2-noise {AUTH_TOKEN}")
                logging.getLogger("unrelated.test").info("unrelated-visible-log")
                if request.method == "GET":
                    return approval_response()
                return accepted_message_response()

            fake = FakeTwilio([noisy_reply, noisy_reply])
            channel, destination = self._channel_and_destination(tmp_path, fake)
            result = channel.send(sample_message(), destination)
            assert result == SendResult.accepted(SM_SID)
            during = list(handler.records)

            messages = [record.getMessage() for record in during]
            assert messages
            assert "unrelated-visible-log" in messages
            assert all(record.name not in PROVIDER_LOGGERS for record in during)
            for item in messages:
                assert ACCOUNT_SID not in item
                assert AUTH_TOKEN not in item
            for name in PROVIDER_LOGGERS:
                assert logging.getLogger(name).filters == []

            handler.records.clear()
            logging.getLogger("httpx").warning("post-send-httpx-visible")
            logging.getLogger("httpcore.http11").warning("post-send-httpcore-visible")
            after = [record.getMessage() for record in handler.records]
            assert "post-send-httpx-visible" in after
            assert "post-send-httpcore-visible" in after
        finally:
            root.removeHandler(handler)
            root.setLevel(old_level)

    def test_provider_log_filters_are_cleaned_after_a_failed_send(
        self, tmp_path: Path
    ) -> None:
        root = logging.getLogger()
        old_level = root.level
        handler = RecordingLogHandler()
        root.addHandler(handler)
        root.setLevel(logging.DEBUG)
        try:
            fake = FakeTwilio(
                [
                    approval_response(),
                    httpx.ReadTimeout("secret-exception-prose"),
                ]
            )
            channel, destination = self._channel_and_destination(tmp_path, fake)
            result = channel.send(sample_message(), destination)
            assert result.kind == "unknown"
            during = [record.getMessage() for record in handler.records]
            assert all(ACCOUNT_SID not in item for item in during)
            assert all(AUTH_TOKEN not in item for item in during)
            assert all(record.name not in PROVIDER_LOGGERS for record in handler.records)
            for name in PROVIDER_LOGGERS:
                assert logging.getLogger(name).filters == []

            handler.records.clear()
            logging.getLogger("httpx").warning("after-failure-httpx-visible")
            after = [record.getMessage() for record in handler.records]
            assert "after-failure-httpx-visible" in after
        finally:
            root.removeHandler(handler)
            root.setLevel(old_level)

    def test_provider_log_filters_are_thread_and_context_scoped(
        self, tmp_path: Path
    ) -> None:
        root = logging.getLogger()
        old_level = root.level
        handler = RecordingLogHandler()
        root.addHandler(handler)
        root.setLevel(logging.DEBUG)
        started = threading.Event()
        release = threading.Event()

        def blocking_reply(request: httpx.Request) -> httpx.Response:
            if request.method == "GET":
                started.set()
                if not release.wait(timeout=5):
                    raise AssertionError("other thread never released the send")
                return approval_response()
            return accepted_message_response()

        def other_thread() -> None:
            if not started.wait(timeout=5):
                return
            logging.getLogger("httpx").warning("other-thread-visible-httpx")
            logging.getLogger("httpcore.connection").warning(
                "other-thread-visible-httpcore"
            )
            release.set()

        try:
            fake = FakeTwilio([blocking_reply, blocking_reply])
            channel, destination = self._channel_and_destination(tmp_path, fake)
            worker = threading.Thread(target=other_thread)
            worker.start()
            try:
                result = channel.send(sample_message(), destination)
            finally:
                release.set()
                worker.join(timeout=5)
            assert result == SendResult.accepted(SM_SID)
            messages = [record.getMessage() for record in handler.records]
            assert "other-thread-visible-httpx" in messages
            assert "other-thread-visible-httpcore" in messages
            for item in messages:
                assert ACCOUNT_SID not in item
                assert AUTH_TOKEN not in item
            for name in PROVIDER_LOGGERS:
                assert logging.getLogger(name).filters == []
        finally:
            release.set()
            root.removeHandler(handler)
            root.setLevel(old_level)


INTEGRATION_DAY = date(2026, 12, 26)


class IntegrationClock:
    def __init__(self, now: datetime) -> None:
        assert now.tzinfo is not None
        self._now = now.astimezone(UTC)
        self._monotonic = 10_000.0

    def now(self) -> datetime:
        return self._now

    def monotonic(self) -> float:
        return self._monotonic


def whatsapp_channel_config(
    *,
    sender: object = SENDER,
    template_id: object = TEMPLATE,
    destination: object = DESTINATION,
    enabled: bool = True,
    confirmed_at: datetime | None = None,
) -> ChannelConfig:
    from ai_news_agent.delivery.whatsapp import whatsapp_destination_fingerprint

    try:
        fingerprint = whatsapp_destination_fingerprint(
            str(sender), str(template_id), str(destination)
        )
    except ValueError:
        fingerprint = "whatsapp-base-fingerprint"
    return ChannelConfig(
        channel="whatsapp",
        enabled=enabled,
        settings=WhatsAppSettings(
            sender=sender,  # type: ignore[arg-type]
            template_id=template_id,  # type: ignore[arg-type]
            destination=destination,  # type: ignore[arg-type]
        ),
        destination_fingerprint=fingerprint,
        confirmed_at=confirmed_at,
    )


def seed_integration_run(
    db_path: Path, day: date = INTEGRATION_DAY
) -> tuple[int, Any, Any]:
    from ai_news_agent.models import (
        Digest,
        DigestEntry,
        FollowUpAction,
        SourceKind,
    )
    from ai_news_agent.scheduling.models import ScheduledRun
    from ai_news_agent.scheduling.store import ScheduleStore
    from ai_news_agent.scheduling.models import DigestSchedule

    ts = datetime(day.year, day.month, day.day, 8, 0, tzinfo=UTC)
    digest_store = DigestStore(db_path)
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
                source_id="repo-1",
                title="Small model release",
                source_name="GitHub",
                source_url="https://github.com/a/repo1",
                summary="S",
                why_it_matters="W",
                background_knowledge="B",
                follow_up_action=FollowUpAction.READ,
            ),
            DigestEntry(
                source_kind=SourceKind.JUYA,
                source_id="juya-1",
                title="Open weights 中文",
                source_name="Juya",
                source_url="https://example.com/juya",
                summary="S2",
                why_it_matters="W2",
                background_knowledge="B2",
                follow_up_action=FollowUpAction.WATCH,
            ),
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
    store = ScheduleStore(db_path)
    store.save_run(run)
    store.save_schedule(
        DigestSchedule(
            enabled=True,
            time_of_day=dt_time(8, 0),
            timezone="UTC",
            sources=(SourceKind.JUYA,),
        )
    )
    return digest_id, digest, run


def scheduled_whatsapp_outcome(outcomes: list[Any]) -> Any:
    rows = [
        outcome
        for outcome in outcomes
        if outcome.kind == "scheduled" and outcome.channel == "whatsapp"
    ]
    assert len(rows) == 1
    return rows[0]


class TestPair5DispatchIntegration:
    def test_send_test_accepts_fixed_sample_then_confirm_activates(
        self, tmp_path: Path
    ) -> None:
        from ai_news_agent.delivery.dispatch import confirm_test, send_test
        from ai_news_agent.delivery.render import sample_message as render_sample
        from ai_news_agent.scheduling.store import ScheduleStore
        from ai_news_agent.delivery.whatsapp import WhatsAppChannel

        db_path = tmp_path / "send-test.db"
        init_db(db_path)
        provider = saved_provider(db_path)
        fake = FakeTwilio([approval_response(), accepted_message_response()])
        channel = WhatsAppChannel(provider, transport=fake.transport())
        registry = ChannelRegistry({"whatsapp": channel})
        clock = IntegrationClock(datetime(2026, 12, 26, 8, 0, tzinfo=UTC))
        store = ScheduleStore(db_path)
        store.save_channel(
            whatsapp_channel_config(enabled=False, confirmed_at=None)
        )
        observed: list[tuple[Any, ...]] = []

        outcome = send_test(
            "whatsapp",
            db_path,
            registry=registry,
            sample_message=render_sample,
            now_fn=clock.now,
            health_observer=lambda *args: observed.append(args),
        )

        assert outcome.kind == "test"
        assert outcome.status == "accepted"
        assert outcome.detail is None
        assert outcome.record_id is not None
        record = store.get_delivery(outcome.record_id)
        assert record is not None
        assert record.kind == "test"
        assert record.status == "accepted"
        assert record.provider_message_id == SM_SID
        assert record.attempt_count == 1
        assert store.get_scheduled_delivery(INTEGRATION_DAY, "whatsapp") is None
        credential_version = health_version_for_source(provider, "twilio")
        assert observed == [
            ("whatsapp", "test", credential_version, True, False)
        ]

        sample = render_sample("whatsapp")
        assert isinstance(sample, WhatsAppMessage)
        assert len(fake.requests) == 2
        approval, submit = fake.requests
        assert approval.method == "GET"
        assert approval.url == CONTENT_URL
        assert submit.method == "POST"
        assert submit.url == MESSAGES_URL
        form = submit.form()
        assert form == {
            "From": [f"whatsapp:{SENDER}"],
            "To": [f"whatsapp:{DESTINATION}"],
            "ContentSid": [TEMPLATE],
            "ContentVariables": [
                json.dumps(sample.variables, ensure_ascii=False)
            ],
        }
        assert "Body" not in form
        assert "MediaUrl" not in form

        stored = store.get_channel("whatsapp")
        assert stored is not None
        assert stored.confirmed_at is None
        confirmation = confirm_test(
            "whatsapp", db_path, registry=registry, now_fn=clock.now
        )
        assert confirmation.confirmed is True
        assert confirmation.confirmed_at == clock.now()
        confirmed = store.get_channel("whatsapp")
        assert confirmed is not None
        assert confirmed.confirmed_at == clock.now()

    def test_missing_template_is_not_ready_and_sends_nothing_on_schedule(
        self, tmp_path: Path
    ) -> None:
        from ai_news_agent.delivery.dispatch import dispatch_scheduled, send_test
        from ai_news_agent.delivery.render import (
            render_whatsapp,
            sample_message as render_sample,
        )
        from ai_news_agent.delivery.whatsapp import WhatsAppChannel
        from ai_news_agent.scheduling.store import ScheduleStore

        db_path = tmp_path / "no-template.db"
        init_db(db_path)
        provider = saved_provider(db_path)
        fake = FakeTwilio([])
        channel = WhatsAppChannel(provider, transport=fake.transport())
        registry = ChannelRegistry({"whatsapp": channel})
        clock = IntegrationClock(datetime(2026, 12, 26, 8, 0, tzinfo=UTC))
        store = ScheduleStore(db_path)
        config = whatsapp_channel_config(
            template_id=None, enabled=True, confirmed_at=clock.now()
        )
        store.save_channel(config)

        readiness = channel.readiness(store.get_channel("whatsapp"))
        assert isinstance(readiness, NotReady)
        assert "template" in readiness.reason.lower()

        test_outcome = send_test(
            "whatsapp",
            db_path,
            registry=registry,
            sample_message=render_sample,
            now_fn=clock.now,
        )
        assert test_outcome.status == "skipped"
        assert test_outcome.reason == "not_ready"
        assert test_outcome.detail == readiness.reason
        assert fake.requests == []

        seed_integration_run(db_path)
        outcomes = dispatch_scheduled(
            db_path,
            INTEGRATION_DAY,
            registry=registry,
            admitted_at=clock.now(),
            renderers={"whatsapp": render_whatsapp},
            now_fn=clock.now,
            deadline=clock.monotonic() + 1800,
            monotonic_fn=clock.monotonic,
        )
        outcome = scheduled_whatsapp_outcome(outcomes)
        assert outcome.status == "skipped"
        assert outcome.reason == "not_ready"
        assert outcome.detail == readiness.reason
        assert fake.requests == []
        assert store.get_scheduled_delivery(INTEGRATION_DAY, "whatsapp") is None

    @pytest.mark.parametrize("sender", [SANDBOX_SENDER, f"whatsapp:{SANDBOX_SENDER}"])
    def test_sandbox_sender_does_not_unlock_scheduled_sends(
        self, tmp_path: Path, sender: str
    ) -> None:
        from ai_news_agent.delivery.dispatch import dispatch_scheduled, send_test
        from ai_news_agent.delivery.render import (
            render_whatsapp,
            sample_message as render_sample,
        )
        from ai_news_agent.delivery.whatsapp import WhatsAppChannel
        from ai_news_agent.scheduling.store import ScheduleStore

        db_path = tmp_path / f"sandbox-{len(sender)}.db"
        init_db(db_path)
        provider = saved_provider(db_path)
        fake = FakeTwilio([])
        channel = WhatsAppChannel(provider, transport=fake.transport())
        registry = ChannelRegistry({"whatsapp": channel})
        clock = IntegrationClock(datetime(2026, 12, 26, 8, 0, tzinfo=UTC))
        store = ScheduleStore(db_path)
        store.save_channel(
            whatsapp_channel_config(
                sender=sender, enabled=True, confirmed_at=clock.now()
            )
        )

        readiness = channel.readiness(store.get_channel("whatsapp"))
        assert isinstance(readiness, NotReady)
        assert "sandbox" in readiness.reason.lower()

        test_outcome = send_test(
            "whatsapp",
            db_path,
            registry=registry,
            sample_message=render_sample,
            now_fn=clock.now,
        )
        assert test_outcome.status == "skipped"
        assert test_outcome.reason == "not_ready"
        assert fake.requests == []

        seed_integration_run(db_path)
        outcomes = dispatch_scheduled(
            db_path,
            INTEGRATION_DAY,
            registry=registry,
            admitted_at=clock.now(),
            renderers={"whatsapp": render_whatsapp},
            now_fn=clock.now,
            deadline=clock.monotonic() + 1800,
            monotonic_fn=clock.monotonic,
        )
        outcome = scheduled_whatsapp_outcome(outcomes)
        assert outcome.status == "skipped"
        assert outcome.reason == "not_ready"
        assert "sandbox" in (outcome.detail or "").lower()
        assert fake.requests == []
        assert store.get_scheduled_delivery(INTEGRATION_DAY, "whatsapp") is None

    def test_scheduled_dispatch_accepts_rendered_template_once(
        self, tmp_path: Path
    ) -> None:
        from ai_news_agent.delivery.dispatch import dispatch_scheduled
        from ai_news_agent.delivery.render import render_whatsapp
        from ai_news_agent.delivery.whatsapp import WhatsAppChannel
        from ai_news_agent.scheduling.store import ScheduleStore

        db_path = tmp_path / "scheduled.db"
        init_db(db_path)
        provider = saved_provider(db_path)
        fake = FakeTwilio(
            [approval_response(), accepted_message_response(sid=MM_SID)]
        )
        channel = WhatsAppChannel(provider, transport=fake.transport())
        registry = ChannelRegistry({"whatsapp": channel})
        clock = IntegrationClock(datetime(2026, 12, 26, 8, 0, tzinfo=UTC))
        store = ScheduleStore(db_path)
        store.save_channel(
            whatsapp_channel_config(enabled=True, confirmed_at=clock.now())
        )
        _, digest, run = seed_integration_run(db_path)

        outcomes = dispatch_scheduled(
            db_path,
            INTEGRATION_DAY,
            registry=registry,
            admitted_at=clock.now(),
            renderers={"whatsapp": render_whatsapp},
            now_fn=clock.now,
            deadline=clock.monotonic() + 1800,
            monotonic_fn=clock.monotonic,
        )
        outcome = scheduled_whatsapp_outcome(outcomes)
        assert outcome.status == "accepted"
        assert outcome.attempt_count == 1
        assert outcome.detail is None
        record = store.get_scheduled_delivery(INTEGRATION_DAY, "whatsapp")
        assert record is not None
        assert record.status == "accepted"
        assert record.provider_message_id == MM_SID
        assert record.error_summary is None
        assert record.destination_fingerprint == whatsapp_channel_config().destination_fingerprint

        rendered = render_whatsapp(digest, run)
        assert len(fake.requests) == 2
        approval, submit = fake.requests
        assert approval.method == "GET"
        assert approval.url == CONTENT_URL
        assert submit.method == "POST"
        assert submit.url == MESSAGES_URL
        form = submit.form()
        assert form == {
            "From": [f"whatsapp:{SENDER}"],
            "To": [f"whatsapp:{DESTINATION}"],
            "ContentSid": [TEMPLATE],
            "ContentVariables": [
                json.dumps(rendered.variables, ensure_ascii=False)
            ],
        }
        assert set(form) == {"From", "To", "ContentSid", "ContentVariables"}
        assert "中文" in json.loads(form["ContentVariables"][0])["3"]

        repeated = dispatch_scheduled(
            db_path,
            INTEGRATION_DAY,
            registry=registry,
            admitted_at=clock.now(),
            renderers={"whatsapp": render_whatsapp},
            now_fn=clock.now,
            deadline=clock.monotonic() + 1800,
            monotonic_fn=clock.monotonic,
        )
        repeated_outcome = scheduled_whatsapp_outcome(repeated)
        assert repeated_outcome.status == "skipped"
        assert repeated_outcome.reason == "terminal"
        assert len(fake.requests) == 2
        again = store.get_scheduled_delivery(INTEGRATION_DAY, "whatsapp")
        assert again is not None
        assert again.provider_message_id == MM_SID

    def test_huge_retry_after_closes_same_day_window_instead_of_retrying(
        self, tmp_path: Path
    ) -> None:
        from ai_news_agent.delivery.dispatch import dispatch_scheduled
        from ai_news_agent.delivery.render import render_whatsapp
        from ai_news_agent.delivery.whatsapp import WhatsAppChannel
        from ai_news_agent.scheduling.store import ScheduleStore

        db_path = tmp_path / "huge-retry-scheduled.db"
        init_db(db_path)
        provider = saved_provider(db_path)
        fake = FakeTwilio(
            [
                approval_response(),
                error_response(
                    429, 20429, headers={"Retry-After": "999999999999"}
                ),
            ]
        )
        channel = WhatsAppChannel(provider, transport=fake.transport())
        registry = ChannelRegistry({"whatsapp": channel})
        clock = IntegrationClock(datetime(2026, 12, 26, 8, 0, tzinfo=UTC))
        store = ScheduleStore(db_path)
        store.save_channel(
            whatsapp_channel_config(enabled=True, confirmed_at=clock.now())
        )
        seed_integration_run(db_path)

        outcomes = dispatch_scheduled(
            db_path,
            INTEGRATION_DAY,
            registry=registry,
            admitted_at=clock.now(),
            renderers={"whatsapp": render_whatsapp},
            now_fn=clock.now,
            deadline=clock.monotonic() + 1800,
            monotonic_fn=clock.monotonic,
        )
        outcome = scheduled_whatsapp_outcome(outcomes)
        assert outcome.status == "failed"
        assert outcome.reason == "retry_window_closed"
        assert outcome.next_attempt_at is None
        record = store.get_scheduled_delivery(INTEGRATION_DAY, "whatsapp")
        assert record is not None
        assert record.status == "failed"
        assert record.next_attempt_at is None
        assert record.attempt_count == 1
        assert len(fake.requests) == 2

        later_clock = IntegrationClock(clock.now() + timedelta(minutes=15))
        later = dispatch_scheduled(
            db_path,
            INTEGRATION_DAY,
            registry=registry,
            admitted_at=later_clock.now(),
            renderers={"whatsapp": render_whatsapp},
            now_fn=later_clock.now,
            deadline=later_clock.monotonic() + 1800,
            monotonic_fn=later_clock.monotonic,
        )
        later_outcome = scheduled_whatsapp_outcome(later)
        assert later_outcome.status == "skipped"
        assert later_outcome.reason == "terminal"
        assert len(fake.requests) == 2

    def test_scheduled_dispatch_unapproved_template_fails_without_freeform(
        self, tmp_path: Path
    ) -> None:
        from ai_news_agent.delivery.dispatch import dispatch_scheduled
        from ai_news_agent.delivery.render import render_whatsapp
        from ai_news_agent.delivery.whatsapp import WhatsAppChannel
        from ai_news_agent.scheduling.store import ScheduleStore

        db_path = tmp_path / "unapproved.db"
        init_db(db_path)
        provider = saved_provider(db_path)
        fake = FakeTwilio(
            [
                approval_response(whatsapp={"status": "pending"}),
                accepted_message_response(),
            ]
        )
        channel = WhatsAppChannel(provider, transport=fake.transport())
        registry = ChannelRegistry({"whatsapp": channel})
        clock = IntegrationClock(datetime(2026, 12, 26, 8, 0, tzinfo=UTC))
        store = ScheduleStore(db_path)
        store.save_channel(
            whatsapp_channel_config(enabled=True, confirmed_at=clock.now())
        )
        seed_integration_run(db_path)

        outcomes = dispatch_scheduled(
            db_path,
            INTEGRATION_DAY,
            registry=registry,
            admitted_at=clock.now(),
            renderers={"whatsapp": render_whatsapp},
            now_fn=clock.now,
            deadline=clock.monotonic() + 1800,
            monotonic_fn=clock.monotonic,
        )
        outcome = scheduled_whatsapp_outcome(outcomes)
        assert outcome.status == "failed"
        assert outcome.detail is not None
        assert outcome.detail.startswith("template_rejected:")
        record = store.get_scheduled_delivery(INTEGRATION_DAY, "whatsapp")
        assert record is not None
        assert record.status == "failed"
        assert record.provider_message_id is None
        assert record.attempt_count == 1
        assert len(fake.requests) == 1
        assert fake.requests[0].method == "GET"

    def test_send_test_auth_rejection_marks_health_and_timeout_does_not(
        self, tmp_path: Path
    ) -> None:
        from ai_news_agent.delivery.dispatch import send_test
        from ai_news_agent.delivery.render import sample_message as render_sample
        from ai_news_agent.delivery.whatsapp import WhatsAppChannel
        from ai_news_agent.scheduling.store import ScheduleStore

        clock = IntegrationClock(datetime(2026, 12, 26, 8, 0, tzinfo=UTC))

        auth_db = tmp_path / "auth.db"
        init_db(auth_db)
        auth_provider = saved_provider(auth_db)
        auth_fake = FakeTwilio(
            [approval_response(), error_response(401, 20003)]
        )
        auth_channel = WhatsAppChannel(auth_provider, transport=auth_fake.transport())
        auth_store = ScheduleStore(auth_db)
        auth_store.save_channel(
            whatsapp_channel_config(enabled=False, confirmed_at=None)
        )
        auth_seen: list[tuple[Any, ...]] = []
        auth_outcome = send_test(
            "whatsapp",
            auth_db,
            registry=ChannelRegistry({"whatsapp": auth_channel}),
            sample_message=render_sample,
            now_fn=clock.now,
            health_observer=lambda *args: auth_seen.append(args),
        )
        assert auth_outcome.status == "failed"
        auth_record = auth_store.get_delivery(auth_outcome.record_id)
        assert auth_record is not None
        assert auth_record.status == "failed"
        assert (auth_record.error_summary or "").startswith("auth_rejected:")
        credential_version = health_version_for_source(auth_provider, "twilio")
        assert auth_seen == [
            ("whatsapp", "test", credential_version, False, True)
        ]
        assert len(auth_fake.requests) == 2

        timeout_db = tmp_path / "timeout.db"
        init_db(timeout_db)
        timeout_provider = saved_provider(timeout_db)
        timeout_fake = FakeTwilio(
            [
                approval_response(),
                httpx.ReadTimeout("secret-exception-prose"),
            ]
        )
        timeout_channel = WhatsAppChannel(
            timeout_provider, transport=timeout_fake.transport()
        )
        timeout_store = ScheduleStore(timeout_db)
        timeout_store.save_channel(
            whatsapp_channel_config(enabled=False, confirmed_at=None)
        )
        timeout_seen: list[tuple[Any, ...]] = []
        timeout_outcome = send_test(
            "whatsapp",
            timeout_db,
            registry=ChannelRegistry({"whatsapp": timeout_channel}),
            sample_message=render_sample,
            now_fn=clock.now,
            health_observer=lambda *args: timeout_seen.append(args),
        )
        assert timeout_outcome.status == "unknown"
        timeout_record = timeout_store.get_delivery(timeout_outcome.record_id)
        assert timeout_record is not None
        assert timeout_record.status == "unknown"
        assert timeout_record.provider_message_id is None
        assert "secret-exception-prose" not in (timeout_record.error_summary or "")
        assert timeout_seen == []
        assert len(timeout_fake.requests) == 2


def _wrapped_transport_error(
    error_cls: type[BaseException], cause: BaseException
) -> BaseException:
    error = error_cls("secret-exception-prose")
    error.__cause__ = cause
    return error


@pytest.mark.parametrize(
    ("error", "expected_code"),
    [
        (
            _wrapped_transport_error(httpx.ReadError, ssl.SSLError("unexpected EOF")),
            "connection_lost",
        ),
        (
            _wrapped_transport_error(httpx.WriteError, ssl.SSLError("unexpected EOF")),
            "connection_lost",
        ),
        (
            _wrapped_transport_error(httpx.ReadTimeout, ssl.SSLError("unexpected EOF")),
            "timeout",
        ),
    ],
)
def test_messages_post_ssl_error_in_chain_is_unknown_not_tls_error(
    tmp_path: Path, error: BaseException, expected_code: str
) -> None:
    from ai_news_agent.delivery.whatsapp import WhatsAppChannel

    fake = FakeTwilio([approval_response(), error])
    provider = saved_provider(tmp_path / "post-ssl.db")
    channel = WhatsAppChannel(provider, transport=fake.transport())
    readiness = channel.readiness(make_config())
    assert isinstance(readiness, Ready)

    result = channel.send(sample_message(), readiness.destination)

    assert result.kind == "unknown"
    assert result.error_code == expected_code
    assert result.error_code != "tls_error"
    assert result.auth_rejected is False
    assert result.message_id is None
    assert result.retry_after is None
    assert len(fake.requests) == 2
    text = result.redacted_error or ""
    assert "secret-exception-prose" not in text


@pytest.mark.parametrize(
    ("error", "expected_code"),
    [
        (
            _wrapped_transport_error(
                httpx.ConnectError, ssl.SSLCertVerificationError("bad cert")
            ),
            "certificate_error",
        ),
        (
            _wrapped_transport_error(httpx.ConnectError, ssl.SSLError("handshake")),
            "tls_error",
        ),
        (
            _wrapped_transport_error(httpx.ConnectError, ssl.CertificateError("bad cert")),
            "certificate_error",
        ),
        (
            _wrapped_transport_error(httpx.ReadError, ssl.SSLError("pre-submit")),
            "tls_error",
        ),
    ],
)
def test_pre_submit_ssl_errors_remain_permanent(
    tmp_path: Path, error: BaseException, expected_code: str
) -> None:
    from ai_news_agent.delivery.whatsapp import WhatsAppChannel

    fake = FakeTwilio([error, accepted_message_response()])
    provider = saved_provider(tmp_path / "pre-ssl.db")
    channel = WhatsAppChannel(provider, transport=fake.transport())
    readiness = channel.readiness(make_config())
    assert isinstance(readiness, Ready)

    result = channel.send(sample_message(), readiness.destination)

    assert result.kind == "permanent"
    assert result.error_code == expected_code
    assert result.auth_rejected is False
    assert len(fake.requests) == 1
    text = result.redacted_error or ""
    assert "secret-exception-prose" not in text
