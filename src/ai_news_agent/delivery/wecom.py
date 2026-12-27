"""WeCom group-bot webhook delivery channel (T8b).

Synchronous, single-request transport with strict webhook URL validation,
response-body outcome classification, and secret-safe error/log handling.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import re
import ssl
import threading
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime

import httpx
from pydantic import SecretStr

from ai_news_agent.credentials import CredentialsProvider
from ai_news_agent.delivery.channel import (
    Destination,
    NotReady,
    Readiness,
    Ready,
    SendResult,
    Unreadable,
)
from ai_news_agent.delivery.render import WeComMessage
from ai_news_agent.scheduling.models import ChannelConfig, ChannelName, WeComSettings

WEBHOOK_CREDENTIAL_NAME = "WECOM_WEBHOOK_URL"

_FINGERPRINT_DOMAIN = b"ai-news-agent:delivery:wecom:webhook:v1\x00"

# Strict ASCII full match: scheme and host are case-insensitive; the path,
# parameter name, and URL-unreserved key token are exact.
_WEBHOOK_URL_RE = re.compile(
    r"(?i:https)://(?i:qyapi\.weixin\.qq\.com)(?::443)?"
    r"/cgi-bin/webhook/send\?key=([A-Za-z0-9\-._~]+)",
    re.ASCII,
)

_WEBHOOK_ROUTE_KEY = "webhook"
_JSON_CONTENT_TYPE = "application/json"
_DEFAULT_TIMEOUT_SECONDS = 10.0

_MAX_TIMEDELTA_SECONDS = timedelta.max.days * 86_400 + timedelta.max.seconds

_TRANSPORT_LOGGER_NAMES: tuple[str, ...] = (
    "httpx",
    "httpcore",
    "httpcore.connection",
    "httpcore.http11",
    "httpcore.http2",
    "httpcore.proxy",
    "httpcore.socks",
)

_TRANSPORT_LOG_SILENCED: ContextVar[bool] = ContextVar(
    "wecom_transport_log_silenced", default=False
)
_LOG_FILTER_LOCK = threading.Lock()
_LOG_FILTER_DEPTH = 0
_LOG_FILTER_INSTALLED_NAMES: set[str] = set()


class _DropTransportLogRecord(logging.Filter):
    """Drop transport log records only while this context is sending."""

    def filter(self, record: logging.LogRecord) -> bool:
        return not _TRANSPORT_LOG_SILENCED.get()


_DROP_TRANSPORT_LOG_RECORD = _DropTransportLogRecord()


def _install_drop_filters() -> None:
    names = set(_TRANSPORT_LOGGER_NAMES)
    for name, logger in list(logging.Logger.manager.loggerDict.items()):
        if isinstance(logger, logging.Logger) and (
            name.startswith("httpx.") or name.startswith("httpcore.")
        ):
            names.add(name)
    for name in names:
        logger = logging.getLogger(name)
        if _DROP_TRANSPORT_LOG_RECORD not in logger.filters:
            logger.addFilter(_DROP_TRANSPORT_LOG_RECORD)
        _LOG_FILTER_INSTALLED_NAMES.add(name)


def _remove_drop_filters() -> None:
    for name in list(_LOG_FILTER_INSTALLED_NAMES):
        logging.getLogger(name).removeFilter(_DROP_TRANSPORT_LOG_RECORD)
    _LOG_FILTER_INSTALLED_NAMES.clear()


@contextmanager
def _suppress_transport_logs() -> Iterator[None]:
    global _LOG_FILTER_DEPTH
    token = _TRANSPORT_LOG_SILENCED.set(True)
    with _LOG_FILTER_LOCK:
        _install_drop_filters()
        _LOG_FILTER_DEPTH += 1
    try:
        yield
    finally:
        try:
            with _LOG_FILTER_LOCK:
                _LOG_FILTER_DEPTH -= 1
                if _LOG_FILTER_DEPTH == 0:
                    _remove_drop_filters()
        finally:
            _TRANSPORT_LOG_SILENCED.reset(token)


def _canonicalize_webhook_url(raw: object) -> str:
    if not isinstance(raw, str):
        raise ValueError("invalid WeCom webhook URL")
    match = _WEBHOOK_URL_RE.fullmatch(raw)
    if match is None:
        raise ValueError("invalid WeCom webhook URL")
    return (
        "https://qyapi.weixin.qq.com/cgi-bin/webhook/send"
        f"?key={match.group(1)}"
    )


def wecom_destination_fingerprint(webhook_url: str) -> str:
    """Return the raw domain-separated SHA-256 identity for a validated URL.

    The result is an unversioned destination identity; ``ScheduleStore`` owns
    any per-change ``vN:`` prefix when a destination changes.
    """
    canonical = _canonicalize_webhook_url(webhook_url)
    return hashlib.sha256(
        _FINGERPRINT_DOMAIN + canonical.encode("ascii")
    ).hexdigest()


def _snapshot_webhook_url(destination: object) -> str | None:
    if not isinstance(destination, Destination):
        return None
    routing: Mapping[str, object] = destination.routing
    if set(routing.keys()) != {_WEBHOOK_ROUTE_KEY}:
        return None
    secret = routing.get(_WEBHOOK_ROUTE_KEY)
    if not isinstance(secret, SecretStr):
        return None
    try:
        canonical = _canonicalize_webhook_url(secret.get_secret_value())
    except (TypeError, ValueError):
        return None
    if wecom_destination_fingerprint(canonical) != destination.fingerprint:
        return None
    return canonical


def _encode_payload(message: WeComMessage) -> bytes:
    return json.dumps(
        {"msgtype": "markdown", "markdown": {"content": message.markdown}},
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")


def _parse_response_body(response: httpx.Response) -> object:
    content = response.content
    if not content:
        return None
    try:
        text = content.decode("utf-8")
    except UnicodeDecodeError:
        return None
    try:
        return json.loads(text)
    except (RecursionError, ValueError):
        return None


def _strict_errcode(body: object) -> int | None:
    if not isinstance(body, dict):
        return None
    raw = body.get("errcode")
    if type(raw) is int:
        return raw
    return None


def _parse_retry_after(response: httpx.Response) -> timedelta | None:
    raw = response.headers.get("Retry-After")
    if not isinstance(raw, str):
        return None
    value = raw.strip()
    if not value:
        return None
    if value.isascii() and value.isdigit():
        try:
            seconds = int(value)
        except ValueError:
            return timedelta.max
        if seconds >= _MAX_TIMEDELTA_SECONDS:
            return timedelta.max
        return timedelta(seconds=seconds)
    try:
        when = parsedate_to_datetime(value)
    except (IndexError, OverflowError, TypeError, ValueError):
        return None
    if when is None:
        return None
    if when.tzinfo is None or when.utcoffset() is None:
        when = when.replace(tzinfo=UTC)
    else:
        when = when.astimezone(UTC)
    try:
        delay = when - datetime.now(UTC)
    except OverflowError:
        return timedelta.max
    except ValueError:
        return None
    if delay <= timedelta(0):
        return timedelta(0)
    if delay > timedelta(days=36500):
        return timedelta.max
    return delay


def _result_for_errcode(errcode: int, response: httpx.Response) -> SendResult:
    if errcode == -1:
        return SendResult.retryable(
            retry_after=_parse_retry_after(response),
            error_code="temporary_failure",
            error_summary="WeCom reported a temporary failure",
        )
    if errcode in (45009, 45033):
        return SendResult.retryable(
            retry_after=_parse_retry_after(response),
            error_code="rate_limited",
            error_summary="WeCom rate limited the request",
        )
    if errcode == 93000:
        return SendResult.permanent(
            error_code="webhook_rejected",
            error_summary="WeCom rejected the webhook",
            auth_rejected=True,
        )
    if errcode == 40001:
        return SendResult.permanent(
            error_code="auth_rejected",
            error_summary="WeCom rejected the webhook secret",
            auth_rejected=True,
        )
    if errcode == 93004:
        return SendResult.permanent(
            error_code="webhook_rejected",
            error_summary="WeCom webhook is disabled",
            auth_rejected=False,
        )
    if errcode in (93001, 40013):
        return SendResult.permanent(
            error_code="provider_rejected",
            error_summary="WeCom rejected the webhook configuration",
            auth_rejected=False,
        )
    if errcode in (40008, 40058, 45002):
        return SendResult.permanent(
            error_code="message_rejected",
            error_summary="WeCom rejected the message payload",
            auth_rejected=False,
        )
    return SendResult.permanent(
        error_code="provider_rejected",
        error_summary="WeCom rejected the request",
        auth_rejected=False,
    )


def _classify_response(response: httpx.Response) -> SendResult:
    body = _parse_response_body(response)
    errcode = _strict_errcode(body)
    status = response.status_code
    is_2xx = 200 <= status <= 299
    if errcode is not None:
        if errcode == 0:
            if is_2xx:
                return SendResult.accepted(None)
            return SendResult.unknown(
                error_code="invalid_response",
                error_summary="WeCom response was contradictory",
            )
        return _result_for_errcode(errcode, response)
    if is_2xx:
        return SendResult.unknown(
            error_code="invalid_response",
            error_summary="WeCom response was malformed",
        )
    if status == 429:
        return SendResult.retryable(
            retry_after=_parse_retry_after(response),
            error_code="rate_limited",
            error_summary="WeCom rate limited the request",
        )
    if status == 401:
        return SendResult.permanent(
            error_code="auth_rejected",
            error_summary="WeCom rejected the webhook credentials",
            auth_rejected=True,
        )
    if 300 <= status <= 399:
        return SendResult.permanent(
            error_code="provider_rejected",
            error_summary="WeCom webhook redirected unexpectedly",
            auth_rejected=False,
        )
    if 400 <= status <= 499:
        return SendResult.permanent(
            error_code="invalid_request" if status == 400 else "provider_rejected",
            error_summary="WeCom rejected the request",
            auth_rejected=False,
        )
    if 500 <= status <= 599:
        return SendResult.unknown(
            error_code="response_unclear",
            error_summary="WeCom returned an ambiguous server response",
        )
    return SendResult.unknown(
        error_code="response_unclear",
        error_summary="WeCom returned an unexpected response",
    )


def _iter_exception_chain(exc: BaseException) -> Iterator[BaseException]:
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen and len(seen) < 32:
        seen.add(id(current))
        yield current
        if current.__cause__ is not None:
            current = current.__cause__
        else:
            current = current.__context__


def _classify_exception(exc: Exception) -> SendResult:
    if isinstance(exc, (httpx.ConnectError, ssl.SSLError, ssl.CertificateError)):
        chain = list(_iter_exception_chain(exc))
        if any(
            isinstance(item, (ssl.SSLCertVerificationError, ssl.CertificateError))
            for item in chain
        ):
            return SendResult.permanent(
                error_code="certificate_error",
                error_summary="WeCom TLS certificate verification failed",
            )
        if any(isinstance(item, ssl.SSLError) for item in chain):
            return SendResult.permanent(
                error_code="tls_error",
                error_summary="WeCom TLS handshake failed",
            )
    if isinstance(exc, httpx.ConnectError):
        return SendResult.retryable(
            error_code="connection_error",
            error_summary="WeCom connection could not be established",
        )
    if isinstance(exc, (httpx.ConnectTimeout, httpx.PoolTimeout)):
        return SendResult.retryable(
            error_code="timeout",
            error_summary="WeCom connection timed out before sending",
        )
    if isinstance(exc, httpx.TimeoutException):
        return SendResult.unknown(
            error_code="timeout",
            error_summary="WeCom response timed out",
        )
    if isinstance(exc, httpx.TransportError):
        return SendResult.unknown(
            error_code="connection_lost",
            error_summary="WeCom connection was lost after sending",
        )
    return SendResult.unknown(
        error_code="response_unclear",
        error_summary="WeCom request outcome is unclear",
    )


class WeComChannel:
    """WeCom delivery channel backed by the group-bot webhook endpoint."""

    channel: ChannelName = "wecom"

    def __init__(
        self,
        provider: CredentialsProvider,
        *,
        transport: httpx.BaseTransport | None = None,
        timeout: float = _DEFAULT_TIMEOUT_SECONDS,
    ) -> None:
        if (
            isinstance(timeout, bool)
            or not isinstance(timeout, (int, float))
            or not math.isfinite(float(timeout))
            or timeout <= 0
        ):
            raise ValueError("timeout must be a positive finite number of seconds")
        self._provider = provider
        self._transport = transport
        self._timeout = float(timeout)

    def readiness(self, config: ChannelConfig) -> Readiness:
        if not isinstance(config, ChannelConfig) or config.channel != "wecom":
            return NotReady("channel configuration is not for WeCom")
        if not isinstance(config.settings, WeComSettings):
            return NotReady("WeCom settings are invalid")
        resolved = self._provider.resolve(WEBHOOK_CREDENTIAL_NAME)
        if resolved.status == "unreadable":
            return Unreadable()
        if resolved.status == "unset" or not resolved.value:
            return NotReady("WECOM_WEBHOOK_URL is not configured")
        try:
            canonical = _canonicalize_webhook_url(resolved.value)
        except ValueError:
            return NotReady("WECOM_WEBHOOK_URL is not a valid WeCom webhook URL")
        if resolved.version is not None:
            credential_version = resolved.version
        elif resolved.status == "env":
            credential_version = "env"
        else:
            return NotReady("WECOM_WEBHOOK_URL is not configured")
        return Ready(
            Destination(
                fingerprint=wecom_destination_fingerprint(canonical),
                credential_version=credential_version,
                routing={_WEBHOOK_ROUTE_KEY: SecretStr(canonical)},
            )
        )

    def send(self, message: WeComMessage, destination: Destination) -> SendResult:
        url = _snapshot_webhook_url(destination)
        if url is None:
            return SendResult.permanent(
                error_code="invalid_request",
                error_summary="WeCom destination snapshot is invalid",
            )
        if not isinstance(message, WeComMessage) or not isinstance(
            message.markdown, str
        ):
            return SendResult.permanent(
                error_code="invalid_request",
                error_summary="WeCom message is invalid",
            )
        try:
            payload = _encode_payload(message)
        except (TypeError, ValueError, UnicodeEncodeError):
            return SendResult.permanent(
                error_code="message_rejected",
                error_summary="WeCom message could not be encoded",
            )
        with _suppress_transport_logs():
            client = httpx.Client(
                timeout=httpx.Timeout(self._timeout),
                trust_env=False,
                follow_redirects=False,
                transport=self._transport,
                verify=True,
            )
            try:
                response = client.post(
                    url,
                    content=payload,
                    headers={"Content-Type": _JSON_CONTENT_TYPE},
                )
            except Exception as exc:
                return _classify_exception(exc)
            finally:
                try:
                    client.close()
                except Exception:
                    pass
        return _classify_response(response)


__all__ = [
    "WEBHOOK_CREDENTIAL_NAME",
    "WeComChannel",
    "wecom_destination_fingerprint",
]
