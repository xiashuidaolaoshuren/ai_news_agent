"""Email delivery channel tests (scheduled digest delivery T8a)."""

from __future__ import annotations

import base64
import ipaddress
import socket
import sqlite3
import ssl
import threading
from datetime import UTC, date, datetime, timedelta
from email import message_from_bytes, policy as email_policy
from pathlib import Path
from typing import Any

import pytest
from cryptography import x509
from cryptography.fernet import Fernet
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from ai_news_agent.credentials import CredentialsProvider
from ai_news_agent.delivery.channel import (
    ERROR_CODES,
    DeliveryChannel,
    Destination,
    NotReady,
    Ready,
    SendResult,
    Unreadable,
    ChannelRegistry,
    destination_identity,
)
from ai_news_agent.delivery.email import (
    EmailChannel,
    email_destination_fingerprint,
)
from ai_news_agent.delivery.render import EmailMessage, render_email
from ai_news_agent.models import Digest, DigestEntry, FollowUpAction, SourceKind
from ai_news_agent.scheduling.models import (
    ChannelConfig,
    EmailSettings,
    ScheduledRun,
    WeComSettings,
)
from ai_news_agent.storage import DigestStore

_HOST = "smtp.example.com"
_PORT = 587
_USERNAME = "news"
_SENDER = "news@example.com"
_RECIPIENT = "owner@example.com"
_PASSWORD = "smtp-fake-secret-9f8e7d"


def _key() -> str:
    return Fernet.generate_key().decode()


def _provider(
    db_path: Path,
    env: dict[str, str] | None = None,
    *,
    key: str | None,
) -> CredentialsProvider:
    environ = dict(env or {})
    if key is not None:
        environ["AI_NEWS_AGENT_SECRET_KEY"] = key
    return CredentialsProvider(db_path, environ=environ)


def _init(db_path: Path) -> None:
    DigestStore(db_path).init_schema()


def _email_config(
    *,
    host: str | None = _HOST,
    port: int | None = _PORT,
    tls_mode: Any = "starttls",
    username: str | None = _USERNAME,
    sender: str | None = _SENDER,
    recipient: str | None = _RECIPIENT,
    enabled: bool = False,
    destination_fingerprint: str | None = None,
    confirmed_at=None,
    **overrides: Any,
) -> ChannelConfig:
    settings = EmailSettings(
        host=host,
        port=port,
        tls_mode=tls_mode,
        username=username,
        sender=sender,
        recipient=recipient,
        **overrides,
    )
    return ChannelConfig(
        channel="email",
        enabled=enabled,
        settings=settings,
        destination_fingerprint=destination_fingerprint,
        confirmed_at=confirmed_at,
    )


def _bound_provider(
    tmp_path: Path,
    *,
    password: str | None = _PASSWORD,
    env: dict[str, str] | None = None,
    key: str | None = None,
    config: ChannelConfig | None = None,
) -> tuple[CredentialsProvider, ChannelConfig]:
    db = tmp_path / "email.db"
    _init(db)
    secret_key = key if key is not None else _key()
    provider = _provider(db, env, key=secret_key)
    cfg = config if config is not None else _email_config()
    provider.save_smtp_config(cfg, password=password)
    return provider, cfg


class SmtpOnlyProvider:
    """Proxy exposing only the authorized SMTP resolution method."""

    def __init__(self, inner: CredentialsProvider) -> None:
        self._inner = inner
        self.calls: list[tuple[str, int]] = []

    def resolve_smtp_password(self, *, host: str, port: int):
        self.calls.append((host, port))
        return self._inner.resolve_smtp_password(host=host, port=port)


def _db_snapshot(db_path: Path) -> dict[str, Any]:
    con = sqlite3.connect(db_path)
    try:
        secrets = con.execute(
            "SELECT name, ciphertext FROM secrets ORDER BY name"
        ).fetchall()
        channels = con.execute(
            "SELECT channel, enabled, settings_json, destination_fingerprint, "
            "confirmed_at FROM delivery_channels ORDER BY channel"
        ).fetchall()
        return {"secrets": secrets, "channels": channels}
    finally:
        con.close()


# --- pair 1: authorized inactive readiness, snapshot, identity ---


def test_email_channel_registers_and_satisfies_delivery_channel(
    tmp_path: Path,
) -> None:
    provider, _config = _bound_provider(tmp_path)
    channel = EmailChannel(provider)

    assert channel.channel == "email"
    assert isinstance(channel, DeliveryChannel)
    registry = ChannelRegistry({"email": channel})
    assert registry.names() == ("email",)
    assert registry.get("email") is channel


def test_readiness_authorized_inactive_config_returns_snapshot_without_writes(
    tmp_path: Path,
) -> None:
    provider, config = _bound_provider(tmp_path)
    proxy = SmtpOnlyProvider(provider)
    channel = EmailChannel(proxy)  # type: ignore[arg-type]
    before = _db_snapshot(tmp_path / "email.db")
    assert config.enabled is False
    assert config.confirmed_at is None
    assert config.destination_fingerprint is None

    readiness = channel.readiness(config)

    assert isinstance(readiness, Ready)
    destination = readiness.destination
    assert isinstance(destination, Destination)
    expected_fp = email_destination_fingerprint(_RECIPIENT)
    assert destination.fingerprint == expected_fp
    assert destination.fingerprint == destination_identity(expected_fp)
    assert not destination.fingerprint.startswith("v")
    resolved = provider.resolve_smtp_password(host=_HOST, port=_PORT)
    assert resolved.status == "ok"
    assert destination.credential_version == resolved.version
    assert dict(destination.routing) == {
        "host": _HOST,
        "port": _PORT,
        "tls_mode": "starttls",
        "username": _USERNAME,
        "sender": _SENDER,
        "recipient": _RECIPIENT,
        "password": _PASSWORD,
    }
    assert proxy.calls == [(_HOST, _PORT)]
    assert _db_snapshot(tmp_path / "email.db") == before
    assert _PASSWORD not in repr(destination)
    assert _PASSWORD not in str(destination)


def test_readiness_ignores_enabled_and_confirmation_and_normalizes_host(
    tmp_path: Path,
) -> None:
    from datetime import UTC, datetime

    provider, _config = _bound_provider(tmp_path)
    proxy = SmtpOnlyProvider(provider)
    channel = EmailChannel(proxy)  # type: ignore[arg-type]
    active = _email_config(
        host="  SMTP.Example.COM ",
        enabled=True,
        destination_fingerprint="v3:stale-identity",
        confirmed_at=datetime(2026, 12, 26, 8, 0, tzinfo=UTC),
    )

    readiness = channel.readiness(active)

    assert isinstance(readiness, Ready)
    assert readiness.destination.fingerprint == email_destination_fingerprint(
        _RECIPIENT
    )
    assert dict(readiness.destination.routing)["host"] == _HOST
    assert proxy.calls == [(_HOST, _PORT)]


def test_email_channel_rejects_invalid_timeout(tmp_path: Path) -> None:
    provider, _config = _bound_provider(tmp_path)
    for bad in (0, -1, float("inf"), float("nan"), True):
        with pytest.raises(ValueError):
            EmailChannel(provider, timeout=bad)


def test_email_destination_fingerprint_canonicalization_and_distinctions() -> None:
    base = email_destination_fingerprint("owner@example.com")
    assert len(base) == 64
    assert all(ch in "0123456789abcdef" for ch in base)
    assert ":" not in base
    assert base == email_destination_fingerprint("  owner@EXAMPLE.com  ")
    assert base == destination_identity(base)

    assert email_destination_fingerprint("Owner@example.com") != base
    assert email_destination_fingerprint("owner+tag@example.com") != base
    assert email_destination_fingerprint("o.wner@example.com") != base
    assert email_destination_fingerprint("owner@other.example") != base


@pytest.mark.parametrize(
    "bad",
    [
        "",
        "   ",
        "not-an-email",
        "@example.com",
        "owner@",
        "owner@example.com, other@example.com",
        "owner@example.com; other@example.com",
        "Name <owner@example.com>",
        "owner@example.com\r\nBcc: evil@example.com",
        "owner@example.com\nBcc: evil@example.com",
        "owner@example.com\x00",
        "own er@example.com",
        "owner@example",
        "owner@.com",
        "owner@example..com",
        "owner..name@example.com",
        ".owner@example.com",
        "owner.@example.com",
        "owner@-example.com",
        "owner@example-.com",
    ],
)
def test_email_destination_fingerprint_rejects_invalid_or_compound_mailboxes(
    bad: str,
) -> None:
    with pytest.raises(ValueError):
        email_destination_fingerprint(bad)


# --- pair 2: incomplete, plaintext, unauthorized, unreadable gates ---

_REASON_HOST = "SMTP host is missing or invalid"
_REASON_PORT = "SMTP port is missing or invalid"
_REASON_TLS = "SMTP TLS mode must be implicit or starttls"
_REASON_USERNAME = "SMTP username is missing or invalid"
_REASON_SENDER = "SMTP sender address is missing or invalid"
_REASON_RECIPIENT = "SMTP recipient address is missing or invalid"
_REASON_PASSWORD = "SMTP password is not configured"
_REASON_UNAUTHORIZED = "SMTP password is not authorized for this server"


def _with_settings(config: ChannelConfig, **update: Any) -> ChannelConfig:
    assert isinstance(config.settings, EmailSettings)
    settings = config.settings.model_copy(update=update)
    return config.model_copy(update={"settings": settings})


