"""Delivery credential tests (scheduled digest delivery T7)."""

from __future__ import annotations

import dataclasses
import json
import sqlite3
from pathlib import Path

import pytest
from cryptography.fernet import Fernet

from ai_news_agent import credential_health as health_module
from ai_news_agent import credentials as credentials_module
from ai_news_agent.credentials import (
    CREDENTIAL_ENV_NAMES,
    LLM_ENV_NAMES,
    CredentialsProvider,
    MissingSecretKeyError,
)
from ai_news_agent.storage import DigestStore

_DELIVERY_NAMES = (
    "SMTP_PASSWORD",
    "WECOM_WEBHOOK_URL",
    "TWILIO_ACCOUNT_SID",
    "TWILIO_AUTH_TOKEN",
)
_EXISTING_CREDENTIAL_NAMES = [
    "GITHUB_TOKEN",
    "HUGGINGFACE_TOKEN",
    "ZHIHU_ACCESS_SECRET",
    "BILIBILI_SESSDATA",
    "BILIBILI_BILI_JCT",
    "BILIBILI_BUVID3",
    "llm",
]


def _init(db_path: Path) -> None:
    DigestStore(db_path).init_schema()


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


def _delivery_names() -> tuple[str, ...]:
    names = getattr(credentials_module, "DELIVERY_CREDENTIAL_NAMES", None)
    assert names == _DELIVERY_NAMES
    return names


def _require(obj: object, name: str):
    attr = getattr(obj, name, None)
    assert callable(attr), f"{name} is missing"
    return attr


def _raw_secrets(db_path: Path) -> dict[str, str]:
    con = sqlite3.connect(db_path)
    try:
        return dict(con.execute("SELECT name, ciphertext FROM secrets").fetchall())
    finally:
        con.close()


def _email_settings_row(db_path: Path) -> dict:
    con = sqlite3.connect(db_path)
    try:
        row = con.execute(
            "SELECT settings_json, enabled, destination_fingerprint, confirmed_at "
            "FROM delivery_channels WHERE channel = 'email'"
        ).fetchone()
    finally:
        con.close()
    assert row is not None
    return {
        "settings": json.loads(row[0]),
        "enabled": row[1],
        "destination_fingerprint": row[2],
        "confirmed_at": row[3],
    }


# --- pair 1: encrypted CRUD, precedence, isolated unreadability, compatibility ---


def test_delivery_credential_names_export_and_existing_names_unchanged() -> None:
    assert _delivery_names() == _DELIVERY_NAMES
    assert CREDENTIAL_ENV_NAMES == (
        "GITHUB_TOKEN",
        "HUGGINGFACE_TOKEN",
        "ZHIHU_ACCESS_SECRET",
        "BILIBILI_SESSDATA",
        "BILIBILI_BILI_JCT",
        "BILIBILI_BUVID3",
    )
    assert LLM_ENV_NAMES == ("OPENAI_API_KEY", "OPENAI_BASE_URL", "OPENAI_MODEL")
    from ai_news_agent.credential_tests import TESTABLE_CREDENTIAL_NAMES

    assert TESTABLE_CREDENTIAL_NAMES == frozenset(
        {"GITHUB_TOKEN", "HUGGINGFACE_TOKEN", "ZHIHU_ACCESS_SECRET", "llm"}
    )


def test_statuses_output_unchanged_after_delivery_secrets_are_saved(tmp_path: Path) -> None:
    db = tmp_path / "status.db"
    _init(db)
    key = _key()
    provider = _provider(db, {}, key=key)
    for index, name in enumerate(_delivery_names()):
        provider.save(name, f"status-secret-{index}")

    rows = provider.statuses()
    assert [row.name for row in rows] == _EXISTING_CREDENTIAL_NAMES
    assert all(row.name not in _DELIVERY_NAMES for row in rows)
    assert [dataclasses.asdict(row) for row in rows] == [
        {
            "name": "GITHUB_TOKEN",
            "status": "unset",
            "last4": None,
            "version": None,
        },
        {
            "name": "HUGGINGFACE_TOKEN",
            "status": "unset",
            "last4": None,
            "version": None,
        },
        {
            "name": "ZHIHU_ACCESS_SECRET",
            "status": "unset",
            "last4": None,
            "version": None,
        },
        {
            "name": "BILIBILI_SESSDATA",
            "status": "unset",
            "last4": None,
            "version": None,
        },
        {
            "name": "BILIBILI_BILI_JCT",
            "status": "unset",
            "last4": None,
            "version": None,
        },
        {
            "name": "BILIBILI_BUVID3",
            "status": "unset",
            "last4": None,
            "version": None,
        },
        {
            "name": "llm",
            "status": "unset",
            "last4": None,
            "version": None,
        },
    ]


@pytest.mark.parametrize("name", _DELIVERY_NAMES)
def test_delivery_secret_saves_resolves_and_deletes_like_existing(
    tmp_path: Path, name: str
) -> None:
    db = tmp_path / f"crud-{name}.db"
    _init(db)
    key = _key()
    env_value = f"env-value-{name}-1234"
    provider = _provider(db, {name: env_value}, key=key)

    assert provider.resolve(name).status == "env"
    secret = f"ui-secret-{name}-9999"
    provider.save(name, secret)

    ciphertext = _raw_secrets(db)[name]
    assert secret not in ciphertext
    resolved = provider.resolve(name)
    assert resolved.status == "ui"
    assert resolved.value == secret
    assert resolved.last4 == "9999"
    assert resolved.version is not None
    assert len(resolved.version) == 16

    provider.delete(name)
    after = provider.resolve(name)
    assert after.status == "env"
    assert after.value == env_value


@pytest.mark.parametrize("name", _DELIVERY_NAMES)
def test_delivery_secret_save_without_secret_key_raises(
    tmp_path: Path, name: str
) -> None:
    db = tmp_path / f"nokey-{name}.db"
    _init(db)
    provider = _provider(db, {}, key=None)
    with pytest.raises(MissingSecretKeyError):
        provider.save(name, "value")
    assert _raw_secrets(db) == {}


def test_unreadable_delivery_secret_blocks_only_its_own_channel(tmp_path: Path) -> None:
    db = tmp_path / "unreadable.db"
    _init(db)
    writer = _provider(db, {}, key=_key())
    writer.save("SMTP_PASSWORD", "smtp-stored-secret-1111")
    writer.save("TWILIO_AUTH_TOKEN", "twilio-stored-token-2222")

    reader_env = {
        "SMTP_PASSWORD": "env-smtp-must-not-fallback",
        "WECOM_WEBHOOK_URL": "https://env.example/hook-3333",
        "TWILIO_ACCOUNT_SID": "ACenv-sid-4444",
        "TWILIO_AUTH_TOKEN": "env-token-must-not-fallback",
    }
    for reader in (
        _provider(db, reader_env, key=_key()),
        _provider(db, reader_env, key=None),
    ):
        smtp = reader.resolve("SMTP_PASSWORD")
        assert smtp.status == "unreadable"
        assert smtp.value is None
        assert smtp.version is not None and len(smtp.version) == 16

        token = reader.resolve("TWILIO_AUTH_TOKEN")
        assert token.status == "unreadable"
        assert token.value is None

        sid = reader.resolve("TWILIO_ACCOUNT_SID")
        assert sid.status == "env"
        assert sid.value == "ACenv-sid-4444"

        wecom = reader.resolve("WECOM_WEBHOOK_URL")
        assert wecom.status == "env"
        assert wecom.value == "https://env.example/hook-3333"


def test_delivery_statuses_report_only_set_unset_unreadable_without_values(
    tmp_path: Path,
) -> None:
    db = tmp_path / "delivery-status.db"
    _init(db)
    writer = _provider(db, {}, key=_key())
    writer.save("SMTP_PASSWORD", "smtp-status-secret-aaaa")
    writer.save("WECOM_WEBHOOK_URL", "https://wecom.invalid/hook-bbbb")

    reader = _provider(
        db,
        {
            "TWILIO_ACCOUNT_SID": "ACenv-sid-cccc",
            "SMTP_PASSWORD": "env-smtp-should-not-win",
            "WECOM_WEBHOOK_URL": "https://env.invalid/should-not-win",
        },
        key=_key(),
    )
    statuses = _require(reader, "delivery_statuses")()
    assert [(row.name, row.status) for row in statuses] == [
        ("SMTP_PASSWORD", "unreadable"),
        ("WECOM_WEBHOOK_URL", "unreadable"),
        ("TWILIO_ACCOUNT_SID", "set"),
        ("TWILIO_AUTH_TOKEN", "unset"),
    ]
    for row in statuses:
        assert {field.name for field in dataclasses.fields(row)} == {"name", "status"}
    rendered = repr([dataclasses.asdict(row) for row in statuses])
    for secret in (
        "smtp-status-secret-aaaa",
        "hook-bbbb",
        "ACenv-sid-cccc",
        "env-smtp-should-not-win",
    ):
        assert secret not in rendered


