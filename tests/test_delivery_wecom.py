"""WeCom delivery channel tests (scheduled digest delivery T8b)."""

from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
import ssl
import threading
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx
import pytest
from cryptography.fernet import Fernet
from pydantic import SecretStr

from ai_news_agent import credential_health as health_module
from ai_news_agent.credentials import CredentialsProvider
from ai_news_agent.delivery.channel import (
    ChannelRegistry,
    DeliveryChannel,
    Destination,
    NotReady,
    Ready,
    SendResult,
    Unreadable,
    destination_identity,
)
from ai_news_agent.delivery.dispatch import send_test
from ai_news_agent.delivery.render import WeComMessage, sample_message
from ai_news_agent.delivery.wecom import (
    WeComChannel,
    wecom_destination_fingerprint,
)
from ai_news_agent.scheduling.models import (
    ChannelConfig,
    EmailSettings,
    WeComSettings,
)
from ai_news_agent.scheduling.store import ScheduleStore
from ai_news_agent.storage import DigestStore

_WEBHOOK_KEY = "test-webhook-key-0123456789abcdef"
_WEBHOOK_URL = (
    f"https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key={_WEBHOOK_KEY}"
)
_WEBHOOK_KEY_B = "second-webhook-key-abcdef0123456789"
_WEBHOOK_URL_B = (
    f"https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key={_WEBHOOK_KEY_B}"
)


def _init(db_path: Path) -> None:
    DigestStore(db_path).init_schema()


def _key() -> str:
    return Fernet.generate_key().decode()


def _provider(
    db_path: Path,
    env: dict[str, str] | None = None,
    *,
    key: str | None = None,
) -> CredentialsProvider:
    environ = dict(env or {})
    if key is not None:
        environ["AI_NEWS_AGENT_SECRET_KEY"] = key
    return CredentialsProvider(db_path, environ=environ)


def _wecom_config(**overrides: object) -> ChannelConfig:
    data: dict[str, object] = {
        "channel": "wecom",
        "enabled": False,
        "settings": WeComSettings(),
    }
    data.update(overrides)
    return ChannelConfig(**data)


def _db_rows(db_path: Path) -> list[tuple]:
    con = sqlite3.connect(db_path)
    try:
        return list(con.iterdump())
    finally:
        con.close()


class _FakeWeComServer:
    """Loopback HTTP server that records POST requests and scripts responses."""

    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self.status = 200
        self.reason: str | None = None
        self.headers: dict[str, str] = {"Content-Type": "application/json"}
        self.body = b'{"errcode":0,"errmsg":"ok"}'
        self.response_gate: threading.Event | None = None
        self.received = threading.Event()
        owner = self

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length)
                owner.requests.append(
                    {
                        "method": "POST",
                        "path": self.path,
                        "headers": dict(self.headers.items()),
                        "body": raw,
                    }
                )
                owner.received.set()
                if owner.response_gate is not None:
                    owner.response_gate.wait(timeout=5)
                try:
                    self.send_response(owner.status, owner.reason)
                    for name, value in owner.headers.items():
                        self.send_header(name, value)
                    self.send_header("Content-Length", str(len(owner.body)))
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.write(owner.body)
                    self.wfile.flush()
                except (
                    BrokenPipeError,
                    ConnectionResetError,
                    ConnectionAbortedError,
                    OSError,
                ):
                    pass

            def log_message(self, format: str, *args: Any) -> None:
                return

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._server.daemon_threads = True
        self._thread = threading.Thread(
            target=self._server.serve_forever, daemon=True
        )
        self._thread.start()

    @property
    def base_url(self) -> str:
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}"

    def close(self) -> None:
        if self.response_gate is not None:
            self.response_gate.set()
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2)

    def __enter__(self) -> "_FakeWeComServer":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


class _LoopbackForwardTransport(httpx.BaseTransport):
    """Forward an already-validated WeCom request to a loopback fake server."""

    def __init__(self, base_url: str) -> None:
        self._base_url = base_url.rstrip("/")
        self._inner = httpx.HTTPTransport()
        self.outer_urls: list[str] = []
        self.requests: list[httpx.Request] = []

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        self.outer_urls.append(str(request.url))
        self.requests.append(request)
        body = request.read()
        extensions: dict[str, Any] = {}
        if "timeout" in request.extensions:
            extensions["timeout"] = request.extensions["timeout"]
        forwarded = httpx.Request(
            method=request.method,
            url=self._base_url + request.url.raw_path.decode("ascii"),
            headers={
                "Content-Type": request.headers.get(
                    "content-type", "application/json"
                )
            },
            content=body,
            extensions=extensions,
        )
        return self._inner.handle_request(forwarded)

    def close(self) -> None:
        self._inner.close()


def _ready_destination(
    channel: WeComChannel,
) -> Destination:
    readiness = channel.readiness(_wecom_config())
    assert isinstance(readiness, Ready)
    return readiness.destination


def _mock_channel(
    tmp_path: Path,
    handler: Any,
    *,
    url: str = _WEBHOOK_URL,
    database: str = "mock.db",
) -> tuple[WeComChannel, Destination]:
    db = tmp_path / database
    _init(db)
    provider = _provider(db, {"WECOM_WEBHOOK_URL": url})
    channel = WeComChannel(provider, transport=httpx.MockTransport(handler))
    return channel, _ready_destination(channel)


# --- pair 1: readiness URL validation, credential resolution, stored identity ---


def test_wecom_fingerprint_helper_is_stable_domain_separated_and_validated() -> None:
    first = wecom_destination_fingerprint(_WEBHOOK_URL)
    assert len(first) == 64
    assert all(char in "0123456789abcdef" for char in first)
    assert not first.startswith("v")
    assert first == wecom_destination_fingerprint(_WEBHOOK_URL)
    assert first != hashlib.sha256(_WEBHOOK_URL.encode()).hexdigest()
    assert first != hashlib.sha256(_WEBHOOK_KEY.encode()).hexdigest()
    assert _WEBHOOK_KEY not in first

    # Scheme and host are case-insensitive and default :443 is canonicalized.
    assert (
        wecom_destination_fingerprint(
            f"HTTPS://QYAPI.WEIXIN.QQ.COM:443/cgi-bin/webhook/send?key={_WEBHOOK_KEY}"
        )
        == first
    )
    assert (
        wecom_destination_fingerprint(
            f"https://QyApi.Weixin.Qq.Com/cgi-bin/webhook/send?key={_WEBHOOK_KEY}"
        )
        == first
    )
    # The key token itself is case-sensitive.
    assert (
        wecom_destination_fingerprint(
            f"https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key={_WEBHOOK_KEY.upper()}"
        )
        != first
    )
    assert wecom_destination_fingerprint(_WEBHOOK_URL_B) != first

    with pytest.raises(ValueError) as excinfo:
        wecom_destination_fingerprint(
            f"http://qyapi.weixin.qq.com/cgi-bin/webhook/send?key={_WEBHOOK_KEY}"
        )
    assert _WEBHOOK_KEY not in str(excinfo.value)
    assert "http://" not in str(excinfo.value)


@pytest.mark.parametrize(
    "url",
    [
        _WEBHOOK_URL,
        f"HTTPS://QYAPI.WEIXIN.QQ.COM/cgi-bin/webhook/send?key={_WEBHOOK_KEY}",
        f"https://qyapi.weixin.qq.com:443/cgi-bin/webhook/send?key={_WEBHOOK_KEY}",
        "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=AB-_.~09",
    ],
)
def test_readiness_accepts_strict_wecom_https_urls(
    tmp_path: Path, url: str
) -> None:
    db = tmp_path / "ready.db"
    _init(db)
    provider = _provider(db, {"WECOM_WEBHOOK_URL": url})
    channel = WeComChannel(provider)

    readiness = channel.readiness(_wecom_config())

    assert isinstance(readiness, Ready)
    assert readiness.destination.fingerprint == wecom_destination_fingerprint(url)
    assert len(readiness.destination.fingerprint) == 64
    assert readiness.destination.credential_version == "env"