def _bad_settings_cases() -> list[tuple[str, str, dict[str, Any]]]:
    cases: list[tuple[str, str, dict[str, Any]]] = []
    for host in (None, "", "   ", "bad host", "smtp.example.com\r\nX", "http://smtp", "smtp\r\n", "smtp/example"):
        cases.append((f"host={host!r}", _REASON_HOST, {"host": host}))
    for port in (None, 0, -1, 65536, True, "587"):
        cases.append((f"port={port!r}", _REASON_PORT, {"port": port}))
    for tls_mode in (None, "plaintext", "none", "IMPLICIT", "ssl", ""):
        cases.append((f"tls={tls_mode!r}", _REASON_TLS, {"tls_mode": tls_mode}))
    for username in (None, "", "   ", "bad\nname", "bad\rname", "täb", "two words"):
        cases.append((f"username={username!r}", _REASON_USERNAME, {"username": username}))
    for sender in (
        None,
        "",
        "   ",
        "a@example.com, b@example.com",
        "Name <a@example.com>",
        "a@example.com\r\nBcc: evil@example.com",
        "a@example.com\nBcc: evil@example.com",
        "a@example",
        "<a@example.com>",
    ):
        cases.append((f"sender={sender!r}", _REASON_SENDER, {"sender": sender}))
    for recipient in (
        None,
        "",
        "   ",
        "owner@example.com, other@example.com",
        "owner@example.com; other@example.com",
        "owner@example.com\r\nBcc: evil@example.com",
        "owner@example.com\x00",
        "<owner@example.com>",
        "owner@",
        "@example.com",
    ):
        cases.append((f"recipient={recipient!r}", _REASON_RECIPIENT, {"recipient": recipient}))
    return cases


@pytest.mark.parametrize(
    ("label", "reason", "update"),
    _bad_settings_cases(),
    ids=lambda value: value if isinstance(value, str) else str(value),
)
def test_readiness_rejects_incomplete_or_invalid_settings_as_not_ready(
    tmp_path: Path, label: str, reason: str, update: dict[str, Any]
) -> None:
    provider, config = _bound_provider(tmp_path)
    proxy = SmtpOnlyProvider(provider)
    channel = EmailChannel(proxy)  # type: ignore[arg-type]
    before = _db_snapshot(tmp_path / "email.db")

    readiness = channel.readiness(_with_settings(config, **update))

    assert isinstance(readiness, NotReady), label
    assert readiness.reason == reason, label
    assert proxy.calls == []
    assert _db_snapshot(tmp_path / "email.db") == before


def test_readiness_rejects_wrong_channel_or_settings_type(tmp_path: Path) -> None:
    provider, _config = _bound_provider(tmp_path)
    channel = EmailChannel(provider)

    wecom_config = ChannelConfig(channel="wecom", settings=WeComSettings())
    with pytest.raises(ValueError):
        channel.readiness(wecom_config)

    forged = ChannelConfig.model_construct(
        channel="email",
        enabled=False,
        settings=WeComSettings(),
        destination_fingerprint=None,
        confirmed_at=None,
    )
    with pytest.raises(ValueError):
        channel.readiness(forged)

    with pytest.raises(ValueError):
        channel.readiness(object())  # type: ignore[arg-type]


def test_readiness_unset_and_unauthorized_password_are_not_ready_not_unreadable(
    tmp_path: Path,
) -> None:
    db = tmp_path / "gates.db"
    _init(db)
    key = _key()
    unset_provider = _provider(db, {}, key=key)
    unset_channel = EmailChannel(unset_provider)
    readiness = unset_channel.readiness(_email_config())
    assert isinstance(readiness, NotReady)
    assert readiness.reason == _REASON_PASSWORD

    env_provider = _provider(
        db, {"SMTP_PASSWORD": "env-smtp-password-1234"}, key=key
    )
    env_channel = EmailChannel(env_provider)
    before = _db_snapshot(db)
    readiness = env_channel.readiness(_email_config())
    assert isinstance(readiness, NotReady)
    assert readiness.reason == _REASON_UNAUTHORIZED
    assert env_provider.resolve("SMTP_PASSWORD").status == "env"
    assert _db_snapshot(db) == before


def test_readiness_unauthorized_for_different_host_or_port(tmp_path: Path) -> None:
    provider, config = _bound_provider(tmp_path)
    channel = EmailChannel(provider)

    other_host = channel.readiness(_with_settings(config, host="smtp2.example.com"))
    assert isinstance(other_host, NotReady)
    assert other_host.reason == _REASON_UNAUTHORIZED

    other_port = channel.readiness(_with_settings(config, port=465))
    assert isinstance(other_port, NotReady)
    assert other_port.reason == _REASON_UNAUTHORIZED


def test_readiness_incoming_authorized_fields_never_grant_access(
    tmp_path: Path,
) -> None:
    db = tmp_path / "incoming-auth.db"
    _init(db)
    key = _key()
    provider = _provider(db, {"SMTP_PASSWORD": "env-smtp-secret-5555"}, key=key)
    before = _db_snapshot(db)
    forged = _email_config(authorized_host=_HOST, authorized_port=_PORT)

    readiness = EmailChannel(provider).readiness(forged)

    assert isinstance(readiness, NotReady)
    assert readiness.reason == _REASON_UNAUTHORIZED
    assert _db_snapshot(db) == before


def test_readiness_unreadable_password_returns_unreadable_state(tmp_path: Path) -> None:
    db = tmp_path / "unreadable.db"
    _init(db)
    writer = _provider(db, {}, key=_key())
    writer.save_smtp_config(_email_config(), password="stored-secret-9876")
    reader = _provider(db, {"SMTP_PASSWORD": "env-must-not-fallback"}, key=_key())
    channel = EmailChannel(reader)
    before = _db_snapshot(db)

    readiness = channel.readiness(_email_config())

    assert isinstance(readiness, Unreadable)
    assert "stored-secret-9876" not in repr(readiness)
    assert "env-must-not-fallback" not in repr(readiness)
    assert _db_snapshot(db) == before


def test_readiness_ok_without_password_value_is_not_ready(tmp_path: Path) -> None:
    config = _email_config()

    class StubProvider:
        def __init__(self, status: str, value: Any) -> None:
            self._status = status
            self._value = value

        def resolve_smtp_password(self, *, host: str, port: int):
            from types import SimpleNamespace

            return SimpleNamespace(
                status=self._status,
                value=self._value,
                version="stub-version",
                source="saved",
                authorized_host=host,
                authorized_port=port,
            )

    for status, value in (
        ("ok", None),
        ("ok", ""),
        ("ok", "   "),
        ("ok", 123),
        ("ok", "non-ascii-password-密码"),
        ("weird", "secret"),
    ):
        channel = EmailChannel(StubProvider(status, value))  # type: ignore[arg-type]
        readiness = channel.readiness(config)
        assert isinstance(readiness, NotReady)
        assert readiness.reason == _REASON_PASSWORD


def test_readiness_performs_no_network_io(tmp_path: Path) -> None:
    import socket

    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        probe.bind(("127.0.0.1", 0))
        closed_port = probe.getsockname()[1]
    finally:
        probe.close()
    config = _email_config(host="127.0.0.1", port=closed_port, tls_mode="implicit")
    provider, bound = _bound_provider(tmp_path, config=config)
    channel = EmailChannel(provider)

    readiness = channel.readiness(bound)

    assert isinstance(readiness, Ready)
    assert dict(readiness.destination.routing)["port"] == closed_port


# --- local fake SMTP server and test PKI ---


def _write_self_signed(
    directory: Path,
    name: str,
    *,
    dns_names: tuple[str, ...] = (),
    ip_addresses: tuple[str, ...] = (),
) -> tuple[Path, Path]:
    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    now = datetime.now(UTC)
    san_entries: list[x509.GeneralName] = [
        x509.DNSName(item) for item in dns_names
    ] + [
        x509.IPAddress(ipaddress.ip_address(item)) for item in ip_addresses
    ]
    builder = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=30))
        .add_extension(
            x509.BasicConstraints(ca=True, path_length=None), critical=True
        )
        .add_extension(
            x509.SubjectAlternativeName(san_entries), critical=False
        )
    )
    cert = builder.sign(key, hashes.SHA256())
    cert_path = directory / f"{name}.crt"
    key_path = directory / f"{name}.key"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    return cert_path, key_path


@pytest.fixture(scope="module")
def tls_certs(tmp_path_factory: pytest.TempPathFactory) -> dict[str, tuple[Path, Path]]:
    directory = tmp_path_factory.mktemp("smtp-certs")
    return {
        "good": _write_self_signed(
            directory,
            "good",
            dns_names=("localhost",),
            ip_addresses=("127.0.0.1",),
        ),
        "wrong_host": _write_self_signed(
            directory, "wrong-host", dns_names=("other.example",)
        ),
        "untrusted": _write_self_signed(
            directory, "untrusted", ip_addresses=("127.0.0.1",)
        ),
    }


def _client_ssl_context(ca_cert: Path) -> ssl.SSLContext:
    context = ssl.create_default_context(cafile=str(ca_cert))
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.check_hostname is True
    return context


