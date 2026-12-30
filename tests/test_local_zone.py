"""Local time zone detection for the first schedule row."""

from __future__ import annotations

import pytest

import ai_news_agent.local_zone as local_zone
from ai_news_agent.local_zone import local_timezone_name


def _detect(monkeypatch: pytest.MonkeyPatch, value: object) -> None:
    def fake() -> str:
        if isinstance(value, BaseException):
            raise value
        return value  # type: ignore[return-value]

    monkeypatch.setattr(local_zone, "_detect_zone_name", fake)


def test_returns_detected_zone_when_it_is_a_known_iana_name(monkeypatch: pytest.MonkeyPatch) -> None:
    _detect(monkeypatch, "Asia/Shanghai")

    assert local_timezone_name() == "Asia/Shanghai"


@pytest.mark.parametrize("detected", [None, "", "Mars/Base", "America"])
def test_falls_back_to_utc_when_detection_is_unusable(
    monkeypatch: pytest.MonkeyPatch, detected: str | None
) -> None:
    _detect(monkeypatch, detected)

    assert local_timezone_name() == "UTC"


def test_falls_back_to_utc_when_detection_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    _detect(monkeypatch, RuntimeError("no zone database"))

    assert local_timezone_name() == "UTC"