@pytest.mark.parametrize(
    "url",
    [
        "",
        "   ",
        f"http://qyapi.weixin.qq.com/cgi-bin/webhook/send?key={_WEBHOOK_KEY}",
        f"ftp://qyapi.weixin.qq.com/cgi-bin/webhook/send?key={_WEBHOOK_KEY}",
        f"https://qyapi.weixin.qq.com.evil.example/cgi-bin/webhook/send?key={_WEBHOOK_KEY}",
        f"https://evil.qyapi.weixin.qq.com/cgi-bin/webhook/send?key={_WEBHOOK_KEY}",
        f"https://qyapi.weixin.qq.com./cgi-bin/webhook/send?key={_WEBHOOK_KEY}",
        f"https://qyapi.weixin.qq.co/cgi-bin/webhook/send?key={_WEBHOOK_KEY}",
        f"https://qyapi.weixin.qq.com:8443/cgi-bin/webhook/send?key={_WEBHOOK_KEY}",
        f"https://qyapi.weixin.qq.com:80/cgi-bin/webhook/send?key={_WEBHOOK_KEY}",
        f"https://qyapi.weixin.qq.com:0443/cgi-bin/webhook/send?key={_WEBHOOK_KEY}",
        f"https://user:pass@qyapi.weixin.qq.com/cgi-bin/webhook/send?key={_WEBHOOK_KEY}",
        f"https://user@qyapi.weixin.qq.com/cgi-bin/webhook/send?key={_WEBHOOK_KEY}",
        f"https://qyapi.weixin.qq.com@evil.example/cgi-bin/webhook/send?key={_WEBHOOK_KEY}",
        f"https://qyapi.weixin.qq.com/cgi-bin/webhook/send/?key={_WEBHOOK_KEY}",
        f"https://qyapi.weixin.qq.com/cgi-bin/webhook/sendx?key={_WEBHOOK_KEY}",
        f"https://qyapi.weixin.qq.com/CGI-BIN/WEBHOOK/SEND?key={_WEBHOOK_KEY}",
        f"https://qyapi.weixin.qq.com/cgi-bin/webhook/send?KEY={_WEBHOOK_KEY}",
        "https://qyapi.weixin.qq.com/cgi-bin/webhook/send",
        "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=",
        f"https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key={_WEBHOOK_KEY}&key=other",
        f"https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key={_WEBHOOK_KEY}&foo=bar",
        f"https://qyapi.weixin.qq.com/cgi-bin/webhook/send?foo=bar&key={_WEBHOOK_KEY}",
        f"https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key={_WEBHOOK_KEY}#frag",
        "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=abc%2Fdef",
        "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=abc%20def",
        "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=abc+def",
        "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=abc/def",
        "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=abc?def",
        "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=abc&def",
        "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=密钥",
        f" {_WEBHOOK_URL}",
        f"{_WEBHOOK_URL} ",
        f"{_WEBHOOK_URL}\n",
        f"{_WEBHOOK_URL}\x00",
        "https:/qyapi.weixin.qq.com/cgi-bin/webhook/send?key=abc",
        "https:///qyapi.weixin.qq.com/cgi-bin/webhook/send?key=abc",
        "https://qyapi.weixin.qq.com\\@evil.example/cgi-bin/webhook/send?key=abc",
    ],
)
def test_readiness_rejects_non_wecom_or_malformed_urls(
    tmp_path: Path, url: str
) -> None:
    db = tmp_path / "invalid.db"
    _init(db)
    provider = _provider(db, {"WECOM_WEBHOOK_URL": url})
    channel = WeComChannel(provider)

    readiness = channel.readiness(_wecom_config())

    assert isinstance(readiness, NotReady)
    assert readiness.reason
    assert _WEBHOOK_KEY not in readiness.reason
    assert "qyapi" not in readiness.reason


def test_readiness_resolves_once_and_returns_secret_free_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = tmp_path / "once.db"
    _init(db)
    key = _key()
    provider = _provider(db, {"WECOM_WEBHOOK_URL": _WEBHOOK_URL}, key=key)
    real_resolve = provider.resolve
    calls: list[str] = []

    def counting_resolve(name: str):
        calls.append(name)
        return real_resolve(name)

    monkeypatch.setattr(provider, "resolve", counting_resolve)
    channel = WeComChannel(provider)

    readiness = channel.readiness(_wecom_config())

    assert isinstance(readiness, Ready)
    assert calls == ["WECOM_WEBHOOK_URL"]
    destination = readiness.destination
    assert destination.credential_version == "env"
    assert destination.credential_version == health_module.health_version_for_source(
        provider, "wecom"
    )
    assert destination.fingerprint == wecom_destination_fingerprint(_WEBHOOK_URL)

    assert set(destination.routing) == {"webhook"}
    webhook = destination.routing["webhook"]
    assert isinstance(webhook, SecretStr)
    assert _WEBHOOK_KEY not in repr(destination)
    assert _WEBHOOK_KEY not in str(destination)
    assert _WEBHOOK_KEY not in repr(destination.routing)
    assert _WEBHOOK_KEY not in str(destination.routing)
    with pytest.raises(TypeError):
        destination.routing["webhook"] = SecretStr("changed")  # type: ignore[index]

    # Saved credentials use the same version as health without a second lookup.
    saved = _provider(db, {}, key=key)
    saved.save("WECOM_WEBHOOK_URL", _WEBHOOK_URL)
    saved_calls: list[str] = []
    real_saved_resolve = saved.resolve

    def saved_counting_resolve(name: str):
        saved_calls.append(name)
        return real_saved_resolve(name)

    monkeypatch.setattr(saved, "resolve", saved_counting_resolve)
    saved_readiness = WeComChannel(saved).readiness(_wecom_config())
    assert isinstance(saved_readiness, Ready)
    assert saved_calls == ["WECOM_WEBHOOK_URL"]
    assert saved_readiness.destination.credential_version == (
        health_module.health_version_for_source(saved, "wecom")
    )
    assert saved_readiness.destination.credential_version not in ("env", "unset")
    assert saved_readiness.destination.fingerprint == wecom_destination_fingerprint(
        _WEBHOOK_URL
    )


def test_readiness_reports_not_ready_unreadable_and_wrong_channel_without_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = tmp_path / "states.db"
    _init(db)
    key = _key()
    writer = _provider(db, {}, key=key)
    writer.save("WECOM_WEBHOOK_URL", _WEBHOOK_URL)
    before_rows = _db_rows(db)

    unreadable = _provider(
        db, {"WECOM_WEBHOOK_URL": _WEBHOOK_URL}, key=_key()
    )
    assert isinstance(
        WeComChannel(unreadable).readiness(_wecom_config()), Unreadable
    )

    unset_db = tmp_path / "unset.db"
    _init(unset_db)
    unset = _provider(unset_db)
    assert isinstance(WeComChannel(unset).readiness(_wecom_config()), NotReady)

    # Disabled and unconfirmed configurations are still ready for send_test.
    ready = WeComChannel(writer).readiness(
        _wecom_config(enabled=False, confirmed_at=None, destination_fingerprint=None)
    )
    assert isinstance(ready, Ready)
    ready_enabled = WeComChannel(writer).readiness(
        _wecom_config(
            enabled=True,
            destination_fingerprint=ready.destination.fingerprint,
            confirmed_at=datetime(2026, 12, 26, 8, 0, tzinfo=UTC),
        )
    )
    assert isinstance(ready_enabled, Ready)
    assert ready_enabled.destination.fingerprint == ready.destination.fingerprint

    # A foreign channel config is refused before any credential lookup.
    conflicting = _provider(tmp_path / "conflict.db", {"WECOM_WEBHOOK_URL": "secret"})
    _init(tmp_path / "conflict.db")
    calls: list[str] = []
    monkeypatch.setattr(
        conflicting, "resolve", lambda name: calls.append(name)
    )
    email_config = ChannelConfig(
        channel="email",
        enabled=True,
        settings=EmailSettings(
            host="smtp.example.com",
            port=587,
            tls_mode="starttls",
            username="news",
            sender="news@example.com",
            recipient="owner@example.com",
        ),
    )
    foreign = WeComChannel(conflicting).readiness(email_config)
    assert isinstance(foreign, NotReady)
    assert calls == []
    invalid_db = tmp_path / "invalid-config.db"
    _init(invalid_db)
    invalid = _provider(invalid_db, {"WECOM_WEBHOOK_URL": "https://evil.example/hook"})
    assert isinstance(
        WeComChannel(invalid).readiness(
            _wecom_config(
                confirmed_at=datetime(2026, 12, 26, 8, 0, tzinfo=UTC),
                destination_fingerprint="fp",
            )
        ),
        NotReady,
    )

    assert _db_rows(db) == before_rows


