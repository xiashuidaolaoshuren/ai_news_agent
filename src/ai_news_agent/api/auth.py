"""Owner-access ASGI middleware (B11)."""

from __future__ import annotations

import re
import secrets

from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from ai_news_agent.access import AccessConfig

_API_PREFIX = "/api/v1"
_HEALTH_PATH = "/api/v1/health"
_CREDENTIALS_PREFIX = "/api/v1/settings/credentials"
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1"})
_CREDENTIAL_WRITE_METHODS = frozenset({"PUT", "DELETE"})

_SCHEDULE_PREFIX = "/api/v1/schedule"
# Everything else at or below the schedule prefix is a local-only control.
_REMOTE_READABLE_SCHEDULE_PATHS = frozenset(
    {f"{_SCHEDULE_PREFIX}/status", f"{_SCHEDULE_PREFIX}/records"}
)
_LOCAL_HOST_HEADER_RE = re.compile(
    r"(?:127\.0\.0\.1|localhost|\[::1\])(?::[0-9]{1,5})?", re.IGNORECASE
)
_PROXY_HEADERS = frozenset(
    {"forwarded", "via", "x-real-ip", "cf-connecting-ip", "true-client-ip"}
)


def _header_values(scope: Scope) -> dict[str, list[str]]:
    values: dict[str, list[str]] = {}
    for name, value in scope.get("headers", []):
        key = name.decode("latin-1").lower()
        values.setdefault(key, []).append(value.decode("latin-1").strip())
    return values


def local_control_denial(scope: Scope, access: AccessConfig) -> str | None:
    """Return why this request may not control the schedule, or ``None``.

    Only a direct request from this computer qualifies: not remote mode, a
    loopback peer, no sign of a proxy, a loopback ``Host``, and no other
    website as the browser's origin. This is on top of the owner token.
    """
    if access.remote:
        return "Schedule controls are disabled in remote mode"
    client = scope.get("client")
    if not client or client[0] not in _LOOPBACK_HOSTS:
        return "Schedule controls are allowed from this computer only"
    headers = _header_values(scope)
    if any(
        name in _PROXY_HEADERS or name.startswith("x-forwarded-") for name in headers
    ):
        return "Schedule controls are not allowed through a proxy"
    hosts = headers.get("host", [])
    if len(hosts) != 1 or not _LOCAL_HOST_HEADER_RE.fullmatch(hosts[0]):
        return "Schedule controls require a local server address"
    origins = headers.get("origin", [])
    if origins:
        if any(origin not in access.cors_origins for origin in origins):
            return "Schedule controls are not allowed from this website"
    elif any(
        site not in ("same-origin", "none")
        for site in headers.get("sec-fetch-site", [])
    ):
        return "Schedule controls are not allowed from this website"
    return None


def _is_schedule_control(scope: Scope, path: str) -> bool:
    if path != _SCHEDULE_PREFIX and not path.startswith(f"{_SCHEDULE_PREFIX}/"):
        return False
    return not (
        scope.get("method") == "GET" and path in _REMOTE_READABLE_SCHEDULE_PATHS
    )


def _bearer_token(scope: Scope) -> str | None:
    for name, value in scope.get("headers", []):
        if name.lower() != b"authorization":
            continue
        text = value.decode("latin-1").strip()
        scheme, _, token = text.partition(" ")
        token = token.strip()
        if scheme.lower() == "bearer" and token:
            return token
        return None
    return None


class OwnerAccessMiddleware:
    """Require the owner bearer token and local access for sensitive routes.

    A configured token applies to every ``/api/v1`` route except ``/health``.
    Without a token (local mode), credential writes accept loopback clients
    only. Schedule controls additionally need a direct local request (see
    :func:`local_control_denial`). CORS stays a browser policy, not
    authentication.
    """

    def __init__(self, app: ASGIApp, *, access: AccessConfig) -> None:
        self.app = app
        self._access = access

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            denial = self._denial(scope)
            if denial is not None:
                detail, status_code, headers = denial
                response = JSONResponse(
                    {"detail": detail}, status_code=status_code, headers=headers
                )
                await response(scope, receive, send)
                return
        await self.app(scope, receive, send)

    def _denial(
        self, scope: Scope
    ) -> tuple[str, int, dict[str, str]] | None:
        path = str(scope.get("path", ""))
        if not path.startswith(_API_PREFIX) or path == _HEALTH_PATH:
            return None
        denial = (
            self._token_denial(scope)
            if self._access.access_token is not None
            else self._loopback_write_denial(scope, path)
        )
        if denial is not None:
            return denial
        if _is_schedule_control(scope, path):
            reason = local_control_denial(scope, self._access)
            if reason is not None:
                return (reason, 403, {})
        return None

    def _token_denial(
        self, scope: Scope
    ) -> tuple[str, int, dict[str, str]] | None:
        provided = _bearer_token(scope)
        if provided is None:
            return ("Missing bearer token", 401, {"WWW-Authenticate": "Bearer"})
        expected = self._access.access_token or ""
        if not secrets.compare_digest(
            provided.encode("utf-8"), expected.encode("utf-8")
        ):
            return ("Invalid bearer token", 401, {"WWW-Authenticate": "Bearer"})
        return None

    def _loopback_write_denial(
        self, scope: Scope, path: str
    ) -> tuple[str, int, dict[str, str]] | None:
        method = str(scope.get("method", ""))
        if method not in _CREDENTIAL_WRITE_METHODS:
            return None
        if not path.startswith(_CREDENTIALS_PREFIX):
            return None
        client = scope.get("client")
        host = client[0] if client else None
        if host not in _LOOPBACK_HOSTS:
            return (
                "Credential writes are allowed from loopback clients only",
                403,
                {},
            )
        return None


__all__ = ["OwnerAccessMiddleware", "local_control_denial"]
