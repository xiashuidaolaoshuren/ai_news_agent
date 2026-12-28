"""Scheduled digest chat, tag, and times (Slice 3 T12)."""

from __future__ import annotations

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime
from pathlib import Path
from threading import Barrier

import pytest

from ai_news_agent.models import (
    ConfidenceLevel,
    ConnectorWarning,
    Digest,
    DigestEntry,
    FollowUpAction,
    NewsItem,
    RankedItem,
    SourceKind,
)
from ai_news_agent.repositories.digest_store import DigestStore

DAY = date(2026, 12, 26)
GENERATED_AT = datetime(2026, 12, 26, 8, 1, tzinfo=UTC)


def _client(db_path: Path):
    from fastapi.testclient import TestClient

    from ai_news_agent.api.app import create_app
    from ai_news_agent.services.composition import build_application

    return TestClient(create_app(build_application(fake=True, db_path=db_path)))


def _save_digest(db_path: Path, *, day: date | None = DAY) -> tuple[int, int]:
    """Persist a two-entry digest and return (digest_id, run_id)."""
    items = [
        NewsItem(
            source=SourceKind.GITHUB,
            source_id=f"owner/repo-{index}",
            url=f"https://github.com/owner/repo-{index}",
            title=f"Scheduled repo {index}",
            published_at=GENERATED_AT,
            collected_at=GENERATED_AT,
            metadata_completeness=0.9,
            content_confidence=ConfidenceLevel.MEDIUM,
        )
        for index in (1, 2)
    ]
    digest = Digest(
        generated_at=GENERATED_AT,
        entries=[
            DigestEntry(
                source_kind=item.source,
                source_id=item.source_id,
                title=item.title,
                source_name="GitHub",
                source_url=item.url,
                summary="Summary",
                why_it_matters="Why",
                background_knowledge="Background",
                follow_up_action=FollowUpAction.READ,
            )
            for item in items
        ],
        topics=["ai"],
        timeframe="today",
    )
    store = DigestStore(db_path)
    run_id = store.save_digest_bundle(
        requested_at=GENERATED_AT,
        timeframe="today",
        topics=["ai"],
        connector_names=["github"],
        items=items,
        warnings=[
            ConnectorWarning(
                connector="bilibili",
                code="rate_limited",
                message="Bilibili was rate limited",
            )
        ],
        ranked=[
            RankedItem(
                item=item,
                score_total=1.0,
                score_breakdown={},
                selected=True,
                selection_reason="top",
            )
            for item in items
        ],
        digest=digest,
        scheduled_date=day,
    )
    digest_id = store.get_digest_id_for_run(run_id)
    assert digest_id is not None
    return digest_id, run_id


def _query(db_path: Path, sql: str) -> list[tuple]:
    conn = sqlite3.connect(db_path)
    try:
        return conn.execute(sql).fetchall()
    finally:
        conn.close()


def _start(client, digest_id: int):
    return client.post(f"/api/v1/history/digests/{digest_id}/chat")


def _assistant_messages(client, session_id: str) -> list[dict]:
    page = client.get(f"/api/v1/sessions/{session_id}/messages").json()
    return [m for m in page["messages"] if m["role"] == "assistant"]


def test_first_call_creates_a_chat_from_saved_evidence(tmp_path: Path) -> None:
    db_path = tmp_path / "chat.db"
    client = _client(db_path)
    digest_id, run_id = _save_digest(db_path)
    store = DigestStore(db_path)
    cli_context_before = store.get_latest_followup_context()

    response = _start(client, digest_id)

    assert response.status_code == 200
    body = response.json()
    assert body["created"] is True
    session_id = body["session_id"]
    page = client.get(f"/api/v1/sessions/{session_id}/messages").json()
    user, assistant = page["messages"]
    assert (user["role"], user["content"]) == (
        "user",
        "Scheduled digest for 2026-12-26",
    )
    assert assistant["run_id"] == run_id
    assert assistant["digest_id"] == digest_id
    assert "Scheduled repo 1" in assistant["content"]
    assert "Bilibili was rate limited" in assistant["content"]
    assert [
        (entry["display_rank"], entry["title"])
        for entry in assistant["digest"]["entries"]
    ] == [(1, "Scheduled repo 1"), (2, "Scheduled repo 2")]

    session = client.get(f"/api/v1/sessions/{session_id}").json()
    assert session["title"] == "Scheduled digest for 2026-12-26"
    assert session["digest_count"] == 1
    assert session["active_request_id"] is None
    # No collection, and CLI follow-up context is untouched.
    assert _query(db_path, "SELECT id, session_id FROM runs") == [(run_id, None)]
    assert store.get_latest_followup_context() == cli_context_before