def test_channel_registers_as_wecom_and_satisfies_protocol(tmp_path: Path) -> None:
    db = tmp_path / "registry.db"
    _init(db)
    provider = _provider(db, {"WECOM_WEBHOOK_URL": _WEBHOOK_URL})
    channel = WeComChannel(provider)

    assert channel.channel == "wecom"
    assert isinstance(channel, DeliveryChannel)
    registry = ChannelRegistry({"wecom": channel})
    assert registry.get("wecom") is channel
    assert registry.names() == ("wecom",)
    assert list(registry) == ["wecom"]


def test_stored_destination_fingerprint_tracks_webhook_changes_and_same_url_resave(
    tmp_path: Path,
) -> None:
    db = tmp_path / "stored-identity.db"
    _init(db)
    key = _key()
    provider = _provider(db, {}, key=key)
    provider.save("WECOM_WEBHOOK_URL", _WEBHOOK_URL)
    channel = WeComChannel(provider)
    store = ScheduleStore(db)
    confirmed = datetime(2026, 12, 26, 8, 0, tzinfo=UTC)

    first_ready = channel.readiness(_wecom_config())
    assert isinstance(first_ready, Ready)
    fp_a = first_ready.destination.fingerprint
    version_a1 = first_ready.destination.credential_version
    assert ":" not in fp_a
    store.save_channel(
        _wecom_config(
            enabled=True,
            destination_fingerprint=fp_a,
            confirmed_at=confirmed,
        )
    )
    stored_a = store.get_channel("wecom")
    assert stored_a is not None
    assert stored_a.destination_fingerprint == fp_a
    assert stored_a.confirmed_at == confirmed

    # Saving the same URL again keeps the stored fingerprint and confirmation.
    provider.save("WECOM_WEBHOOK_URL", _WEBHOOK_URL)
    fresh_a = channel.readiness(_wecom_config())
    assert isinstance(fresh_a, Ready)
    assert fresh_a.destination.fingerprint == fp_a
    assert fresh_a.destination.credential_version != version_a1
    store.save_channel(
        _wecom_config(
            enabled=True,
            destination_fingerprint=fresh_a.destination.fingerprint,
        )
    )
    resaved_a = store.get_channel("wecom")
    assert resaved_a is not None
    assert resaved_a.destination_fingerprint == fp_a
    assert resaved_a.confirmed_at == confirmed

    # A changed webhook produces a new versioned fingerprint and clears confirmation.
    provider.save("WECOM_WEBHOOK_URL", _WEBHOOK_URL_B)
    fp_b = channel.readiness(_wecom_config()).destination.fingerprint
    assert fp_b != fp_a
    stored_b = store.get_channel("wecom")
    assert stored_b is not None
    assert stored_b.destination_fingerprint != fp_a
    assert destination_identity(stored_b.destination_fingerprint) == fp_b
    assert stored_b.destination_fingerprint.startswith("v1:")
    assert stored_b.confirmed_at is None

    # Returning to the old webhook is a fresh version, never the old unversioned id.
    provider.save("WECOM_WEBHOOK_URL", _WEBHOOK_URL)
    back_a = channel.readiness(_wecom_config())
    assert isinstance(back_a, Ready)
    assert back_a.destination.fingerprint == fp_a
    stored_back = store.get_channel("wecom")
    assert stored_back is not None
    assert stored_back.destination_fingerprint != stored_b.destination_fingerprint
    assert stored_back.destination_fingerprint != fp_a
    assert destination_identity(stored_back.destination_fingerprint) == fp_a
    assert stored_back.destination_fingerprint.startswith("v2:")
    assert stored_back.confirmed_at is None

    # Confirming the versioned destination, then re-saving the same URL,
    # keeps the stored fingerprint and its confirmation.
    store.save_channel(
        _wecom_config(
            enabled=True,
            destination_fingerprint=back_a.destination.fingerprint,
            confirmed_at=confirmed,
        )
    )
    confirmed_back = store.get_channel("wecom")
    assert confirmed_back is not None
    assert confirmed_back.destination_fingerprint == stored_back.destination_fingerprint
    assert confirmed_back.confirmed_at == confirmed
    provider.save("WECOM_WEBHOOK_URL", _WEBHOOK_URL)
    again_a = channel.readiness(_wecom_config())
    assert isinstance(again_a, Ready)
    store.save_channel(
        _wecom_config(
            enabled=True,
            destination_fingerprint=again_a.destination.fingerprint,
        )
    )
    kept = store.get_channel("wecom")
    assert kept is not None
    assert kept.destination_fingerprint == stored_back.destination_fingerprint
    assert kept.confirmed_at == confirmed

    dumped = "\n".join(_db_rows(db))
    assert _WEBHOOK_KEY not in dumped
    assert _WEBHOOK_KEY_B not in dumped


# --- pair 2: immutable-snapshot POST, body acceptance, request-log safety ---


def test_send_posts_markdown_once_to_fake_wecom_server_and_accepts(
    tmp_path: Path,
) -> None:
    db = tmp_path / "fake-accept.db"
    _init(db)
    provider = _provider(db, {"WECOM_WEBHOOK_URL": _WEBHOOK_URL})
    message = WeComMessage(markdown="## AI News Digest\n\n**#1 Story**\n")
    with _FakeWeComServer() as server:
        transport = _LoopbackForwardTransport(server.base_url)
        channel = WeComChannel(provider, transport=transport, timeout=2.0)
        destination = _ready_destination(channel)
        result = channel.send(message, destination)

    assert result == SendResult.accepted(None)
    assert result.kind == "accepted"
    assert result.message_id is None
    assert result.retry_after is None
    assert result.error_code is None
    assert result.error_summary is None
    assert result.auth_rejected is False

    assert len(server.requests) == 1
    received = server.requests[0]
    assert received["method"] == "POST"
    assert received["path"] == f"/cgi-bin/webhook/send?key={_WEBHOOK_KEY}"
    content_type = {
        key.lower(): value for key, value in received["headers"].items()
    }["content-type"]
    assert content_type.lower().startswith("application/json")
    assert json.loads(received["body"].decode("utf-8")) == {
        "msgtype": "markdown",
        "markdown": {"content": message.markdown},
    }
    assert transport.outer_urls == [_WEBHOOK_URL]
    assert len(transport.requests) == 1


@pytest.mark.parametrize("status", [200, 201, 202, 299])
def test_accepted_requires_2xx_and_strict_zero_errcode(
    tmp_path: Path, status: int
) -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(status, json={"errcode": 0, "errmsg": "ok"})

    channel, destination = _mock_channel(tmp_path, handler)
    result = channel.send(WeComMessage(markdown="## hi"), destination)

    assert result == SendResult.accepted(None)
    assert len(seen) == 1


def test_send_uses_readiness_snapshot_without_resolving_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = tmp_path / "snapshot.db"
    _init(db)
    key = _key()
    provider = _provider(db, {"WECOM_WEBHOOK_URL": _WEBHOOK_URL}, key=key)
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"errcode": 0})

    channel = WeComChannel(provider, transport=httpx.MockTransport(handler))
    destination = _ready_destination(channel)
    provider.save("WECOM_WEBHOOK_URL", _WEBHOOK_URL_B)

    def must_not_resolve(name: str) -> None:
        raise AssertionError("send must not resolve credentials")

    monkeypatch.setattr(provider, "resolve", must_not_resolve)
    result = channel.send(WeComMessage(markdown="## snapshot"), destination)

    assert result == SendResult.accepted(None)
    assert len(seen) == 1
    assert str(seen[0].url) == _WEBHOOK_URL
    assert seen[0].method == "POST"
    assert json.loads(seen[0].content.decode("utf-8")) == {
        "msgtype": "markdown",
        "markdown": {"content": "## snapshot"},
    }