def test_get_settings_credentials_output_unchanged_with_delivery_secrets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fastapi.testclient import TestClient

    from ai_news_agent.api.app import create_app
    from ai_news_agent.services.composition import build_application

    for name in _DELIVERY_NAMES:
        monkeypatch.delenv(name, raising=False)
    key = _key()
    monkeypatch.setenv("AI_NEWS_AGENT_SECRET_KEY", key)
    db = tmp_path / "settings-compat.db"
    application = build_application(fake=True, db_path=db)
    client = TestClient(create_app(application), client=("127.0.0.1", 50000))
    application.credentials_service.save(
        "WECOM_WEBHOOK_URL", "https://wecom.invalid/hook-secret-value"
    )

    body = client.get("/api/v1/settings/credentials").json()
    assert [row["name"] for row in body["credentials"]] == _EXISTING_CREDENTIAL_NAMES
    assert "hook-secret-value" not in str(body)
    assert set(body) == {"credentials", "secret_key_configured", "llm_config"}


@pytest.mark.parametrize("client_host", ["127.0.0.1", "203.0.113.10"])
def test_legacy_settings_credentials_routes_404_for_delivery_names(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    client_host: str,
) -> None:
    from fastapi.testclient import TestClient

    from ai_news_agent.access import AccessConfig
    from ai_news_agent.api.app import create_app
    from ai_news_agent.services.composition import build_application

    monkeypatch.setenv("AI_NEWS_AGENT_SECRET_KEY", _key())
    for name in _DELIVERY_NAMES:
        monkeypatch.delenv(name, raising=False)
    db = tmp_path / f"legacy-404-{client_host}.db"
    application = build_application(
        fake=True,
        db_path=db,
        access=AccessConfig(remote=True, access_token="owner-token"),
    )
    client = TestClient(create_app(application), client=(client_host, 50000))
    headers = {"Authorization": "Bearer owner-token"}
    before_secrets = _raw_secrets(db)
    before_email = _email_settings_row(db)

    for name in _DELIVERY_NAMES:
        put = client.put(
            f"/api/v1/settings/credentials/{name}",
            json={"value": "must-not-save"},
            headers=headers,
        )
        assert put.status_code == 404
        delete = client.delete(
            f"/api/v1/settings/credentials/{name}", headers=headers
        )
        assert delete.status_code == 404
        test = client.post(
            f"/api/v1/settings/credentials/{name}/test", headers=headers
        )
        assert test.status_code == 404
        assert application.credentials_service.resolve(name).status == "unset"

    assert _raw_secrets(db) == before_secrets
    assert _email_settings_row(db) == before_email


# --- pair 2: explicit initial env authorization, no implicit binding ---


def _email_config(
    *,
    host: str | None = "smtp.example.com",
    port: int | None = 587,
    recipient: str = "owner@example.com",
    enabled: bool = False,
    destination_fingerprint: str | None = None,
    confirmed_at=None,
    **settings_overrides,
):
    from ai_news_agent.scheduling.models import ChannelConfig, EmailSettings

    settings = EmailSettings(
        host=host,
        port=port,
        tls_mode="starttls" if host is not None or port is not None else None,
        username="news",
        sender="news@example.com",
        recipient=recipient,
        **settings_overrides,
    )
    return ChannelConfig(
        channel="email",
        enabled=enabled,
        settings=settings,
        destination_fingerprint=destination_fingerprint,
        confirmed_at=confirmed_at,
    )


def _save_smtp(provider: CredentialsProvider, config, *, password: str | None = None):
    save = _require(provider, "save_smtp_config")
    return save(config, password=password)


def _resolve_smtp(provider: CredentialsProvider, *, host: str, port: int):
    resolve = _require(provider, "resolve_smtp_password")
    return resolve(host=host, port=port)


def test_first_explicit_local_setup_binds_env_password_without_copying(
    tmp_path: Path,
) -> None:
    db = tmp_path / "env-bind.db"
    _init(db)
    key = _key()
    env_secret = "env-smtp-secret-9876"
    provider = _provider(db, {"SMTP_PASSWORD": env_secret}, key=key)

    before = _resolve_smtp(provider, host="smtp.example.com", port=587)
    assert before.status == "unauthorized"
    assert before.value is None

    config = _email_config(
        authorized_host="attacker.example",
        authorized_port=25,
    )
    _save_smtp(provider, config, password=None)

    assert _raw_secrets(db) == {}
    stored = _email_settings_row(db)["settings"]
    assert stored["host"] == "smtp.example.com"
    assert stored["port"] == 587
    assert stored["authorized_host"] == "smtp.example.com"
    assert stored["authorized_port"] == 587
    assert stored["username"] == "news"
    assert stored["recipient"] == "owner@example.com"

    resolved = _resolve_smtp(provider, host="smtp.example.com", port=587)
    assert resolved.status == "ok"
    assert resolved.value == env_secret
    assert resolved.source == "environment"
    assert resolved.version == "env"

    wrong_host = _resolve_smtp(provider, host="other.example.com", port=587)
    assert wrong_host.status == "unauthorized"
    assert wrong_host.value is None
    wrong_port = _resolve_smtp(provider, host="smtp.example.com", port=465)
    assert wrong_port.status == "unauthorized"
    assert wrong_port.value is None

    assert provider.resolve("SMTP_PASSWORD").status == "env"
    assert provider.resolve("SMTP_PASSWORD").value == env_secret


def test_no_implicit_binding_from_readiness_restart_or_env_rotation(
    tmp_path: Path,
) -> None:
    db = tmp_path / "no-implicit-bind.db"
    _init(db)
    key = _key()
    env_secret = "env-smtp-early-0000"
    first = _provider(db, {"SMTP_PASSWORD": env_secret}, key=key)
    for _ in range(2):
        result = _resolve_smtp(first, host="smtp.example.com", port=587)
        assert result.status == "unauthorized"
        assert result.value is None
    restarted = _provider(db, {"SMTP_PASSWORD": env_secret}, key=key)
    assert _resolve_smtp(restarted, host="smtp.example.com", port=587).status == (
        "unauthorized"
    )
    persisted = _email_settings_row(db)["settings"]
    assert persisted.get("authorized_host") is None
    assert persisted.get("authorized_port") is None

    no_env_db = tmp_path / "env-rotation.db"
    _init(no_env_db)
    without_env = _provider(no_env_db, {}, key=key)
    config = _email_config()
    _save_smtp(without_env, config, password=None)
    stored = _email_settings_row(no_env_db)["settings"]
    assert stored.get("authorized_host") is None
    assert stored.get("authorized_port") is None
    assert _resolve_smtp(without_env, host="smtp.example.com", port=587).status == (
        "unset"
    )

    rotated = _provider(
        no_env_db, {"SMTP_PASSWORD": "env-smtp-rotated-1111"}, key=key
    )
    rotated_result = _resolve_smtp(rotated, host="smtp.example.com", port=587)
    assert rotated_result.status == "unauthorized"
    assert rotated_result.value is None
    assert _resolve_smtp(rotated, host="smtp.example.com", port=587).status == (
        "unauthorized"
    )
    stored_after_resolves = _email_settings_row(no_env_db)["settings"]
    assert stored_after_resolves.get("authorized_host") is None
    assert stored_after_resolves.get("authorized_port") is None

    _save_smtp(rotated, config, password=None)
    assert _raw_secrets(no_env_db) == {}
    bound = _resolve_smtp(rotated, host="smtp.example.com", port=587)
    assert bound.status == "ok"
    assert bound.value == "env-smtp-rotated-1111"
    assert bound.source == "environment"