class FakeSMTPServer:
    """Scriptable local SMTP server supporting implicit TLS and STARTTLS."""

    def __init__(
        self,
        *,
        implicit_tls: bool = False,
        certfile: str | None = None,
        keyfile: str | None = None,
        advertise_starttls: bool = True,
        starttls_reply: bytes = b"220 2.0.0 ready to start TLS",
        starttls_garbage: bool = False,
        auth_mechanisms: str = "PLAIN LOGIN",
        auth_statuses: list[int] | None = None,
        greeting: bytes = b"220 fake.local ESMTP marker-greeting",
        mail_reply: bytes = b"250 2.1.0 sender ok marker-mail",
        rcpt_reply: bytes = b"250 2.1.5 recipient ok marker-rcpt",
        data_cmd_reply: bytes = b"354 begin data marker-data",
        final_reply: bytes = b"250 2.0.0 queued marker-final",
        final_raw: bytes | None = None,
        drop_at: str | None = None,
        stall_before_data_reply: bool = False,
        stall_after_data_prompt: bool = False,
        drop_after_terminator: bool = False,
        stall_after_terminator: bool = False,
        quit_mode: str = "normal",
        stall_seconds: float = 3.0,
    ) -> None:
        self.implicit_tls = implicit_tls
        self.advertise_starttls = advertise_starttls
        self.starttls_reply = starttls_reply
        self.starttls_garbage = starttls_garbage
        self.auth_mechanisms = auth_mechanisms
        self.auth_statuses = list(auth_statuses) if auth_statuses else [235]
        self.greeting = greeting
        self.mail_reply = mail_reply
        self.rcpt_reply = rcpt_reply
        self.data_cmd_reply = data_cmd_reply
        self.final_reply = final_reply
        self.final_raw = final_raw
        self.drop_at = drop_at
        self.stall_before_data_reply = stall_before_data_reply
        self.stall_after_data_prompt = stall_after_data_prompt
        self.drop_after_terminator = drop_after_terminator
        self.stall_after_terminator = stall_after_terminator
        self.quit_mode = quit_mode
        self.stall_seconds = stall_seconds

        self._ssl_ctx: ssl.SSLContext | None = None
        if certfile is not None and keyfile is not None:
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ctx.load_cert_chain(certfile=certfile, keyfile=keyfile)
            self._ssl_ctx = ctx

        self._stop_event = threading.Event()
        self._listener: socket.socket | None = None
        self._conn: socket.socket | None = None
        self._thread: threading.Thread | None = None
        self.port = 0

        self.connections = 0
        self.commands: list[str] = []
        self.ehlo_count = 0
        self.tls_established = False
        self.tls_failed = False
        self.auth_seen = False
        self.cleartext_auth = False
        self.auth_attempts = 0
        self.auth_usernames: list[str] = []
        self.auth_passwords: list[str] = []
        self.envelope_from: str | None = None
        self.envelope_to: list[str] = []
        self.raw_data_lines: list[bytes] = []
        self.data_complete = False
        self.error: Exception | None = None
        self._auth_index = 0
        self._tls_active = False

    def __enter__(self) -> "FakeSMTPServer":
        self.start()
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.stop()

    def start(self) -> None:
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("127.0.0.1", 0))
        listener.listen(5)
        listener.settimeout(0.1)
        self._listener = listener
        self.port = listener.getsockname()[1]
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        if self._listener is not None:
            try:
                self._listener.close()
            except OSError:
                pass
        conn = self._conn
        if conn is not None:
            try:
                conn.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                conn.close()
            except OSError:
                pass
        if self._thread is not None:
            self._thread.join(timeout=3.0)

    def message_bytes(self) -> bytes:
        lines: list[bytes] = []
        for line in self.raw_data_lines:
            if line.startswith(b"."):
                line = line[1:]
            lines.append(line)
        return b"".join(lines)

    def _run(self) -> None:
        while not self._stop_event.is_set():
            listener = self._listener
            if listener is None:
                return
            try:
                conn, _addr = listener.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            self.connections += 1
            self._conn = conn
            try:
                conn.settimeout(10.0)
                self._handle(conn)
            except (OSError, ssl.SSLError, ValueError):
                pass
            except Exception as exc:  # pragma: no cover - surfaced in assertions
                self.error = exc
            finally:
                try:
                    conn.close()
                except OSError:
                    pass
                self._conn = None

    def _send_raw(self, data: bytes) -> None:
        if not data.endswith(b"\r\n"):
            data = data + b"\r\n"
        assert self._conn is not None
        self._conn.sendall(data)

    def _next_auth_status(self) -> int:
        index = min(self._auth_index, len(self.auth_statuses) - 1)
        status = self.auth_statuses[index]
        self._auth_index += 1
        return status

    @staticmethod
    def _auth_reply(code: int) -> bytes:
        label = b"authenticated" if code == 235 else b"auth response"
        return f"{code} 5.7.8 {label.decode()} marker-auth".encode()

    def _record_plain(self, payload: bytes) -> None:
        parts = payload.split(b"\x00")
        if len(parts) >= 3:
            self.auth_usernames.append(parts[1].decode("utf-8", "replace"))
            self.auth_passwords.append(parts[2].decode("utf-8", "replace"))

    def _handle(self, conn: socket.socket) -> None:
        self._tls_active = False
        if self.implicit_tls:
            assert self._ssl_ctx is not None
            try:
                conn = self._ssl_ctx.wrap_socket(conn, server_side=True)
            except (ssl.SSLError, OSError):
                self.tls_failed = True
                return
            self._conn = conn
            self._tls_active = True
            self.tls_established = True
        if self.drop_at == "greeting":
            return
        self._send_raw(self.greeting)
        file = conn.makefile("rb")
        try:
            self._serve(file, conn)
        finally:
            try:
                file.close()
            except OSError:
                pass

    def _serve(self, file: Any, conn: socket.socket) -> None:
        while True:
            line = file.readline()
            if not line:
                return
            raw = line.rstrip(b"\r\n")
            upper = raw.upper()
            if upper.startswith(b"EHLO"):
                self.commands.append("EHLO")
                self.ehlo_count += 1
                if self.drop_at == "ehlo":
                    return
                self._send_ehlo()
            elif upper.startswith(b"HELO"):
                self.commands.append("HELO")
                self._send_raw(b"250 fake.local")
            elif upper.startswith(b"STARTTLS"):
                self.commands.append("STARTTLS")
                if self.drop_at == "starttls":
                    return
                if not self.starttls_reply.startswith(b"220"):
                    self._send_raw(self.starttls_reply)
                    continue
                self._send_raw(self.starttls_reply)
                if self.starttls_garbage:
                    # Let the client consume the 220 line before the garbage
                    # arrives so its TLS handshake (not a read timeout) fails.
                    self._stop_event.wait(0.05)
                    conn.sendall(b"garbage-not-a-tls-record\r\n")
                    self._stop_event.wait(self.stall_seconds)
                    return
                file.close()
                assert self._ssl_ctx is not None
                try:
                    conn = self._ssl_ctx.wrap_socket(conn, server_side=True)
                except (ssl.SSLError, OSError):
                    self.tls_failed = True
                    return
                self._conn = conn
                self._tls_active = True
                self.tls_established = True
                file = conn.makefile("rb")
            elif upper.startswith(b"AUTH"):
                self.auth_seen = True
                if not self._tls_active:
                    self.cleartext_auth = True
                if self.drop_at == "auth":
                    return
                parts = raw.split()
                mechanism = parts[1].decode("ascii", "replace").upper()
                self.commands.append(f"AUTH {mechanism}")
                self.auth_attempts += 1
                if mechanism == "PLAIN":
                    if len(parts) >= 3:
                        self._record_plain(base64.b64decode(parts[2]))
                    else:
                        self._send_raw(b"334 ")
                        response = file.readline()
                        if not response:
                            return
                        self._record_plain(base64.b64decode(response.strip()))
                    self._send_raw(self._auth_reply(self._next_auth_status()))
                elif mechanism == "LOGIN":
                    if len(parts) >= 3:
                        self.auth_usernames.append(
                            base64.b64decode(parts[2]).decode("utf-8", "replace")
                        )
                    else:
                        self._send_raw(b"334 VXNlcm5hbWU6")
                        response = file.readline()
                        if not response:
                            return
                        self.auth_usernames.append(
                            base64.b64decode(response.strip()).decode(
                                "utf-8", "replace"
                            )
                        )
                    self._send_raw(b"334 UGFzc3dvcmQ6")
                    response = file.readline()
                    if not response:
                        return
                    self.auth_passwords.append(
                        base64.b64decode(response.strip()).decode(
                            "utf-8", "replace"
                        )
                    )
                    self._send_raw(self._auth_reply(self._next_auth_status()))
                else:
                    self._send_raw(self._auth_reply(self._next_auth_status()))
            elif upper.startswith(b"MAIL FROM"):
                self.commands.append("MAIL FROM")
                self.envelope_from = raw.split(b":", 1)[1].strip().decode(
                    "ascii", "replace"
                ).strip("<>")
                if self.drop_at == "mail":
                    return
                self._send_raw(self.mail_reply)
            elif upper.startswith(b"RCPT TO"):
                self.commands.append("RCPT TO")
                self.envelope_to.append(
                    raw.split(b":", 1)[1]
                    .strip()
                    .decode("ascii", "replace")
                    .strip("<>")
                )
                if self.drop_at == "rcpt":
                    return
                self._send_raw(self.rcpt_reply)
            elif upper == b"DATA":
                self.commands.append("DATA")
                if self.drop_at == "data_cmd":
                    return
                if self.stall_before_data_reply:
                    self._stop_event.wait(self.stall_seconds)
                    return
                self._send_raw(self.data_cmd_reply)
                if not self.data_cmd_reply.startswith(b"354"):
                    continue
                if self.stall_after_data_prompt:
                    self._stop_event.wait(self.stall_seconds)
                    return
                lines: list[bytes] = []
                while True:
                    body_line = file.readline()
                    if not body_line:
                        return
                    if body_line in (b".\r\n", b".\n"):
                        break
                    lines.append(body_line)
                self.raw_data_lines = lines
                self.data_complete = True
                if self.drop_after_terminator:
                    return
                if self.stall_after_terminator:
                    self._stop_event.wait(self.stall_seconds)
                    return
                if self.final_raw is not None:
                    conn.sendall(self.final_raw)
                else:
                    self._send_raw(self.final_reply)
            elif upper.startswith(b"QUIT"):
                self.commands.append("QUIT")
                if self.quit_mode == "drop":
                    return
                if self.quit_mode == "garbage":
                    self._send_raw(b"garbage-quit-reply")
                    return
                self._send_raw(b"221 2.0.0 bye")
                return
            elif upper.startswith(b"RSET") or upper.startswith(b"NOOP"):
                self.commands.append(raw.decode("ascii", "replace").split()[0].upper())
                self._send_raw(b"250 OK")
            else:
                self.commands.append("<unknown>")
                self._send_raw(b"502 5.5.2 command not recognized")

    def _send_ehlo(self) -> None:
        features = ["SIZE 10485760"]
        if not self.implicit_tls and not self._tls_active:
            if self.advertise_starttls:
                features.append("STARTTLS")
        elif self.auth_mechanisms:
            features.append(f"AUTH {self.auth_mechanisms}")
        lines = [b"250-fake.local"]
        for feature in features[:-1]:
            lines.append(b"250-" + feature.encode())
        if features:
            lines.append(b"250 " + features[-1].encode())
        else:
            lines.append(b"250 OK")
        self._send_raw(b"\r\n".join(lines))