def test_send_rejects_malformed_or_foreign_snapshots_without_io(
    tmp_path: Path,
) -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json={"errcode": 0})

    channel, destination = _mock_channel(tmp_path, handler)
    message = WeComMessage(markdown="## hi")
    base = destination.fingerprint
    bad_destinations: list[object] = [
        None,
        {"webhook": _WEBHOOK_URL},
        Destination(
            fingerprint=base,
            credential_version="env",
            routing={"to": "someone"},
        ),
        Destination(
            fingerprint=base,
            credential_version="env",
            routing={"webhook": _WEBHOOK_URL},
        ),
        Destination(
            fingerprint=base,
            credential_version="env",
            routing={
                "webhook": SecretStr(_WEBHOOK_URL),
                "extra": "value",
            },
        ),
        Destination(
            fingerprint=wecom_destination_fingerprint(_WEBHOOK_URL_B),
            credential_version="env",
            routing={"webhook": SecretStr(_WEBHOOK_URL)},
        ),
        Destination(
            fingerprint=f"v1:{base}",
            credential_version="env",
            routing={"webhook": SecretStr(_WEBHOOK_URL)},
        ),
        Destination(
            fingerprint=base,
            credential_version="env",
            routing={
                "webhook": SecretStr(
                    "http://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=abc"
                )
            },
        ),
    ]
    for bad in bad_destinations:
        result = channel.send(message, bad)  # type: ignore[arg-type]
        assert result.kind == "permanent"
        assert result.error_code == "invalid_request"
        assert result.auth_rejected is False
        assert _WEBHOOK_KEY not in repr(result)
        assert _WEBHOOK_KEY not in (result.error_summary or "")
        assert _WEBHOOK_KEY not in (result.redacted_error or "")

    bad_messages: list[object] = [
        None,
        object(),
        "## hi",
        {"markdown": "## hi"},
        WeComMessage(markdown=123),  # type: ignore[arg-type]
    ]
    for bad_message in bad_messages:
        result = channel.send(bad_message, destination)  # type: ignore[arg-type]
        assert result.kind == "permanent"
        assert result.error_code == "invalid_request"
        assert result.auth_rejected is False

    assert calls == []


def test_transport_logs_are_dropped_during_send_and_restored_after(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    suppressed = (
        "httpx",
        "httpcore",
        "httpcore.connection",
        "httpcore.http11",
        "httpcore.http2",
    )
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        for name in suppressed:
            logger = logging.getLogger(name)
            logger.info("sentinel-url %s", str(request.url))
            logger.debug("sentinel-header key=%s", _WEBHOOK_KEY)
        logging.getLogger("test.unrelated").warning("unrelated-marker")
        return httpx.Response(200, json={"errcode": 0})

    channel, destination = _mock_channel(tmp_path, handler)
    first = channel.send(WeComMessage(markdown="## one"), destination)
    filter_count = len(logging.getLogger("httpx").filters)
    second = channel.send(WeComMessage(markdown="## two"), destination)

    assert first == SendResult.accepted(None)
    assert second == SendResult.accepted(None)
    assert calls == 2
    assert len(logging.getLogger("httpx").filters) == filter_count

    assert "sentinel-url" not in caplog.text
    assert "sentinel-header" not in caplog.text
    assert _WEBHOOK_KEY not in caplog.text
    for record in caplog.records:
        assert record.name not in suppressed
        assert not record.name.startswith(("httpx.", "httpcore."))
        assert _WEBHOOK_KEY not in record.getMessage()
        assert _WEBHOOK_KEY not in repr(record.args)
        assert _WEBHOOK_KEY not in str(record.msg)
    assert "unrelated-marker" in caplog.text
    assert sum("unrelated-marker" in record.getMessage() for record in caplog.records) == 2

    caplog.clear()
    logging.getLogger("httpx").warning("after-send-httpx-marker")
    logging.getLogger("httpcore.connection").warning("after-send-httpcore-marker")
    assert "after-send-httpx-marker" in caplog.text
    assert "after-send-httpcore-marker" in caplog.text


def test_real_httpx_request_log_never_contains_webhook_key(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    db = tmp_path / "real-log.db"
    _init(db)
    provider = _provider(db, {"WECOM_WEBHOOK_URL": _WEBHOOK_URL})
    with _FakeWeComServer() as server:
        transport = _LoopbackForwardTransport(server.base_url)
        channel = WeComChannel(provider, transport=transport, timeout=2.0)
        destination = _ready_destination(channel)
        result = channel.send(WeComMessage(markdown="## hi"), destination)

    assert result == SendResult.accepted(None)
    assert len(server.requests) == 1
    assert _WEBHOOK_KEY not in caplog.text
    for record in caplog.records:
        assert _WEBHOOK_KEY not in record.getMessage()
        assert _WEBHOOK_KEY not in repr(record.args)
        assert _WEBHOOK_KEY not in str(record.msg)


@pytest.mark.parametrize("timeout", [0, 0.0, -1, -0.5, float("inf"), float("nan"), True])
def test_channel_rejects_invalid_timeout(tmp_path: Path, timeout: object) -> None:
    db = tmp_path / "timeout.db"
    _init(db)
    provider = _provider(db, {"WECOM_WEBHOOK_URL": _WEBHOOK_URL})
    with pytest.raises(ValueError):
        WeComChannel(provider, timeout=timeout)  # type: ignore[arg-type]


# --- pair 3: definite temporary responses and Retry-After parsing ---


@pytest.mark.parametrize(
    ("errcode", "expected_code"),
    [
        (-1, "temporary_failure"),
        (45009, "rate_limited"),
        (45033, "rate_limited"),
    ],
)
def test_explicit_temporary_errcodes_are_retryable(
    tmp_path: Path, errcode: int, expected_code: str
) -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(
            200,
            json={"errcode": errcode, "errmsg": f"echo {_WEBHOOK_URL}"},
        )

    channel, destination = _mock_channel(
        tmp_path, handler, database=f"temp-{errcode}.db"
    )
    result = channel.send(WeComMessage(markdown="## hi"), destination)

    assert result.kind == "retryable"
    assert result.error_code == expected_code
    assert result.auth_rejected is False
    assert result.message_id is None
    assert result.retry_after is None
    assert result.error_summary
    assert _WEBHOOK_KEY not in (result.error_summary or "")
    assert _WEBHOOK_KEY not in repr(result)
    assert "errmsg" not in (result.error_summary or "")
    assert len(calls) == 1


@pytest.mark.parametrize(
    ("status", "errcode", "expected_code"),
    [
        (500, -1, "temporary_failure"),
        (502, 45009, "rate_limited"),
        (503, 45033, "rate_limited"),
        (504, -1, "temporary_failure"),
    ],
)
def test_5xx_with_explicit_temporary_errcode_is_retryable(
    tmp_path: Path, status: int, errcode: int, expected_code: str
) -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(status, json={"errcode": errcode})

    channel, destination = _mock_channel(
        tmp_path, handler, database=f"temp5xx-{status}-{errcode}.db"
    )
    result = channel.send(WeComMessage(markdown="## hi"), destination)

    assert result.kind == "retryable"
    assert result.error_code == expected_code
    assert len(calls) == 1


def test_http_429_without_provider_errcode_is_retryable_via_fake_server(
    tmp_path: Path,
) -> None:
    db = tmp_path / "fake-429.db"
    _init(db)
    provider = _provider(db, {"WECOM_WEBHOOK_URL": _WEBHOOK_URL})
    with _FakeWeComServer() as server:
        server.status = 429
        server.headers = {
            "Content-Type": "application/json",
            "Retry-After": "2",
        }
        server.body = b"rate limited"
        transport = _LoopbackForwardTransport(server.base_url)
        channel = WeComChannel(provider, transport=transport, timeout=2.0)
        destination = _ready_destination(channel)
        result = channel.send(WeComMessage(markdown="## hi"), destination)

    assert result.kind == "retryable"
    assert result.error_code == "rate_limited"
    assert result.retry_after == timedelta(seconds=2)
    assert result.auth_rejected is False
    assert len(server.requests) == 1
    assert server.requests[0]["path"] == (
        f"/cgi-bin/webhook/send?key={_WEBHOOK_KEY}"
    )
    assert _WEBHOOK_KEY not in repr(result)


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        ("0", timedelta(0)),
        ("5", timedelta(seconds=5)),
        (" 120 ", timedelta(seconds=120)),
        ("999999999999999999999999999999", timedelta.max),
        ("9" * 5000, timedelta.max),
    ],
    ids=["zero", "five", "padded", "huge-int", "thousands-digits"],
)
def test_retry_after_delta_seconds_is_parsed_and_clamped(
    tmp_path: Path, header: str, expected: timedelta
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"Retry-After": header},
            json={"errcode": 45009},
        )

    channel, destination = _mock_channel(tmp_path, handler)
    result = channel.send(WeComMessage(markdown="## hi"), destination)

    assert result.kind == "retryable"
    assert result.error_code == "rate_limited"
    assert result.retry_after == expected


