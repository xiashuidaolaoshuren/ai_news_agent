"""Encrypted credential overrides in SQLite (B9)."""

from __future__ import annotations

import getpass
import hashlib
import json
import os
import sqlite3
import stat
import subprocess
import tempfile
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

from cryptography.fernet import Fernet, InvalidToken

CredentialStatus = Literal["ui", "env", "unset", "unreadable"]

KeyFileStatus = Literal[
    "env",
    "existing",
    "created",
    "invalid",
    "recovery_required",
    "unavailable",
]

CREDENTIAL_ENV_NAMES: tuple[str, ...] = (
    "GITHUB_TOKEN",
    "HUGGINGFACE_TOKEN",
    "ZHIHU_ACCESS_SECRET",
    "BILIBILI_SESSDATA",
    "BILIBILI_BILI_JCT",
    "BILIBILI_BUVID3",
)

LLM_ENV_NAMES: tuple[str, ...] = (
    "OPENAI_API_KEY",
    "OPENAI_BASE_URL",
    "OPENAI_MODEL",
)

DELIVERY_CREDENTIAL_NAMES: tuple[str, ...] = (
    "SMTP_PASSWORD",
    "WECOM_WEBHOOK_URL",
    "TWILIO_ACCOUNT_SID",
    "TWILIO_AUTH_TOKEN",
)

_ALL_KNOWN_NAMES: frozenset[str] = (
    frozenset(CREDENTIAL_ENV_NAMES)
    | frozenset(LLM_ENV_NAMES)
    | frozenset(DELIVERY_CREDENTIAL_NAMES)
)

_SECRET_KEY_ENV = "AI_NEWS_AGENT_SECRET_KEY"
_SMTP_AUTH_USED_KEY = "smtp_password_authorization_used"


def key_file_path_for(db_path: Path | str) -> Path:
    """Return the sidecar key path beside *db_path*: ``<database name>.key``."""
    resolved = Path(db_path).expanduser().resolve()
    return resolved.parent / f"{resolved.name}.key"


def _protect_owner_only(path: Path) -> None:
    """Restrict *path* to the current owner before key bytes are written."""
    if os.name == "nt":
        try:
            subprocess.run(
                [
                    "icacls",
                    str(path),
                    "/inheritance:r",
                    "/grant:r",
                    f"{getpass.getuser()}:F",
                ],
                check=True,
                capture_output=True,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise OSError("could not restrict key-file permissions") from exc
        return
    os.chmod(path, 0o600)


class MissingSecretKeyError(RuntimeError):
    """Raised when a write requires AI_NEWS_AGENT_SECRET_KEY but it is missing or invalid."""


class UnknownCredentialNameError(ValueError):
    """Raised when a credential name is not one of the supported env names."""


@dataclass(frozen=True)
class ResolvedCredential:
    status: CredentialStatus
    value: str | None
    last4: str | None
    version: str | None


LlmFieldSource = Literal["saved", "environment"]


@dataclass(frozen=True)
class ResolvedLlmConfig:
    status: CredentialStatus
    api_key: str | None
    base_url: str | None
    model: str | None
    last4: str | None
    version: str | None
    base_url_source: LlmFieldSource | None = None
    model_source: LlmFieldSource | None = None


def _llm_field_source(status: CredentialStatus) -> LlmFieldSource | None:
    if status == "ui":
        return "saved"
    if status == "env":
        return "environment"
    return None


def sanitize_llm_base_url(value: str) -> str | None:
    """Return a public endpoint label without credentials, query, or private paths."""
    raw = value.strip()
    if not raw:
        return None
    try:
        parsed = urlsplit(raw)
        scheme = parsed.scheme.lower()
        hostname = parsed.hostname
        port = parsed.port
    except ValueError:
        return None
    if scheme not in ("http", "https") or not hostname:
        return None
    host = hostname.lower()
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    netloc = f"{host}:{port}" if port is not None else host
    path = parsed.path.rstrip("/")
    folded = path.casefold()
    if folded in ("", "/v1", "/api/v1"):
        safe_path = path
    elif folded.startswith("/v1/"):
        safe_path = "/v1"
    elif folded.startswith("/api/v1/"):
        safe_path = "/api/v1"
    else:
        safe_path = ""
    return f"{scheme}://{netloc}{safe_path}"


@dataclass(frozen=True)
class CredentialStatusRow:
    name: str
    status: CredentialStatus
    last4: str | None
    version: str | None


DeliverySecretStatus = Literal["set", "unset", "unreadable"]


@dataclass(frozen=True)
class DeliveryCredentialStatus:
    name: str
    status: DeliverySecretStatus


SmtpPasswordStatus = Literal["ok", "unset", "unreadable", "unauthorized"]
SmtpPasswordSource = Literal["saved", "environment"]


@dataclass(frozen=True)
class ResolvedSmtpPassword:
    """Immutable SMTP password resolution tied to a persisted server endpoint."""

    status: SmtpPasswordStatus
    value: str | None
    version: str
    source: SmtpPasswordSource | None
    authorized_host: str | None
    authorized_port: int | None


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (name,),
    ).fetchone()
    return row is not None


