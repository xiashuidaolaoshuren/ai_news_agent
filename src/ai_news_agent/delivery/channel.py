"""Delivery channel contract: results, readiness, destinations, and registry (T5).

This module is a leaf: it imports only the stored scheduling models so T6
renderers, T7 credentials, and T8 transports can depend on the contract without
eagerly importing any provider implementation.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from datetime import timedelta
from types import MappingProxyType
from typing import Any, ClassVar, Literal, Protocol, TypeVar, runtime_checkable

from ai_news_agent.scheduling.models import ChannelConfig, ChannelName

SendResultKind = Literal["accepted", "retryable", "permanent", "unknown"]
MessageT = TypeVar("MessageT", contravariant=True)

HealthObserver = Callable[
    [ChannelName, Literal["connector", "test"], str | None, bool, bool], None
]

CHANNEL_ORDER: tuple[ChannelName, ...] = ("email", "wecom", "whatsapp")

# Redacted machine-readable error codes a channel may return. Provider bodies
# and secret-bearing text never go in a code; ``error_summary`` carries only a
# short human-safe description.
ERROR_CODES: frozenset[str] = frozenset(
    {
        "auth_rejected",
        "rate_limited",
        "temporary_failure",
        "timeout",
        "connection_error",
        "connection_lost",
        "connection_refused",
        "tls_error",
        "certificate_error",
        "starttls_unsupported",
        "permanent_failure",
        "message_rejected",
        "recipient_rejected",
        "sender_rejected",
        "invalid_request",
        "invalid_response",
        "response_unclear",
        "provider_rejected",
        "webhook_rejected",
        "template_rejected",
        "not_ready",
        "channel_exception",
        "unknown_outcome",
        "destination_changed",
        "retry_window_closed",
        "render_failed",
        "deadline_exceeded",
        "internal_error",
    }
)

_MAX_MESSAGE_ID = 512
_MAX_ERROR_SUMMARY = 200
_MAX_REASON = 200


def _check_safe_text(value: str, field: str, *, max_length: int) -> str:
    if not isinstance(value, str):
        raise TypeError(f"{field} must be a string")
    if any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise ValueError(f"{field} must not contain control characters")
    if len(value) > max_length:
        raise ValueError(f"{field} must be at most {max_length} characters")
    return value


@dataclass(frozen=True)
class SendResult:
    """Outcome of one submission attempt to a provider channel."""

    kind: SendResultKind
    message_id: str | None = None
    retry_after: timedelta | None = None
    error_code: str | None = None
    error_summary: str | None = None
    auth_rejected: bool = False

    def __post_init__(self) -> None:
        if self.kind not in ("accepted", "retryable", "permanent", "unknown"):
            raise ValueError(f"unknown send result kind: {self.kind!r}")
        if not isinstance(self.auth_rejected, bool):
            raise ValueError("auth_rejected must be a bool")
        if self.message_id is not None:
            if not isinstance(self.message_id, str):
                raise ValueError("message_id must be a string or None")
            if not self.message_id:
                raise ValueError("message_id must not be empty")
            _check_safe_text(self.message_id, "message_id", max_length=_MAX_MESSAGE_ID)
        if self.retry_after is not None:
            if not isinstance(self.retry_after, timedelta):
                raise ValueError("retry_after must be a timedelta or None")
            if self.retry_after < timedelta(0):
                raise ValueError("retry_after must not be negative")
        if self.error_code is not None:
            if self.error_code not in ERROR_CODES:
                raise ValueError(f"error_code is not allowlisted: {self.error_code!r}")
        if self.error_summary is not None:
            if not isinstance(self.error_summary, str):
                raise ValueError("error_summary must be a string or None")
            summary = self.error_summary.strip()
            if not summary:
                raise ValueError("error_summary must not be empty")
            _check_safe_text(summary, "error_summary", max_length=_MAX_ERROR_SUMMARY)

        if self.kind == "accepted":
            if self.auth_rejected:
                raise ValueError("accepted result cannot set auth_rejected")
            if self.retry_after is not None:
                raise ValueError("accepted result cannot set retry_after")
            if self.error_code is not None or self.error_summary is not None:
                raise ValueError("accepted result cannot set an error")
        elif self.kind == "unknown":
            if self.message_id is not None:
                raise ValueError("unknown result cannot set message_id")
            if self.retry_after is not None:
                raise ValueError("unknown result cannot set retry_after")
            if self.auth_rejected:
                raise ValueError("unknown result cannot set auth_rejected")
        else:
            if self.auth_rejected and self.kind != "permanent":
                raise ValueError("auth_rejected requires a permanent result")
            if self.message_id is not None:
                raise ValueError(f"{self.kind} result cannot set message_id")
            if self.kind == "permanent" and self.retry_after is not None:
                raise ValueError("permanent result cannot set retry_after")

    @property
    def redacted_error(self) -> str | None:
        """Return the safe persisted error text for this result, if any."""
        code = self.error_code
        summary = self.error_summary.strip() if self.error_summary else None
        if code and summary:
            return f"{code}: {summary}"
        return code or summary

    @classmethod
    def accepted(cls, message_id: str | None = None) -> "SendResult":
        return cls(kind="accepted", message_id=message_id)

    @classmethod
    def retryable(
        cls,
        retry_after: timedelta | None = None,
        *,
        error_code: str | None = None,
        error_summary: str | None = None,
        auth_rejected: bool = False,
    ) -> "SendResult":
        return cls(
            kind="retryable",
            retry_after=retry_after,
            error_code=error_code,
            error_summary=error_summary,
            auth_rejected=auth_rejected,
        )

    @classmethod
    def permanent(
        cls,
        *,
        error_code: str | None = None,
        error_summary: str | None = None,
        auth_rejected: bool = False,
    ) -> "SendResult":
        return cls(
            kind="permanent",
            error_code=error_code,
            error_summary=error_summary,
            auth_rejected=auth_rejected,
        )

    @classmethod
    def unknown(
        cls,
        *,
        error_code: str | None = None,
        error_summary: str | None = None,
    ) -> "SendResult":
        return cls(
            kind="unknown",
            error_code=error_code,
            error_summary=error_summary,
        )


def _freeze(value: Any) -> Any:
    if isinstance(value, Mapping):
        return MappingProxyType({key: _freeze(item) for key, item in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(_freeze(item) for item in value)
    if isinstance(value, (set, frozenset)):
        return frozenset(_freeze(item) for item in value)
    return value


class Destination:
    """Immutable, non-serializable, non-revealing snapshot of one destination.

    Transports build this once during ``readiness`` (from the same read
    snapshot as any resolved credential) and use it verbatim for one
    ``send`` call, so secrets are never re-resolved during submission.
    """

    __slots__ = ("_fingerprint", "_credential_version", "_routing")

    def __init__(
        self,
        *,
        fingerprint: str,
        routing: Mapping[str, object],
        credential_version: str | None = None,
    ) -> None:
        if not isinstance(fingerprint, str) or not fingerprint.strip():
            raise ValueError("destination fingerprint must be a non-empty string")
        _check_safe_text(fingerprint, "fingerprint", max_length=512)
        if credential_version is not None:
            if not isinstance(credential_version, str) or not credential_version:
                raise ValueError("credential_version must be a non-empty string or None")
            _check_safe_text(
                credential_version, "credential_version", max_length=512
            )
        if not isinstance(routing, Mapping):
            raise ValueError("routing must be a mapping")
        object.__setattr__(self, "_fingerprint", fingerprint)
        object.__setattr__(self, "_credential_version", credential_version)
        object.__setattr__(self, "_routing", _freeze(dict(routing)))

    @property
    def fingerprint(self) -> str:
        return self._fingerprint

    @property
    def credential_version(self) -> str | None:
        return self._credential_version

    @property
    def routing(self) -> Mapping[str, object]:
        return self._routing

    def __setattr__(self, name: str, value: Any) -> None:
        raise AttributeError("Destination is immutable")

    def __repr__(self) -> str:
        return "Destination(<redacted>)"

    def __str__(self) -> str:
        return self.__repr__()

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, Destination):
            return NotImplemented
        return (
            self._fingerprint == other._fingerprint
            and self._credential_version == other._credential_version
            and self._routing == other._routing
        )

    __hash__ = None  # type: ignore[assignment]

    def __reduce__(self) -> Any:
        raise TypeError("Destination snapshots are not serializable")

    def __reduce_ex__(self, protocol: Any) -> Any:
        raise TypeError("Destination snapshots are not serializable")

    def __getstate__(self) -> Any:
        raise TypeError("Destination snapshots are not serializable")

    def __copy__(self) -> "Destination":
        return self

    def __deepcopy__(self, memo: Any) -> "Destination":
        return self


@dataclass(frozen=True)
class Ready:
    """Transport is ready; ``destination`` is the exact snapshot to send to."""

    destination: Destination
    state: ClassVar[str] = "ready"

    def __post_init__(self) -> None:
        if not isinstance(self.destination, Destination):
            raise TypeError("Ready requires a Destination snapshot")


@dataclass(frozen=True)
class NotReady:
    """Transport configuration is complete enough to explain what is missing."""

    reason: str
    state: ClassVar[str] = "not_ready"

    def __post_init__(self) -> None:
        if not isinstance(self.reason, str):
            raise TypeError("reason must be a string")
        reason = self.reason.strip()
        if not reason:
            raise ValueError("reason must not be empty")
        _check_safe_text(reason, "reason", max_length=_MAX_REASON)


@dataclass(frozen=True)
class Unreadable:
    """A saved secret cannot be read; the channel must be skipped."""

    state: ClassVar[str] = "unreadable"


Readiness = Ready | NotReady | Unreadable


@runtime_checkable
class DeliveryChannel(Protocol[MessageT]):
    """One channel's readiness check and synchronous transport submission."""

    def readiness(self, config: ChannelConfig) -> Readiness:
        """Return the transport readiness and, when ready, its snapshot."""
        ...

    def send(self, message: MessageT, destination: Destination) -> SendResult:
        """Submit ``message`` to the exact ``destination`` snapshot."""
        ...