@pytest.mark.parametrize(
    "header",
    [
        "",
        "   ",
        "soon",
        "-1",
        "1.5",
        "+5",
        "1abc",
        "5, 10",
        "Mon, 99 Foo 9999 00:00:00 GMT",
        _WEBHOOK_KEY,
    ],
)
def test_malformed_retry_after_is_ignored(tmp_path: Path, header: str) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            429, headers={"Retry-After": header}, content=b"slow down"
        )

    channel, destination = _mock_channel(tmp_path, handler)
    result = channel.send(WeComMessage(markdown="## hi"), destination)

    assert result.kind == "retryable"
    assert result.error_code == "rate_limited"
    assert result.retry_after is None
    assert _WEBHOOK_KEY not in repr(result)


def test_retry_after_http_date_past_clamps_to_zero_and_future_parses(
    tmp_path: Path,
) -> None:
    past = format_datetime(datetime(2020, 1, 1, tzinfo=UTC), usegmt=True)
    future = format_datetime(
        datetime.now(UTC) + timedelta(seconds=120), usegmt=True
    )

    def past_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, headers={"Retry-After": past})

    past_channel, past_destination = _mock_channel(
        tmp_path, past_handler, database="past.db"
    )
    past_result = past_channel.send(
        WeComMessage(markdown="## hi"), past_destination
    )
    assert past_result.kind == "retryable"
    assert past_result.error_code == "rate_limited"
    assert past_result.retry_after == timedelta(0)

    def future_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"Retry-After": future},
            json={"errcode": 45009},
        )

    future_channel, future_destination = _mock_channel(
        tmp_path, future_handler, database="future.db"
    )
    future_result = future_channel.send(
        WeComMessage(markdown="## hi"), future_destination
    )
    assert future_result.kind == "retryable"
    assert future_result.retry_after is not None
    assert timedelta(seconds=60) <= future_result.retry_after <= timedelta(
        seconds=130
    )


def test_retry_after_is_ignored_for_accepted_result(
    tmp_path: Path,
) -> None:
    def accepted_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, headers={"Retry-After": "5"}, json={"errcode": 0}
        )

    accepted_channel, accepted_destination = _mock_channel(
        tmp_path, accepted_handler, database="ra-accepted.db"
    )
    accepted = accepted_channel.send(
        WeComMessage(markdown="## hi"), accepted_destination
    )
    assert accepted == SendResult.accepted(None)


# --- pair 4: permanent/auth vs payload, policy, 4xx, and redirect perms ---


def test_invalid_webhook_errcode_is_permanent_auth_rejected_via_fake_server(
    tmp_path: Path,
) -> None:
    db = tmp_path / "fake-93000.db"
    _init(db)
    provider = _provider(db, {"WECOM_WEBHOOK_URL": _WEBHOOK_URL})
    with _FakeWeComServer() as server:
        server.headers = {
            "Content-Type": "application/json",
            "Retry-After": "5",
        }
        server.body = json.dumps(
            {"errcode": 93000, "errmsg": f"invalid webhook {_WEBHOOK_URL}"}
        ).encode("utf-8")
        transport = _LoopbackForwardTransport(server.base_url)
        channel = WeComChannel(provider, transport=transport, timeout=2.0)
        destination = _ready_destination(channel)
        result = channel.send(WeComMessage(markdown="## hi"), destination)

    assert result.kind == "permanent"
    assert result.error_code == "webhook_rejected"
    assert result.auth_rejected is True
    assert result.retry_after is None
    assert len(server.requests) == 1
    assert _WEBHOOK_KEY not in repr(result)
    assert _WEBHOOK_KEY not in (result.error_summary or "")
    assert _WEBHOOK_KEY not in (result.redacted_error or "")


def test_invalid_secret_errcode_is_permanent_auth_rejected(tmp_path: Path) -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(
            200,
            headers={"Retry-After": "5"},
            json={"errcode": 40001, "errmsg": f"bad secret {_WEBHOOK_URL}"},
        )

    channel, destination = _mock_channel(tmp_path, handler)
    result = channel.send(WeComMessage(markdown="## hi"), destination)

    assert result.kind == "permanent"
    assert result.error_code == "auth_rejected"
    assert result.auth_rejected is True
    assert result.retry_after is None
    assert len(calls) == 1
    assert _WEBHOOK_KEY not in repr(result)
    assert _WEBHOOK_KEY not in (result.error_summary or "")


def test_http_401_without_provider_errcode_is_permanent_auth_rejected_via_fake_server(
    tmp_path: Path,
) -> None:
    db = tmp_path / "fake-401.db"
    _init(db)
    provider = _provider(db, {"WECOM_WEBHOOK_URL": _WEBHOOK_URL})
    with _FakeWeComServer() as server:
        server.status = 401
        server.headers = {
            "Content-Type": "text/plain",
            "Retry-After": "5",
            "X-Echo": _WEBHOOK_URL,
        }
        server.body = f"unauthorized for {_WEBHOOK_URL}".encode("utf-8")
        transport = _LoopbackForwardTransport(server.base_url)
        channel = WeComChannel(provider, transport=transport, timeout=2.0)
        destination = _ready_destination(channel)
        result = channel.send(WeComMessage(markdown="## hi"), destination)

    assert result.kind == "permanent"
    assert result.error_code == "auth_rejected"
    assert result.auth_rejected is True
    assert result.retry_after is None
    assert len(server.requests) == 1
    assert _WEBHOOK_KEY not in repr(result)
    assert _WEBHOOK_KEY not in (result.error_summary or "")
    assert _WEBHOOK_KEY not in (result.redacted_error or "")


@pytest.mark.parametrize(
    ("errcode", "expected_code"),
    [
        (93004, "webhook_rejected"),
        (93001, "provider_rejected"),
        (40013, "provider_rejected"),
        (40008, "message_rejected"),
        (40058, "message_rejected"),
        (45002, "message_rejected"),
        (12345, "provider_rejected"),
        (-2, "provider_rejected"),
    ],
)
def test_policy_payload_and_unknown_errcodes_are_permanent_without_auth_flag(
    tmp_path: Path, errcode: int, expected_code: str
) -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(
            200, json={"errcode": errcode, "errmsg": f"echo {_WEBHOOK_URL}"}
        )

    channel, destination = _mock_channel(
        tmp_path, handler, database=f"perm-{errcode}.db"
    )
    result = channel.send(WeComMessage(markdown="## hi"), destination)

    assert result.kind == "permanent"
    assert result.error_code == expected_code
    assert result.auth_rejected is False
    assert result.retry_after is None
    assert result.message_id is None
    assert len(calls) == 1
    assert _WEBHOOK_KEY not in repr(result)
    assert _WEBHOOK_KEY not in (result.error_summary or "")