def test_later_calls_return_the_same_chat(tmp_path: Path) -> None:
    db_path = tmp_path / "again.db"
    client = _client(db_path)
    digest_id, _run_id = _save_digest(db_path)

    first = _start(client, digest_id).json()
    second = _start(client, digest_id).json()

    assert second == {"session_id": first["session_id"], "created": False}
    assert _query(db_path, "SELECT COUNT(*) FROM sessions") == [(1,)]
    assert _query(db_path, "SELECT COUNT(*) FROM session_messages") == [(2,)]


def test_simultaneous_calls_create_one_chat(tmp_path: Path) -> None:
    from ai_news_agent.services.scheduled_chat import start_or_continue_chat

    db_path = tmp_path / "race.db"
    DigestStore(db_path).init_schema()
    digest_id, _run_id = _save_digest(db_path)
    workers = 8
    barrier = Barrier(workers)

    def call(_index: int):
        barrier.wait()
        return start_or_continue_chat(db_path, digest_id)

    with ThreadPoolExecutor(max_workers=workers) as pool:
        results = list(pool.map(call, range(workers)))

    assert len({result.session_id for result in results}) == 1
    assert sum(result.created for result in results) == 1
    assert _query(db_path, "SELECT COUNT(*) FROM sessions") == [(1,)]


def test_unknown_and_unscheduled_digests_are_rejected(tmp_path: Path) -> None:
    db_path = tmp_path / "reject.db"
    client = _client(db_path)
    digest_id, _run_id = _save_digest(db_path, day=None)

    assert _start(client, 999).status_code == 404
    assert _start(client, digest_id).status_code == 409
    assert _query(db_path, "SELECT COUNT(*) FROM sessions") == [(0,)]


@pytest.mark.parametrize("digest_id", [-1, 0, 2**63])
def test_out_of_range_digest_ids_are_not_found(
    tmp_path: Path, digest_id: int
) -> None:
    db_path = tmp_path / "range.db"
    client = _client(db_path)

    assert _start(client, digest_id).status_code == 404
    assert _query(db_path, "SELECT COUNT(*) FROM sessions") == [(0,)]