def _normalize_host(host: str | None) -> str:
    return host.strip().casefold() if isinstance(host, str) else ""


def _same_endpoint(
    host_a: str | None,
    port_a: int | None,
    host_b: str | None,
    port_b: int | None,
) -> bool:
    normalized_a = _normalize_host(host_a)
    return (
        bool(normalized_a)
        and normalized_a == _normalize_host(host_b)
        and port_a is not None
        and port_a == port_b
    )


def _smtp_auth_used(conn: sqlite3.Connection) -> bool:
    if not _table_exists(conn, "app_settings"):
        return False
    row = conn.execute(
        "SELECT value FROM app_settings WHERE key = ?",
        (_SMTP_AUTH_USED_KEY,),
    ).fetchone()
    if row is None:
        return False
    value = row["value"] if isinstance(row, sqlite3.Row) else row[0]
    return str(value).strip() == "1"


def _mark_smtp_auth_used(conn: sqlite3.Connection) -> None:
    if not _table_exists(conn, "app_settings"):
        return
    conn.execute(
        """
        INSERT INTO app_settings (key, value)
        VALUES (?, ?)
        ON CONFLICT(key) DO UPDATE SET value = excluded.value
        """,
        (_SMTP_AUTH_USED_KEY, "1"),
    )


def _smtp_auth_state(
    authorized_host: str | None,
    authorized_port: int | None,
    used: bool,
) -> Literal["bound", "revoked", "never"]:
    if (
        isinstance(authorized_host, str)
        and authorized_host.strip() != ""
        and authorized_port is not None
    ):
        return "bound"
    if used or authorized_host is not None or authorized_port is not None:
        return "revoked"
    return "never"


def _version_from_ciphertext(ciphertext: str) -> str:
    return hashlib.sha256(ciphertext.encode("utf-8")).hexdigest()[:16]


def _last4(value: str) -> str:
    return value[-4:] if value else ""


