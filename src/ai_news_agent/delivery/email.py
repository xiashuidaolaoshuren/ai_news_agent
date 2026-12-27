"""Email delivery channel over verified SMTP TLS (scheduled digest delivery T8a)."""

from __future__ import annotations

import hashlib
import ipaddress
import math
import re
import smtplib
import ssl
from dataclasses import dataclass
from email import policy as stdlib_email_policy
from email.message import EmailMessage as _StdlibEmailMessage
from email.utils import formatdate
from typing import Any, Literal

from ai_news_agent.credentials import CredentialsProvider
from ai_news_agent.delivery.channel import (
    ChannelName,
    Destination,
    NotReady,
    Readiness,
    Ready,
    SendResult,
    Unreadable,
)
from ai_news_agent.delivery.render import EmailMessage
from ai_news_agent.scheduling.models import ChannelConfig, EmailSettings

_FINGERPRINT_DOMAIN = b"ai-news-agent:delivery:email-destination:v1\x00"
_ATEXT = r"A-Za-z0-9!#$%&'*+/=?^_`{|}~-"
_LOCAL_RE = re.compile(rf"^[{_ATEXT}]+(?:\.[{_ATEXT}]+)*$")
_DOMAIN_LABEL_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?$")

_HOST_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")

_REASON_HOST = "SMTP host is missing or invalid"
_REASON_PORT = "SMTP port is missing or invalid"
_REASON_TLS = "SMTP TLS mode must be implicit or starttls"
_REASON_USERNAME = "SMTP username is missing or invalid"
_REASON_SENDER = "SMTP sender address is missing or invalid"
_REASON_RECIPIENT = "SMTP recipient address is missing or invalid"
_REASON_PASSWORD = "SMTP password is not configured"
_REASON_UNAUTHORIZED = "SMTP password is not authorized for this server"

TlsMode = Literal["implicit", "starttls"]


class _Abort(Exception):
    def __init__(self, result: SendResult) -> None:
        super().__init__("email submission aborted")
        self.result = result


def _close_quietly(conn: smtplib.SMTP) -> None:
    try:
        conn.close()
    except Exception:
        pass


def _require_verified_context(context: object) -> ssl.SSLContext:
    if not isinstance(context, ssl.SSLContext):
        raise ValueError("ssl_context must be an ssl.SSLContext")
    if context.verify_mode != ssl.CERT_REQUIRED or context.check_hostname is not True:
        raise ValueError(
            "ssl_context must require certificate verification and hostname checks"
        )
    return context


def _tls_failure(exc: BaseException) -> SendResult:
    if isinstance(exc, (ssl.SSLCertVerificationError, ssl.CertificateError)):
        return SendResult.permanent(
            error_code="certificate_error",
            error_summary="SMTP server certificate verification failed",
        )
    return SendResult.permanent(
        error_code="tls_error",
        error_summary="TLS connection to SMTP server failed",
    )


def _disconnected_failure() -> SendResult:
    return SendResult.retryable(
        error_code="connection_lost",
        error_summary="SMTP connection was lost",
    )


def _invalid_response_failure() -> SendResult:
    return SendResult.permanent(
        error_code="invalid_response",
        error_summary="SMTP server returned an unexpected response",
    )


def _io_failure(exc: BaseException) -> SendResult:
    if isinstance(exc, TimeoutError):
        return SendResult.retryable(
            error_code="timeout",
            error_summary="SMTP connection timed out",
        )
    if isinstance(exc, ConnectionRefusedError):
        return SendResult.retryable(
            error_code="connection_refused",
            error_summary="SMTP connection was refused",
        )
    if isinstance(
        exc, (ConnectionResetError, ConnectionAbortedError, BrokenPipeError)
    ):
        return SendResult.retryable(
            error_code="connection_lost",
            error_summary="SMTP connection was lost",
        )
    return SendResult.retryable(
        error_code="connection_error",
        error_summary="SMTP connection failed",
    )


_STAGE_REJECTION: dict[str, tuple[str, str]] = {
    "connect": ("provider_rejected", "SMTP server rejected the connection"),
    "ehlo": ("provider_rejected", "SMTP server refused EHLO"),
    "auth": ("provider_rejected", "SMTP server rejected authentication"),
    "mail": ("sender_rejected", "SMTP server rejected the sender address"),
    "rcpt": ("recipient_rejected", "SMTP server rejected the recipient address"),
    "data": ("message_rejected", "SMTP server rejected the message"),
    "final": ("message_rejected", "SMTP server rejected the message"),
    "starttls": ("starttls_unsupported", "SMTP server refused STARTTLS"),
}