def test_followups_target_the_scheduled_digest_after_a_newer_one(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "followup.db"
    client = _client(db_path)
    digest_id, run_id = _save_digest(db_path)
    session_id = _start(client, digest_id).json()["session_id"]
    store = DigestStore(db_path)
    assert store.get_followup_context_for_session(session_id).run_id == run_id

    url = f"/api/v1/sessions/{session_id}/messages"
    newer = client.post(url, json={"content": "Give me today's AI digest"})
    assert newer.status_code == 200
    newer_context = store.get_followup_context_for_session(session_id)
    assert newer_context.run_id not in (None, run_id)

    target = {"digest_id": digest_id, "display_rank": 2}
    for action, content in (("deep_dive", "Deep dive"), ("ask", "What is it?")):
        response = client.post(
            url,
            json={
                "content": content,
                "followup_target": target,
                "followup_action": action,
            },
        )
        assert response.status_code == 200
        assert "event: error" not in response.text
        reply = _assistant_messages(client, session_id)[-1]
        assert reply["followup_target"] == target
        assert reply["followup_action"] == action
    # Untargeted questions still use the newer digest.
    assert (
        store.get_followup_context_for_session(session_id).run_id
        == newer_context.run_id
    )


def test_deleting_the_chat_allows_a_new_one(tmp_path: Path) -> None:
    db_path = tmp_path / "delete.db"
    client = _client(db_path)
    digest_id, _run_id = _save_digest(db_path)
    first = _start(client, digest_id).json()

    assert client.delete(f"/api/v1/sessions/{first['session_id']}").status_code == 204
    match = client.get("/api/v1/history/search?text=repo").json()["matches"][0]
    assert match["scheduled"] is True
    assert match["scheduled_chat_id"] is None

    second = _start(client, digest_id).json()
    assert second["created"] is True
    assert second["session_id"] != first["session_id"]


def test_history_search_tags_scheduled_digests(tmp_path: Path) -> None:
    db_path = tmp_path / "tags.db"
    client = _client(db_path)
    scheduled_id, _ = _save_digest(db_path)
    ordinary_id, _ = _save_digest(db_path, day=None)
    session_id = _start(client, scheduled_id).json()["session_id"]

    matches = client.get("/api/v1/history/search?text=repo").json()["matches"]

    tags = {
        match["ref"]["digest_id"]: (match["scheduled"], match["scheduled_chat_id"])
        for match in matches
    }
    assert tags == {scheduled_id: (True, session_id), ordinary_id: (False, None)}


def _digest_times(client, session_id: str) -> tuple[str | None, str | None]:
    digest = _assistant_messages(client, session_id)[0]["digest"]
    return digest["scheduled_for"], digest["collected_at"]


def _save_scheduled_run(db_path: Path, run_id: int) -> None:
    from ai_news_agent.scheduling.models import ScheduledRun
    from ai_news_agent.scheduling.store import ScheduleStore

    ScheduleStore(db_path).save_run(
        ScheduledRun(
            scheduled_date=DAY,
            status="generated",
            generation_attempts=1,
            run_id=run_id,
            scheduled_for=datetime(2026, 12, 26, 8, 0, tzinfo=UTC),
            collected_at=datetime(2026, 12, 26, 8, 0, 30, tzinfo=UTC),
        )
    )


def test_digest_view_carries_the_scheduled_and_collection_times(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "times.db"
    client = _client(db_path)
    digest_id, run_id = _save_digest(db_path)
    _save_scheduled_run(db_path, run_id)

    session_id = _start(client, digest_id).json()["session_id"]

    scheduled_for, collected_at = _digest_times(client, session_id)
    assert datetime.fromisoformat(scheduled_for) == datetime(
        2026, 12, 26, 8, 0, tzinfo=UTC
    )
    assert datetime.fromisoformat(collected_at) == datetime(
        2026, 12, 26, 8, 0, 30, tzinfo=UTC
    )


def test_digest_view_times_fall_back_when_the_date_row_does_not_own_the_run(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "fallback.db"
    client = _client(db_path)
    digest_id, _run_id = _save_digest(db_path)
    session_id = _start(client, digest_id).json()["session_id"]

    # No scheduled_runs row (a recovered digest).
    scheduled_for, collected_at = _digest_times(client, session_id)
    assert scheduled_for is None
    assert datetime.fromisoformat(collected_at) == GENERATED_AT

    _other_digest, other_run = _save_digest(db_path, day=None)
    _save_scheduled_run(db_path, other_run)
    scheduled_for, collected_at = _digest_times(client, session_id)
    assert scheduled_for is not None
    assert datetime.fromisoformat(collected_at) == GENERATED_AT


def test_ordinary_digest_view_has_no_scheduled_times(tmp_path: Path) -> None:
    db_path = tmp_path / "ordinary.db"
    client = _client(db_path)
    session_id = client.post("/api/v1/sessions").json()["id"]
    client.post(
        f"/api/v1/sessions/{session_id}/messages",
        json={"content": "Give me today's AI digest"},
    )

    assert _digest_times(client, session_id) == (None, None)


def _save_schedule_zone(db_path: Path, timezone: str) -> None:
    from ai_news_agent.scheduling.models import DigestSchedule
    from ai_news_agent.scheduling.store import ScheduleStore

    ScheduleStore(db_path).save_schedule(
        DigestSchedule(enabled=True, timezone=timezone)
    )


def test_scheduled_digest_view_carries_the_schedule_zone(tmp_path: Path) -> None:
    db_path = tmp_path / "zone.db"
    client = _client(db_path)
    digest_id, run_id = _save_digest(db_path)
    _save_scheduled_run(db_path, run_id)
    _save_schedule_zone(db_path, "Asia/Shanghai")

    session_id = _start(client, digest_id).json()["session_id"]

    digest = _assistant_messages(client, session_id)[0]["digest"]
    assert digest["schedule_timezone"] == "Asia/Shanghai"


def test_ordinary_digest_view_has_no_schedule_zone(tmp_path: Path) -> None:
    db_path = tmp_path / "zone-ordinary.db"
    client = _client(db_path)
    _save_schedule_zone(db_path, "Asia/Shanghai")
    session_id = client.post("/api/v1/sessions").json()["id"]
    client.post(
        f"/api/v1/sessions/{session_id}/messages",
        json={"content": "Give me today's AI digest"},
    )

    digest = _assistant_messages(client, session_id)[0]["digest"]
    assert digest["schedule_timezone"] is None


def test_session_reports_its_scheduled_digest(tmp_path: Path) -> None:
    db_path = tmp_path / "scheduled-id.db"
    client = _client(db_path)
    digest_id, _run_id = _save_digest(db_path)
    session_id = _start(client, digest_id).json()["session_id"]

    session = client.get(f"/api/v1/sessions/{session_id}").json()
    assert session["scheduled_digest_id"] == digest_id

    ordinary = client.post("/api/v1/sessions").json()
    assert ordinary["scheduled_digest_id"] is None
    listed = {row["id"]: row for row in client.get("/api/v1/sessions").json()["sessions"]}
    assert listed[session_id]["scheduled_digest_id"] == digest_id
    assert listed[ordinary["id"]]["scheduled_digest_id"] is None
