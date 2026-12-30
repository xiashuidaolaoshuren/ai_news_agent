"""The machine's IANA time zone, used as the first schedule's default zone."""

from __future__ import annotations

from zoneinfo import available_timezones

from tzlocal import get_localzone_name

_FALLBACK = "UTC"


def _detect_zone_name() -> str | None:
    return get_localzone_name()


def local_timezone_name() -> str:
    """Return this machine's IANA zone name, or UTC when it cannot be read as one.

    Detection must never stop a database from opening, so any failure falls back.
    """
    try:
        name = _detect_zone_name()
    except Exception:
        return _FALLBACK
    if not name or name not in available_timezones():
        return _FALLBACK
    return name
