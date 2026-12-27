"""Twilio WhatsApp template delivery channel (scheduled digest delivery T8c).

The channel submits only an owner-configured, provider-approved Twilio Content
template. There is no free-form fallback: without a valid production template
the channel stays ``NotReady`` locally, and at send time the template approval
endpoint must confirm approval before the single Messages request is made.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import re
import ssl
import threading
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from typing import Any

import httpx

from ai_news_agent.credential_health import health_version_for_source
from ai_news_agent.credentials import CredentialsProvider, ResolvedCredential
from ai_news_agent.delivery.channel import (
    ChannelName,
    Destination,
    NotReady,
    Readiness,
    Ready,
    SendResult,
    Unreadable,
)
from ai_news_agent.delivery.render import WhatsAppMessage
from ai_news_agent.scheduling.models import ChannelConfig, WhatsAppSettings

WHATSAPP_FINGERPRINT_DOMAIN = "ai_news_agent.delivery.whatsapp.destination.v1"

_DEFAULT_TIMEOUT = 10.0
_SANDBOX_SENDER = "+14155238886"
_WHATSAPP_PREFIX = "whatsapp:"
_E164_RE = re.compile(r"\+[1-9][0-9]{1,14}", re.ASCII)
_TEMPLATE_RE = re.compile(r"HX[0-9a-fA-F]{32}", re.ASCII)
_ACCOUNT_SID_RE = re.compile(r"AC[0-9a-fA-F]{32}", re.ASCII)
_MESSAGE_SID_RE = re.compile(r"(?:SM|MM)[0-9a-fA-F]{32}", re.ASCII)

_CONTENT_HOST = "https://content.twilio.com"
_API_HOST = "https://api.twilio.com"

_FAILURE_STATUSES = frozenset({"failed", "undelivered", "canceled", "cancelled"})

_AUTH_ERROR_CODES = frozenset({20003, 20008})
_RATE_LIMIT_ERROR_CODES = frozenset({20429})
_TEMPLATE_ERROR_CODES = frozenset({63016, 63027, 63040})
_SENDER_ERROR_CODES = frozenset({63007})

_RETRY_AFTER_SECONDS_RE = re.compile(r"[0-9]+", re.ASCII)
_RETRY_AFTER_MAX = timedelta(days=36500)

_APPROVAL_REJECTED_SUMMARY = "Twilio WhatsApp template is not approved for this account"
_AUTH_REJECTED_SUMMARY = "Twilio rejected the account credentials"
_TEMPLATE_REJECTED_SUMMARY = "Twilio rejected the WhatsApp template"
_SENDER_REJECTED_SUMMARY = "Twilio rejected the WhatsApp sender"
_PROVIDER_REJECTED_SUMMARY = "Twilio rejected the WhatsApp request"
_RATE_LIMITED_SUMMARY = "Twilio rate limited the WhatsApp request"
_INVALID_RESPONSE_SUMMARY = "WhatsApp provider response did not include a valid message identifier"
_RESPONSE_UNCLEAR_SUMMARY = "WhatsApp provider response did not confirm acceptance"
_TEMPORARY_FAILURE_SUMMARY = "WhatsApp provider is temporarily unavailable"
_TIMEOUT_SUMMARY = "WhatsApp provider request timed out"
_CONNECTION_ERROR_SUMMARY = (
    "Connection to the WhatsApp provider failed before the request was sent"
)
_CONNECTION_LOST_SUMMARY = (
    "Connection to the WhatsApp provider was lost during submission"
)
_CERTIFICATE_ERROR_SUMMARY = (
    "TLS certificate verification failed for the WhatsApp provider"
)
_TLS_ERROR_SUMMARY = "TLS connection to the WhatsApp provider failed"

_PROVIDER_LOGGERS = (
    "httpx",
    "httpcore",
    "httpcore.connection",
    "httpcore.http11",
    "httpcore.http2",
)
_PROVIDER_LOG_SCOPE: ContextVar[bool] = ContextVar(
    "whatsapp_provider_log_scope", default=False
)


class _ProviderLogDropFilter(logging.Filter):
    """Drop provider-transport log records only inside a WhatsApp send scope."""

    def filter(self, record: logging.LogRecord) -> bool:
        return not _PROVIDER_LOG_SCOPE.get()


_PROVIDER_LOG_FILTER = _ProviderLogDropFilter()
_PROVIDER_LOG_LOCK = threading.Lock()
_PROVIDER_LOG_DEPTH = 0


@contextmanager
def _redact_provider_logs() -> Iterator[None]:
    """Suppress httpx/httpcore records for this context only.

    The filters stay installed while any send is active so concurrent sends
    cannot remove them early; unrelated loggers and other threads/contexts keep
    flowing because the filter reads the per-context flag.
    """
    global _PROVIDER_LOG_DEPTH
    token = _PROVIDER_LOG_SCOPE.set(True)
    with _PROVIDER_LOG_LOCK:
        if _PROVIDER_LOG_DEPTH == 0:
            for name in _PROVIDER_LOGGERS:
                logger = logging.getLogger(name)
                if _PROVIDER_LOG_FILTER not in logger.filters:
                    logger.addFilter(_PROVIDER_LOG_FILTER)
        _PROVIDER_LOG_DEPTH += 1
    try:
        yield
    finally:
        _PROVIDER_LOG_SCOPE.reset(token)
        with _PROVIDER_LOG_LOCK:
            _PROVIDER_LOG_DEPTH -= 1
            if _PROVIDER_LOG_DEPTH == 0:
                for name in _PROVIDER_LOGGERS:
                    logging.getLogger(name).removeFilter(_PROVIDER_LOG_FILTER)


def _walk_exception_chain(exc: BaseException) -> Iterator[BaseException]:
    seen: set[int] = set()
    pending: list[BaseException] = [exc]
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        yield current
        cause = getattr(current, "__cause__", None)
        if isinstance(cause, BaseException):
            pending.append(cause)
        context = getattr(current, "__context__", None)
        if isinstance(context, BaseException):
            pending.append(context)


def _tls_failure_code(exc: BaseException) -> str | None:
    chain = list(_walk_exception_chain(exc))
    if any(
        isinstance(item, (ssl.SSLCertVerificationError, ssl.CertificateError))
        for item in chain
    ):
        return "certificate_error"
    if any(isinstance(item, ssl.SSLError) for item in chain):
        return "tls_error"
    return None


def _transport_failure(exc: BaseException, *, submitted: bool) -> SendResult:
    """Classify an HTTP transport exception without exposing its text."""
    tls_code = (
        _tls_failure_code(exc)
        if not submitted
        or isinstance(exc, (httpx.ConnectError, ssl.SSLError, ssl.CertificateError))
        else None
    )
    if tls_code == "certificate_error":
        return SendResult.permanent(
            error_code="certificate_error",
            error_summary=_CERTIFICATE_ERROR_SUMMARY,
        )
    if tls_code == "tls_error":
        return SendResult.permanent(
            error_code="tls_error",
            error_summary=_TLS_ERROR_SUMMARY,
        )
    if isinstance(exc, httpx.ConnectTimeout):
        return SendResult.retryable(
            error_code="timeout",
            error_summary=_TIMEOUT_SUMMARY,
        )
    if isinstance(exc, (httpx.ConnectError, httpx.PoolTimeout)):
        return SendResult.retryable(
            error_code="connection_error",
            error_summary=_CONNECTION_ERROR_SUMMARY,
        )
    if isinstance(exc, httpx.TimeoutException):
        if submitted:
            return SendResult.unknown(
                error_code="timeout",
                error_summary=_TIMEOUT_SUMMARY,
            )
        return SendResult.retryable(
            error_code="timeout",
            error_summary=_TIMEOUT_SUMMARY,
        )
    if isinstance(exc, (httpx.NetworkError, httpx.ProtocolError)):
        if submitted:
            return SendResult.unknown(
                error_code="connection_lost",
                error_summary=_CONNECTION_LOST_SUMMARY,
            )
        return SendResult.retryable(
            error_code="connection_error",
            error_summary=_CONNECTION_ERROR_SUMMARY,
        )
    if isinstance(exc, (httpx.TransportError, OSError)):
        if submitted:
            if isinstance(exc, httpx.TransportError):
                return SendResult.unknown(
                    error_code="unknown_outcome",
                    error_summary=_RESPONSE_UNCLEAR_SUMMARY,
                )
            return SendResult.unknown(
                error_code="connection_lost",
                error_summary=_CONNECTION_LOST_SUMMARY,
            )
        return SendResult.retryable(
            error_code="temporary_failure",
            error_summary=_TEMPORARY_FAILURE_SUMMARY,
        )
    if submitted:
        return SendResult.unknown(
            error_code="unknown_outcome",
            error_summary=_RESPONSE_UNCLEAR_SUMMARY,
        )
    return SendResult.retryable(
        error_code="temporary_failure",
        error_summary=_TEMPORARY_FAILURE_SUMMARY,
    )


def _twilio_error_code(response: httpx.Response) -> int | None:
    data = _json_object(response)
    if data is None:
        return None
    raw = data.get("code")
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw
    if isinstance(raw, str) and _RETRY_AFTER_SECONDS_RE.fullmatch(raw):
        try:
            return int(raw)
        except ValueError:
            return None
    return None


def _parse_retry_after(raw: str | None) -> timedelta | None:
    if not isinstance(raw, str):
        return None
    value = raw.strip()
    if not value:
        return None
    if _RETRY_AFTER_SECONDS_RE.fullmatch(value):
        try:
            seconds = int(value)
        except ValueError:
            return timedelta.max
        try:
            delta = timedelta(seconds=seconds)
        except OverflowError:
            return timedelta.max
        return delta if delta <= _RETRY_AFTER_MAX else timedelta.max
    try:
        parsed = parsedate_to_datetime(value)
    except (TypeError, ValueError, IndexError, OverflowError):
        return None
    if parsed is None:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        parsed = parsed.replace(tzinfo=UTC)
    try:
        delta = parsed - datetime.now(UTC)
    except (OverflowError, ValueError):
        return timedelta.max
    if delta <= timedelta(0):
        return timedelta(0)
    if delta > _RETRY_AFTER_MAX:
        return timedelta.max
    return delta


def _auth_or_rate_failure(
    response: httpx.Response, code: int | None
) -> SendResult | None:
    if response.status_code in (401, 403) or code in _AUTH_ERROR_CODES:
        return SendResult.permanent(
            error_code="auth_rejected",
            error_summary=_AUTH_REJECTED_SUMMARY,
            auth_rejected=True,
        )
    if response.status_code == 429 or code in _RATE_LIMIT_ERROR_CODES:
        return SendResult.retryable(
            retry_after=_parse_retry_after(response.headers.get("retry-after")),
            error_code="rate_limited",
            error_summary=_RATE_LIMITED_SUMMARY,
        )
    return None


def _approval_failure(response: httpx.Response) -> SendResult:
    code = _twilio_error_code(response)
    shared = _auth_or_rate_failure(response, code)
    if shared is not None:
        return shared
    status = response.status_code
    if status == 404 or 200 <= status < 400:
        return SendResult.permanent(
            error_code="template_rejected",
            error_summary=_APPROVAL_REJECTED_SUMMARY,
        )
    if 400 <= status < 500:
        return SendResult.permanent(
            error_code="provider_rejected",
            error_summary=_PROVIDER_REJECTED_SUMMARY,
        )
    if 500 <= status < 600:
        return SendResult.retryable(
            retry_after=_parse_retry_after(response.headers.get("retry-after")),
            error_code="temporary_failure",
            error_summary=_TEMPORARY_FAILURE_SUMMARY,
        )
    return SendResult.permanent(
        error_code="template_rejected",
        error_summary=_APPROVAL_REJECTED_SUMMARY,
    )


def _post_failure(response: httpx.Response) -> SendResult:
    code = _twilio_error_code(response)
    shared = _auth_or_rate_failure(response, code)
    if shared is not None:
        return shared
    if code in _TEMPLATE_ERROR_CODES:
        return SendResult.permanent(
            error_code="template_rejected",
            error_summary=_TEMPLATE_REJECTED_SUMMARY,
        )
    if code in _SENDER_ERROR_CODES:
        return SendResult.permanent(
            error_code="sender_rejected",
            error_summary=_SENDER_REJECTED_SUMMARY,
        )
    if 500 <= response.status_code < 600:
        return SendResult.unknown(
            error_code="response_unclear",
            error_summary=_RESPONSE_UNCLEAR_SUMMARY,
        )
    return SendResult.permanent(
        error_code="provider_rejected",
        error_summary=_PROVIDER_REJECTED_SUMMARY,
    )


def _content_approval_url(template_id: str) -> str:
    return f"{_CONTENT_HOST}/v1/Content/{template_id}/ApprovalRequests"


def _messages_url(account_sid: str) -> str:
    return f"{_API_HOST}/2010-04-01/Accounts/{account_sid}/Messages.json"


def _json_object(response: httpx.Response) -> dict[str, Any] | None:
    try:
        data = response.json()
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _has_explicit_failure(data: Mapping[str, Any]) -> bool:
    status = data.get("status")
    if status is not None:
        if not isinstance(status, str) or status.strip().lower() in _FAILURE_STATUSES:
            return True
    for key in ("error_code", "error_message", "code"):
        if data.get(key) not in (None, ""):
            return True
    return False


def _approval_confirmed(
    response: httpx.Response, template_id: str, account_sid: str
) -> bool:
    if response.status_code != 200:
        return False
    data = _json_object(response)
    if data is None:
        return False
    whatsapp = data.get("whatsapp")
    return (
        data.get("sid") == template_id
        and data.get("account_sid") == account_sid
        and isinstance(whatsapp, dict)
        and whatsapp.get("status") == "approved"
    )


@dataclass(frozen=True)
class _WhatsAppTarget:
    sender: str
    template_id: str
    destination: str
    account_sid: str = field(repr=False)
    auth_token: str = field(repr=False)


def _snapshot_target(destination: Destination) -> _WhatsAppTarget:
    if not isinstance(destination, Destination):
        raise TypeError("destination must be a Destination snapshot")
    routing = destination.routing
    if not isinstance(routing, Mapping):
        raise ValueError("WhatsApp destination snapshot is invalid")
    sender = normalize_whatsapp_number(routing.get("sender"))
    template_id = _canonical_template_id(routing.get("template_id"))
    recipient = normalize_whatsapp_number(routing.get("destination"))
    if sender == _SANDBOX_SENDER:
        raise ValueError("WhatsApp destination snapshot uses the sandbox sender")
    account_secret = routing.get("account_sid")
    token_secret = routing.get("auth_token")
    if not isinstance(account_secret, _Secret) or not isinstance(
        token_secret, _Secret
    ):
        raise ValueError("WhatsApp destination snapshot is missing credentials")
    account_sid = account_secret.reveal()
    auth_token = token_secret.reveal()
    if not _ACCOUNT_SID_RE.fullmatch(account_sid):
        raise ValueError("WhatsApp destination snapshot has an invalid account SID")
    if not auth_token.strip():
        raise ValueError("WhatsApp destination snapshot has an invalid auth token")
    return _WhatsAppTarget(
        sender=sender,
        template_id=template_id,
        destination=recipient,
        account_sid=account_sid,
        auth_token=auth_token,
    )


def normalize_whatsapp_number(raw: object) -> str:
    """Return canonical E.164 for one optional ``whatsapp:``-prefixed number."""
    if not isinstance(raw, str) or not raw:
        raise ValueError("WhatsApp number must be a non-empty string")
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        raise ValueError(
            "WhatsApp number must not contain whitespace or control characters"
        )
    candidate = raw
    if candidate.startswith(_WHATSAPP_PREFIX):
        candidate = candidate[len(_WHATSAPP_PREFIX) :]
    if not _E164_RE.fullmatch(candidate):
        raise ValueError("WhatsApp number must be canonical E.164")
    return candidate


def _canonical_template_id(raw: object) -> str:
    if not isinstance(raw, str) or not _TEMPLATE_RE.fullmatch(raw):
        raise ValueError("WhatsApp template identifier must be a full HX content SID")
    return raw


def whatsapp_destination_fingerprint(
    sender: str, template_id: str, destination: str
) -> str:
    """Return the base destination fingerprint for a WhatsApp configuration.

    The fingerprint covers the canonical sender, template identifier, and
    canonical destination only; Twilio credentials never affect it and it
    never carries a ``vN:`` version prefix.
    """
    canonical_sender = normalize_whatsapp_number(sender)
    canonical_template = _canonical_template_id(template_id)
    canonical_destination = normalize_whatsapp_number(destination)
    payload = json.dumps(
        ["whatsapp", canonical_sender, canonical_template, canonical_destination],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(
        f"{WHATSAPP_FINGERPRINT_DOMAIN}\n{payload}".encode("utf-8")
    ).hexdigest()


class _Secret:
    """Opaque snapshot secret: no revealing repr, string form, or pickle."""

    __slots__ = ("_value",)

    def __init__(self, value: str) -> None:
        if not isinstance(value, str) or not value:
            raise ValueError("secret value must be a non-empty string")
        object.__setattr__(self, "_value", value)

    def reveal(self) -> str:
        return self._value

    def __setattr__(self, name: str, value: Any) -> None:
        raise AttributeError("snapshot secrets are immutable")

    def __repr__(self) -> str:
        return "<redacted>"

    __str__ = __repr__

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, _Secret):
            return NotImplemented
        return hmac.compare_digest(self._value, other._value)

    __hash__ = None  # type: ignore[assignment]

    def __reduce__(self) -> Any:
        raise TypeError("snapshot secrets are not serializable")

    def __reduce_ex__(self, protocol: Any) -> Any:
        raise TypeError("snapshot secrets are not serializable")

    def __getstate__(self) -> Any:
        raise TypeError("snapshot secrets are not serializable")

    def __copy__(self) -> "_Secret":
        return self

    def __deepcopy__(self, memo: Any) -> "_Secret":
        return self


class _SnapshotCredentialSource:
    """Answer Twilio health-version lookups from already-captured credentials."""

    def __init__(
        self, sid: ResolvedCredential, token: ResolvedCredential
    ) -> None:
        self._sid = sid
        self._token = token

    def resolve(self, name: str) -> ResolvedCredential:
        if name == "TWILIO_ACCOUNT_SID":
            return self._sid
        if name == "TWILIO_AUTH_TOKEN":
            return self._token
        raise KeyError(name)


class WhatsAppChannel:
    """Twilio WhatsApp transport satisfying the T5 delivery channel contract."""

    channel: ChannelName = "whatsapp"

    def __init__(
        self,
        provider: CredentialsProvider,
        *,
        transport: httpx.BaseTransport | None = None,
        timeout: float = _DEFAULT_TIMEOUT,
    ) -> None:
        if (
            isinstance(timeout, bool)
            or not isinstance(timeout, (int, float))
            or timeout <= 0
        ):
            raise ValueError("timeout must be a positive number")
        self._provider = provider
        self._transport = transport
        self._timeout = float(timeout)

    def readiness(self, config: ChannelConfig) -> Readiness:
        """Check local WhatsApp configuration without any network or write."""
        if (
            not isinstance(config, ChannelConfig)
            or config.channel != "whatsapp"
            or not isinstance(config.settings, WhatsAppSettings)
        ):
            raise ValueError("WhatsAppChannel requires a WhatsApp channel config")
        settings = config.settings

        raw_sender = settings.sender
        if raw_sender is None or raw_sender == "":
            return NotReady("WhatsApp sender is not configured")
        try:
            sender = normalize_whatsapp_number(raw_sender)
        except ValueError:
            return NotReady("WhatsApp sender is not a valid E.164 number")
        if sender == _SANDBOX_SENDER:
            return NotReady(
                "Twilio sandbox sender cannot be used for scheduled WhatsApp delivery"
            )

        raw_destination = settings.destination
        if raw_destination is None or raw_destination == "":
            return NotReady("WhatsApp destination is not configured")
        try:
            destination = normalize_whatsapp_number(raw_destination)
        except ValueError:
            return NotReady("WhatsApp destination is not a valid E.164 number")

        raw_template = settings.template_id
        if raw_template is None or raw_template == "":
            return NotReady("WhatsApp template identifier is not configured")
        try:
            template_id = _canonical_template_id(raw_template)
        except ValueError:
            return NotReady("WhatsApp template identifier is invalid")

        sid_credential = self._provider.resolve("TWILIO_ACCOUNT_SID")
        token_credential = self._provider.resolve("TWILIO_AUTH_TOKEN")
        if (
            sid_credential.status == "unreadable"
            or token_credential.status == "unreadable"
        ):
            return Unreadable()

        account_sid = sid_credential.value
        if account_sid is None or account_sid == "":
            return NotReady("Twilio account SID is not configured")
        if not isinstance(account_sid, str) or not _ACCOUNT_SID_RE.fullmatch(
            account_sid
        ):
            return NotReady("Twilio account SID is invalid")

        auth_token = token_credential.value
        if not isinstance(auth_token, str) or not auth_token.strip():
            return NotReady("Twilio auth token is not configured")

        fingerprint = whatsapp_destination_fingerprint(
            sender, template_id, destination
        )
        credential_version = health_version_for_source(
            _SnapshotCredentialSource(sid_credential, token_credential),  # type: ignore[arg-type]
            "twilio",
        )
        routing: dict[str, object] = {
            "sender": sender,
            "template_id": template_id,
            "destination": destination,
            "account_sid": _Secret(account_sid),
            "auth_token": _Secret(auth_token),
        }
        return Ready(
            Destination(
                fingerprint=fingerprint,
                routing=routing,
                credential_version=credential_version,
            )
        )

    def send(self, message: WhatsAppMessage, destination: Destination) -> SendResult:
        """Confirm template approval, then submit one templated WhatsApp message."""
        if not isinstance(message, WhatsAppMessage):
            raise TypeError("WhatsAppChannel requires a WhatsAppMessage")
        variables = message.variables
        if not isinstance(variables, Mapping) or any(
            not isinstance(key, str) or not isinstance(value, str)
            for key, value in variables.items()
        ):
            raise TypeError("WhatsApp variables must map strings to strings")
        target = _snapshot_target(destination)

        with _redact_provider_logs(), httpx.Client(
            timeout=self._timeout,
            trust_env=False,
            follow_redirects=False,
            transport=self._transport,
            auth=(target.account_sid, target.auth_token),
        ) as client:
            try:
                approval = client.get(_content_approval_url(target.template_id))
            except (httpx.HTTPError, ssl.SSLError, OSError) as exc:
                return _transport_failure(exc, submitted=False)
            if not _approval_confirmed(
                approval, target.template_id, target.account_sid
            ):
                return _approval_failure(approval)

            try:
                response = client.post(
                    _messages_url(target.account_sid),
                    data={
                        "From": f"whatsapp:{target.sender}",
                        "To": f"whatsapp:{target.destination}",
                        "ContentSid": target.template_id,
                        "ContentVariables": json.dumps(
                            dict(variables), ensure_ascii=False
                        ),
                    },
                )
            except (httpx.HTTPError, ssl.SSLError, OSError) as exc:
                return _transport_failure(exc, submitted=True)

            if 200 <= response.status_code < 300:
                data = _json_object(response)
                if data is None:
                    return SendResult.unknown(
                        error_code="invalid_response",
                        error_summary=_INVALID_RESPONSE_SUMMARY,
                    )
                sid = data.get("sid")
                if not isinstance(sid, str) or not _MESSAGE_SID_RE.fullmatch(sid):
                    return SendResult.unknown(
                        error_code="invalid_response",
                        error_summary=_INVALID_RESPONSE_SUMMARY,
                    )
                if _has_explicit_failure(data):
                    return SendResult.unknown(
                        error_code="response_unclear",
                        error_summary=_RESPONSE_UNCLEAR_SUMMARY,
                    )
                return SendResult.accepted(sid)
            return _post_failure(response)


__all__ = [
    "WHATSAPP_FINGERPRINT_DOMAIN",
    "WhatsAppChannel",
    "normalize_whatsapp_number",
    "whatsapp_destination_fingerprint",
]