@pytest.mark.parametrize(
    ("status", "errcode", "expected_code", "auth_rejected"),
    [
        (400, 40058, "message_rejected", False),
        (401, 93004, "webhook_rejected", False),
        (500, 93000, "webhook_rejected", True),
        (503, 99999, "provider_rejected", False),
    ],
)
def test_explicit_nonzero_errcode_takes_precedence_over_http_status(
    tmp_path: Path,
    status: int,
    errcode: int,
    expected_code: str,
    auth_rejected: bool,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, json={"errcode": errcode})

    channel, destination = _mock_channel(
        tmp_path, handler, database=f"prec-{status}-{errcode}.db"
    )
    result = channel.send(WeComMessage(markdown="## hi"), destination)

    assert result.kind == "permanent"
    assert result.error_code == expected_code
    assert result.auth_rejected is auth_rejected
    assert result.retry_after is None


@pytest.mark.parametrize(
    ("status", "expected_code"),
    [
        (400, "invalid_request"),
        (403, "provider_rejected"),
        (404, "provider_rejected"),
        (405, "provider_rejected"),
        (410, "provider_rejected"),
        (418, "provider_rejected"),
        (499, "provider_rejected"),
    ],
)
def test_definite_4xx_without_provider_errcode_is_permanent_without_auth_flag(
    tmp_path: Path, status: int, expected_code: str
) -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(
            status,
            headers={"Retry-After": "5", "X-Echo": _WEBHOOK_URL},
            content=f"rejected {_WEBHOOK_URL}".encode("utf-8"),
        )

    channel, destination = _mock_channel(
        tmp_path, handler, database=f"4xx-{status}.db"
    )
    result = channel.send(WeComMessage(markdown="## hi"), destination)

    assert result.kind == "permanent"
    assert result.error_code == expected_code
    assert result.auth_rejected is False
    assert result.retry_after is None
    assert len(calls) == 1
    assert _WEBHOOK_KEY not in repr(result)
    assert _WEBHOOK_KEY not in (result.error_summary or "")


@pytest.mark.parametrize("status", [300, 301, 302, 303, 307, 308])
def test_redirects_are_permanent_and_never_followed(
    tmp_path: Path, status: int
) -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(
            status,
            headers={
                "Location": f"https://evil.example/next?key={_WEBHOOK_KEY}"
            },
            content=f"moved {_WEBHOOK_URL}".encode("utf-8"),
        )

    channel, destination = _mock_channel(
        tmp_path, handler, database=f"redirect-{status}.db"
    )
    result = channel.send(WeComMessage(markdown="## hi"), destination)

    assert result.kind == "permanent"
    assert result.error_code == "provider_rejected"
    assert result.auth_rejected is False
    assert result.retry_after is None
    assert len(calls) == 1
    assert _WEBHOOK_KEY not in repr(result)
    assert _WEBHOOK_KEY not in (result.error_summary or "")


# --- pair 5: malformed/ambiguous responses, transport failures, redaction ---


@pytest.mark.parametrize(
    ("status", "body"),
    [
        (200, b""),
        (200, b"not json"),
        (200, b"[]"),
        (200, b"null"),
        (200, b'"ok"'),
        (200, b"0"),
        (200, b"{}"),
        (200, b'{"errcode": false}'),
        (200, b'{"errcode": true}'),
        (200, b'{"errcode": 0.0}'),
        (200, b'{"errcode": "0"}'),
        (200, b'{"errcode": null}'),
        (200, b'{"errcode": [0]}'),
        (200, b'{"errcode": {"value": 0}}'),
        (200, b'{"errcode": 0} trailing'),
        (200, b'{"errmsg": "ok"}'),
        (200, b"\xff\xfe\x00"),
        (201, b"not json"),
        (204, b""),
    ],
    ids=[
        "empty",
        "text",
        "array",
        "null",
        "string",
        "number",
        "missing-errcode",
        "bool-false",
        "bool-true",
        "float-zero",
        "string-zero",
        "null-errcode",
        "list-errcode",
        "object-errcode",
        "trailing-garbage",
        "only-errmsg",
        "invalid-utf8",
        "created-text",
        "no-content",
    ],
)
def test_malformed_or_non_success_2xx_bodies_are_unknown(
    tmp_path: Path, status: int, body: bytes
) -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(
            status,
            content=body,
            headers={"Content-Type": "application/json"},
        )

    channel, destination = _mock_channel(
        tmp_path, handler, database=f"malformed-{status}-{len(body)}.db"
    )
    result = channel.send(WeComMessage(markdown="## hi"), destination)

    assert result.kind == "unknown"
    assert result.error_code == "invalid_response"
    assert result.message_id is None
    assert result.retry_after is None
    assert result.auth_rejected is False
    assert result.error_summary
    assert len(calls) == 1
    assert _WEBHOOK_KEY not in repr(result)


@pytest.mark.parametrize("status", [199, 300, 302, 400, 401, 429, 500, 503, 600])
def test_non_2xx_with_contradictory_zero_errcode_is_unknown(
    tmp_path: Path, status: int
) -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(
            status,
            headers={"Retry-After": "5"},
            json={"errcode": 0, "errmsg": "ok"},
        )

    channel, destination = _mock_channel(
        tmp_path, handler, database=f"contradictory-{status}.db"
    )
    result = channel.send(WeComMessage(markdown="## hi"), destination)

    assert result.kind == "unknown"
    assert result.error_code == "invalid_response"
    assert result.message_id is None
    assert result.retry_after is None
    assert result.auth_rejected is False
    assert len(calls) == 1


@pytest.mark.parametrize(
    ("status", "body"),
    [
        (500, b""),
        (500, b"internal error"),
        (500, b'{"errmsg": "oops"}'),
        (500, b'{"errcode": null}'),
        (500, b'{"errcode": "500"}'),
        (502, b""),
        (502, b"bad gateway"),
        (503, b"unavailable"),
        (504, b""),
        (504, b"gateway timeout"),
        (599, b""),
        (199, b""),
        (600, b""),
    ],
    ids=[
        "500-empty",
        "500-text",
        "500-no-errcode",
        "500-null-errcode",
        "500-string-errcode",
        "502-empty",
        "502-text",
        "503-text",
        "504-empty",
        "504-text",
        "599-empty",
        "199-empty",
        "600-empty",
    ],
)
def test_ambiguous_bare_5xx_and_unexpected_statuses_are_unknown_without_retry(
    tmp_path: Path, status: int, body: bytes
) -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(
            status,
            content=body,
            headers={"Retry-After": "1"},
        )

    channel, destination = _mock_channel(
        tmp_path, handler, database=f"ambiguous-{status}-{len(body)}.db"
    )
    result = channel.send(WeComMessage(markdown="## hi"), destination)

    assert result.kind == "unknown"
    assert result.error_code == "response_unclear"
    assert result.message_id is None
    assert result.retry_after is None
    assert result.auth_rejected is False
    assert len(calls) == 1
    assert _WEBHOOK_KEY not in repr(result)


def _chain(*items: BaseException) -> BaseException:
    for outer, inner in zip(items, items[1:]):
        outer.__cause__ = inner
    return items[0]


def _certificate_chain() -> BaseException:
    return _chain(
        httpx.ConnectError(f"connect failed {_WEBHOOK_URL}"),
        ssl.SSLCertVerificationError(f"certificate failed {_WEBHOOK_KEY}"),
    )


def _nested_tls_chain() -> BaseException:
    return _chain(
        httpx.ConnectError(f"outer connect failed {_WEBHOOK_URL}"),
        httpx.ConnectError("inner connect failed"),
        ssl.SSLError(f"handshake failed {_WEBHOOK_KEY}"),
    )