def _response_failure(code: int, stage: str, *, in_auth: bool = False) -> SendResult:
    if in_auth and code in (535, 534, 530):
        return SendResult.permanent(
            error_code="auth_rejected",
            error_summary="SMTP authentication was rejected",
            auth_rejected=True,
        )
    if 400 <= code <= 499:
        return SendResult.retryable(
            error_code="temporary_failure",
            error_summary="SMTP server returned a temporary failure",
        )
    if 500 <= code <= 599:
        error_code, summary = _STAGE_REJECTION.get(
            stage, ("provider_rejected", "SMTP server rejected the request")
        )
        return SendResult.permanent(error_code=error_code, error_summary=summary)
    return SendResult.permanent(
        error_code="invalid_response",
        error_summary="SMTP server returned an unexpected response",
    )


def _run_step(action: Any) -> tuple[int, bytes]:
    try:
        return action()
    except smtplib.SMTPResponseException:
        raise _Abort(_invalid_response_failure()) from None
    except smtplib.SMTPServerDisconnected:
        raise _Abort(_disconnected_failure()) from None
    except smtplib.SMTPException:
        raise _Abort(_disconnected_failure()) from None
    except ssl.SSLError as exc:
        raise _Abort(_tls_failure(exc)) from None
    except OSError as exc:
        raise _Abort(_io_failure(exc)) from None


def _ehlo_checked(conn: smtplib.SMTP) -> None:
    try:
        code, _reply = conn.ehlo()
    except smtplib.SMTPResponseException:
        raise _Abort(_invalid_response_failure()) from None
    except ssl.SSLError as exc:
        raise _Abort(_tls_failure(exc)) from None
    except smtplib.SMTPServerDisconnected:
        raise _Abort(_disconnected_failure()) from None
    except smtplib.SMTPException:
        raise _Abort(_disconnected_failure()) from None
    except OSError as exc:
        raise _Abort(_io_failure(exc)) from None
    if code != 250:
        raise _Abort(_response_failure(code, "ehlo"))


def _normalize_host(raw: object) -> str:
    if not isinstance(raw, str):
        raise ValueError("host must be a string")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        raise ValueError("host is invalid")
    host = raw.strip().casefold()
    if not host or len(host) > 253:
        raise ValueError("host is invalid")
    if any(ord(ch) < 32 or ord(ch) == 127 or ch.isspace() for ch in host):
        raise ValueError("host is invalid")
    if "%" not in host:
        try:
            ipaddress.ip_address(host)
        except ValueError:
            pass
        else:
            return host
    if not host.isascii():
        raise ValueError("host is invalid")
    for label in host.split("."):
        if not _HOST_LABEL_RE.match(label):
            raise ValueError("host is invalid")
    return host


def _validate_port(raw: object) -> int:
    if isinstance(raw, bool) or not isinstance(raw, int) or not 1 <= raw <= 65535:
        raise ValueError("port must be an integer from 1 to 65535")
    return raw


def _validate_tls_mode(raw: object) -> TlsMode:
    if not isinstance(raw, str) or raw not in ("implicit", "starttls"):
        raise ValueError("tls mode must be implicit or starttls")
    return raw  # type: ignore[return-value]


def _validate_username(raw: object) -> str:
    if not isinstance(raw, str):
        raise ValueError("username must be a string")
    username = raw.strip()
    if not username:
        raise ValueError("username must not be blank")
    if not all(0x21 <= ord(ch) <= 0x7E for ch in username):
        raise ValueError("username contains unsupported characters")
    return username


def _normalize_mailbox(raw: object) -> str:
    """Validate one bare ASCII mailbox and return its canonical form."""
    if not isinstance(raw, str):
        raise ValueError("mailbox must be a string")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        raise ValueError("mailbox must not contain control characters")
    mailbox = raw.strip()
    if not mailbox or len(mailbox) > 254:
        raise ValueError("mailbox is invalid")
    if mailbox.count("@") != 1:
        raise ValueError("mailbox must be a single bare address")
    local, domain = mailbox.split("@")
    if not local or len(local) > 64 or not _LOCAL_RE.match(local):
        raise ValueError("mailbox local part is invalid")
    labels = domain.split(".")
    if len(labels) < 2:
        raise ValueError("mailbox domain is invalid")
    for label in labels:
        if not _DOMAIN_LABEL_RE.match(label):
            raise ValueError("mailbox domain is invalid")
    if len(labels[-1]) < 2:
        raise ValueError("mailbox domain is invalid")
    return f"{local}@{domain.lower()}"