class CredentialsProvider:
    """Resolve and persist Fernet-encrypted secrets in the B5 ``secrets`` table."""

    def __init__(
        self,
        db_path: Path | str,
        *,
        environ: Mapping[str, str] | None = None,
        key_file: Path | None = None,
    ) -> None:
        self._db_path = Path(db_path)
        self._environ = environ if environ is not None else os.environ
        self._key_file = key_file

    def has_secret_key(self) -> bool:
        return self._fernet() is not None

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        """Yield an owned connection that always commits/rolls back and closes."""
        conn = sqlite3.connect(self._db_path)
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def bootstrap_key_file(self) -> KeyFileStatus:
        """Resolve the env key or an existing sidecar, creating one only when safe."""
        raw = self._environ.get(_SECRET_KEY_ENV)
        if raw and raw.strip():
            try:
                Fernet(raw.encode("utf-8"))
            except (ValueError, TypeError):
                return "invalid"
            return "env"
        if self._key_file is None:
            return "unavailable"
        try:
            info: os.stat_result | None = os.lstat(self._key_file)
        except FileNotFoundError:
            info = None
        except (OSError, ValueError):
            return "unavailable"
        if info is not None:
            if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
                return "invalid"
            data = self._read_key_file()
            if data is None:
                return "invalid"
            try:
                Fernet(data)
            except (ValueError, TypeError):
                return "invalid"
            return "existing"
        if self._has_encrypted_rows():
            return "recovery_required"
        return self._create_key_file()

    def _has_encrypted_rows(self) -> bool:
        try:
            with self._connect() as conn:
                row = conn.execute("SELECT 1 FROM secrets LIMIT 1").fetchone()
        except sqlite3.Error:
            # Cannot prove the database holds no ciphertext; never rotate blindly.
            return True
        return row is not None

    def _create_key_file(self) -> KeyFileStatus:
        if self._key_file is None:
            return "unavailable"
        try:
            self._key_file.parent.mkdir(parents=True, exist_ok=True)
            fd, raw_tmp = tempfile.mkstemp(
                prefix=f".{self._key_file.name}.",
                suffix=".key",
                dir=self._key_file.parent,
            )
        except OSError:
            return "unavailable"
        os.close(fd)
        tmp = Path(raw_tmp)
        try:
            try:
                _protect_owner_only(tmp)
                with tmp.open("wb") as handle:
                    handle.write(Fernet.generate_key() + b"\n")
                    handle.flush()
                    os.fsync(handle.fileno())
            except OSError:
                return "unavailable"
            try:
                os.link(tmp, self._key_file)
            except FileExistsError:
                data = self._read_key_file()
                if data is None:
                    return "invalid"
                try:
                    Fernet(data)
                except (ValueError, TypeError):
                    return "invalid"
                return "existing"
            except OSError:
                return "unavailable"
            return "created"
        finally:
            try:
                tmp.unlink()
            except OSError:
                pass

    def save(self, name: str, value: str) -> None:
        self._validate_name(name)
        fernet = self._require_fernet()
        ciphertext = fernet.encrypt(value.encode("utf-8")).decode("utf-8")
        if name == "SMTP_PASSWORD":
            conn = sqlite3.connect(self._db_path, isolation_level=None)
            conn.row_factory = sqlite3.Row
            try:
                conn.execute("BEGIN IMMEDIATE")
                self._upsert_row(name, ciphertext, conn=conn)
                self._revoke_smtp_authorization(conn)
                conn.commit()
            except Exception:
                if conn.in_transaction:
                    conn.rollback()
                raise
            finally:
                conn.close()
            return
        if name == "WECOM_WEBHOOK_URL":
            conn = sqlite3.connect(self._db_path, isolation_level=None)
            conn.row_factory = sqlite3.Row
            try:
                conn.execute("BEGIN IMMEDIATE")
                self._upsert_row(name, ciphertext, conn=conn)
                self._sync_wecom_destination(conn, value)
                conn.commit()
            except Exception:
                if conn.in_transaction:
                    conn.rollback()
                raise
            finally:
                conn.close()
            return
        self._upsert_row(name, ciphertext)

    def delete(self, name: str) -> None:
        self._validate_name(name)
        if name == "SMTP_PASSWORD":
            conn = sqlite3.connect(self._db_path, isolation_level=None)
            conn.row_factory = sqlite3.Row
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute("DELETE FROM secrets WHERE name = ?", (name,))
                self._revoke_smtp_authorization(conn)
                conn.commit()
            except Exception:
                if conn.in_transaction:
                    conn.rollback()
                raise
            finally:
                conn.close()
            return
        if name == "WECOM_WEBHOOK_URL":
            conn = sqlite3.connect(self._db_path, isolation_level=None)
            conn.row_factory = sqlite3.Row
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute("DELETE FROM secrets WHERE name = ?", (name,))
                self._sync_wecom_destination(conn, None)
                conn.commit()
            except Exception:
                if conn.in_transaction:
                    conn.rollback()
                raise
            finally:
                conn.close()
            return
        with self._connect() as conn:
            conn.execute("DELETE FROM secrets WHERE name = ?", (name,))

    def _sync_wecom_destination(
        self, conn: sqlite3.Connection, webhook_url: str | None
    ) -> None:
        """Keep the WeCom channel destination in sync with a raw secret edit."""
        from ai_news_agent.delivery.channel import (
            _version_number,
            destination_identity,
        )
        from ai_news_agent.delivery.wecom import wecom_destination_fingerprint
        from ai_news_agent.scheduling.store import (
            ScheduleStore,
            _read_destination_version,
            _write_destination_version,
        )

        if not _table_exists(conn, "delivery_channels"):
            return
        new_fp: str | None = None
        if webhook_url is not None:
            try:
                new_fp = wecom_destination_fingerprint(webhook_url)
            except (ValueError, TypeError):
                new_fp = None
        store = ScheduleStore(self._db_path, conn=conn)
        try:
            existing = store.get_channel("wecom")
        except (ValueError, TypeError):
            row = conn.execute(
                "SELECT destination_fingerprint FROM delivery_channels WHERE channel = 'wecom'"
            ).fetchone()
            if row is None:
                return
            old_fp = row["destination_fingerprint"] if isinstance(row, sqlite3.Row) else row[0]
            counter = _read_destination_version(conn, "wecom")
            old_identity: str | None = None
            old_version = 0
            if isinstance(old_fp, str) and old_fp:
                try:
                    old_identity = destination_identity(old_fp)
                    old_version = _version_number(old_fp)
                except ValueError:
                    old_identity = None
            new_version: int | None = counter
            if new_fp is None:
                stored_fp = None
                if old_fp is not None:
                    new_version = max(counter or 0, old_version)
            elif old_fp is not None and old_identity == destination_identity(new_fp):
                stored_fp = old_fp
                if counter is not None:
                    new_version = max(counter, old_version)
            elif old_fp is None and counter is None:
                stored_fp = new_fp
                new_version = 0
            else:
                next_v = max(counter or 0, old_version) + 1
                stored_fp = f"v{next_v}:{destination_identity(new_fp)}"
                new_version = next_v
            if new_version is not None and new_version != counter:
                _write_destination_version(conn, "wecom", new_version)
            changed = old_fp is None or stored_fp != old_fp
            if changed:
                conn.execute(
                    """
                    UPDATE delivery_channels
                    SET destination_fingerprint = ?, confirmed_at = NULL
                    WHERE channel = 'wecom'
                    """,
                    (stored_fp,),
                )
            if _table_exists(conn, "delivery_records"):
                now_iso = datetime.now(UTC).isoformat()
                if stored_fp is None:
                    conn.execute(
                        """
                        UPDATE delivery_records SET
                          status = 'cancelled',
                          next_attempt_at = NULL,
                          updated_at = ?,
                          error_summary = COALESCE(NULLIF(error_summary, ''), 'destination_changed')
                        WHERE kind = 'scheduled' AND channel = 'wecom'
                          AND status IN ('pending', 'retryable')
                        """,
                        (now_iso,),
                    )
                else:
                    conn.execute(
                        """
                        UPDATE delivery_records SET
                          status = 'cancelled',
                          next_attempt_at = NULL,
                          updated_at = ?,
                          error_summary = COALESCE(NULLIF(error_summary, ''), 'destination_changed')
                        WHERE kind = 'scheduled' AND channel = 'wecom'
                          AND status IN ('pending', 'retryable')
                          AND (destination_fingerprint IS NULL OR destination_fingerprint != ?)
                        """,
                        (now_iso, stored_fp),
                    )
            return
        if existing is None:
            return
        store.save_channel(
            existing.model_copy(
                update={
                    "destination_fingerprint": new_fp,
                    "confirmed_at": None,
                }
            )
        )

    def _revoke_smtp_authorization(self, conn: sqlite3.Connection) -> None:
        """Invalidate a persisted SMTP endpoint binding after a raw secret change."""
        from ai_news_agent.scheduling.models import EmailSettings

        if not _table_exists(conn, "delivery_channels"):
            return
        row = conn.execute(
            "SELECT settings_json FROM delivery_channels WHERE channel = 'email'"
        ).fetchone()
        if row is None:
            return
        settings_json = row["settings_json"] if isinstance(row, sqlite3.Row) else row[0]
        try:
            settings = EmailSettings.model_validate(json.loads(settings_json))
        except (ValueError, TypeError):
            return
        if settings.authorized_host is None and settings.authorized_port is None:
            # Never authorized: raw storage alone does not create authorization history.
            return
        updated = settings.model_copy(
            update={"authorized_host": None, "authorized_port": None}
        )
        conn.execute(
            "UPDATE delivery_channels SET settings_json = ? WHERE channel = 'email'",
            (updated.model_dump_json(exclude_none=True),),
        )
        _mark_smtp_auth_used(conn)

    def save_smtp_config(
        self,
        config: Any,
        *,
        password: str | None = None,
    ) -> Any:
        """Save email channel config, binding SMTP authorization on explicit setup."""
        from ai_news_agent.scheduling.models import ChannelConfig, EmailSettings
        from ai_news_agent.scheduling.store import ScheduleStore

        if not isinstance(config, ChannelConfig):
            raise TypeError("config must be a ChannelConfig")
        if config.channel != "email" or not isinstance(config.settings, EmailSettings):
            raise ValueError("save_smtp_config requires an email channel config")
        settings = config.settings
        host_value = (
            settings.host.strip()
            if isinstance(settings.host, str) and settings.host.strip()
            else None
        )
        port = settings.port
        complete = host_value is not None and port is not None

        ciphertext: str | None = None
        if password is not None:
            if not isinstance(password, str) or not password.strip():
                raise ValueError("SMTP password must not be blank")
            if not complete:
                raise ValueError("SMTP host and port are required to authorize a password")
            fernet = self._require_fernet()
            ciphertext = fernet.encrypt(password.encode("utf-8")).decode("utf-8")

        conn = sqlite3.connect(self._db_path, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("BEGIN IMMEDIATE")
            if not _table_exists(conn, "delivery_channels"):
                raise RuntimeError("delivery_channels table is missing")
            store = ScheduleStore(self._db_path, conn=conn)
            existing = store.get_channel("email")
            existing_settings = (
                existing.settings
                if existing is not None and isinstance(existing.settings, EmailSettings)
                else None
            )
            prev_host = existing_settings.host if existing_settings is not None else None
            prev_port = existing_settings.port if existing_settings is not None else None
            prev_auth_host = (
                existing_settings.authorized_host if existing_settings is not None else None
            )
            prev_auth_port = (
                existing_settings.authorized_port if existing_settings is not None else None
            )
            marker_used = _smtp_auth_used(conn)
            state = _smtp_auth_state(prev_auth_host, prev_auth_port, marker_used)
            secret_row = self._fetch_row("SMTP_PASSWORD", conn=conn)
            has_env = bool(self._environ.get("SMTP_PASSWORD"))
            has_secret = secret_row is not None or has_env

            new_auth_host: str | None
            new_auth_port: int | None
            if password is not None:
                new_auth_host = host_value
                new_auth_port = port
                _mark_smtp_auth_used(conn)
            elif not complete:
                # Draft edits keep the authorization record, so clearing the
                # endpoint cannot be used to retarget it without a password.
                new_auth_host = prev_auth_host
                new_auth_port = prev_auth_port
            elif state == "bound":
                if _same_endpoint(prev_auth_host, prev_auth_port, host_value, port):
                    new_auth_host = host_value
                    new_auth_port = port
                    _mark_smtp_auth_used(conn)
                else:
                    raise ValueError(
                        "SMTP host or port changed; re-enter the SMTP password "
                        "to authorize it"
                    )
            elif state == "revoked":
                same_prior = _same_endpoint(prev_host, prev_port, host_value, port)
                if not has_secret or same_prior:
                    new_auth_host = None
                    new_auth_port = None
                else:
                    raise ValueError(
                        "SMTP host or port changed; re-enter the SMTP password "
                        "to authorize it"
                    )
            else:
                if secret_row is None and has_env:
                    # First explicit local setup binds the env password without
                    # copying it into SQLite.
                    new_auth_host = host_value
                    new_auth_port = port
                    _mark_smtp_auth_used(conn)
                else:
                    new_auth_host = None
                    new_auth_port = None

            updated_settings = settings.model_copy(
                update={
                    "host": host_value,
                    "authorized_host": new_auth_host,
                    "authorized_port": new_auth_port,
                }
            )
            updated_config = config.model_copy(update={"settings": updated_settings})
            if ciphertext is not None:
                self._upsert_row("SMTP_PASSWORD", ciphertext, conn=conn)
            store.save_channel(updated_config)
            conn.commit()
            return updated_config
        except Exception:
            if conn.in_transaction:
                conn.rollback()
            raise
        finally:
            conn.close()

    def resolve_smtp_password(self, *, host: str, port: int) -> ResolvedSmtpPassword:
        """Resolve the SMTP password and its host/port authorization in one snapshot."""
        from ai_news_agent.scheduling.models import EmailSettings

        conn = sqlite3.connect(self._db_path, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("BEGIN")
            row = self._fetch_row("SMTP_PASSWORD", conn=conn)
            settings_json: str | None = None
            if _table_exists(conn, "delivery_channels"):
                channel_row = conn.execute(
                    "SELECT settings_json FROM delivery_channels WHERE channel = 'email'"
                ).fetchone()
                if channel_row is not None:
                    settings_json = channel_row["settings_json"]
        finally:
            if conn.in_transaction:
                conn.rollback()
            conn.close()

        settings: EmailSettings | None = None
        if settings_json is not None:
            try:
                settings = EmailSettings.model_validate(json.loads(settings_json))
            except (ValueError, TypeError):
                settings = None
        authorized_host = settings.authorized_host if settings is not None else None
        authorized_port = settings.authorized_port if settings is not None else None

        if row is not None:
            ciphertext = row["ciphertext"]
            version = _version_from_ciphertext(ciphertext)
            plain = self._decrypt(ciphertext)
            if plain is None:
                return ResolvedSmtpPassword(
                    status="unreadable",
                    value=None,
                    version=version,
                    source="saved",
                    authorized_host=authorized_host,
                    authorized_port=authorized_port,
                )
            source: SmtpPasswordSource = "saved"
            value = plain
        else:
            env_val = self._environ.get("SMTP_PASSWORD")
            if not env_val:
                return ResolvedSmtpPassword(
                    status="unset",
                    value=None,
                    version="unset",
                    source=None,
                    authorized_host=authorized_host,
                    authorized_port=authorized_port,
                )
            version = "env"
            source = "environment"
            value = env_val

        target_host = _normalize_host(host)
        authorized = (
            settings is not None
            and target_host != ""
            and authorized_port is not None
            and authorized_port == port
            and settings.port == authorized_port
            and isinstance(authorized_host, str)
            and _normalize_host(authorized_host) == target_host
            and _normalize_host(settings.host) == target_host
        )
        if not authorized:
            return ResolvedSmtpPassword(
                status="unauthorized",
                value=None,
                version=version,
                source=source,
                authorized_host=authorized_host,
                authorized_port=authorized_port,
            )
        return ResolvedSmtpPassword(
            status="ok",
            value=value,
            version=version,
            source=source,
            authorized_host=authorized_host,
            authorized_port=authorized_port,
        )

    def save_llm(
        self,
        *,
        api_key: str,
        base_url: str | None = None,
        model: str | None = None,
    ) -> None:
        if not api_key or not api_key.strip():
            raise ValueError("api_key must not be blank")
        fernet = self._require_fernet()
        now = datetime.now(UTC).isoformat()
        rows: list[tuple[str, str]] = [(LLM_ENV_NAMES[0], fernet.encrypt(api_key.encode()).decode())]
        deletes: list[str] = []
        if base_url is not None:
            rows.append(
                (LLM_ENV_NAMES[1], fernet.encrypt(base_url.encode()).decode()),
            )
        else:
            deletes.append(LLM_ENV_NAMES[1])
        if model is not None:
            rows.append((LLM_ENV_NAMES[2], fernet.encrypt(model.encode()).decode()))
        else:
            deletes.append(LLM_ENV_NAMES[2])

        with self._connect() as conn:
            for name in deletes:
                conn.execute("DELETE FROM secrets WHERE name = ?", (name,))
            for name, ciphertext in rows:
                conn.execute(
                    """
                    INSERT INTO secrets (name, ciphertext, updated_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(name) DO UPDATE SET
                      ciphertext = excluded.ciphertext,
                      updated_at = excluded.updated_at
                    """,
                    (name, ciphertext, now),
                )
            conn.commit()

    def delete_llm(self) -> None:
        with self._connect() as conn:
            for name in LLM_ENV_NAMES:
                conn.execute("DELETE FROM secrets WHERE name = ?", (name,))

    def resolve(self, name: str) -> ResolvedCredential:
        self._validate_name(name)
        row = self._fetch_row(name)
        if row is None:
            env_val = self._environ.get(name)
            if env_val:
                return ResolvedCredential(
                    status="env",
                    value=env_val,
                    last4=_last4(env_val),
                    version=None,
                )
            return ResolvedCredential(status="unset", value=None, last4=None, version=None)

        ciphertext = row["ciphertext"]
        version = _version_from_ciphertext(ciphertext)
        plain = self._decrypt(ciphertext)
        if plain is None:
            return ResolvedCredential(
                status="unreadable",
                value=None,
                last4=None,
                version=version,
            )
        return ResolvedCredential(
            status="ui",
            value=plain,
            last4=_last4(plain),
            version=version,
        )

    def resolve_llm(self) -> ResolvedLlmConfig:
        parts = {name: self.resolve(name) for name in LLM_ENV_NAMES}
        version = self._llm_version(parts)
        if any(p.status == "unreadable" for p in parts.values()):
            return ResolvedLlmConfig(
                status="unreadable",
                api_key=None,
                base_url=None,
                model=None,
                last4=None,
                version=version,
            )

        api = parts["OPENAI_API_KEY"]
        base = parts["OPENAI_BASE_URL"]
        model_part = parts["OPENAI_MODEL"]

        if api.status == "ui":
            status: CredentialStatus = "ui"
        elif api.status == "env":
            status = "env"
        elif self._environ.get("OPENAI_API_KEY"):
            status = "env"
        else:
            status = "unset"

        return ResolvedLlmConfig(
            status=status,
            api_key=api.value,
            base_url=base.value,
            model=model_part.value,
            last4=api.last4 if api.status in ("ui", "env") else None,
            version=version,
            base_url_source=_llm_field_source(base.status),
            model_source=_llm_field_source(model_part.status),
        )

    def statuses(self) -> list[CredentialStatusRow]:
        rows: list[CredentialStatusRow] = []
        for name in CREDENTIAL_ENV_NAMES:
            resolved = self.resolve(name)
            rows.append(
                CredentialStatusRow(
                    name=name,
                    status=resolved.status,
                    last4=resolved.last4 if resolved.status in ("ui", "env") else None,
                    version=resolved.version,
                )
            )
        llm = self.resolve_llm()
        rows.append(
            CredentialStatusRow(
                name="llm",
                status=llm.status,
                last4=llm.last4 if llm.status in ("ui", "env") else None,
                version=llm.version,
            )
        )
        return rows

    def delivery_statuses(self) -> list[DeliveryCredentialStatus]:
        """Report delivery credential presence without values, tails, or errors."""
        rows: list[DeliveryCredentialStatus] = []
        for name in DELIVERY_CREDENTIAL_NAMES:
            resolved = self.resolve(name)
            if resolved.status == "unreadable":
                status: DeliverySecretStatus = "unreadable"
            elif resolved.status in ("ui", "env"):
                status = "set"
            else:
                status = "unset"
            rows.append(DeliveryCredentialStatus(name=name, status=status))
        return rows

    def _llm_version(self, parts: dict[str, ResolvedCredential]) -> str | None:
        versions: list[str] = []
        for name in LLM_ENV_NAMES:
            row = self._fetch_row(name)
            if row is not None:
                versions.append(_version_from_ciphertext(row["ciphertext"]))
        if not versions:
            return None
        combined = "|".join(sorted(versions))
        return hashlib.sha256(combined.encode()).hexdigest()[:16]

    def _validate_name(self, name: str) -> None:
        if name not in _ALL_KNOWN_NAMES:
            raise UnknownCredentialNameError(name)

    def _fernet(self) -> Fernet | None:
        raw = self._environ.get(_SECRET_KEY_ENV)
        if raw and raw.strip():
            # A nonblank env key is authoritative; a malformed one stays unusable
            # rather than silently falling back to the sidecar.
            try:
                return Fernet(raw.encode("utf-8"))
            except (ValueError, TypeError):
                return None
        data = self._read_key_file()
        if data is None:
            return None
        try:
            return Fernet(data)
        except (ValueError, TypeError):
            return None

    def _read_key_file(self) -> bytes | None:
        if self._key_file is None:
            return None
        try:
            info = os.lstat(self._key_file)
        except (OSError, ValueError):
            return None
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
            return None
        try:
            raw = self._key_file.read_bytes()
        except OSError:
            return None
        data = raw.strip()
        return data or None

    def _require_fernet(self) -> Fernet:
        fernet = self._fernet()
        if fernet is None:
            raise MissingSecretKeyError(_SECRET_KEY_ENV)
        return fernet

    def _decrypt(self, ciphertext: str) -> str | None:
        fernet = self._fernet()
        if fernet is None:
            return None
        try:
            return fernet.decrypt(ciphertext.encode("utf-8")).decode("utf-8")
        except InvalidToken:
            return None

    def _fetch_row(
        self,
        name: str,
        *,
        conn: sqlite3.Connection | None = None,
    ) -> dict[str, Any] | None:
        def _select(connection: sqlite3.Connection) -> Any | None:
            return connection.execute(
                "SELECT name, ciphertext, updated_at FROM secrets WHERE name = ?",
                (name,),
            ).fetchone()

        if conn is not None:
            row = _select(conn)
        else:
            with self._connect() as owned:
                row = _select(owned)
        if row is None:
            return None
        if isinstance(row, sqlite3.Row):
            return dict(row)
        return {"name": row[0], "ciphertext": row[1], "updated_at": row[2]}

    def _upsert_row(
        self,
        name: str,
        ciphertext: str,
        *,
        conn: sqlite3.Connection | None = None,
    ) -> None:
        now = datetime.now(UTC).isoformat()
        statement = """
            INSERT INTO secrets (name, ciphertext, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(name) DO UPDATE SET
              ciphertext = excluded.ciphertext,
              updated_at = excluded.updated_at
        """
        if conn is not None:
            conn.execute(statement, (name, ciphertext, now))
            return
        with self._connect() as owned:
            owned.execute(statement, (name, ciphertext, now))
            owned.commit()


__all__ = [
    "CREDENTIAL_ENV_NAMES",
    "DELIVERY_CREDENTIAL_NAMES",
    "LLM_ENV_NAMES",
    "CredentialStatusRow",
    "DeliveryCredentialStatus",
    "DeliverySecretStatus",
    "CredentialsProvider",
    "KeyFileStatus",
    "MissingSecretKeyError",
    "key_file_path_for",
    "ResolvedCredential",
    "ResolvedLlmConfig",
    "ResolvedSmtpPassword",
    "SmtpPasswordSource",
    "SmtpPasswordStatus",
    "UnknownCredentialNameError",
]