def test_incomplete_setup_never_binds_env_and_rejects_password(
    tmp_path: Path,
) -> None:
    db = tmp_path / "incomplete.db"
    _init(db)
    key = _key()
    provider = _provider(db, {"SMTP_PASSWORD": "env-smtp-secret-2222"}, key=key)

    _save_smtp(provider, _email_config(host="smtp.example.com", port=None))
    assert _email_settings_row(db)["settings"].get("authorized_host") is None
    assert _email_settings_row(db)["settings"].get("authorized_port") is None
    assert _resolve_smtp(provider, host="smtp.example.com", port=587).status == (
        "unauthorized"
    )

    _save_smtp(provider, _email_config(host=None, port=587))
    assert _email_settings_row(db)["settings"].get("authorized_host") is None
    assert _email_settings_row(db)["settings"].get("authorized_port") is None
    assert _resolve_smtp(provider, host="smtp.example.com", port=587).status == (
        "unauthorized"
    )

    with pytest.raises(ValueError):
        _save_smtp(
            provider,
            _email_config(host="smtp.example.com", port=None),
            password="explicit-password-3333",
        )
    with pytest.raises(ValueError):
        _save_smtp(
            provider,
            _email_config(host=None, port=587),
            password="explicit-password-3333",
        )
    for blank in ("", "   "):
        with pytest.raises(ValueError):
            _save_smtp(provider, _email_config(), password=blank)
    assert _raw_secrets(db) == {}
    assert _email_settings_row(db)["settings"].get("authorized_host") is None

    _save_smtp(provider, _email_config(), password=None)
    bound = _resolve_smtp(provider, host="smtp.example.com", port=587)
    assert bound.status == "ok"
    assert bound.value == "env-smtp-secret-2222"


def test_explicit_password_setup_saves_encrypted_override_and_binds_endpoint(
    tmp_path: Path,
) -> None:
    import hashlib

    db = tmp_path / "explicit-password.db"
    _init(db)
    key = _key()
    provider = _provider(
        db,
        {"SMTP_PASSWORD": "env-smtp-should-lose-4444"},
        key=key,
    )
    explicit = "override-smtp-secret-5555"
    _save_smtp(
        provider,
        _email_config(authorized_host="evil.example", authorized_port=25),
        password=explicit,
    )

    raw = _raw_secrets(db)
    assert set(raw) == {"SMTP_PASSWORD"}
    assert explicit not in raw["SMTP_PASSWORD"]
    stored = _email_settings_row(db)["settings"]
    assert stored["authorized_host"] == "smtp.example.com"
    assert stored["authorized_port"] == 587

    resolved = _resolve_smtp(provider, host="smtp.example.com", port=587)
    expected_version = hashlib.sha256(
        raw["SMTP_PASSWORD"].encode("utf-8")
    ).hexdigest()[:16]
    assert resolved.status == "ok"
    assert resolved.value == explicit
    assert resolved.source == "saved"
    assert resolved.version == expected_version

    assert _resolve_smtp(provider, host="smtp.example.com", port=465).status == (
        "unauthorized"
    )
    assert provider.resolve("SMTP_PASSWORD").status == "ui"
    assert provider.resolve("SMTP_PASSWORD").value == explicit


# --- pair 3: endpoint change refusal, re-entry, atomic replacement ---

_ENV_SMTP_SECRET = "env-smtp-secret-abcdef"
_INITIAL_OVERRIDE = "initial-override-secret-1111"


def _bound_provider(
    tmp_path: Path,
    *,
    bound_with: str,
    host: str = "smtp.example.com",
    port: int = 587,
) -> tuple[CredentialsProvider, Path]:
    db = tmp_path / f"bound-{bound_with}-{host}-{port}.db"
    _init(db)
    key = _key()
    provider = _provider(db, {"SMTP_PASSWORD": _ENV_SMTP_SECRET}, key=key)
    if bound_with == "environment":
        _save_smtp(provider, _email_config(host=host, port=port), password=None)
    else:
        _save_smtp(
            provider,
            _email_config(host=host, port=port),
            password=_INITIAL_OVERRIDE,
        )
    return provider, db


@pytest.mark.parametrize("bound_with", ["environment", "override"])
def test_host_only_port_only_and_client_auth_changes_are_refused(
    tmp_path: Path, bound_with: str
) -> None:
    provider, db = _bound_provider(tmp_path, bound_with=bound_with)
    before_row = _email_settings_row(db)
    before_secrets = _raw_secrets(db)
    expected_value = (
        _ENV_SMTP_SECRET if bound_with == "environment" else _INITIAL_OVERRIDE
    )

    bad_configs = [
        _email_config(host="smtp2.example.com", port=587),
        _email_config(host="smtp.example.com", port=465),
        _email_config(host="smtp2.example.com", port=465),
        _email_config(
            host="smtp2.example.com",
            port=587,
            authorized_host="smtp.example.com",
            authorized_port=587,
        ),
    ]
    for bad_config in bad_configs:
        with pytest.raises(ValueError):
            _save_smtp(provider, bad_config, password=None)
        assert _email_settings_row(db) == before_row
        assert _raw_secrets(db) == before_secrets

    still_ok = _resolve_smtp(provider, host="smtp.example.com", port=587)
    assert still_ok.status == "ok"
    assert still_ok.value == expected_value
    assert _resolve_smtp(provider, host="smtp2.example.com", port=587).status == (
        "unauthorized"
    )
    assert _resolve_smtp(provider, host="smtp.example.com", port=465).status == (
        "unauthorized"
    )


@pytest.mark.parametrize("bound_with", ["environment", "override"])
def test_reentered_password_replaces_host_and_port_and_denies_stale_server(
    tmp_path: Path, bound_with: str
) -> None:
    provider, db = _bound_provider(tmp_path, bound_with=bound_with)

    _save_smtp(
        provider,
        _email_config(host="smtp2.example.com", port=465),
        password="new-override-secret-7777",
    )
    stored = _email_settings_row(db)["settings"]
    assert stored["host"] == "smtp2.example.com"
    assert stored["port"] == 465
    assert stored["authorized_host"] == "smtp2.example.com"
    assert stored["authorized_port"] == 465
    raw = _raw_secrets(db)
    assert "new-override-secret-7777" not in raw["SMTP_PASSWORD"]

    # Stale host/port targets remain denied even though env still holds a password.
    stale = _resolve_smtp(provider, host="smtp.example.com", port=587)
    assert stale.status == "unauthorized"
    assert stale.value is None
    current = _resolve_smtp(provider, host="smtp2.example.com", port=465)
    assert current.status == "ok"
    assert current.value == "new-override-secret-7777"
    assert current.source == "saved"

    # Port-only replacement.
    _save_smtp(
        provider,
        _email_config(host="smtp2.example.com", port=2525),
        password="port-change-secret-8888",
    )
    stored = _email_settings_row(db)["settings"]
    assert stored["authorized_host"] == "smtp2.example.com"
    assert stored["authorized_port"] == 2525
    assert _resolve_smtp(provider, host="smtp2.example.com", port=465).status == (
        "unauthorized"
    )
    port_changed = _resolve_smtp(provider, host="smtp2.example.com", port=2525)
    assert port_changed.value == "port-change-secret-8888"

    # Host-only replacement.
    _save_smtp(
        provider,
        _email_config(host="smtp3.example.com", port=2525),
        password="host-change-secret-9999",
    )
    stored = _email_settings_row(db)["settings"]
    assert stored["authorized_host"] == "smtp3.example.com"
    assert stored["authorized_port"] == 2525
    assert _resolve_smtp(provider, host="smtp2.example.com", port=2525).status == (
        "unauthorized"
    )
    host_changed = _resolve_smtp(provider, host="smtp3.example.com", port=2525)
    assert host_changed.value == "host-change-secret-9999"


@pytest.mark.parametrize("bound_with", ["environment", "override"])
def test_blank_reentered_password_on_change_is_refused_without_mutation(
    tmp_path: Path, bound_with: str
) -> None:
    provider, db = _bound_provider(tmp_path, bound_with=bound_with)
    before_row = _email_settings_row(db)
    before_secrets = _raw_secrets(db)
    expected_value = (
        _ENV_SMTP_SECRET if bound_with == "environment" else _INITIAL_OVERRIDE
    )
    for blank in ("", "   ", "\t"):
        with pytest.raises(ValueError):
            _save_smtp(
                provider,
                _email_config(host="smtp2.example.com", port=465),
                password=blank,
            )
        assert _email_settings_row(db) == before_row
        assert _raw_secrets(db) == before_secrets
    still_ok = _resolve_smtp(provider, host="smtp.example.com", port=587)
    assert still_ok.status == "ok"
    assert still_ok.value == expected_value