def email_destination_fingerprint(recipient: str) -> str:
    """Return the base destination identity for one canonical recipient."""
    canonical = _normalize_mailbox(recipient)
    return hashlib.sha256(
        _FINGERPRINT_DOMAIN + canonical.encode("ascii")
    ).hexdigest()


@dataclass(frozen=True)
class _EmailSnapshot:
    host: str
    port: int
    tls_mode: TlsMode
    username: str
    sender: str
    recipient: str
    password: str

    def __repr__(self) -> str:
        return "_EmailSnapshot(<redacted>)"


def _validate_password(raw: object) -> str:
    if not isinstance(raw, str) or not raw.strip() or not raw.isascii():
        raise ValueError("password is invalid")
    return raw


def _snapshot_from_destination(destination: object) -> _EmailSnapshot | None:
    if not isinstance(destination, Destination):
        return None
    routing = destination.routing
    try:
        snapshot = _EmailSnapshot(
            host=_normalize_host(routing.get("host")),
            port=_validate_port(routing.get("port")),
            tls_mode=_validate_tls_mode(routing.get("tls_mode")),
            username=_validate_username(routing.get("username")),
            sender=_normalize_mailbox(routing.get("sender")),
            recipient=_normalize_mailbox(routing.get("recipient")),
            password=_validate_password(routing.get("password")),
        )
    except ValueError:
        return None
    if destination.fingerprint != email_destination_fingerprint(snapshot.recipient):
        return None
    return snapshot


def _validate_message(message: object) -> EmailMessage | None:
    if not isinstance(message, EmailMessage):
        return None
    if not isinstance(message.subject, str):
        return None
    if not isinstance(message.text, str) or not isinstance(message.html, str):
        return None
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in message.subject):
        return None
    return message


def _dot_stuff(data: bytes) -> bytes:
    """Dot-stuff CRLF-terminated message bytes per RFC 5321 without terminator."""
    if not data.endswith(b"\r\n"):
        data = data + b"\r\n"
    lines = data.split(b"\r\n")[:-1]
    out = bytearray()
    for line in lines:
        if line.startswith(b"."):
            out += b"."
        out += line
        out += b"\r\n"
    return bytes(out)


def _build_mime(message: EmailMessage, snapshot: _EmailSnapshot) -> bytes:
    mime = _StdlibEmailMessage(policy=stdlib_email_policy.SMTP)
    mime["From"] = snapshot.sender
    mime["To"] = snapshot.recipient
    mime["Subject"] = message.subject
    mime["Date"] = formatdate(usegmt=True)
    mime.set_content(
        message.text, subtype="plain", charset="utf-8", cte="quoted-printable"
    )
    mime.add_alternative(
        message.html, subtype="html", charset="utf-8", cte="quoted-printable"
    )
    return mime.as_bytes(policy=stdlib_email_policy.SMTP)