def _ready_channel(
    tmp_path: Path,
    *,
    port: int,
    ssl_context: ssl.SSLContext | None = None,
    tls_mode: str = "implicit",
    host: str = "127.0.0.1",
    password: str = _PASSWORD,
    recipient: str = _RECIPIENT,
    sender: str = _SENDER,
    username: str = _USERNAME,
    timeout: float = 2.0,
) -> tuple[EmailChannel, Destination, CredentialsProvider, ChannelConfig]:
    db = tmp_path / "email.db"
    _init(db)
    provider = _provider(db, {}, key=_key())
    config = _email_config(
        host=host,
        port=port,
        tls_mode=tls_mode,
        username=username,
        sender=sender,
        recipient=recipient,
    )
    provider.save_smtp_config(config, password=password)
    channel = EmailChannel(provider, timeout=timeout, ssl_context=ssl_context)
    readiness = channel.readiness(config)
    assert isinstance(readiness, Ready)
    return channel, readiness.destination, provider, config


# --- pair 3: implicit TLS accepted + MIME/envelope + pinned credentials ---


def test_implicit_tls_send_accepts_utf8_multipart_email(
    tls_certs: dict[str, tuple[Path, Path]], tmp_path: Path
) -> None:
    cert, key = tls_certs["good"]
    message = EmailMessage(
        subject="AI News Digest - 2026-12-26 — 摘要",
        text="Plain body line 1.\nSecond line.\n",
        html="<html><body><p>Hello 世界 &amp; friends</p></body></html>",
    )
    with FakeSMTPServer(
        implicit_tls=True, certfile=str(cert), keyfile=str(key)
    ) as server:
        context = _client_ssl_context(cert)
        _channel, destination, provider, _config = _ready_channel(
            tmp_path,
            port=server.port,
            ssl_context=context,
            tls_mode="implicit",
        )
        proxy = SmtpOnlyProvider(provider)
        channel = EmailChannel(proxy, timeout=2.0, ssl_context=context)  # type: ignore[arg-type]
        result = channel.send(message, destination)

    assert result.kind == "accepted"
    assert result.message_id is None
    assert result.error_code is None
    assert result.error_summary is None
    assert result.auth_rejected is False
    assert result == SendResult.accepted(None)

    assert proxy.calls == []
    assert server.error is None
    assert server.tls_established is True
    assert server.tls_failed is False
    assert server.cleartext_auth is False
    assert server.auth_seen is True
    assert server.auth_usernames == [_USERNAME]
    assert server.auth_passwords == [_PASSWORD]
    assert server.envelope_from == _SENDER
    assert server.envelope_to == [_RECIPIENT]
    assert server.data_complete is True
    assert server.commands == [
        "EHLO",
        "AUTH PLAIN",
        "MAIL FROM",
        "RCPT TO",
        "DATA",
        "QUIT",
    ]

    raw = server.message_bytes()
    assert raw.isascii()
    assert _PASSWORD.encode("ascii") not in raw
    parsed = message_from_bytes(raw, policy=email_policy.default)
    assert parsed["From"] == _SENDER
    assert parsed["To"] == _RECIPIENT
    assert parsed["Subject"] == message.subject
    assert parsed["Bcc"] is None
    assert parsed["Cc"] is None
    assert parsed["Reply-To"] is None
    assert parsed.get_content_type() == "multipart/alternative"
    parts = list(parsed.iter_parts())
    assert [part.get_content_type() for part in parts] == [
        "text/plain",
        "text/html",
    ]
    for part in parts:
        assert part.get_content_charset() == "utf-8"
        assert part["Content-Transfer-Encoding"] in (
            "base64",
            "quoted-printable",
            "7bit",
        )
    assert (
        parts[0].get_content().replace("\r\n", "\n").rstrip("\n")
        == message.text.rstrip("\n")
    )
    assert (
        parts[1].get_content().replace("\r\n", "\n").rstrip("\n")
        == message.html.rstrip("\n")
    )


def test_send_uses_only_pinned_snapshot_after_password_rotation(
    tls_certs: dict[str, tuple[Path, Path]], tmp_path: Path
) -> None:
    cert, key = tls_certs["good"]
    message = EmailMessage(
        subject="AI News Digest - 2026-12-26",
        text="Plain\n",
        html="<p>HTML</p>",
    )
    with FakeSMTPServer(
        implicit_tls=True, certfile=str(cert), keyfile=str(key)
    ) as server:
        context = _client_ssl_context(cert)
        db = tmp_path / "email.db"
        _init(db)
        provider = _provider(db, {}, key=_key())
        config = _email_config(
            host="127.0.0.1", port=server.port, tls_mode="implicit"
        )
        provider.save_smtp_config(config, password=_PASSWORD)
        proxy = SmtpOnlyProvider(provider)
        channel = EmailChannel(proxy, timeout=2.0, ssl_context=context)  # type: ignore[arg-type]
        readiness = channel.readiness(config)
        assert isinstance(readiness, Ready)
        destination = readiness.destination
        assert proxy.calls == [("127.0.0.1", server.port)]
        before_version = destination.credential_version

        rotated = "smtp-rotated-secret-1111"
        provider.save_smtp_config(config, password=rotated)
        with pytest.raises(AttributeError):
            destination.routing = {}  # type: ignore[misc]

        result = channel.send(message, destination)
        assert proxy.calls == [("127.0.0.1", server.port)]
        fresh = channel.readiness(config)
        assert isinstance(fresh, Ready)

    assert result.kind == "accepted"
    assert proxy.calls == [("127.0.0.1", server.port), ("127.0.0.1", server.port)]
    assert server.auth_passwords == [_PASSWORD]
    assert rotated not in server.auth_passwords
    assert isinstance(fresh, Ready)
    assert fresh.destination.routing["password"] == rotated
    assert fresh.destination.credential_version != before_version
    assert fresh.destination.fingerprint == destination.fingerprint
    assert destination.fingerprint == email_destination_fingerprint(_RECIPIENT)


def test_send_accepts_rendered_digest_email_from_t6(
    tls_certs: dict[str, tuple[Path, Path]], tmp_path: Path
) -> None:
    cert, key = tls_certs["good"]
    digest = Digest(
        generated_at=datetime(2026, 12, 26, 8, 5, tzinfo=UTC),
        entries=[
            DigestEntry(
                source_kind=SourceKind.JUYA,
                source_id="story-1",
                title="<b>Bold</b> & headline 摘要",
                source_name="Juya",
                source_url="https://example.com/story-1",
                summary="Summary with <script>alert(1)</script>.",
                why_it_matters="Because it matters.",
                background_knowledge="Background.",
                follow_up_action=FollowUpAction.READ,
                confidence_caveat=None,
                language="zh",
            )
        ],
        topics=["AI"],
        timeframe="last 24 hours",
    )
    run = ScheduledRun(
        scheduled_date=date(2026, 12, 26),
        status="generated",
        scheduled_for=datetime(2026, 12, 26, 8, 0, tzinfo=UTC),
        collected_at=datetime(2026, 12, 26, 8, 5, tzinfo=UTC),
        failed_sources=(),
        juya_omitted_count=0,
    )
    message = render_email(digest, run)
    with FakeSMTPServer(
        implicit_tls=True, certfile=str(cert), keyfile=str(key)
    ) as server:
        context = _client_ssl_context(cert)
        channel, destination, _provider_obj, _config = _ready_channel(
            tmp_path, port=server.port, ssl_context=context, tls_mode="implicit"
        )
        result = channel.send(message, destination)

    assert result.kind == "accepted"
    parsed = message_from_bytes(
        server.message_bytes(), policy=email_policy.default
    )
    assert parsed["Subject"] == message.subject
    parts = list(parsed.iter_parts())
    plain = parts[0].get_content().replace("\r\n", "\n").rstrip("\n")
    html = parts[1].get_content().replace("\r\n", "\n").rstrip("\n")
    assert plain == message.text.rstrip("\n")
    assert html == message.html.rstrip("\n")
    assert "<b>Bold</b>" in plain
    assert "<b>Bold</b>" not in html
    assert "&lt;b&gt;Bold&lt;/b&gt;" in html


# --- pair 4: required STARTTLS success ---


def test_required_starttls_authenticates_only_after_verified_tls(
    tls_certs: dict[str, tuple[Path, Path]], tmp_path: Path
) -> None:
    cert, key = tls_certs["good"]
    message = EmailMessage(
        subject="AI News Digest - 2026-12-26",
        text="Plain STARTTLS body\n",
        html="<p>HTML STARTTLS body</p>",
    )
    with FakeSMTPServer(
        implicit_tls=False, certfile=str(cert), keyfile=str(key)
    ) as server:
        context = _client_ssl_context(cert)
        channel, destination, _provider_obj, _config = _ready_channel(
            tmp_path,
            port=server.port,
            ssl_context=context,
            tls_mode="starttls",
        )
        assert destination.routing["tls_mode"] == "starttls"
        result = channel.send(message, destination)

    assert result.kind == "accepted"
    assert server.error is None
    assert server.tls_established is True
    assert server.tls_failed is False
    assert server.cleartext_auth is False
    assert server.auth_seen is True
    assert server.auth_passwords == [_PASSWORD]
    assert server.envelope_from == _SENDER
    assert server.envelope_to == [_RECIPIENT]
    assert server.data_complete is True
    assert server.ehlo_count == 2
    assert server.commands == [
        "EHLO",
        "STARTTLS",
        "EHLO",
        "AUTH PLAIN",
        "MAIL FROM",
        "RCPT TO",
        "DATA",
        "QUIT",
    ]
    parsed = message_from_bytes(
        server.message_bytes(), policy=email_policy.default
    )
    assert parsed["Subject"] == message.subject
    assert parsed["From"] == _SENDER
    assert parsed["To"] == _RECIPIENT