@pytest.mark.parametrize("bound_with", ["environment", "override"])
def test_clear_then_retarget_without_password_is_refused(
    tmp_path: Path, bound_with: str
) -> None:
    provider, db = _bound_provider(tmp_path, bound_with=bound_with)
    before_secrets = _raw_secrets(db)
    expected_value = (
        _ENV_SMTP_SECRET if bound_with == "environment" else _INITIAL_OVERRIDE
    )

    _save_smtp(provider, _email_config(host=None, port=None), password=None)
    cleared = _email_settings_row(db)["settings"]
    assert cleared.get("host") is None
    assert cleared.get("port") is None
    assert _resolve_smtp(provider, host="smtp.example.com", port=587).status == (
        "unauthorized"
    )

    for retarget in (
        _email_config(host="smtp2.example.com", port=465),
        _email_config(host="smtp2.example.com", port=587),
        _email_config(host="smtp.example.com", port=465),
        _email_config(host="smtp.example.com", port=2525),
    ):
        with pytest.raises(ValueError):
            _save_smtp(provider, retarget, password=None)
        assert _email_settings_row(db)["settings"].get("host") is None
        assert _email_settings_row(db)["settings"].get("port") is None
        assert _raw_secrets(db) == before_secrets

    # Returning to the original authorized server is still allowed.
    _save_smtp(provider, _email_config(), password=None)
    restored = _resolve_smtp(provider, host="smtp.example.com", port=587)
    assert restored.status == "ok"
    assert restored.value == expected_value

    # Clearing only the port also blocks a port retarget.
    _save_smtp(provider, _email_config(host="smtp.example.com", port=None), password=None)
    with pytest.raises(ValueError):
        _save_smtp(provider, _email_config(host="smtp.example.com", port=465), password=None)
    assert _raw_secrets(db) == before_secrets


def test_same_host_different_case_or_whitespace_is_not_an_endpoint_change(
    tmp_path: Path,
) -> None:
    provider, db = _bound_provider(tmp_path, bound_with="environment")
    _save_smtp(
        provider,
        _email_config(host=" SMTP.Example.COM ", port=587),
        password=None,
    )
    stored = _email_settings_row(db)["settings"]
    assert stored["host"] == "SMTP.Example.COM"
    assert stored["authorized_host"] == "SMTP.Example.COM"
    resolved = _resolve_smtp(provider, host="smtp.example.com", port=587)
    assert resolved.status == "ok"
    assert resolved.value == _ENV_SMTP_SECRET


def test_endpoint_change_without_secret_key_does_not_mutate(tmp_path: Path) -> None:
    provider, db = _bound_provider(tmp_path, bound_with="environment")
    before_row = _email_settings_row(db)
    before_secrets = _raw_secrets(db)
    no_key = _provider(db, {"SMTP_PASSWORD": _ENV_SMTP_SECRET}, key=None)
    with pytest.raises(MissingSecretKeyError):
        _save_smtp(
            no_key,
            _email_config(host="smtp2.example.com", port=465),
            password="new-override-secret-7777",
        )
    assert _email_settings_row(db) == before_row
    assert _raw_secrets(db) == before_secrets
    resolved = _resolve_smtp(provider, host="smtp.example.com", port=587)
    assert resolved.status == "ok"
    assert resolved.value == _ENV_SMTP_SECRET


def test_save_smtp_config_rolls_back_password_when_channel_write_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ai_news_agent.scheduling.store import ScheduleStore

    provider, db = _bound_provider(tmp_path, bound_with="environment")
    before_row = _email_settings_row(db)
    before_secrets = _raw_secrets(db)

    def fail_save_channel(self, config):  # noqa: ANN001, ANN002
        raise RuntimeError("channel write failed")

    monkeypatch.setattr(ScheduleStore, "save_channel", fail_save_channel)
    with pytest.raises(RuntimeError, match="channel write failed"):
        _save_smtp(
            provider,
            _email_config(host="smtp2.example.com", port=465),
            password="new-override-secret-7777",
        )

    assert _raw_secrets(db) == before_secrets
    assert _email_settings_row(db) == before_row
    old = _resolve_smtp(provider, host="smtp.example.com", port=587)
    assert old.status == "ok"
    assert old.value == _ENV_SMTP_SECRET
    assert _resolve_smtp(provider, host="smtp2.example.com", port=465).status == (
        "unauthorized"
    )