class ChannelRegistry:
    """Per-composition join of channel names to channel implementations."""

    def __init__(
        self,
        channels: Mapping[ChannelName, DeliveryChannel[Any]] | None = None,
    ) -> None:
        self._channels: dict[ChannelName, DeliveryChannel[Any]] = {}
        if channels:
            for name, channel in channels.items():
                self.register(name, channel)

    def register(
        self, name: ChannelName, channel: DeliveryChannel[Any]
    ) -> None:
        if name not in CHANNEL_ORDER:
            raise ValueError(f"unknown channel name: {name!r}")
        if name in self._channels:
            raise ValueError(f"channel already registered: {name!r}")
        if not callable(getattr(channel, "readiness", None)) or not callable(
            getattr(channel, "send", None)
        ):
            raise TypeError(f"channel {name!r} must define readiness and send")
        self._channels[name] = channel

    def get(self, name: ChannelName) -> DeliveryChannel[Any] | None:
        return self._channels.get(name)

    def names(self) -> tuple[ChannelName, ...]:
        return tuple(name for name in CHANNEL_ORDER if name in self._channels)

    def items(self) -> tuple[tuple[ChannelName, DeliveryChannel[Any]], ...]:
        return tuple((name, self._channels[name]) for name in self.names())

    def __contains__(self, name: object) -> bool:
        return name in self._channels

    def __iter__(self) -> Iterator[ChannelName]:
        return iter(self.names())

    def __len__(self) -> int:
        return len(self._channels)