# --- pair 5: TLS downgrade and certificate refusal before AUTH ---


def _plain_message() -> EmailMessage:
    return EmailMessage(
        subject="AI News Digest - 2026-12-26",
        text="Plain body\n",
        html="<p>HTML body</p>",
    )


def _assert_never_authenticated(server: FakeSMTPServer, result: SendResult) -> None:
    assert server.auth_seen is False
    assert server.cleartext_auth is False
    assert server.auth_attempts == 0
    assert server.auth_passwords == []
    assert server.auth_usernames == []
    assert _PASSWORD not in repr(result)
    assert _PASSWORD not in str(result.redacted_error)


def test_starttls_not_advertised_is_refused_before_auth(
    tls_certs: dict[str, tuple[Path, Path]], tmp_path: Path
) -> None:
    cert, key = tls_certs["good"]
    with FakeSMTPServer(
        advertise_starttls=False, certfile=str(cert), keyfile=str(key)
    ) as server:
        context = _client_ssl_context(cert)
        channel, destination, _provider_obj, _config = _ready_channel(
            tmp_path,
            port=server.port,
            ssl_context=context,
            tls_mode="starttls",
        )
        result = channel.send(_plain_message(), destination)

    assert result.kind == "permanent"
    assert result.error_code == "starttls_unsupported"
    assert result.auth_rejected is False
    assert server.tls_established is False
    assert server.connections == 1
    _assert_never_authenticated(server, result)


@pytest.mark.parametrize(
    ("reply", "kind", "error_code"),
    [
        (b"454 4.7.0 temporarily unavailable marker-starttls", "retryable", "temporary_failure"),
        (b"502 5.5.1 command not implemented marker-starttls", "permanent", "starttls_unsupported"),
        (b"504 5.5.4 unrecognized marker-starttls", "permanent", "starttls_unsupported"),
    ],
)
def test_starttls_command_refusal_is_classified_before_auth(
    tls_certs: dict[str, tuple[Path, Path]],
    tmp_path: Path,
    reply: bytes,
    kind: str,
    error_code: str,
) -> None:
    cert, key = tls_certs["good"]
    with FakeSMTPServer(
        keyfile=str(key), certfile=str(cert), starttls_reply=reply
    ) as server:
        context = _client_ssl_context(cert)
        channel, destination, _provider_obj, _config = _ready_channel(
            tmp_path,
            port=server.port,
            ssl_context=context,
            tls_mode="starttls",
        )
        result = channel.send(_plain_message(), destination)

    assert result.kind == kind
    assert result.error_code == error_code
    assert result.auth_rejected is False
    assert "marker-starttls" not in (result.error_summary or "")
    assert server.tls_established is False
    _assert_never_authenticated(server, result)


@pytest.mark.parametrize("tls_mode", ["implicit", "starttls"])
def test_untrusted_certificate_refused_before_auth(
    tls_certs: dict[str, tuple[Path, Path]], tmp_path: Path, tls_mode: str
) -> None:
    server_cert, server_key = tls_certs["untrusted"]
    trusted_cert, _trusted_key = tls_certs["good"]
    with FakeSMTPServer(
        implicit_tls=(tls_mode == "implicit"),
        certfile=str(server_cert),
        keyfile=str(server_key),
    ) as server:
        context = _client_ssl_context(trusted_cert)
        channel, destination, _provider_obj, _config = _ready_channel(
            tmp_path,
            port=server.port,
            ssl_context=context,
            tls_mode=tls_mode,
        )
        result = channel.send(_plain_message(), destination)

    assert result.kind == "permanent"
    assert result.error_code == "certificate_error"
    assert result.auth_rejected is False
    assert server.tls_established is False
    _assert_never_authenticated(server, result)


@pytest.mark.parametrize("tls_mode", ["implicit", "starttls"])
def test_wrong_host_certificate_refused_before_auth(
    tls_certs: dict[str, tuple[Path, Path]], tmp_path: Path, tls_mode: str
) -> None:
    server_cert, server_key = tls_certs["wrong_host"]
    with FakeSMTPServer(
        implicit_tls=(tls_mode == "implicit"),
        certfile=str(server_cert),
        keyfile=str(server_key),
    ) as server:
        context = _client_ssl_context(server_cert)
        channel, destination, _provider_obj, _config = _ready_channel(
            tmp_path,
            port=server.port,
            ssl_context=context,
            tls_mode=tls_mode,
        )
        result = channel.send(_plain_message(), destination)

    assert result.kind == "permanent"
    assert result.error_code == "certificate_error"
    assert result.auth_rejected is False
    assert server.tls_established is False
    _assert_never_authenticated(server, result)


def test_tls_handshake_failure_is_tls_error_before_auth(
    tls_certs: dict[str, tuple[Path, Path]], tmp_path: Path
) -> None:
    cert, key = tls_certs["good"]
    with FakeSMTPServer(
        certfile=str(cert), keyfile=str(key), starttls_garbage=True
    ) as server:
        context = _client_ssl_context(cert)
        channel, destination, _provider_obj, _config = _ready_channel(
            tmp_path,
            port=server.port,
            ssl_context=context,
            tls_mode="starttls",
        )
        result = channel.send(_plain_message(), destination)

    assert result.kind == "permanent"
    assert result.error_code == "tls_error"
    assert result.auth_rejected is False
    assert server.tls_established is False
    _assert_never_authenticated(server, result)


def test_unverified_ssl_context_is_rejected_at_construction_and_before_send(
    tls_certs: dict[str, tuple[Path, Path]], tmp_path: Path
) -> None:
    cert, key = tls_certs["good"]
    bad_contexts: list[ssl.SSLContext] = [ssl._create_unverified_context()]
    no_host = ssl.create_default_context()
    no_host.check_hostname = False
    bad_contexts.append(no_host)
    for bad in bad_contexts:
        with pytest.raises(ValueError):
            EmailChannel(object(), ssl_context=bad)  # type: ignore[arg-type]
        db = tmp_path / "construct.db"
        _init(db)
        provider = _provider(db, {}, key=_key())
        with pytest.raises(ValueError):
            EmailChannel(provider, ssl_context=bad)

    with FakeSMTPServer(
        implicit_tls=True, certfile=str(cert), keyfile=str(key)
    ) as server:
        context = _client_ssl_context(cert)
        channel, destination, _provider_obj, _config = _ready_channel(
            tmp_path,
            port=server.port,
            ssl_context=context,
            tls_mode="implicit",
        )
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        result = channel.send(_plain_message(), destination)

    assert result.kind == "permanent"
    assert result.error_code == "tls_error"
    assert result.auth_rejected is False
    assert server.connections == 0


def test_forged_plaintext_tls_mode_refused_pre_io(tmp_path: Path) -> None:
    with FakeSMTPServer() as server:
        context = ssl.create_default_context()
        channel, destination, _provider_obj, _config = _ready_channel(
            tmp_path,
            port=server.port,
            ssl_context=context,
            tls_mode="implicit",
        )
        forged_routing = {**dict(destination.routing), "tls_mode": "plaintext"}
        forged = Destination(
            fingerprint=destination.fingerprint,
            credential_version=destination.credential_version,
            routing=forged_routing,
        )
        result = channel.send(_plain_message(), forged)

    assert result.kind == "permanent"
    assert result.error_code == "invalid_request"
    assert result.auth_rejected is False
    assert server.connections == 0


# --- pair 6: header and DATA dot-stuffing injection defenses ---


@pytest.mark.parametrize(
    "subject",
    [
        "Good\r\nBcc: evil@example.com",
        "Good\nBcc: evil@example.com",
        "Good\rBcc: evil@example.com",
        "Good\r\n\r\nBody hijack",
        "Good\x00null",
        "Good\x1funit",
        "Good\x7fdel",
    ],
)
def test_header_injection_in_subject_rejected_before_io(
    tls_certs: dict[str, tuple[Path, Path]], tmp_path: Path, subject: str
) -> None:
    cert, key = tls_certs["good"]
    with FakeSMTPServer(
        implicit_tls=True, certfile=str(cert), keyfile=str(key)
    ) as server:
        context = _client_ssl_context(cert)
        channel, destination, _provider_obj, _config = _ready_channel(
            tmp_path,
            port=server.port,
            ssl_context=context,
            tls_mode="implicit",
        )
        result = channel.send(
            EmailMessage(subject=subject, text="Body\n", html="<p>Body</p>"),
            destination,
        )

    assert result.kind == "permanent"
    assert result.error_code == "invalid_request"
    assert result.auth_rejected is False
    assert "evil@example.com" not in repr(result)
    assert server.connections == 0


def test_invalid_message_shape_rejected_before_io(
    tls_certs: dict[str, tuple[Path, Path]], tmp_path: Path
) -> None:
    cert, key = tls_certs["good"]
    with FakeSMTPServer(
        implicit_tls=True, certfile=str(cert), keyfile=str(key)
    ) as server:
        context = _client_ssl_context(cert)
        channel, destination, _provider_obj, _config = _ready_channel(
            tmp_path,
            port=server.port,
            ssl_context=context,
            tls_mode="implicit",
        )
        bad_messages: list[Any] = [
            {"subject": "s", "text": "t", "html": "h"},
            None,
            "not a message",
            EmailMessage(subject=None, text="t", html="h"),  # type: ignore[arg-type]
            EmailMessage(subject="s", text=None, html="h"),  # type: ignore[arg-type]
            EmailMessage(subject="s", text="t", html=123),  # type: ignore[arg-type]
            EmailMessage(
                subject="s", text="lone \ud800 surrogate", html="<p>h</p>"
            ),
        ]
        results = [channel.send(item, destination) for item in bad_messages]

    for result in results:
        assert result.kind == "permanent"
        assert result.error_code == "invalid_request"
        assert result.auth_rejected is False
    assert server.connections == 0