def test_save_smtp_config_rolls_back_config_when_credential_write_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider, db = _bound_provider(tmp_path, bound_with="environment")
    before_row = _email_settings_row(db)
    before_secrets = _raw_secrets(db)

    def fail_upsert(self, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003
        raise RuntimeError("secret write failed")

    monkeypatch.setattr(provider, "_upsert_row", fail_upsert)
    with pytest.raises(RuntimeError, match="secret write failed"):
        _save_smtp(
            provider,
            _email_config(host="smtp2.example.com", port=465),
            password="new-override-secret-7777",
        )

    assert _raw_secrets(db) == before_secrets
    assert _email_settings_row(db) == before_row


# --- pair 4: raw save/delete invalidate authority while env still resolves ---


def test_raw_save_is_storage_only_and_never_authorizes_by_itself(
    tmp_path: Path,
) -> None:
    db = tmp_path / "raw-save.db"
    _init(db)
    key = _key()
    provider = _provider(db, {}, key=key)

    provider.save("SMTP_PASSWORD", "raw-saved-secret-aaaa")
    stored = _email_settings_row(db)["settings"]
    assert stored.get("authorized_host") is None
    assert stored.get("authorized_port") is None
    blocked = _resolve_smtp(provider, host="smtp.example.com", port=587)
    assert blocked.status == "unauthorized"
    assert blocked.value is None
    assert blocked.source == "saved"

    _save_smtp(provider, _email_config(), password=None)
    still_blocked = _resolve_smtp(provider, host="smtp.example.com", port=587)
    assert still_blocked.status == "unauthorized"
    assert still_blocked.value is None
    stored = _email_settings_row(db)["settings"]
    assert stored.get("authorized_host") is None
    assert stored.get("authorized_port") is None

    _save_smtp(provider, _email_config(), password="reentered-secret-bbbb")
    resolved = _resolve_smtp(provider, host="smtp.example.com", port=587)
    assert resolved.status == "ok"
    assert resolved.value == "reentered-secret-bbbb"
    assert resolved.source == "saved"

    env_db = tmp_path / "raw-save-env.db"
    _init(env_db)
    env_provider = _provider(
        env_db, {"SMTP_PASSWORD": _ENV_SMTP_SECRET}, key=key
    )
    env_provider.save("SMTP_PASSWORD", "raw-over-env-secret-cccc")
    _save_smtp(env_provider, _email_config(), password=None)
    stored = _email_settings_row(env_db)["settings"]
    assert stored.get("authorized_host") is None
    assert stored.get("authorized_port") is None
    assert _resolve_smtp(env_provider, host="smtp.example.com", port=587).status == (
        "unauthorized"
    )


@pytest.mark.parametrize("bound_with", ["environment", "override"])
def test_raw_save_invalidates_existing_authorization(
    tmp_path: Path, bound_with: str
) -> None:
    provider, db = _bound_provider(tmp_path, bound_with=bound_with)
    provider.save("SMTP_PASSWORD", "raw-replacement-secret-dddd")

    stored = _email_settings_row(db)["settings"]
    assert stored["host"] == "smtp.example.com"
    assert stored["port"] == 587
    assert stored.get("authorized_host") is None
    assert stored.get("authorized_port") is None

    for host, port in (("smtp.example.com", 587), ("other.example.com", 465)):
        denied = _resolve_smtp(provider, host=host, port=port)
        assert denied.status == "unauthorized"
        assert denied.value is None
        assert denied.source == "saved"

    with pytest.raises(ValueError):
        _save_smtp(
            provider,
            _email_config(host="other.example.com", port=465),
            password=None,
        )


def test_raw_save_of_other_delivery_secret_keeps_smtp_authorization(
    tmp_path: Path,
) -> None:
    provider, db = _bound_provider(tmp_path, bound_with="environment")
    provider.save("WECOM_WEBHOOK_URL", "https://wecom.invalid/hook-dddd")
    resolved = _resolve_smtp(provider, host="smtp.example.com", port=587)
    assert resolved.status == "ok"
    assert resolved.value == _ENV_SMTP_SECRET


def test_raw_delete_restores_env_resolution_but_revokes_binding_and_retarget(
    tmp_path: Path,
) -> None:
    provider, db = _bound_provider(tmp_path, bound_with="override")

    provider.delete("SMTP_PASSWORD")
    assert _raw_secrets(db) == {}
    restored = provider.resolve("SMTP_PASSWORD")
    assert restored.status == "env"
    assert restored.value == _ENV_SMTP_SECRET

    stored = _email_settings_row(db)["settings"]
    assert stored["host"] == "smtp.example.com"
    assert stored["port"] == 587
    assert stored.get("authorized_host") is None
    assert stored.get("authorized_port") is None
    denied = _resolve_smtp(provider, host="smtp.example.com", port=587)
    assert denied.status == "unauthorized"
    assert denied.value is None
    assert denied.source == "environment"

    # A non-secret edit on the same persisted server is allowed but stays unbound.
    _save_smtp(provider, _email_config(recipient="new@example.com"), password=None)
    assert _resolve_smtp(provider, host="smtp.example.com", port=587).status == (
        "unauthorized"
    )
    assert _email_settings_row(db)["settings"].get("authorized_host") is None

    # Direct retarget without a password is refused.
    with pytest.raises(ValueError):
        _save_smtp(
            provider,
            _email_config(host="smtp2.example.com", port=465),
            password=None,
        )

    # Clear-then-retarget is also refused after the binding was revoked.
    _save_smtp(provider, _email_config(host=None, port=None), password=None)
    for retarget in (
        _email_config(host="smtp2.example.com", port=465),
        _email_config(host="smtp.example.com", port=587),
        _email_config(host="smtp.example.com", port=465),
    ):
        with pytest.raises(ValueError):
            _save_smtp(provider, retarget, password=None)
    assert _resolve_smtp(provider, host="smtp.example.com", port=587).status == (
        "unauthorized"
    )

    provider.delete("SMTP_PASSWORD")
    _save_smtp(
        provider,
        _email_config(host="smtp2.example.com", port=465),
        password="replacement-override-secret-eeee",
    )
    stored = _email_settings_row(db)["settings"]
    assert stored["authorized_host"] == "smtp2.example.com"
    assert stored["authorized_port"] == 465
    current = _resolve_smtp(provider, host="smtp2.example.com", port=465)
    assert current.status == "ok"
    assert current.value == "replacement-override-secret-eeee"
    assert current.source == "saved"
    assert _resolve_smtp(provider, host="smtp.example.com", port=587).status == (
        "unauthorized"
    )


def test_raw_delete_of_env_bound_authorization_revokes_it(
    tmp_path: Path,
) -> None:
    provider, db = _bound_provider(tmp_path, bound_with="environment")
    assert _raw_secrets(db) == {}
    provider.delete("SMTP_PASSWORD")
    stored = _email_settings_row(db)["settings"]
    assert stored.get("authorized_host") is None
    assert stored.get("authorized_port") is None
    assert provider.resolve("SMTP_PASSWORD").status == "env"
    assert _resolve_smtp(provider, host="smtp.example.com", port=587).status == (
        "unauthorized"
    )
    with pytest.raises(ValueError):
        _save_smtp(
            provider,
            _email_config(host="smtp2.example.com", port=465),
            password=None,
        )
    _save_smtp(
        provider,
        _email_config(host="smtp2.example.com", port=465),
        password="explicit-rebind-secret-ffff",
    )
    resolved = _resolve_smtp(provider, host="smtp2.example.com", port=465)
    assert resolved.status == "ok"
    assert resolved.value == "explicit-rebind-secret-ffff"


def test_raw_delete_without_any_setup_or_secret_is_a_noop(tmp_path: Path) -> None:
    db = tmp_path / "raw-delete-noop.db"
    _init(db)
    key = _key()
    provider = _provider(db, {}, key=key)
    provider.delete("SMTP_PASSWORD")
    assert provider.resolve("SMTP_PASSWORD").status == "unset"
    assert _resolve_smtp(provider, host="smtp.example.com", port=587).status == "unset"

    # No authorization ever existed, so a later first explicit setup may bind env.
    with_env = _provider(db, {"SMTP_PASSWORD": _ENV_SMTP_SECRET}, key=key)
    _save_smtp(with_env, _email_config(), password=None)
    resolved = _resolve_smtp(with_env, host="smtp.example.com", port=587)
    assert resolved.status == "ok"
    assert resolved.value == _ENV_SMTP_SECRET


# --- pair 5: health source mapping and version staleness ---


def test_credential_name_to_source_maps_delivery_and_existing_names() -> None:
    mapping = health_module.credential_name_to_source
    assert mapping("SMTP_PASSWORD") == "smtp"
    assert mapping("WECOM_WEBHOOK_URL") == "wecom"
    assert mapping("TWILIO_ACCOUNT_SID") == "twilio"
    assert mapping("TWILIO_AUTH_TOKEN") == "twilio"
    assert mapping("GITHUB_TOKEN") == "github"
    assert mapping("HUGGINGFACE_TOKEN") == "huggingface"
    assert mapping("ZHIHU_ACCESS_SECRET") == "zhihu"
    assert mapping("BILIBILI_SESSDATA") == "bilibili"
    assert mapping("BILIBILI_BILI_JCT") == "bilibili"
    assert mapping("BILIBILI_BUVID3") == "bilibili"
    assert mapping("llm") == "llm"
    assert mapping("UNKNOWN_NAME") is None


def test_delivery_sources_stay_outside_digest_connector_health(tmp_path: Path) -> None:
    from ai_news_agent.credential_health import (
        CredentialHealthStore,
        record_connector_health_from_digest,
        summary_for_catalog_source,
    )
    from ai_news_agent.models import ConnectorWarning

    db = tmp_path / "connector-health-delivery.db"
    _init(db)
    key = _key()
    provider = _provider(
        db,
        {
            "SMTP_PASSWORD": "env-smtp",
            "WECOM_WEBHOOK_URL": "https://env.invalid/hook",
            "TWILIO_ACCOUNT_SID": "ACenv",
            "TWILIO_AUTH_TOKEN": "env-token",
            "GITHUB_TOKEN": "ghp_env_ignored",
        },
        key=key,
    )
    store = CredentialHealthStore(db)
    record_connector_health_from_digest(
        store=store,
        provider=provider,
        warnings=[
            ConnectorWarning(connector="smtp", code="auth_required_rejected", message="x"),
            ConnectorWarning(connector="wecom", code="timeout", message="x"),
            ConnectorWarning(connector="twilio", code="rate_limited", message="x"),
        ],
        connector_names={"smtp", "wecom", "twilio"},
    )
    for source in ("smtp", "wecom", "twilio"):
        assert store.has_any_for_source(source) is False
        summary = summary_for_catalog_source(store, provider, source)
        assert summary.current is None
        assert summary.stale is False
        assert summary.credential_version == "unset"


def test_smtp_and_wecom_health_versions_track_ciphertext_env_unset_and_unreadable(
    tmp_path: Path,
) -> None:
    import hashlib

    db = tmp_path / "smtp-wecom-health.db"
    _init(db)
    key = _key()
    env = {
        "SMTP_PASSWORD": "env-smtp",
        "WECOM_WEBHOOK_URL": "https://env.invalid/hook",
    }
    provider = _provider(db, env, key=key)
    assert health_module.health_version_for_source(provider, "smtp") == "env"
    assert health_module.health_version_for_source(provider, "wecom") == "env"

    provider.save("SMTP_PASSWORD", "saved-smtp-one")
    provider.save("WECOM_WEBHOOK_URL", "https://wecom.invalid/hook-one")
    raw = _raw_secrets(db)
    smtp_v1 = health_module.health_version_for_source(provider, "smtp")
    wecom_v1 = health_module.health_version_for_source(provider, "wecom")
    assert smtp_v1 == hashlib.sha256(raw["SMTP_PASSWORD"].encode()).hexdigest()[:16]
    assert wecom_v1 == hashlib.sha256(
        raw["WECOM_WEBHOOK_URL"].encode()
    ).hexdigest()[:16]
    assert smtp_v1 not in ("env", "unset")
    assert wecom_v1 not in ("env", "unset")

    provider.save("SMTP_PASSWORD", "saved-smtp-two")
    provider.save("WECOM_WEBHOOK_URL", "https://wecom.invalid/hook-two")
    assert health_module.health_version_for_source(provider, "smtp") != smtp_v1
    assert health_module.health_version_for_source(provider, "wecom") != wecom_v1

    unreadable = _provider(db, env, key=_key())
    smtp_v2 = health_module.health_version_for_source(provider, "smtp")
    wecom_v2 = health_module.health_version_for_source(provider, "wecom")
    assert health_module.health_version_for_source(unreadable, "smtp") == smtp_v2
    assert health_module.health_version_for_source(unreadable, "wecom") == wecom_v2
    assert smtp_v2 not in ("env", "unset")
    assert wecom_v2 not in ("env", "unset")

    provider.delete("SMTP_PASSWORD")
    provider.delete("WECOM_WEBHOOK_URL")
    assert health_module.health_version_for_source(provider, "smtp") == "env"
    assert health_module.health_version_for_source(provider, "wecom") == "env"

    unset_db = tmp_path / "unset-health.db"
    _init(unset_db)
    unset_provider = _provider(unset_db, {}, key=key)
    assert health_module.health_version_for_source(unset_provider, "smtp") == "unset"
    assert health_module.health_version_for_source(unset_provider, "wecom") == "unset"


def test_twilio_health_version_aggregates_both_parts_and_invalidates_on_either_change(
    tmp_path: Path,
) -> None:
    from ai_news_agent.credential_health import CredentialHealthStore

    db = tmp_path / "twilio-health.db"
    _init(db)
    key = _key()
    version_for = health_module.health_version_for_source

    unset_provider = _provider(db, {}, key=key)
    assert version_for(unset_provider, "twilio") == "unset"

    both_env = _provider(
        db,
        {"TWILIO_ACCOUNT_SID": "ACenv-sid", "TWILIO_AUTH_TOKEN": "env-token"},
        key=key,
    )
    assert version_for(both_env, "twilio") == "env"

    sid_only_env = _provider(db, {"TWILIO_ACCOUNT_SID": "ACenv-sid"}, key=key)
    sid_only_version = version_for(sid_only_env, "twilio")
    assert sid_only_version not in ("env", "unset")
    assert len(sid_only_version) == 16
    token_only_env = _provider(db, {}, key=key)
    assert version_for(token_only_env, "twilio") == "unset"

    writer = _provider(db, {}, key=key)
    writer.save("TWILIO_ACCOUNT_SID", "AC-saved-sid-1111")
    v_sid = version_for(writer, "twilio")
    assert v_sid not in ("env", "unset")
    writer.save("TWILIO_AUTH_TOKEN", "saved-token-2222")
    v_both = version_for(writer, "twilio")
    assert v_both not in ("env", "unset")
    assert v_both != v_sid
    writer.save("TWILIO_ACCOUNT_SID", "AC-saved-sid-new-3333")
    v_sid_changed = version_for(writer, "twilio")
    assert v_sid_changed != v_both
    writer.save("TWILIO_AUTH_TOKEN", "saved-token-new-4444")
    v_token_changed = version_for(writer, "twilio")
    assert v_token_changed != v_sid_changed

    store = CredentialHealthStore(db)
    store.record(
        source="twilio",
        credential_version=v_token_changed,
        kind="connector",
        result="ok",
    )
    con = sqlite3.connect(db)
    try:
        rows = con.execute(
            "SELECT source, credential_version, kind, result FROM credential_health"
        ).fetchall()
    finally:
        con.close()
    rendered = repr(rows)
    for secret in ("AC-saved-sid-new-3333", "saved-token-new-4444"):
        assert secret not in rendered

    writer.delete("TWILIO_ACCOUNT_SID")
    v_sid_deleted = version_for(writer, "twilio")
    assert v_sid_deleted != v_token_changed
    summary = store.summary_for_source("twilio", v_sid_deleted)
    assert summary.current is None
    assert summary.stale is True

    writer.delete("TWILIO_AUTH_TOKEN")
    assert version_for(writer, "twilio") == "unset"

    # Clearing an env-supplied part changes the aggregate even with the other saved.
    env_db = tmp_path / "twilio-mixed-env.db"
    _init(env_db)
    mixed = _provider(
        env_db,
        {"TWILIO_ACCOUNT_SID": "ACenv-mixed", "TWILIO_AUTH_TOKEN": "env-mixed"},
        key=key,
    )
    mixed.save("TWILIO_ACCOUNT_SID", "AC-saved-mixed")
    v_mixed = version_for(mixed, "twilio")
    assert v_mixed not in ("env", "unset")
    token_cleared = _provider(
        env_db, {"TWILIO_ACCOUNT_SID": "ACenv-mixed"}, key=key
    )
    v_token_cleared = version_for(token_cleared, "twilio")
    assert v_token_cleared != v_mixed
    assert v_token_cleared not in ("env", "unset")
    both_cleared = _provider(env_db, {}, key=key)
    assert version_for(both_cleared, "twilio") == v_token_cleared

    unreadable = _provider(db, {}, key=_key())
    writer.save("TWILIO_ACCOUNT_SID", "AC-saved-sid-5555")
    writer.save("TWILIO_AUTH_TOKEN", "saved-token-6666")
    saved_version = version_for(writer, "twilio")
    assert version_for(unreadable, "twilio") == saved_version
    assert len(saved_version) == 16


def test_resolve_smtp_password_version_matches_smtp_health_version(
    tmp_path: Path,
) -> None:
    provider, db = _bound_provider(tmp_path, bound_with="environment")
    env_resolved = _resolve_smtp(provider, host="smtp.example.com", port=587)
    assert env_resolved.version == health_module.health_version_for_source(
        provider, "smtp"
    )
    assert env_resolved.version == "env"

    provider.save("SMTP_PASSWORD", "raw-version-secret-1234")
    unauthorized = _resolve_smtp(provider, host="smtp.example.com", port=587)
    saved_version = health_module.health_version_for_source(provider, "smtp")
    assert unauthorized.status == "unauthorized"
    assert unauthorized.version == saved_version
    assert saved_version not in ("env", "unset")
    assert len(saved_version) == 16


# --- pair 6: delivery health recording semantics ---


def _record_delivery_health(**kwargs):
    record = getattr(health_module, "record_delivery_health", None)
    assert callable(record), "record_delivery_health is missing"
    return record(**kwargs)


def _health_rows(db_path: Path, source: str) -> list[tuple]:
    con = sqlite3.connect(db_path)
    try:
        return con.execute(
            "SELECT credential_version, kind, result, observed_at "
            "FROM credential_health WHERE source = ? ORDER BY id",
            (source,),
        ).fetchall()
    finally:
        con.close()


def test_record_delivery_health_auth_rejection_acceptance_and_no_observation(
    tmp_path: Path,
) -> None:
    from ai_news_agent.credential_health import CredentialHealthStore

    db = tmp_path / "delivery-health.db"
    _init(db)
    store = CredentialHealthStore(db)
    version = "abc123version456"

    empty = _record_delivery_health(
        store=store,
        source="wecom",
        credential_version=version,
        kind="connector",
        accepted=False,
        auth_rejected=False,
    )
    assert empty is None
    assert store.has_any_for_source("wecom") is False
    assert store.summary_for_source("wecom", version).current is None

    rejected_at = _record_delivery_health(
        store=store,
        source="smtp",
        credential_version=version,
        kind="connector",
        accepted=False,
        auth_rejected=True,
    )
    assert isinstance(rejected_at, str)
    summary = store.summary_for_source("smtp", version)
    assert summary.current == "auth_error"
    assert summary.kind == "connector"
    assert summary.stale is False
    assert summary.observed_at == rejected_at
    assert _health_rows(db, "smtp") == [
        (version, "connector", "auth_error", rejected_at)
    ]

    # Timeout/unknown/transient: no observation, existing auth_error stays intact.
    no_obs = _record_delivery_health(
        store=store,
        source="smtp",
        credential_version=version,
        kind="connector",
        accepted=False,
        auth_rejected=False,
    )
    assert no_obs is None
    after_timeout = store.summary_for_source("smtp", version)
    assert after_timeout.current == "auth_error"
    assert after_timeout.observed_at == rejected_at
    assert len(_health_rows(db, "smtp")) == 1

    accepted_at = _record_delivery_health(
        store=store,
        source="smtp",
        credential_version=version,
        kind="connector",
        accepted=True,
        auth_rejected=False,
    )
    assert isinstance(accepted_at, str)
    after_accept = store.summary_for_source("smtp", version)
    assert after_accept.current == "ok"
    assert after_accept.kind == "connector"
    assert after_accept.observed_at == accepted_at
    assert len(_health_rows(db, "smtp")) == 2

    # A later timeout does not erase an accepted observation either.
    assert (
        _record_delivery_health(
            store=store,
            source="smtp",
            credential_version=version,
            kind="connector",
            accepted=False,
            auth_rejected=False,
        )
        is None
    )
    assert store.summary_for_source("smtp", version).current == "ok"
    assert len(_health_rows(db, "smtp")) == 2

    # Explicit auth rejection wins over accepted if both are passed.
    both_at = _record_delivery_health(
        store=store,
        source="smtp",
        credential_version=version,
        kind="connector",
        accepted=True,
        auth_rejected=True,
    )
    assert isinstance(both_at, str)
    assert store.summary_for_source("smtp", version).current == "auth_error"
    assert len(_health_rows(db, "smtp")) == 3

    # Test-sample kind is stored as "test".
    test_at = _record_delivery_health(
        store=store,
        source="wecom",
        credential_version=version,
        kind="test",
        accepted=True,
        auth_rejected=False,
    )
    assert isinstance(test_at, str)
    wecom_summary = store.summary_for_source("wecom", version)
    assert wecom_summary.current == "ok"
    assert wecom_summary.kind == "test"
    assert _health_rows(db, "wecom") == [(version, "test", "ok", test_at)]

    twilio_at = _record_delivery_health(
        store=store,
        source="twilio",
        credential_version=version,
        kind="test",
        accepted=False,
        auth_rejected=True,
    )
    assert isinstance(twilio_at, str)
    twilio_summary = store.summary_for_source("twilio", version)
    assert twilio_summary.current == "auth_error"
    assert twilio_summary.kind == "test"


def test_record_delivery_health_version_pinned_and_stale_after_smtp_reentry(
    tmp_path: Path,
) -> None:
    from ai_news_agent.credential_health import CredentialHealthStore

    provider, db = _bound_provider(tmp_path, bound_with="environment")
    store = CredentialHealthStore(db)
    env_resolved = _resolve_smtp(provider, host="smtp.example.com", port=587)
    env_version = env_resolved.version
    assert env_version == "env"

    _record_delivery_health(
        store=store,
        source="smtp",
        credential_version=env_version,
        kind="connector",
        accepted=False,
        auth_rejected=True,
    )
    assert store.summary_for_source("smtp", env_version).current == "auth_error"

    new_secret = "reentered-auth-reject-secret-5555"
    _save_smtp(provider, _email_config(), password=new_secret)
    saved_resolved = _resolve_smtp(provider, host="smtp.example.com", port=587)
    saved_version = saved_resolved.version
    assert saved_version != env_version
    assert saved_version == health_module.health_version_for_source(provider, "smtp")

    new_summary = store.summary_for_source("smtp", saved_version)
    assert new_summary.current is None
    assert new_summary.stale is True
    old_summary = store.summary_for_source("smtp", env_version)
    assert old_summary.current == "auth_error"
    assert old_summary.stale is False

    timeout = _record_delivery_health(
        store=store,
        source="smtp",
        credential_version=saved_version,
        kind="connector",
        accepted=False,
        auth_rejected=False,
    )
    assert timeout is None
    unaffected = store.summary_for_source("smtp", saved_version)
    assert unaffected.current is None
    assert unaffected.stale is True

    _record_delivery_health(
        store=store,
        source="smtp",
        credential_version=saved_version,
        kind="connector",
        accepted=True,
        auth_rejected=False,
    )
    cleared = store.summary_for_source("smtp", saved_version)
    assert cleared.current == "ok"
    assert cleared.stale is False

    rows = repr(_health_rows(db, "smtp"))
    assert new_secret not in rows
    assert _ENV_SMTP_SECRET not in rows


def test_record_delivery_health_twilio_staleness_when_either_part_changes(
    tmp_path: Path,
) -> None:
    from ai_news_agent.credential_health import CredentialHealthStore

    db = tmp_path / "twilio-health-pinned.db"
    _init(db)
    key = _key()
    provider = _provider(db, {}, key=key)
    store = CredentialHealthStore(db)
    provider.save("TWILIO_ACCOUNT_SID", "AC-pinned-sid-1111")
    provider.save("TWILIO_AUTH_TOKEN", "pinned-token-2222")
    v1 = health_module.health_version_for_source(provider, "twilio")
    _record_delivery_health(
        store=store,
        source="twilio",
        credential_version=v1,
        kind="connector",
        accepted=False,
        auth_rejected=True,
    )
    assert store.summary_for_source("twilio", v1).current == "auth_error"

    provider.save("TWILIO_ACCOUNT_SID", "AC-pinned-sid-3333")
    v2 = health_module.health_version_for_source(provider, "twilio")
    assert v2 != v1
    rotated = store.summary_for_source("twilio", v2)
    assert rotated.current is None
    assert rotated.stale is True
    assert store.summary_for_source("twilio", v1).current == "auth_error"

    _record_delivery_health(
        store=store,
        source="twilio",
        credential_version=v2,
        kind="test",
        accepted=True,
        auth_rejected=False,
    )
    assert store.summary_for_source("twilio", v2).current == "ok"
    assert store.summary_for_source("twilio", v2).kind == "test"


def test_record_delivery_health_rejects_invalid_source_or_kind(
    tmp_path: Path,
) -> None:
    from ai_news_agent.credential_health import CredentialHealthStore

    db = tmp_path / "delivery-health-invalid.db"
    _init(db)
    store = CredentialHealthStore(db)
    with pytest.raises(ValueError):
        _record_delivery_health(
            store=store,
            source="github",
            credential_version="v",
            kind="connector",
            accepted=True,
            auth_rejected=False,
        )
    with pytest.raises(ValueError):
        _record_delivery_health(
            store=store,
            source="smtp",
            credential_version="v",
            kind="other",
            accepted=True,
            auth_rejected=False,
        )
    assert store.has_any_for_source("smtp") is False


def test_owned_sqlite_connections_are_closed_after_credential_operations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = tmp_path / "closed-handles.db"
    _init(db)
    key_file = tmp_path / "sidecar.key"
    provider = CredentialsProvider(db, environ={}, key_file=key_file)
    tracked: list[sqlite3.Connection] = []
    real_connect = sqlite3.connect

    def recording_connect(*args: object, **kwargs: object) -> sqlite3.Connection:
        conn = real_connect(*args, **kwargs)
        tracked.append(conn)
        return conn

    monkeypatch.setattr(credentials_module.sqlite3, "connect", recording_connect)

    assert provider.bootstrap_key_file() == "created"
    provider.save("TWILIO_AUTH_TOKEN", "secret-token")
    provider.delivery_statuses()
    provider.delete("TWILIO_AUTH_TOKEN")
    provider.save_llm(
        api_key="llm-key",
        base_url="https://api.example/v1",
        model="test-model",
    )
    provider.delete_llm()

    assert tracked
    for conn in tracked:
        with pytest.raises(sqlite3.ProgrammingError):
            conn.execute("SELECT 1")


def _seed_wecom_delivery(
    db_path: Path, *, fingerprint: str, status: str = "pending"
) -> tuple[Any, int, Any]:
    from datetime import UTC, date, datetime, timedelta

    from ai_news_agent.models import Digest, DigestEntry, FollowUpAction, SourceKind
    from ai_news_agent.scheduling import ScheduleStore
    from ai_news_agent.scheduling.models import DeliveryRecord, ScheduledRun

    t0 = datetime(2026, 12, 26, 8, 0, tzinfo=UTC)
    day = date(2026, 12, 26)
    digest_store = DigestStore(db_path)
    run_id = digest_store.save_run(
        requested_at=t0,
        timeframe="today",
        topics=["RAG"],
        connector_names=["github"],
        scheduled_date=day,
    )
    digest = Digest(
        generated_at=t0,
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
    digest_id = digest_store.save_digest(run_id, digest)
    store = ScheduleStore(db_path)
    store.save_run(ScheduledRun(scheduled_date=day, status="pending"))
    record_id = store.insert_delivery(
        DeliveryRecord(
            kind="scheduled",
            scheduled_date=day,
            channel="wecom",
            digest_id=digest_id,
            destination_fingerprint=fingerprint,
            status=status,  # type: ignore[arg-type]
            attempt_count=0 if status == "pending" else 1,
            created_at=t0,
            updated_at=t0,
            last_attempt_at=None if status == "pending" else t0,
            next_attempt_at=t0 + timedelta(minutes=15),
        )
    )
    return t0, record_id, day


def test_wecom_webhook_save_syncs_fingerprint_and_preserves_same_url(
    tmp_path: Path,
) -> None:
    from ai_news_agent.delivery.wecom import wecom_destination_fingerprint
    from ai_news_agent.scheduling import ScheduleStore

    db = tmp_path / "wecom-sync-same.db"
    _init(db)
    provider = _provider(db, {}, key=_key())
    store = ScheduleStore(db)
    url_a = "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=wecom-sync-key-a"
    variant = (
        "HTTPS://QYAPI.WEIXIN.QQ.COM:443/cgi-bin/webhook/send?key=wecom-sync-key-a"
    )
    fp_a = wecom_destination_fingerprint(url_a)

    provider.save("WECOM_WEBHOOK_URL", url_a)
    channel = store.get_channel("wecom")
    assert channel is not None
    assert channel.destination_fingerprint == fp_a
    assert channel.confirmed_at is None

    t0, record_id, _day = _seed_wecom_delivery(
        db, fingerprint=fp_a, status="retryable"
    )
    store.save_channel(
        channel.model_copy(update={"enabled": True, "confirmed_at": t0}), at=t0
    )

    provider.save("WECOM_WEBHOOK_URL", variant)
    same = store.get_channel("wecom")
    assert same is not None
    assert same.destination_fingerprint == fp_a
    assert same.confirmed_at == t0
    record = store.get_delivery(record_id)
    assert record is not None
    assert record.status == "retryable"
    assert record.next_attempt_at == t0 + __import__("datetime").timedelta(minutes=15)


def test_wecom_webhook_change_bumps_version_cancels_and_aba_rejects_old_test(
    tmp_path: Path,
) -> None:
    from datetime import timedelta

    from ai_news_agent.delivery.channel import ChannelRegistry, Destination, Ready
    from ai_news_agent.delivery.dispatch import confirm_test
    from ai_news_agent.delivery.wecom import wecom_destination_fingerprint
    from ai_news_agent.scheduling import ScheduleStore
    from ai_news_agent.scheduling.models import DeliveryRecord

    db = tmp_path / "wecom-sync-change.db"
    _init(db)
    provider = _provider(db, {}, key=_key())
    store = ScheduleStore(db)
    url_a = "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=wecom-sync-key-a"
    url_b = "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=wecom-sync-key-b"
    fp_a = wecom_destination_fingerprint(url_a)
    fp_b = wecom_destination_fingerprint(url_b)

    class _StubChannel:
        def readiness(self, config):  # noqa: ANN001, ARG002
            return Ready(
                Destination(
                    fingerprint=fp_a,
                    credential_version="cred-v1",
                    routing={},
                )
            )

        def send(self, message, destination):  # noqa: ANN001, ARG002
            raise AssertionError("send must not be called")

    registry = ChannelRegistry({"wecom": _StubChannel()})
    provider.save("WECOM_WEBHOOK_URL", url_a)
    channel = store.get_channel("wecom")
    assert channel is not None
    t0, record_id, _day = _seed_wecom_delivery(
        db, fingerprint=fp_a, status="pending"
    )
    store.save_channel(
        channel.model_copy(
            update={
                "enabled": True,
                "destination_fingerprint": fp_a,
                "confirmed_at": t0,
            }
        ),
        at=t0,
    )
    store.insert_delivery(
        DeliveryRecord(
            kind="test",
            channel="wecom",
            destination_fingerprint=fp_a,
            status="accepted",
            attempt_count=1,
            created_at=t0,
            updated_at=t0,
            last_attempt_at=t0,
            provider_message_id="old-test",
        )
    )
    confirmed = confirm_test(
        "wecom", db, registry=registry, now_fn=lambda: t0
    )
    assert confirmed.confirmed is True

    provider.save("WECOM_WEBHOOK_URL", url_b)
    after_b = store.get_channel("wecom")
    assert after_b is not None
    assert after_b.destination_fingerprint == f"v1:{fp_b}"
    assert after_b.confirmed_at is None
    pending = store.get_delivery(record_id)
    assert pending is not None
    assert pending.status == "cancelled"
    assert pending.next_attempt_at is None
    assert pending.error_summary == "destination_changed"

    provider.save("WECOM_WEBHOOK_URL", url_a)
    back = store.get_channel("wecom")
    assert back is not None
    assert back.destination_fingerprint == f"v2:{fp_a}"
    assert back.confirmed_at is None
    stale = confirm_test(
        "wecom",
        db,
        registry=registry,
        now_fn=lambda: t0 + timedelta(minutes=5),
    )
    assert stale.confirmed is False
    assert stale.reason == "test_not_accepted"


def test_wecom_webhook_delete_clears_destination_and_cancels_retries(
    tmp_path: Path,
) -> None:
    from ai_news_agent.delivery.wecom import wecom_destination_fingerprint
    from ai_news_agent.scheduling import ScheduleStore

    db = tmp_path / "wecom-sync-delete.db"
    _init(db)
    provider = _provider(db, {}, key=_key())
    store = ScheduleStore(db)
    url_a = "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=wecom-sync-key-a"
    fp_a = wecom_destination_fingerprint(url_a)
    provider.save("WECOM_WEBHOOK_URL", url_a)
    channel = store.get_channel("wecom")
    assert channel is not None
    t0, record_id, _day = _seed_wecom_delivery(
        db, fingerprint=fp_a, status="retryable"
    )
    store.save_channel(
        channel.model_copy(update={"enabled": True, "confirmed_at": t0}), at=t0
    )

    provider.delete("WECOM_WEBHOOK_URL")
    cleared = store.get_channel("wecom")
    assert cleared is not None
    assert cleared.destination_fingerprint is None
    assert cleared.confirmed_at is None
    record = store.get_delivery(record_id)
    assert record is not None
    assert record.status == "cancelled"
    assert record.next_attempt_at is None
    assert record.error_summary == "destination_changed"

    provider.save("WECOM_WEBHOOK_URL", url_a)
    restored = store.get_channel("wecom")
    assert restored is not None
    assert restored.destination_fingerprint == f"v1:{fp_a}"
    assert restored.confirmed_at is None


def test_wecom_webhook_invalid_url_save_still_succeeds_and_clears_destination(
    tmp_path: Path,
) -> None:
    from ai_news_agent.delivery.wecom import wecom_destination_fingerprint
    from ai_news_agent.scheduling import ScheduleStore

    db = tmp_path / "wecom-sync-invalid.db"
    _init(db)
    provider = _provider(db, {}, key=_key())
    store = ScheduleStore(db)
    url_a = "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=wecom-sync-key-a"
    fp_a = wecom_destination_fingerprint(url_a)
    provider.save("WECOM_WEBHOOK_URL", url_a)
    channel = store.get_channel("wecom")
    assert channel is not None
    t0, record_id, _day = _seed_wecom_delivery(
        db, fingerprint=fp_a, status="pending"
    )
    store.save_channel(
        channel.model_copy(update={"enabled": True, "confirmed_at": t0}), at=t0
    )

    provider.save("WECOM_WEBHOOK_URL", "https://example.invalid/placeholder")
    resolved = provider.resolve("WECOM_WEBHOOK_URL")
    assert resolved.status == "ui"
    cleared = store.get_channel("wecom")
    assert cleared is not None
    assert cleared.destination_fingerprint is None
    assert cleared.confirmed_at is None
    record = store.get_delivery(record_id)
    assert record is not None
    assert record.status == "cancelled"


def test_r2_wecom_save_with_malformed_settings_still_syncs_and_cancels_retry(
    tmp_path: Path,
) -> None:
    from ai_news_agent.delivery.wecom import wecom_destination_fingerprint
    from ai_news_agent.scheduling import ScheduleStore

    db = tmp_path / "wecom-sync-corrupt.db"
    _init(db)
    provider = _provider(db, {}, key=_key())
    store = ScheduleStore(db)
    url_a = "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=wecom-corrupt-a"
    url_b = "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=wecom-corrupt-b"
    fp_a = wecom_destination_fingerprint(url_a)
    fp_b = wecom_destination_fingerprint(url_b)
    provider.save("WECOM_WEBHOOK_URL", url_a)
    channel = store.get_channel("wecom")
    assert channel is not None
    t0, record_id, _day = _seed_wecom_delivery(
        db, fingerprint=fp_a, status="retryable"
    )
    store.save_channel(
        channel.model_copy(update={"enabled": True, "confirmed_at": t0}), at=t0
    )

    # Corrupt settings_json on the wecom row directly.
    conn = sqlite3.connect(db)
    try:
        conn.execute(
            "UPDATE delivery_channels SET settings_json = '{corrupt' WHERE channel = 'wecom'"
        )
        conn.commit()
    finally:
        conn.close()

    # Changing the webhook secret must STILL bump destination_fingerprint,
    # clear confirmation, and cancel pending retries.
    provider.save("WECOM_WEBHOOK_URL", url_b)
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(
            "SELECT destination_fingerprint, confirmed_at FROM delivery_channels WHERE channel = 'wecom'"
        ).fetchone()
    finally:
        conn.close()
    assert row is not None
    assert row["destination_fingerprint"] == f"v1:{fp_b}"
    assert row["confirmed_at"] is None
    record = store.get_delivery(record_id)
    assert record is not None
    assert record.status == "cancelled"
    assert record.next_attempt_at is None