class EmailChannel:
    """SMTP delivery channel using the owner's authorized SMTP password."""

    channel: ChannelName = "email"

    def __init__(
        self,
        provider: CredentialsProvider,
        *,
        timeout: float = 30.0,
        ssl_context: ssl.SSLContext | None = None,
    ) -> None:
        if (
            isinstance(timeout, bool)
            or not isinstance(timeout, (int, float))
            or not math.isfinite(timeout)
            or timeout <= 0
        ):
            raise ValueError("timeout must be a positive finite number")
        self._provider = provider
        self._timeout = float(timeout)
        if ssl_context is not None:
            self._ssl_context = _require_verified_context(ssl_context)
        else:
            self._ssl_context = ssl.create_default_context()

    def readiness(self, config: ChannelConfig) -> Readiness:
        if (
            not isinstance(config, ChannelConfig)
            or config.channel != "email"
            or not isinstance(config.settings, EmailSettings)
        ):
            raise ValueError("EmailChannel requires an email ChannelConfig")
        settings = config.settings
        try:
            host = _normalize_host(settings.host)
        except ValueError:
            return NotReady(_REASON_HOST)
        try:
            port = _validate_port(settings.port)
        except ValueError:
            return NotReady(_REASON_PORT)
        try:
            tls_mode = _validate_tls_mode(settings.tls_mode)
        except ValueError:
            return NotReady(_REASON_TLS)
        try:
            username = _validate_username(settings.username)
        except ValueError:
            return NotReady(_REASON_USERNAME)
        try:
            sender = _normalize_mailbox(settings.sender)
        except ValueError:
            return NotReady(_REASON_SENDER)
        try:
            recipient = _normalize_mailbox(settings.recipient)
        except ValueError:
            return NotReady(_REASON_RECIPIENT)

        resolved = self._provider.resolve_smtp_password(host=host, port=port)
        if resolved.status == "unreadable":
            return Unreadable()
        if resolved.status == "unset":
            return NotReady(_REASON_PASSWORD)
        if resolved.status == "unauthorized":
            return NotReady(_REASON_UNAUTHORIZED)
        if resolved.status != "ok":
            return NotReady(_REASON_PASSWORD)
        try:
            password = _validate_password(resolved.value)
        except ValueError:
            return NotReady(_REASON_PASSWORD)

        destination = Destination(
            fingerprint=email_destination_fingerprint(recipient),
            credential_version=resolved.version,
            routing={
                "host": host,
                "port": port,
                "tls_mode": tls_mode,
                "username": username,
                "sender": sender,
                "recipient": recipient,
                "password": password,
            },
        )
        return Ready(destination)

    def _open_connection(self, snapshot: _EmailSnapshot) -> smtplib.SMTP:
        if snapshot.tls_mode == "implicit":
            try:
                conn: smtplib.SMTP = smtplib.SMTP_SSL(
                    snapshot.host,
                    snapshot.port,
                    timeout=self._timeout,
                    context=self._ssl_context,
                )
            except ssl.SSLError as exc:
                raise _Abort(_tls_failure(exc)) from None
            except smtplib.SMTPResponseException as exc:
                raise _Abort(
                    _response_failure(exc.smtp_code, "connect")
                ) from None
            except smtplib.SMTPServerDisconnected:
                raise _Abort(_disconnected_failure()) from None
            except smtplib.SMTPException:
                raise _Abort(_disconnected_failure()) from None
            except OSError as exc:
                raise _Abort(_io_failure(exc)) from None
            try:
                _ehlo_checked(conn)
            except BaseException:
                _close_quietly(conn)
                raise
            return conn

        try:
            plain: smtplib.SMTP = smtplib.SMTP(
                snapshot.host, snapshot.port, timeout=self._timeout
            )
        except smtplib.SMTPResponseException as exc:
            raise _Abort(
                _response_failure(exc.smtp_code, "connect")
            ) from None
        except ssl.SSLError as exc:
            raise _Abort(_tls_failure(exc)) from None
        except smtplib.SMTPServerDisconnected:
            raise _Abort(_disconnected_failure()) from None
        except smtplib.SMTPException:
            raise _Abort(_disconnected_failure()) from None
        except OSError as exc:
            raise _Abort(_io_failure(exc)) from None
        try:
            _ehlo_checked(plain)
            if not plain.has_extn("starttls"):
                raise _Abort(
                    SendResult.permanent(
                        error_code="starttls_unsupported",
                        error_summary="SMTP server does not support STARTTLS",
                    )
                )
            try:
                code, _reply = plain.starttls(context=self._ssl_context)
            except ssl.SSLError as exc:
                raise _Abort(_tls_failure(exc)) from None
            except smtplib.SMTPResponseException as exc:
                raise _Abort(
                    _response_failure(exc.smtp_code, "starttls")
                ) from None
            except smtplib.SMTPServerDisconnected:
                raise _Abort(_disconnected_failure()) from None
            except smtplib.SMTPNotSupportedError:
                raise _Abort(
                    SendResult.permanent(
                        error_code="starttls_unsupported",
                        error_summary="SMTP server does not support STARTTLS",
                    )
                ) from None
            except smtplib.SMTPException:
                raise _Abort(_disconnected_failure()) from None
            except OSError as exc:
                raise _Abort(_io_failure(exc)) from None
            if code != 220:
                raise _Abort(_response_failure(code, "starttls"))
            _ehlo_checked(plain)
        except BaseException:
            _close_quietly(plain)
            raise
        return plain

    def send(self, message: EmailMessage, destination: Destination) -> SendResult:
        snapshot = _snapshot_from_destination(destination)
        if snapshot is None:
            return SendResult.permanent(
                error_code="invalid_request",
                error_summary="email destination is invalid",
            )
        try:
            _require_verified_context(self._ssl_context)
        except ValueError:
            return SendResult.permanent(
                error_code="tls_error",
                error_summary="TLS certificate verification is required",
            )
        valid_message = _validate_message(message)
        if valid_message is None:
            return SendResult.permanent(
                error_code="invalid_request",
                error_summary="email message is invalid",
            )
        try:
            body = _dot_stuff(_build_mime(valid_message, snapshot))
        except (UnicodeError, ValueError, TypeError):
            return SendResult.permanent(
                error_code="invalid_request",
                error_summary="email message is invalid",
            )
        conn: smtplib.SMTP | None = None
        accepted = False
        try:
            conn = self._open_connection(snapshot)
            try:
                conn.login(snapshot.username, snapshot.password)
            except ssl.SSLError as exc:
                raise _Abort(_tls_failure(exc)) from None
            except smtplib.SMTPAuthenticationError as exc:
                raise _Abort(
                    _response_failure(exc.smtp_code, "auth", in_auth=True)
                ) from None
            except smtplib.SMTPResponseException:
                raise _Abort(_invalid_response_failure()) from None
            except smtplib.SMTPServerDisconnected:
                raise _Abort(_disconnected_failure()) from None
            except smtplib.SMTPNotSupportedError:
                raise _Abort(
                    SendResult.permanent(
                        error_code="provider_rejected",
                        error_summary=(
                            "SMTP authentication is not supported by the server"
                        ),
                    )
                ) from None
            except smtplib.SMTPException:
                raise _Abort(
                    SendResult.permanent(
                        error_code="provider_rejected",
                        error_summary="SMTP authentication is not available",
                    )
                ) from None
            except UnicodeError:
                raise _Abort(
                    SendResult.permanent(
                        error_code="invalid_request",
                        error_summary=(
                            "SMTP credentials are not valid for authentication"
                        ),
                    )
                ) from None
            except OSError as exc:
                raise _Abort(_io_failure(exc)) from None
            code, _reply = _run_step(lambda: conn.mail(snapshot.sender))
            if code != 250:
                raise _Abort(_response_failure(code, "mail"))
            code, _reply = _run_step(lambda: conn.rcpt(snapshot.recipient))
            if code not in (250, 251):
                raise _Abort(_response_failure(code, "rcpt"))
            code, _reply = _run_step(lambda: conn.docmd("DATA"))
            if code != 354:
                raise _Abort(_response_failure(code, "data"))
            try:
                conn.send(body)
            except ssl.SSLError as exc:
                raise _Abort(_tls_failure(exc)) from None
            except smtplib.SMTPServerDisconnected:
                raise _Abort(_disconnected_failure()) from None
            except smtplib.SMTPException:
                raise _Abort(_disconnected_failure()) from None
            except OSError as exc:
                raise _Abort(_io_failure(exc)) from None
            try:
                conn.send(b".\r\n")
                code, _reply = conn.getreply()
            except smtplib.SMTPResponseException:
                raise _Abort(
                    SendResult.unknown(
                        error_code="response_unclear",
                        error_summary=(
                            "SMTP server returned an unclear final response"
                        ),
                    )
                ) from None
            except (ssl.SSLError, smtplib.SMTPException, OSError):
                raise _Abort(
                    SendResult.unknown(
                        error_code="unknown_outcome",
                        error_summary=(
                            "SMTP message outcome is unknown after submission"
                        ),
                    )
                ) from None
            if code == 250:
                accepted = True
                return SendResult.accepted(None)
            if 400 <= code <= 499 or 500 <= code <= 599:
                raise _Abort(_response_failure(code, "final"))
            raise _Abort(
                SendResult.unknown(
                    error_code="response_unclear",
                    error_summary="SMTP server returned an unclear final response",
                )
            )
        except _Abort as exc:
            return exc.result
        except Exception:
            return SendResult.unknown(
                error_code="channel_exception",
                error_summary="email submission outcome is unknown",
            )
        finally:
            if conn is not None:
                if accepted:
                    try:
                        conn.quit()
                    except Exception:
                        pass
                _close_quietly(conn)


__all__ = [
    "EmailChannel",
    "email_destination_fingerprint",
]