def test_routing_header_injection_rejected_before_io(
    tls_certs: dict[str, tuple[Path, Path]], tmp_path: Path
) -> None:
    cert, key = tls_certs["good"]
    with FakeSMTPServer(
        implicit_tls=True, certfile=str(cert), keyfile=str(key)
    ) as server:
        context = _client_ssl_context(cert)
        channel, destination, _provider_obj, _config = _ready_channel(
            tmp_path,
            port=server.port,
            ssl_context=context,
            tls_mode="implicit",
        )
        base_routing = dict(destination.routing)
        forged_values = [
            {"recipient": "owner@example.com\r\nBcc: evil@example.com"},
            {"sender": "news@example.com\r\nBcc: evil@example.com"},
            {"username": "news\r\nAUTH PLAIN"},
            {"host": "127.0.0.1\r\nMAIL FROM:<evil@example.com>"},
        ]
        results = []
        for update in forged_values:
            forged = Destination(
                fingerprint=destination.fingerprint,
                credential_version=destination.credential_version,
                routing={**base_routing, **update},
            )
            results.append(channel.send(_plain_message(), forged))

    for result in results:
        assert result.kind == "permanent"
        assert result.error_code == "invalid_request"
        assert result.auth_rejected is False
        assert "evil@example.com" not in repr(result)
    assert server.connections == 0


def test_data_dot_stuffing_preserves_leading_dots_in_one_transaction(
    tls_certs: dict[str, tuple[Path, Path]], tmp_path: Path
) -> None:
    cert, key = tls_certs["good"]
    text = (
        "First line\n"
        ".\n"
        "..two dots\n"
        ".leading dot\n"
        "Normal.\n"
        ".\r\n"
        "Last line\n"
    )
    message = EmailMessage(subject="Dot stuffing", text=text, html="<p>dot</p>")
    with FakeSMTPServer(
        implicit_tls=True, certfile=str(cert), keyfile=str(key)
    ) as server:
        context = _client_ssl_context(cert)
        channel, destination, _provider_obj, _config = _ready_channel(
            tmp_path,
            port=server.port,
            ssl_context=context,
            tls_mode="implicit",
        )
        result = channel.send(message, destination)

    assert result.kind == "accepted"
    assert server.data_complete is True
    assert server.commands == [
        "EHLO",
        "AUTH PLAIN",
        "MAIL FROM",
        "RCPT TO",
        "DATA",
        "QUIT",
    ]
    raw_lines = server.raw_data_lines
    assert not any(line == b".\r\n" for line in raw_lines)
    assert b"..\r\n" in raw_lines
    assert b"...two dots\r\n" in raw_lines
    assert b"..leading dot\r\n" in raw_lines
    parsed = message_from_bytes(
        server.message_bytes(), policy=email_policy.default
    )
    parts = list(parsed.iter_parts())
    decoded = parts[0].get_content().replace("\r\n", "\n").rstrip("\n")
    assert decoded == text.replace("\r\n", "\n").rstrip("\n")


# --- pair 7: explicit AUTH rejection vs temporary/other rejection ---


@pytest.mark.parametrize(
    ("mechanisms", "statuses", "expected_attempts"),
    [
        ("PLAIN LOGIN", [535, 535], 2),
        ("LOGIN", [535], 1),
        ("PLAIN", [534], 1),
        ("PLAIN", [530], 1),
    ],
)
def test_explicit_auth_rejection_marks_auth_rejected(
    tls_certs: dict[str, tuple[Path, Path]],
    tmp_path: Path,
    mechanisms: str,
    statuses: list[int],
    expected_attempts: int,
) -> None:
    cert, key = tls_certs["good"]
    with FakeSMTPServer(
        implicit_tls=True,
        certfile=str(cert),
        keyfile=str(key),
        auth_mechanisms=mechanisms,
        auth_statuses=statuses,
    ) as server:
        context = _client_ssl_context(cert)
        channel, destination, _provider_obj, _config = _ready_channel(
            tmp_path,
            port=server.port,
            ssl_context=context,
            tls_mode="implicit",
        )
        result = channel.send(_plain_message(), destination)

    assert result.kind == "permanent"
    assert result.error_code == "auth_rejected"
    assert result.auth_rejected is True
    assert result.message_id is None
    assert result.retry_after is None
    assert server.auth_attempts == expected_attempts
    assert server.data_complete is False
    assert "marker-auth" not in (result.error_summary or "")
    assert _PASSWORD not in repr(result)
    assert _PASSWORD not in str(result.redacted_error)


def test_temporary_auth_failure_is_retryable_without_auth_flag(
    tls_certs: dict[str, tuple[Path, Path]], tmp_path: Path
) -> None:
    cert, key = tls_certs["good"]
    with FakeSMTPServer(
        implicit_tls=True,
        certfile=str(cert),
        keyfile=str(key),
        auth_mechanisms="PLAIN",
        auth_statuses=[454],
    ) as server:
        context = _client_ssl_context(cert)
        channel, destination, _provider_obj, _config = _ready_channel(
            tmp_path,
            port=server.port,
            ssl_context=context,
            tls_mode="implicit",
        )
        result = channel.send(_plain_message(), destination)

    assert result.kind == "retryable"
    assert result.error_code == "temporary_failure"
    assert result.auth_rejected is False
    assert server.data_complete is False
    assert "marker-auth" not in (result.error_summary or "")


@pytest.mark.parametrize("status", [500, 504])
def test_other_auth_5xx_is_permanent_without_auth_flag(
    tls_certs: dict[str, tuple[Path, Path]], tmp_path: Path, status: int
) -> None:
    cert, key = tls_certs["untrusted"]
    good_cert, _good_key = tls_certs["good"]
    with FakeSMTPServer(
        implicit_tls=True,
        certfile=str(cert),
        keyfile=str(key),
        auth_mechanisms="PLAIN",
        auth_statuses=[status],
    ) as server:
        context = _client_ssl_context(cert)
        channel, destination, _provider_obj, _config = _ready_channel(
            tmp_path,
            port=server.port,
            ssl_context=context,
            tls_mode="implicit",
        )
        result = channel.send(_plain_message(), destination)

    assert result.kind == "permanent"
    assert result.error_code == "provider_rejected"
    assert result.auth_rejected is False
    assert server.auth_seen is True
    assert server.data_complete is False


def test_missing_authentication_extension_is_permanent_without_auth_flag(
    tls_certs: dict[str, tuple[Path, Path]], tmp_path: Path
) -> None:
    cert, key = tls_certs["good"]
    with FakeSMTPServer(
        implicit_tls=True,
        certfile=str(cert),
        keyfile=str(key),
        auth_mechanisms="",
    ) as server:
        context = _client_ssl_context(cert)
        channel, destination, _provider_obj, _config = _ready_channel(
            tmp_path,
            port=server.port,
            ssl_context=context,
            tls_mode="implicit",
        )
        result = channel.send(_plain_message(), destination)

    assert result.kind == "permanent"
    assert result.error_code == "provider_rejected"
    assert result.auth_rejected is False
    assert server.auth_seen is False
    assert server.auth_attempts == 0
    assert server.data_complete is False


def test_unsupported_auth_mechanism_never_sends_password_or_marks_auth_flag(
    tls_certs: dict[str, tuple[Path, Path]], tmp_path: Path
) -> None:
    cert, key = tls_certs["good"]
    with FakeSMTPServer(
        implicit_tls=True,
        certfile=str(cert),
        keyfile=str(key),
        auth_mechanisms="XOAUTH2",
    ) as server:
        context = _client_ssl_context(cert)
        channel, destination, _provider_obj, _config = _ready_channel(
            tmp_path,
            port=server.port,
            ssl_context=context,
            tls_mode="implicit",
        )
        result = channel.send(_plain_message(), destination)

    assert result.kind == "permanent"
    assert result.error_code == "provider_rejected"
    assert result.auth_rejected is False
    assert server.auth_attempts == 0
    assert server.auth_passwords == []
    assert server.data_complete is False


@pytest.mark.parametrize("status", [530, 535])
def test_530_or_535_outside_auth_is_not_password_rejection(
    tls_certs: dict[str, tuple[Path, Path]], tmp_path: Path, status: int
) -> None:
    cert, key = tls_certs["good"]
    reply = f"{status} 5.7.0 marker-envelope".encode()
    with FakeSMTPServer(
        implicit_tls=True,
        certfile=str(cert),
        keyfile=str(key),
        mail_reply=reply,
    ) as server:
        context = _client_ssl_context(cert)
        channel, destination, _provider_obj, _config = _ready_channel(
            tmp_path,
            port=server.port,
            ssl_context=context,
            tls_mode="implicit",
        )
        result = channel.send(_plain_message(), destination)

    assert result.kind == "permanent"
    assert result.auth_rejected is False
    assert result.error_code is not None
    assert result.error_code != "auth_rejected"
    assert "marker-envelope" not in (result.error_summary or "")
    assert server.auth_seen is True
    assert server.data_complete is False


# --- pair 8: definitive 4xx/5xx by stage incl final ---


def _assert_safe_result(result: SendResult, *markers: str) -> None:
    assert result.error_code is not None
    assert result.error_code in ERROR_CODES
    assert result.error_summary
    for marker in markers:
        assert marker not in result.error_summary
        assert marker not in (result.redacted_error or "")
    assert _PASSWORD not in repr(result)
    assert _PASSWORD not in (result.redacted_error or "")


