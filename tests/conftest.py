"""Shared test fixtures."""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _pin_seeded_schedule_zone(monkeypatch: pytest.MonkeyPatch) -> None:
    """Seed new schedules as UTC so tests do not depend on the machine's own zone."""
    monkeypatch.setattr(
        "ai_news_agent.repositories.digest_store.local_timezone_name",
        lambda: "UTC",
    )