@pytest.mark.parametrize(
    ("factory", "expected_kind", "expected_code"),
    [
        pytest.param(
            lambda: httpx.ConnectError(f"dial failed {_WEBHOOK_URL}"),
            "retryable",
            "connection_error",
            id="connect-error",
        ),
        pytest.param(
            lambda: httpx.ConnectTimeout(f"connect timeout {_WEBHOOK_URL}"),
            "retryable",
            "timeout",
            id="connect-timeout",
        ),
        pytest.param(
            lambda: httpx.PoolTimeout(f"pool timeout {_WEBHOOK_URL}"),
            "retryable",
            "timeout",
            id="pool-timeout",
        ),
        pytest.param(
            _certificate_chain,
            "permanent",
            "certificate_error",
            id="tls-certificate-chain",
        ),
        pytest.param(
            lambda: ssl.SSLCertVerificationError(
                f"certificate failed {_WEBHOOK_KEY}"
            ),
            "permanent",
            "certificate_error",
            id="tls-certificate-direct",
        ),
        pytest.param(
            _nested_tls_chain,
            "permanent",
            "tls_error",
            id="tls-handshake-nested-chain",
        ),
    ],
)
def test_pre_send_transport_failures_are_retryable_and_tls_failures_permanent(
    tmp_path: Path,
    factory: Any,
    expected_kind: str,
    expected_code: str,
) -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        raise factory()

    channel, destination = _mock_channel(
        tmp_path, handler, database=f"pre-{expected_code}.db"
    )
    result = channel.send(WeComMessage(markdown="## hi"), destination)

    assert result.kind == expected_kind
    assert result.error_code == expected_code
    assert result.auth_rejected is False
    assert result.retry_after is None
    assert result.message_id is None
    assert len(calls) == 1
    assert _WEBHOOK_KEY not in repr(result)
    assert _WEBHOOK_KEY not in (result.error_summary or "")
    assert _WEBHOOK_KEY not in (result.redacted_error or "")


class _HostileTransportError(httpx.TransportError):
    def __str__(self) -> str:
        raise AssertionError("exception text must never be read")


@pytest.mark.parametrize(
    ("factory", "expected_code"),
    [
        pytest.param(
            lambda: httpx.ReadTimeout(f"read timeout {_WEBHOOK_URL}"),
            "timeout",
            id="read-timeout",
        ),
        pytest.param(
            lambda: httpx.WriteTimeout(f"write timeout {_WEBHOOK_URL}"),
            "timeout",
            id="write-timeout",
        ),
        pytest.param(
            lambda: httpx.ReadError(f"read failed {_WEBHOOK_URL}"),
            "connection_lost",
            id="read-error",
        ),
        pytest.param(
            lambda: httpx.WriteError(f"write failed {_WEBHOOK_URL}"),
            "connection_lost",
            id="write-error",
        ),
        pytest.param(
            lambda: httpx.RemoteProtocolError(f"disconnect {_WEBHOOK_URL}"),
            "connection_lost",
            id="remote-disconnect",
        ),
        pytest.param(
            lambda: httpx.CloseError(f"close failed {_WEBHOOK_URL}"),
            "connection_lost",
            id="close-error",
        ),
        pytest.param(
            lambda: RuntimeError(f"boom {_WEBHOOK_URL}"),
            "response_unclear",
            id="generic-error",
        ),
        pytest.param(
            lambda: _HostileTransportError(f"hostile {_WEBHOOK_KEY}"),
            "connection_lost",
            id="hostile-transport-error",
        ),
    ],
)
def test_post_send_transport_failures_are_unknown(
    tmp_path: Path, factory: Any, expected_code: str
) -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        raise factory()

    channel, destination = _mock_channel(
        tmp_path, handler, database=f"post-{expected_code}-{len(calls)}.db"
    )
    result = channel.send(WeComMessage(markdown="## hi"), destination)

    assert result.kind == "unknown"
    assert result.error_code == expected_code
    assert result.auth_rejected is False
    assert result.retry_after is None
    assert result.message_id is None
    assert len(calls) == 1
    assert _WEBHOOK_KEY not in repr(result)
    assert _WEBHOOK_KEY not in (result.error_summary or "")
    assert _WEBHOOK_KEY not in (result.redacted_error or "")