_VERSION_RE = re.compile(r"^v([0-9]+):(.+)$")


def destination_identity(fingerprint: str) -> str:
    """Return the identity part of an opaque (possibly versioned) fingerprint."""
    if not isinstance(fingerprint, str) or not fingerprint:
        raise ValueError("fingerprint must be a non-empty string")
    match = _VERSION_RE.match(fingerprint)
    return match.group(2) if match else fingerprint


def _version_number(fingerprint: str | None) -> int:
    if not fingerprint:
        return 0
    match = _VERSION_RE.match(fingerprint)
    return int(match.group(1)) if match else 0


def next_destination_fingerprint(
    identity: str, *, previous: str | None = None
) -> str:
    """Return a per-change opaque fingerprint for ``identity``.

    Returning to an earlier destination after a change produces a new version,
    so accepted-sample evidence for the old destination can never confirm the
    new one. An unchanged identity keeps ``previous`` verbatim.
    """
    base = destination_identity(identity)
    if previous is None:
        return base
    if not isinstance(previous, str) or not previous:
        raise ValueError("previous fingerprint must be a non-empty string or None")
    if destination_identity(previous) == base:
        return previous
    return f"v{_version_number(previous) + 1}:{base}"


__all__ = [
    "CHANNEL_ORDER",
    "ChannelRegistry",
    "DeliveryChannel",
    "Destination",
    "ERROR_CODES",
    "HealthObserver",
    "MessageT",
    "NotReady",
    "Readiness",
    "Ready",
    "SendResult",
    "SendResultKind",
    "Unreadable",
    "destination_identity",
    "next_destination_fingerprint",
]