@pytest.mark.parametrize(
    ("reply", "kind", "error_code"),
    [
        (b"451 4.3.0 marker-mail", "retryable", "temporary_failure"),
        (b"421 4.7.0 marker-mail", "retryable", "temporary_failure"),
        (b"550 5.1.0 marker-mail", "permanent", "sender_rejected"),
        (b"553 5.1.3 marker-mail", "permanent", "sender_rejected"),
    ],
)
def test_mail_from_rejection_classified_by_stage(
    tls_certs: dict[str, tuple[Path, Path]],
    tmp_path: Path,
    reply: bytes,
    kind: str,
    error_code: str,
) -> None:
    cert, key = tls_certs["good"]
    with FakeSMTPServer(
        implicit_tls=True,
        certfile=str(cert),
        keyfile=str(key),
        mail_reply=reply,
    ) as server:
        context = _client_ssl_context(cert)
        channel, destination, _provider_obj, _config = _ready_channel(
            tmp_path,
            port=server.port,
            ssl_context=context,
            tls_mode="implicit",
        )
        result = channel.send(_plain_message(), destination)

    assert result.kind == kind
    assert result.error_code == error_code
    assert result.auth_rejected is False
    assert server.data_complete is False
    assert "RCPT TO" not in server.commands
    _assert_safe_result(result, "marker-mail")


@pytest.mark.parametrize(
    ("reply", "kind", "error_code"),
    [
        (b"450 4.2.0 marker-rcpt", "retryable", "temporary_failure"),
        (b"452 4.2.2 marker-rcpt", "retryable", "temporary_failure"),
        (b"550 5.1.1 marker-rcpt", "permanent", "recipient_rejected"),
        (b"552 5.2.2 marker-rcpt", "permanent", "recipient_rejected"),
    ],
)
def test_rcpt_to_rejection_classified_by_stage(
    tls_certs: dict[str, tuple[Path, Path]],
    tmp_path: Path,
    reply: bytes,
    kind: str,
    error_code: str,
) -> None:
    cert, key = tls_certs["good"]
    with FakeSMTPServer(
        implicit_tls=True,
        certfile=str(cert),
        keyfile=str(key),
        rcpt_reply=reply,
    ) as server:
        context = _client_ssl_context(cert)
        channel, destination, _provider_obj, _config = _ready_channel(
            tmp_path,
            port=server.port,
            ssl_context=context,
            tls_mode="implicit",
        )
        result = channel.send(_plain_message(), destination)

    assert result.kind == kind
    assert result.error_code == error_code
    assert result.auth_rejected is False
    assert server.data_complete is False
    assert "DATA" not in server.commands
    _assert_safe_result(result, "marker-rcpt")


def test_rcpt_251_is_accepted(tls_certs: dict[str, tuple[Path, Path]], tmp_path: Path) -> None:
    cert, key = tls_certs["good"]
    with FakeSMTPServer(
        implicit_tls=True,
        certfile=str(cert),
        keyfile=str(key),
        rcpt_reply=b"251 2.1.5 user not local; will forward marker-rcpt",
    ) as server:
        context = _client_ssl_context(cert)
        channel, destination, _provider_obj, _config = _ready_channel(
            tmp_path,
            port=server.port,
            ssl_context=context,
            tls_mode="implicit",
        )
        result = channel.send(_plain_message(), destination)

    assert result.kind == "accepted"
    assert server.data_complete is True


@pytest.mark.parametrize(
    ("reply", "kind", "error_code"),
    [
        (b"451 4.3.0 marker-data", "retryable", "temporary_failure"),
        (b"554 5.5.1 marker-data", "permanent", "message_rejected"),
        (b"503 5.5.1 marker-data", "permanent", "message_rejected"),
    ],
)
def test_data_prompt_rejection_classified_by_stage(
    tls_certs: dict[str, tuple[Path, Path]],
    tmp_path: Path,
    reply: bytes,
    kind: str,
    error_code: str,
) -> None:
    cert, key = tls_certs["good"]
    with FakeSMTPServer(
        implicit_tls=True,
        certfile=str(cert),
        keyfile=str(key),
        data_cmd_reply=reply,
    ) as server:
        context = _client_ssl_context(cert)
        channel, destination, _provider_obj, _config = _ready_channel(
            tmp_path,
            port=server.port,
            ssl_context=context,
            tls_mode="implicit",
        )
        result = channel.send(_plain_message(), destination)

    assert result.kind == kind
    assert result.error_code == error_code
    assert result.auth_rejected is False
    assert server.data_complete is False
    _assert_safe_result(result, "marker-data")


@pytest.mark.parametrize(
    ("reply", "kind", "error_code"),
    [
        (b"451 4.3.0 marker-final", "retryable", "temporary_failure"),
        (b"452 4.3.1 marker-final", "retryable", "temporary_failure"),
        (b"554 5.5.0 marker-final", "permanent", "message_rejected"),
        (b"552 5.3.4 marker-final", "permanent", "message_rejected"),
    ],
)
def test_final_reply_rejection_classified_by_stage(
    tls_certs: dict[str, tuple[Path, Path]],
    tmp_path: Path,
    reply: bytes,
    kind: str,
    error_code: str,
) -> None:
    cert, key = tls_certs["good"]
    with FakeSMTPServer(
        implicit_tls=True,
        certfile=str(cert),
        keyfile=str(key),
        final_reply=reply,
    ) as server:
        context = _client_ssl_context(cert)
        channel, destination, _provider_obj, _config = _ready_channel(
            tmp_path,
            port=server.port,
            ssl_context=context,
            tls_mode="implicit",
        )
        result = channel.send(_plain_message(), destination)

    assert result.kind == kind
    assert result.error_code == error_code
    assert result.auth_rejected is False
    assert server.data_complete is True
    _assert_safe_result(result, "marker-final")


@pytest.mark.parametrize(
    ("greeting", "kind", "error_code"),
    [
        (b"421 4.3.2 marker-greeting", "retryable", "temporary_failure"),
        (b"554 5.7.1 marker-greeting", "permanent", "provider_rejected"),
        (b"garbage-not-a-code marker-greeting", "permanent", "invalid_response"),
    ],
)
@pytest.mark.parametrize("tls_mode", ["implicit", "starttls"])
def test_connect_greeting_rejection_classified(
    tls_certs: dict[str, tuple[Path, Path]],
    tmp_path: Path,
    greeting: bytes,
    kind: str,
    error_code: str,
    tls_mode: str,
) -> None:
    cert, key = tls_certs["good"]
    with FakeSMTPServer(
        implicit_tls=(tls_mode == "implicit"),
        certfile=str(cert),
        keyfile=str(key),
        greeting=greeting,
    ) as server:
        context = _client_ssl_context(cert)
        channel, destination, _provider_obj, _config = _ready_channel(
            tmp_path,
            port=server.port,
            ssl_context=context,
            tls_mode=tls_mode,
        )
        result = channel.send(_plain_message(), destination)

    assert result.kind == kind
    assert result.error_code == error_code
    assert result.auth_rejected is False
    assert server.auth_seen is False
    assert server.data_complete is False
    _assert_safe_result(result, "marker-greeting", "garbage-not-a-code")


@pytest.mark.parametrize(
    ("server_kwargs", "expected_commands"),
    [
        ({"data_cmd_reply": b"250 marker-unexpected"}, ["EHLO", "AUTH PLAIN", "MAIL FROM", "RCPT TO", "DATA"]),
        ({"mail_reply": b"354 marker-unexpected"}, ["EHLO", "AUTH PLAIN", "MAIL FROM"]),
        ({"rcpt_reply": b"200 marker-unexpected"}, ["EHLO", "AUTH PLAIN", "MAIL FROM", "RCPT TO"]),
    ],
)
def test_unexpected_pre_submit_codes_fail_closed_as_invalid_response(
    tls_certs: dict[str, tuple[Path, Path]],
    tmp_path: Path,
    server_kwargs: dict[str, Any],
    expected_commands: list[str],
) -> None:
    cert, key = tls_certs["good"]
    with FakeSMTPServer(
        implicit_tls=True, certfile=str(cert), keyfile=str(key), **server_kwargs
    ) as server:
        context = _client_ssl_context(cert)
        channel, destination, _provider_obj, _config = _ready_channel(
            tmp_path,
            port=server.port,
            ssl_context=context,
            tls_mode="implicit",
        )
        result = channel.send(_plain_message(), destination)

    assert result.kind == "permanent"
    assert result.error_code == "invalid_response"
    assert result.auth_rejected is False
    assert server.data_complete is False
    assert server.commands[: len(expected_commands)] == expected_commands
    _assert_safe_result(result, "marker-unexpected")


# --- pair 9: pre-submit disconnect safe retry ---


@pytest.mark.parametrize(
    ("tls_mode", "drop_at"),
    [
        ("implicit", "ehlo"),
        ("implicit", "auth"),
        ("implicit", "mail"),
        ("implicit", "rcpt"),
        ("implicit", "data_cmd"),
        ("starttls", "ehlo"),
        ("starttls", "starttls"),
        ("starttls", "auth"),
        ("starttls", "rcpt"),
        ("starttls", "data_cmd"),
    ],
)
def test_presubmit_disconnect_is_retryable_not_unknown(
    tls_certs: dict[str, tuple[Path, Path]],
    tmp_path: Path,
    tls_mode: str,
    drop_at: str,
) -> None:
    cert, key = tls_certs["good"]
    with FakeSMTPServer(
        implicit_tls=(tls_mode == "implicit"),
        certfile=str(cert),
        keyfile=str(key),
        drop_at=drop_at,
    ) as server:
        context = _client_ssl_context(cert)
        channel, destination, _provider_obj, _config = _ready_channel(
            tmp_path,
            port=server.port,
            ssl_context=context,
            tls_mode=tls_mode,
        )
        result = channel.send(_plain_message(), destination)

    assert result.kind == "retryable"
    assert result.error_code == "connection_lost"
    assert result.auth_rejected is False
    assert result.message_id is None
    assert result.retry_after is None
    assert server.data_complete is False
    _assert_safe_result(result)


@pytest.mark.parametrize("tls_mode", ["implicit", "starttls"])
def test_connection_refused_is_retryable(
    tls_certs: dict[str, tuple[Path, Path]], tmp_path: Path, tls_mode: str
) -> None:
    cert, _key = tls_certs["good"]
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        probe.bind(("127.0.0.1", 0))
        closed_port = probe.getsockname()[1]
    finally:
        probe.close()
    context = _client_ssl_context(cert)
    channel, destination, _provider_obj, _config = _ready_channel(
        tmp_path,
        port=closed_port,
        ssl_context=context,
        tls_mode=tls_mode,
        timeout=2.0,
    )

    result = channel.send(_plain_message(), destination)

    assert result.kind == "retryable"
    assert result.error_code in ("connection_refused", "timeout")
    assert result.auth_rejected is False
    _assert_safe_result(result)