def test_malformed_response_via_fake_server_is_unknown(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    db = tmp_path / "fake-malformed.db"
    _init(db)
    provider = _provider(db, {"WECOM_WEBHOOK_URL": _WEBHOOK_URL})
    with _FakeWeComServer() as server:
        server.headers = {"Content-Type": "application/json"}
        server.body = json.dumps(
            {"errcode": "0", "errmsg": f"echo {_WEBHOOK_URL}"}
        ).encode("utf-8")
        transport = _LoopbackForwardTransport(server.base_url)
        channel = WeComChannel(provider, transport=transport, timeout=2.0)
        destination = _ready_destination(channel)
        result = channel.send(WeComMessage(markdown="## hi"), destination)

    assert result.kind == "unknown"
    assert result.error_code == "invalid_response"
    assert len(server.requests) == 1
    assert _WEBHOOK_KEY not in repr(result)
    assert _WEBHOOK_KEY not in caplog.text


def test_timeout_after_sending_via_fake_server_is_unknown(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    db = tmp_path / "fake-timeout.db"
    _init(db)
    provider = _provider(db, {"WECOM_WEBHOOK_URL": _WEBHOOK_URL})
    gate = threading.Event()
    with _FakeWeComServer() as server:
        server.response_gate = gate
        transport = _LoopbackForwardTransport(server.base_url)
        channel = WeComChannel(provider, transport=transport, timeout=0.5)
        destination = _ready_destination(channel)
        result = channel.send(WeComMessage(markdown="## hi"), destination)

    assert server.received.is_set()
    assert len(server.requests) == 1
    assert server.requests[0]["body"]
    assert result.kind == "unknown"
    assert result.error_code == "timeout"
    assert result.auth_rejected is False
    assert result.retry_after is None
    assert result.message_id is None
    assert _WEBHOOK_KEY not in repr(result)
    assert _WEBHOOK_KEY not in caplog.text


def test_adversarial_echoes_never_leak_webhook_key_to_logs_results_or_db(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    db = tmp_path / "adversarial.db"
    _init(db)
    provider = _provider(db, {"WECOM_WEBHOOK_URL": _WEBHOOK_URL})
    store = ScheduleStore(db)
    with _FakeWeComServer() as server:
        server.reason = f"OK {_WEBHOOK_KEY}"
        server.headers = {
            "Content-Type": "application/json",
            "X-Echo-Url": _WEBHOOK_URL,
            "X-Echo-Key": _WEBHOOK_KEY,
        }
        server.body = json.dumps(
            {
                "errcode": 93000,
                "errmsg": f"invalid webhook {_WEBHOOK_URL} key={_WEBHOOK_KEY}",
            }
        ).encode("utf-8")
        transport = _LoopbackForwardTransport(server.base_url)
        channel = WeComChannel(provider, transport=transport, timeout=2.0)
        destination = _ready_destination(channel)
        store.save_channel(
            _wecom_config(
                enabled=False,
                destination_fingerprint=destination.fingerprint,
            )
        )

        direct = channel.send(
            WeComMessage(markdown=f"## hi {_WEBHOOK_KEY}"), destination
        )
        outcome = send_test(
            "wecom",
            db,
            registry=ChannelRegistry({"wecom": channel}),
            sample_message=sample_message,
        )

    assert direct.kind == "permanent"
    assert direct.error_code == "webhook_rejected"
    assert direct.auth_rejected is True
    for text in (
        repr(direct),
        str(direct),
        direct.error_summary or "",
        direct.redacted_error or "",
    ):
        assert _WEBHOOK_KEY not in text
        assert _WEBHOOK_URL not in text

    assert len(server.requests) == 2
    assert outcome.status == "failed"
    assert outcome.record_id is not None
    record = store.get_delivery(outcome.record_id)
    assert record is not None
    assert record.status == "failed"
    assert record.provider_message_id is None
    assert record.error_summary == "webhook_rejected: WeCom rejected the webhook"
    assert _WEBHOOK_KEY not in repr(outcome)
    assert _WEBHOOK_KEY not in (outcome.detail or "")

    assert _WEBHOOK_KEY not in caplog.text
    assert _WEBHOOK_URL not in caplog.text
    for log_record in caplog.records:
        assert not log_record.name.startswith(("httpx", "httpcore"))
        assert _WEBHOOK_KEY not in log_record.getMessage()
        assert _WEBHOOK_KEY not in repr(log_record.args)
        assert _WEBHOOK_KEY not in str(log_record.msg)

    dumped = "\n".join(_db_rows(db))
    assert _WEBHOOK_KEY not in dumped
    assert _WEBHOOK_URL not in dumped
    assert destination.fingerprint not in (_WEBHOOK_KEY, _WEBHOOK_URL)


def test_raised_exception_secret_never_leaks_to_result_or_logs(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadError(
            f"read failed for {_WEBHOOK_URL} key={_WEBHOOK_KEY}"
        )

    channel, destination = _mock_channel(tmp_path, handler)
    result = channel.send(WeComMessage(markdown="## hi"), destination)

    assert result.kind == "unknown"
    assert result.error_code == "connection_lost"
    assert _WEBHOOK_KEY not in repr(result)
    assert _WEBHOOK_URL not in repr(result)
    assert _WEBHOOK_KEY not in (result.error_summary or "")
    assert _WEBHOOK_KEY not in (result.redacted_error or "")
    assert _WEBHOOK_KEY not in caplog.text
    for log_record in caplog.records:
        assert _WEBHOOK_KEY not in log_record.getMessage()
        assert _WEBHOOK_KEY not in repr(log_record.args)
        assert _WEBHOOK_KEY not in str(log_record.msg)


def test_dispatch_send_test_accepts_and_posts_sample_without_secret_in_db(
    tmp_path: Path,
) -> None:
    db = tmp_path / "dispatch-test.db"
    _init(db)
    provider = _provider(db, {"WECOM_WEBHOOK_URL": _WEBHOOK_URL})
    store = ScheduleStore(db)
    with _FakeWeComServer() as server:
        transport = _LoopbackForwardTransport(server.base_url)
        channel = WeComChannel(provider, transport=transport, timeout=2.0)
        destination = _ready_destination(channel)
        store.save_channel(
            _wecom_config(
                enabled=False,
                destination_fingerprint=destination.fingerprint,
            )
        )
        outcome = send_test(
            "wecom",
            db,
            registry=ChannelRegistry({"wecom": channel}),
            sample_message=sample_message,
        )

    assert outcome.status == "accepted"
    assert outcome.reason is None
    assert outcome.record_id is not None
    record = store.get_delivery(outcome.record_id)
    assert record is not None
    assert record.status == "accepted"
    assert record.provider_message_id is None
    assert record.error_summary is None
    assert record.destination_fingerprint == destination.fingerprint
    assert len(server.requests) == 1
    posted = json.loads(server.requests[0]["body"].decode("utf-8"))
    assert posted == {
        "msgtype": "markdown",
        "markdown": {"content": sample_message("wecom").markdown},
    }
    dumped = "\n".join(_db_rows(db))
    assert _WEBHOOK_KEY not in dumped
    assert _WEBHOOK_URL not in dumped


def test_wecom_429_huge_retry_after_closes_window_in_dispatch(
    tmp_path: Path,
) -> None:
    from datetime import date, time as dt_time

    from ai_news_agent.delivery.dispatch import dispatch_scheduled
    from ai_news_agent.delivery.render import render_wecom
    from ai_news_agent.models import (
        Digest,
        DigestEntry,
        FollowUpAction,
        SourceKind,
    )
    from ai_news_agent.scheduling.models import DigestSchedule, ScheduledRun

    db = tmp_path / "wecom-huge-retry.db"
    _init(db)
    day = date(2026, 12, 26)
    ts = datetime(2026, 12, 26, 8, 0, tzinfo=UTC)
    digest_store = DigestStore(db)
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
                title="Headline",
                source_name="GitHub",
                source_url="https://github.com/a/b",
                summary="S",
                why_it_matters="W",
                background_knowledge="B",
                follow_up_action=FollowUpAction.READ,
            )
        ],
        topics=["RAG"],
        timeframe="today",
    )
    digest_store.save_digest(run_id, digest)
    store = ScheduleStore(db)
    store.save_run(
        ScheduledRun(
            scheduled_date=day,
            status="generated",
            generation_attempts=1,
            run_id=run_id,
            scheduled_for=ts,
            collected_at=ts,
        )
    )
    store.save_schedule(
        DigestSchedule(
            enabled=True,
            time_of_day=dt_time(8, 0),
            timezone="UTC",
            sources=(SourceKind.GITHUB,),
        )
    )
    provider = _provider(db, {"WECOM_WEBHOOK_URL": _WEBHOOK_URL})
    fake = _FakeWeComServer()
    fake.status = 429
    fake.headers = {"Retry-After": "999999999999999", "Content-Type": "text/plain"}
    fake.body = b"slow down"
    with fake:
        channel = WeComChannel(
            provider,
            transport=_LoopbackForwardTransport(fake.base_url),
        )
        readiness = channel.readiness(_wecom_config())
        assert isinstance(readiness, Ready)
        store.save_channel(
            _wecom_config(
                enabled=True,
                destination_fingerprint=readiness.destination.fingerprint,
                confirmed_at=ts,
            )
        )
        outcomes = dispatch_scheduled(
            db,
            day,
            registry=ChannelRegistry({"wecom": channel}),
            admitted_at=ts,
            renderers={"wecom": render_wecom},
            now_fn=lambda: ts,
            deadline=__import__("time").monotonic() + 1800,
            monotonic_fn=__import__("time").monotonic,
        )

    rows = [
        outcome
        for outcome in outcomes
        if outcome.kind == "scheduled" and outcome.channel == "wecom"
    ]
    assert len(rows) == 1
    assert rows[0].status == "failed"
    assert rows[0].reason == "retry_window_closed"
    assert rows[0].next_attempt_at is None
    record = store.get_scheduled_delivery(day, "wecom")
    assert record is not None
    assert record.status == "failed"
    assert record.next_attempt_at is None
    assert record.attempt_count == 1


@pytest.mark.parametrize(
    ("factory", "expected_code"),
    [
        pytest.param(
            lambda: _chain(
                httpx.ReadError("read failed after send"),
                ssl.SSLError("unexpected EOF"),
            ),
            "connection_lost",
            id="read-error-ssl",
        ),
        pytest.param(
            lambda: _chain(
                httpx.WriteError("write failed after send"),
                ssl.SSLError("unexpected EOF"),
            ),
            "connection_lost",
            id="write-error-ssl",
        ),
        pytest.param(
            lambda: _chain(
                httpx.ReadTimeout("read timed out after send"),
                ssl.SSLError("unexpected EOF"),
            ),
            "timeout",
            id="read-timeout-ssl",
        ),
    ],
)
def test_post_send_ssl_error_in_chain_is_unknown_not_tls_error(
    tmp_path: Path, factory: Any, expected_code: str
) -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        raise factory()

    channel, destination = _mock_channel(
        tmp_path, handler, database="post-ssl.db"
    )
    result = channel.send(WeComMessage(markdown="## hi"), destination)

    assert result.kind == "unknown"
    assert result.error_code == expected_code
    assert result.error_code != "tls_error"
    assert result.auth_rejected is False
    assert len(calls) == 1


@pytest.mark.parametrize(
    ("cause", "expected_code"),
    [
        (
            ssl.SSLCertVerificationError("certificate failed"),
            "certificate_error",
        ),
        (ssl.SSLError("handshake failed"), "tls_error"),
    ],
)
def test_pre_connect_ssl_errors_remain_permanent(
    tmp_path: Path, cause: BaseException, expected_code: str
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise _chain(httpx.ConnectError("connect failed"), cause)

    channel, destination = _mock_channel(
        tmp_path, handler, database="pre-connect-ssl.db"
    )
    result = channel.send(WeComMessage(markdown="## hi"), destination)

    assert result.kind == "permanent"
    assert result.error_code == expected_code
    assert result.auth_rejected is False