def test_timeout_waiting_for_data_prompt_is_retryable(
    tls_certs: dict[str, tuple[Path, Path]], tmp_path: Path
) -> None:
    cert, key = tls_certs["good"]
    with FakeSMTPServer(
        implicit_tls=True,
        certfile=str(cert),
        keyfile=str(key),
        stall_before_data_reply=True,
        stall_seconds=5.0,
    ) as server:
        context = _client_ssl_context(cert)
        channel, destination, _provider_obj, _config = _ready_channel(
            tmp_path,
            port=server.port,
            ssl_context=context,
            tls_mode="implicit",
            timeout=0.4,
        )
        result = channel.send(_plain_message(), destination)

    assert result.kind == "retryable"
    assert result.error_code == "connection_lost"
    assert result.auth_rejected is False
    assert server.data_complete is False
    _assert_safe_result(result)


def test_timeout_writing_body_before_terminator_is_retryable(
    tls_certs: dict[str, tuple[Path, Path]], tmp_path: Path
) -> None:
    cert, key = tls_certs["good"]
    large_text = "A" * 4_000_000 + "\n"
    message = EmailMessage(
        subject="Large body", text=large_text, html="<p>large</p>"
    )
    with FakeSMTPServer(
        implicit_tls=True,
        certfile=str(cert),
        keyfile=str(key),
        stall_after_data_prompt=True,
        stall_seconds=5.0,
    ) as server:
        context = _client_ssl_context(cert)
        channel, destination, _provider_obj, _config = _ready_channel(
            tmp_path,
            port=server.port,
            ssl_context=context,
            tls_mode="implicit",
            timeout=0.5,
        )
        result = channel.send(message, destination)

    assert result.kind == "retryable"
    assert result.error_code in ("connection_lost", "timeout", "connection_error")
    assert result.auth_rejected is False
    assert server.data_complete is False
    assert "DATA" in server.commands
    _assert_safe_result(result)


@pytest.mark.parametrize(
    ("server_kwargs", "allowed_commands"),
    [
        ({"mail_reply": b"garbage-mail-reply\r\n"}, ["EHLO", "AUTH PLAIN", "MAIL FROM"]),
        ({"data_cmd_reply": b"garbage-data-reply\r\n"}, ["EHLO", "AUTH PLAIN", "MAIL FROM", "RCPT TO", "DATA"]),
    ],
)
def test_malformed_presubmit_response_fails_closed_permanent(
    tls_certs: dict[str, tuple[Path, Path]],
    tmp_path: Path,
    server_kwargs: dict[str, Any],
    allowed_commands: list[str],
) -> None:
    cert, key = tls_certs["good"]
    with FakeSMTPServer(
        implicit_tls=True, certfile=str(cert), keyfile=str(key), **server_kwargs
    ) as server:
        context = _client_ssl_context(cert)
        channel, destination, _provider_obj, _config = _ready_channel(
            tmp_path,
            port=server.port,
            ssl_context=context,
            tls_mode="implicit",
        )
        result = channel.send(_plain_message(), destination)

    assert result.kind == "permanent"
    assert result.error_code == "invalid_response"
    assert result.auth_rejected is False
    assert server.data_complete is False
    assert server.commands[: len(allowed_commands)] == allowed_commands
    assert "garbage" not in (result.error_summary or "")


# --- pair 10: ambiguous post-submit outcomes and teardown ---


def test_drop_after_terminator_is_unknown_not_retryable(
    tls_certs: dict[str, tuple[Path, Path]], tmp_path: Path
) -> None:
    cert, key = tls_certs["good"]
    with FakeSMTPServer(
        implicit_tls=True,
        certfile=str(cert),
        keyfile=str(key),
        drop_after_terminator=True,
    ) as server:
        context = _client_ssl_context(cert)
        channel, destination, _provider_obj, _config = _ready_channel(
            tmp_path,
            port=server.port,
            ssl_context=context,
            tls_mode="implicit",
        )
        result = channel.send(_plain_message(), destination)

    assert result.kind == "unknown"
    assert result.error_code == "unknown_outcome"
    assert result.auth_rejected is False
    assert result.message_id is None
    assert result.retry_after is None
    assert server.data_complete is True
    _assert_safe_result(result)


def test_timeout_after_terminator_is_unknown_not_retryable(
    tls_certs: dict[str, tuple[Path, Path]], tmp_path: Path
) -> None:
    cert, key = tls_certs["good"]
    with FakeSMTPServer(
        implicit_tls=True,
        certfile=str(cert),
        keyfile=str(key),
        stall_after_terminator=True,
        stall_seconds=5.0,
    ) as server:
        context = _client_ssl_context(cert)
        channel, destination, _provider_obj, _config = _ready_channel(
            tmp_path,
            port=server.port,
            ssl_context=context,
            tls_mode="implicit",
            timeout=0.4,
        )
        result = channel.send(_plain_message(), destination)

    assert result.kind == "unknown"
    assert result.error_code == "unknown_outcome"
    assert result.auth_rejected is False
    assert server.data_complete is True
    _assert_safe_result(result)


@pytest.mark.parametrize(
    ("final_raw", "marker"),
    [
        (b"OK-no-code marker-final-unclear\r\n", "marker-final-unclear"),
        (b"xyz marker-final-unclear\r\n", "marker-final-unclear"),
        (b"354 continue marker-final-unclear\r\n", "marker-final-unclear"),
        (b"350 unexpected marker-final-unclear\r\n", "marker-final-unclear"),
        (b"259 unexpected marker-final-unclear\r\n", "marker-final-unclear"),
        (b"250 " + b"x" * 9000 + b"\r\n", "xxx"),
    ],
)
def test_unclear_or_malformed_final_reply_is_unknown(
    tls_certs: dict[str, tuple[Path, Path]],
    tmp_path: Path,
    final_raw: bytes,
    marker: str,
) -> None:
    cert, key = tls_certs["good"]
    with FakeSMTPServer(
        implicit_tls=True,
        certfile=str(cert),
        keyfile=str(key),
        final_raw=final_raw,
        quit_mode="drop",
    ) as server:
        context = _client_ssl_context(cert)
        channel, destination, _provider_obj, _config = _ready_channel(
            tmp_path,
            port=server.port,
            ssl_context=context,
            tls_mode="implicit",
        )
        result = channel.send(_plain_message(), destination)

    assert result.kind == "unknown"
    assert result.error_code == "response_unclear"
    assert result.auth_rejected is False
    assert result.message_id is None
    assert result.retry_after is None
    assert server.data_complete is True
    assert marker not in (result.error_summary or "")
    _assert_safe_result(result)


@pytest.mark.parametrize("quit_mode", ["normal", "drop", "garbage"])
def test_teardown_failure_cannot_overturn_accepted_250(
    tls_certs: dict[str, tuple[Path, Path]], tmp_path: Path, quit_mode: str
) -> None:
    cert, key = tls_certs["good"]
    with FakeSMTPServer(
        implicit_tls=True,
        certfile=str(cert),
        keyfile=str(key),
        quit_mode=quit_mode,
    ) as server:
        context = _client_ssl_context(cert)
        channel, destination, _provider_obj, _config = _ready_channel(
            tmp_path,
            port=server.port,
            ssl_context=context,
            tls_mode="implicit",
        )
        result = channel.send(_plain_message(), destination)

    assert result == SendResult.accepted(None)
    assert result.kind == "accepted"
    assert result.auth_rejected is False
    assert server.data_complete is True


@pytest.mark.parametrize(
    ("exc", "expected_code"),
    [
        (TimeoutError("timed out"), "timeout"),
        (ConnectionResetError("reset"), "connection_lost"),
    ],
)
def test_starttls_transient_oserror_is_retryable(
    tls_certs: dict[str, tuple[Path, Path]],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    exc: BaseException,
    expected_code: str,
) -> None:
    import smtplib

    cert, key = tls_certs["good"]
    with FakeSMTPServer(certfile=str(cert), keyfile=str(key)) as server:
        context = _client_ssl_context(cert)
        channel, destination, _provider_obj, _config = _ready_channel(
            tmp_path,
            port=server.port,
            ssl_context=context,
            tls_mode="starttls",
        )

        def raise_exc(self, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003
            raise exc

        monkeypatch.setattr(smtplib.SMTP, "starttls", raise_exc)
        result = channel.send(_plain_message(), destination)

    assert result.kind == "retryable"
    assert result.error_code == expected_code
    assert result.auth_rejected is False
    assert server.tls_established is False


@pytest.mark.parametrize(
    ("exc", "expected_code"),
    [
        (ssl.SSLCertVerificationError("bad cert"), "certificate_error"),
        (ssl.CertificateError("bad cert"), "certificate_error"),
        (ssl.SSLError("handshake failed"), "tls_error"),
    ],
)
def test_starttls_ssl_errors_remain_permanent(
    tls_certs: dict[str, tuple[Path, Path]],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    exc: BaseException,
    expected_code: str,
) -> None:
    import smtplib

    cert, key = tls_certs["good"]
    with FakeSMTPServer(certfile=str(cert), keyfile=str(key)) as server:
        context = _client_ssl_context(cert)
        channel, destination, _provider_obj, _config = _ready_channel(
            tmp_path,
            port=server.port,
            ssl_context=context,
            tls_mode="starttls",
        )

        def raise_exc(self, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003
            raise exc

        monkeypatch.setattr(smtplib.SMTP, "starttls", raise_exc)
        result = channel.send(_plain_message(), destination)

    assert result.kind == "permanent"
    assert result.error_code == expected_code
    assert result.auth_rejected is False
    assert server.tls_established is False
