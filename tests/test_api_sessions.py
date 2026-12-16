"""Tests for /api/v1 session and meta routes (Milestone 8A.1 T13–T15)."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path

import pytest


def _build_test_client(*, fake: bool, db_path: Path):
    from fastapi.testclient import TestClient

    from ai_news_agent.api.app import create_app
    from ai_news_agent.services.composition import build_application

    application = build_application(fake=fake, db_path=db_path)
    return TestClient(create_app(application))


def _parse_sse_events(body: str) -> list[tuple[str, dict]]:
    events: list[tuple[str, dict]] = []
    for block in body.split("\n\n"):
        if not block.strip():
            continue
        event_name: str | None = None
        data: dict | None = None
        for line in block.split("\n"):
            if line.startswith("event: "):
                event_name = line[len("event: ") :]
            elif line.startswith("data: "):
                data = json.loads(line[len("data: ") :])
        if event_name is not None and data is not None:
            events.append((event_name, data))
    return events


def test_post_message_natural_starter_prompts_start_a_digest(tmp_path: Path) -> None:
    client = _build_test_client(fake=True, db_path=tmp_path / "natural-starters.db")
    session_id = client.post("/api/v1/sessions").json()["id"]

    expected_topics = ["open-weight models", "agent tooling", "AI"]
    for index, content in enumerate(
        (
            "What shipped in open-weight models this week?",
            "Trending agent tooling on GitHub, 5 per source",
            "Summarize the latest Juya AI 早报 for a beginner",
        )
    ):
        with client.stream(
            "POST",
            f"/api/v1/sessions/{session_id}/messages",
            json={"content": content, "client_request_id": f"natural-{index}"},
        ) as response:
            assert response.status_code == 200
            body = response.read().decode()

        events = _parse_sse_events(body)
        started = next(payload for name, payload in events if name == "started")
        assert started["intent"] == "digest", content
        assert started["request"]["topics"] == [expected_topics[index]], content
        assert any(name == "digest" for name, _ in events), content


def test_weekly_starter_discloses_when_nothing_matches_its_window(
    tmp_path: Path,
) -> None:
    client = _build_test_client(fake=True, db_path=tmp_path / "weekly-empty.db")
    session_id = client.post("/api/v1/sessions").json()["id"]

    with client.stream(
        "POST",
        f"/api/v1/sessions/{session_id}/messages",
        json={"content": "What shipped in open-weight models this week?"},
    ) as response:
        body = response.read().decode()

    events = _parse_sse_events(body)
    digest_payload = next(payload for name, payload in events if name == "digest")
    assert digest_payload["digest"]["entries"] == []
    assert any(
        warning["code"] == "timeframe_excluded_items"
        for warning in digest_payload["warnings"]
    )


def test_post_message_rejects_invalid_juya_item_mode(tmp_path: Path) -> None:
    client = _build_test_client(fake=True, db_path=tmp_path / "juya-mode-invalid.db")
    session_id = client.post("/api/v1/sessions").json()["id"]

    response = client.post(
        f"/api/v1/sessions/{session_id}/messages",
        json={"content": "Give me today's AI digest", "juya_item_mode": "chapters"},
    )

    assert response.status_code in (400, 422)


def test_post_message_juya_stories_mode_returns_story_digest_entries(tmp_path: Path) -> None:
    client = _build_test_client(fake=True, db_path=tmp_path / "juya-stories.db")
    session_id = client.post(
        "/api/v1/sessions",
        json={"connector_names": ["juya"]},
    ).json()["id"]

    with client.stream(
        "POST",
        f"/api/v1/sessions/{session_id}/messages",
        json={
            "content": "Give me today's AI digest",
            "client_request_id": "req-juya-stories",
            "juya_item_mode": "stories",
        },
    ) as response:
        assert response.status_code == 200
        body = response.read().decode()

    digest_payload = next(payload for name, payload in _parse_sse_events(body) if name == "digest")
    entries = digest_payload["digest"]["entries"]
    assert len(entries) >= 2
    assert entries[0]["item_type"] == "story"
    assert entries[0]["story"]["number"] == 1
    assert entries[1]["story"]["number"] == 2

    transcript = client.get(f"/api/v1/sessions/{session_id}/messages").json()
    assistant = next(m for m in transcript["messages"] if m["role"] == "assistant")
    assert assistant["digest"]["entries"][0]["item_type"] == "story"


def test_fake_openrouter_scenarios_cover_fallback_failure_and_in_window(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _build_test_client(fake=True, db_path=tmp_path / "openrouter-scenarios.db")
    session_id = client.post("/api/v1/sessions").json()["id"]
    patched = client.patch(
        f"/api/v1/sessions/{session_id}",
        json={"connector_names": ["openrouter"]},
    )
    assert patched.status_code == 200

    def run(content: str, request_id: str) -> tuple[dict, dict]:
        with client.stream(
            "POST",
            f"/api/v1/sessions/{session_id}/messages",
            json={"content": content, "client_request_id": request_id},
        ) as response:
            assert response.status_code == 200
            events = _parse_sse_events(response.read().decode())
        started = next(payload for name, payload in events if name == "started")
        digest = next(payload for name, payload in events if name == "digest")
        return started, digest

    monkeypatch.setenv("AI_NEWS_AGENT_FAKE_OPENROUTER", "empty-today")
    started, digest = run("Digest today's AI news", "fallback")
    assert started["request"]["timeframe"] == "today"
    assert [entry["source_id"] for entry in digest["digest"]["entries"]] == [
        "lab/fallback-model"
    ]
    assert [
        (warning["connector"], warning["code"]) for warning in digest["warnings"]
    ] == [("openrouter", "window_widened")]

    monkeypatch.setenv("AI_NEWS_AGENT_FAKE_OPENROUTER", "request-failed")
    _, failed = run("Digest today's AI news", "failed")
    assert failed["digest"]["entries"] == []
    assert [
        (warning["connector"], warning["code"]) for warning in failed["warnings"]
    ] == [("openrouter", "request_failed")]

    monkeypatch.setenv("AI_NEWS_AGENT_FAKE_OPENROUTER", "in-window")
    _, current = run("Digest today's AI news", "current")
    assert [entry["source_id"] for entry in current["digest"]["entries"]] == [
        "lab/today-model"
    ]
    assert current["warnings"] == []

    saved = client.get(f"/api/v1/sessions/{session_id}/messages").json()
    assistant_digests = [
        message for message in saved["messages"] if message.get("digest") is not None
    ]
    assert [
        entry["source_id"]
        for entry in assistant_digests[0]["digest"]["entries"]
    ] == ["lab/fallback-model"]
    assert [
        (warning["connector"], warning["code"])
        for warning in assistant_digests[0]["warnings"]
    ] == [("openrouter", "window_widened")]


def test_post_message_fake_mode_all_sources_returns_presentation_evidence(
    tmp_path: Path,
) -> None:
    client = _build_test_client(fake=True, db_path=tmp_path / "fake-all-sources.db")
    session_id = client.post("/api/v1/sessions").json()["id"]
    patched = client.patch(
        f"/api/v1/sessions/{session_id}",
        json={
            "connector_names": ["juya", "github", "huggingface", "zhihu", "bilibili"],
            "items_per_source": 5,
        },
    )
    assert patched.status_code == 200

    with client.stream(
        "POST",
        f"/api/v1/sessions/{session_id}/messages",
        json={"content": "Give me today's AI digest", "client_request_id": "req-all-sources"},
    ) as response:
        assert response.status_code == 200
        body = response.read().decode()

    digest_payload = next(
        payload for name, payload in _parse_sse_events(body) if name == "digest"
    )
    entries = digest_payload["digest"]["entries"]
    by_source_id = {entry["source_id"]: entry for entry in entries}

    # GitHub: an enriched repo, a partial repo, and a bare repo cover values and nulls.
    enriched = by_source_id["fake-github-1"]
    assert enriched["stars_today"] == 42
    assert enriched["stars"] == 1280
    assert enriched["language"] == "Python"
    assert enriched["owner"]["name"] == "demo-org"
    assert enriched["owner"]["type"] == "organisation"
    assert enriched["owner"]["avatar_url"].startswith("https://")
    assert enriched["preview_image_url"].startswith("https://")

    partial = by_source_id["fake-github-2"]
    assert partial["owner"]["name"] == "octocat"
    assert partial["owner"]["type"] == "person"
    assert partial["owner"]["avatar_url"] is None
    assert partial["preview_image_url"] is None
    assert partial["stars_today"] is None

    bare = by_source_id["fake-github-3"]
    assert bare["owner"] is None
    assert bare["stars"] is None
    assert bare["language"] is None
    assert bare["stars_today"] is None

    # Hugging Face: one model with an owner and base model, one bare null case.
    hf_enriched = by_source_id["fake-huggingface-1"]
    assert hf_enriched["base_model"] == "meta-llama/Llama-3.1-8B"
    assert hf_enriched["owner"]["name"] == "demo-org"

    hf_bare = by_source_id["fake-huggingface-2"]
    assert hf_bare["base_model"] is None
    assert hf_bare["owner"] is None

    # Juya bulletin carries the issue cover and lead.
    juya = by_source_id["fake-juya-1"]
    assert juya["item_type"] == "issue"
    assert juya["issue"]["cover_url"].startswith("https://")
    assert juya["issue"]["lead_title"] == "Fake Juya lead headline"


def test_post_message_forwards_research_fields(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from ai_news_agent.services.chat import StartedEvent

    client = _build_test_client(fake=True, db_path=tmp_path / "research-forward.db")
    session_id = client.post("/api/v1/sessions").json()["id"]
    captured = {}

    async def fake_stream(message, **kwargs):
        captured.update(kwargs)
        yield StartedEvent(request_id="r", user_message_id=1)

    monkeypatch.setattr(client.app.state.application.chat_service, "stream_events", fake_stream)
    response = client.post(
        f"/api/v1/sessions/{session_id}/messages",
        json={"content": "Research this", "research_target": {"digest_id": 3, "display_rank": 2},
              "research_continuation_of": "previous"},
    )
    assert response.status_code == 200
    assert captured["research_target"].model_dump() == {"digest_id": 3, "display_rank": 2}
    assert captured["research_continuation_of"] == "previous"


def test_research_rejects_mixed_operations_before_creating_turn(tmp_path: Path) -> None:
    from pydantic import ValidationError
    from ai_news_agent.api.schemas.sessions import PostMessageBody

    target = {"digest_id": 1, "display_rank": 1}
    with pytest.raises(ValidationError):
        PostMessageBody(content="Research", research_target=target,
                        followup_target=target, followup_action="ask")
    client = _build_test_client(fake=True, db_path=tmp_path / "research-mixed.db")
    session_id = client.post("/api/v1/sessions").json()["id"]
    target = {"digest_id": 1, "display_rank": 1}
    for extra in (
        {"followup_target": target, "followup_action": "ask"},
        {"repeat_of_user_message_id": 1},
    ):
        response = client.post(
            f"/api/v1/sessions/{session_id}/messages",
            json={"content": "Research", "research_target": target, **extra},
        )
        assert response.status_code == 400
    assert client.get(f"/api/v1/sessions/{session_id}/messages").json()["messages"] == []


def test_post_message_body_followup_target_and_action_must_be_paired() -> None:
    from pydantic import ValidationError

    from ai_news_agent.api.schemas.sessions import PostMessageBody

    body = PostMessageBody(
        content="Explain this entry",
        followup_target={"digest_id": 1, "display_rank": 2},
        followup_action="deep_dive",
    )
    assert body.followup_target is not None
    assert body.followup_target.digest_id == 1
    assert body.followup_target.display_rank == 2
    assert body.followup_action == "deep_dive"

    with pytest.raises(ValidationError):
        PostMessageBody(
            content="x",
            followup_target={"digest_id": 1, "display_rank": 1},
        )
    with pytest.raises(ValidationError):
        PostMessageBody(content="x", followup_action="ask")


def test_post_message_body_repeat_fields_require_the_repeat_id_and_exclude_followups() -> None:
    from pydantic import ValidationError

    from ai_news_agent.api.schemas.sessions import PostMessageBody

    body = PostMessageBody(
        content="Run again",
        repeat_of_user_message_id=7,
        replace_source="huggingface",
    )
    assert body.repeat_of_user_message_id == 7
    assert body.replace_source == "huggingface"

    plain = PostMessageBody(content="Run again", repeat_of_user_message_id=7)
    assert plain.replace_source is None

    with pytest.raises(ValidationError):
        PostMessageBody(content="x", replace_source="huggingface")
    with pytest.raises(ValidationError):
        PostMessageBody(
            content="x",
            repeat_of_user_message_id=7,
            followup_target={"digest_id": 1, "display_rank": 1},
            followup_action="deep_dive",
        )


def _seed_session_owned_digest(
    tmp_path: Path,
    *,
    db_name: str = "target-digest.db",
    titles: tuple[str, ...] = ("Repo 1",),
    languages: tuple[str | None, ...] | None = None,
) -> tuple[object, str, int]:
    """Session with one digest linked through a succeeded session_request."""
    from ai_news_agent.models import Digest, DigestEntry, FollowUpAction, SourceKind
    from ai_news_agent.repositories.session_store import SessionStore
    from ai_news_agent.services.composition import build_application
    from ai_news_agent.storage import DigestStore
    from fastapi.testclient import TestClient

    from ai_news_agent.api.app import create_app

    db_path = tmp_path / db_name
    application = build_application(fake=True, db_path=db_path)
    client = TestClient(create_app(application))
    session_id = client.post("/api/v1/sessions").json()["id"]

    store = DigestStore(db_path)
    collected = datetime(2026, 5, 17, 12, 0, tzinfo=UTC)
    run_id = store.save_run(
        requested_at=collected,
        timeframe="today",
        topics=["ai"],
        connector_names=["github"],
        session_id=session_id,
    )
    digest = Digest(
        generated_at=collected,
        entries=[
            DigestEntry(
                source_kind=SourceKind.GITHUB,
                source_id=f"repo-{index}",
                title=title,
                source_name="GitHub",
                source_url=f"https://example.com/repo-{index}",
                summary="summary",
                why_it_matters="why",
                background_knowledge="bg",
                follow_up_action=FollowUpAction.READ,
                language=(
                    languages[index - 1]
                    if languages is not None and index - 1 < len(languages)
                    else None
                ),
            )
            for index, title in enumerate(titles, start=1)
        ],
        topics=["ai"],
        timeframe="today",
    )
    digest_id = store.save_digest(run_id, digest)

    session_store = SessionStore(db_path)
    user_message_id = session_store.insert_message(
        session_id,
        role="user",
        content="Give me a digest",
    )
    session_store.create_request(
        session_id,
        "req-digest",
        user_message_id=user_message_id,
        correlation_id="corr-digest",
    )
    session_store.update_request_run_id(session_id, "req-digest", run_id)
    session_store.mark_terminal(session_id, "req-digest", status="succeeded")
    return client, session_id, digest_id


def test_research_rejects_unknown_continuation_without_creating_turn(tmp_path: Path) -> None:
    client, session_id, _ = _seed_session_owned_digest(tmp_path)
    path = f"/api/v1/sessions/{session_id}/messages"
    before = client.get(path).json()["messages"]
    response = client.post(path, json={"content": "Continue", "research_continuation_of": "missing"})
    assert response.status_code == 400
    assert client.get(path).json()["messages"] == before


def test_research_changed_invalid_target_conflicts_before_validation(tmp_path: Path) -> None:
    client, session_id, digest_id = _seed_session_owned_digest(tmp_path)
    path = f"/api/v1/sessions/{session_id}/messages"
    body = {"content": "Research this", "client_request_id": "research", "research_target": {"digest_id": digest_id, "display_rank": 1}}
    assert client.post(path, json=body).status_code == 200
    changed = {**body, "research_target": {"digest_id": digest_id, "display_rank": 999}}
    response = client.post(path, json=changed)
    assert response.status_code == 409
    assert response.json()["detail"] == {"code": "request_conflict"}


def test_research_rejects_invalid_target_without_creating_turn(tmp_path: Path) -> None:
    client, session_id, digest_id = _seed_session_owned_digest(tmp_path)
    before = client.get(f"/api/v1/sessions/{session_id}/messages").json()["messages"]
    for target in ({"digest_id": digest_id + 500, "display_rank": 1},
                   {"digest_id": digest_id, "display_rank": 999}):
        response = client.post(f"/api/v1/sessions/{session_id}/messages", json={
            "content": "Research", "research_target": target,
        })
        assert response.status_code == 400
    assert client.get(f"/api/v1/sessions/{session_id}/messages").json()["messages"] == before


def test_post_message_rejects_unknown_followup_digest(tmp_path: Path) -> None:
    client, session_id, _digest_id = _seed_session_owned_digest(tmp_path)

    response = client.post(
        f"/api/v1/sessions/{session_id}/messages",
        json={
            "content": "Deep dive",
            "followup_target": {"digest_id": 9999, "display_rank": 1},
            "followup_action": "deep_dive",
        },
    )
    assert response.status_code == 400


def test_post_message_rejects_followup_rank_out_of_range(tmp_path: Path) -> None:
    client, session_id, digest_id = _seed_session_owned_digest(tmp_path)

    response = client.post(
        f"/api/v1/sessions/{session_id}/messages",
        json={
            "content": "Deep dive",
            "followup_target": {"digest_id": digest_id, "display_rank": 99},
            "followup_action": "deep_dive",
        },
    )
    assert response.status_code == 400


def test_list_messages_includes_followup_target_on_user_and_assistant(
    tmp_path: Path,
) -> None:
    client, session_id, digest_id = _seed_session_owned_digest(tmp_path)

    with client.stream(
        "POST",
        f"/api/v1/sessions/{session_id}/messages",
        json={
            "content": "follow up on item 1",
            "client_request_id": "req-target-projection",
            "followup_target": {"digest_id": digest_id, "display_rank": 1},
            "followup_action": "deep_dive",
        },
    ) as response:
        assert response.status_code == 200
        response.read()

    page = client.get(f"/api/v1/sessions/{session_id}/messages").json()
    target = {"digest_id": digest_id, "display_rank": 1}
    for message in page["messages"]:
        if message["role"] not in {"user", "assistant"}:
            continue
        if message["content"] in {"Give me a digest", "Digest text"}:
            continue
        assert message["followup_target"] == target
        assert message["followup_action"] == "deep_dive"

    reloaded = client.get(f"/api/v1/sessions/{session_id}/messages").json()
    assert reloaded["messages"] == page["messages"]


def test_deep_dive_reply_carries_related_ranks_when_digest_is_off_page(
    tmp_path: Path,
) -> None:
    client, session_id, digest_id = _seed_session_owned_digest(
        tmp_path, titles=("Llama 3.1 8B", "Llama 3.1 8B")
    )

    with client.stream(
        "POST",
        f"/api/v1/sessions/{session_id}/messages",
        json={
            "content": "follow up on item 1",
            "client_request_id": "req-related-ranks",
            "followup_target": {"digest_id": digest_id, "display_rank": 1},
            "followup_action": "deep_dive",
        },
    ) as response:
        assert response.status_code == 200
        response.read()

    # Only the follow-up user/assistant pair fits on the page; the digest is older.
    page = client.get(f"/api/v1/sessions/{session_id}/messages?limit=2").json()
    by_role = {message["role"]: message for message in page["messages"]}
    assert by_role["assistant"]["digest"] is None
    assert by_role["assistant"]["followup_related_display_ranks"] == [2]
    assert by_role["user"]["followup_related_display_ranks"] == []


def _seed_saved_research_reply(
    client,
    session_id: str,
    *,
    request_id: str,
    digest_id: int,
    stop_reason: str,
    continuation_available: bool,
) -> None:
    """Commit one research reply and its saved record through the real service."""
    from ai_news_agent.repositories.digest_store import ResearchRecord

    service = client.app.state.application.session_service
    created = service.begin_request(
        session_id,
        content="Research this entry",
        request_id=request_id,
        research_target={"digest_id": digest_id, "display_rank": 1},
    )
    service.set_request_interpretation(
        session_id,
        created.id,
        {
            "intent": "research",
            "research": {
                "target": {"digest_id": digest_id, "display_rank": 1},
                "question": "Research this entry",
                "subject": None,
                "continuation_of": None,
            },
        },
    )
    service.complete_request(
        session_id,
        request_id,
        status="succeeded",
        content=f"Saved research answer {request_id}.",
        research_record=ResearchRecord(
            session_id=session_id,
            request_id=request_id,
            question="Research this entry",
            digest_id=digest_id,
            display_rank=1,
            stop_reason=stop_reason,
            continuation_available=continuation_available,
        ),
    )


def test_reloaded_research_reply_keeps_its_summary_on_an_older_page(
    tmp_path: Path,
) -> None:
    client, session_id, digest_id = _seed_session_owned_digest(tmp_path)
    _seed_saved_research_reply(
        client,
        session_id,
        request_id="req-research",
        digest_id=digest_id,
        stop_reason="retrieval_limit",
        continuation_available=True,
    )
    service = client.app.state.application.session_service
    saved_reply = next(
        message
        for message in service.list_messages(session_id)
        if message.content == "Saved research answer req-research."
    )
    for index in range(3):
        filler = service.begin_request(
            session_id, content=f"Later question {index}", request_id=f"later-{index}"
        )
        service.complete_request(
            session_id, filler.id, status="succeeded", content=f"Later answer {index}"
        )

    newest = client.get(f"/api/v1/sessions/{session_id}/messages?limit=2").json()
    assert "Saved research answer req-research." not in {
        message["content"] for message in newest["messages"]
    }
    older = client.get(
        f"/api/v1/sessions/{session_id}/messages?limit=20&cursor={newest['next_cursor']}"
    ).json()
    saved = next(
        message
        for message in older["messages"]
        if message["id"] == saved_reply.id
    )
    expected = {
        "record_request_id": "req-research",
        "stop_reason": "retrieval_limit",
        "continuation_available": True,
    }
    assert saved["research"] == expected
    for message in older["messages"]:
        if message["id"] != saved["id"]:
            assert message["research"] is None

    other = _build_test_client(fake=True, db_path=tmp_path / "other-session.db")
    other_session = other.post("/api/v1/sessions").json()["id"]
    _seed_saved_research_reply(
        other,
        other_session,
        request_id="req-research",
        digest_id=1,
        stop_reason="model_stop",
        continuation_available=False,
    )
    other_page = other.get(f"/api/v1/sessions/{other_session}/messages").json()
    other_saved = next(
        message
        for message in other_page["messages"]
        if message["content"] == "Saved research answer req-research."
    )
    assert other_saved["research"] == {
        "record_request_id": "req-research",
        "stop_reason": "model_stop",
        "continuation_available": False,
    }
    assert other_saved["id"] != saved["id"]


def test_post_message_rejects_followup_target_from_other_session(
    tmp_path: Path,
) -> None:
    client_a, _session_a, digest_id = _seed_session_owned_digest(
        tmp_path,
        db_name="target-owner-a.db",
    )
    client_b = _build_test_client(fake=True, db_path=tmp_path / "target-owner-b.db")
    session_b = client_b.post("/api/v1/sessions").json()["id"]

    response = client_b.post(
        f"/api/v1/sessions/{session_b}/messages",
        json={
            "content": "Deep dive",
            "followup_target": {"digest_id": digest_id, "display_rank": 1},
            "followup_action": "deep_dive",
        },
    )
    assert response.status_code == 400


def test_post_message_repeat_streams_from_stored_resolution_and_rejects_unknown(
    tmp_path: Path,
) -> None:
    from ai_news_agent.repositories.session_store import SessionStore
    from ai_news_agent.request import DigestRequest
    from ai_news_agent.services.conversation import request_metadata, request_payload
    from ai_news_agent.services.session_service import SessionService

    client, session_id, _digest_id = _seed_session_owned_digest(tmp_path)
    db_path = tmp_path / "target-digest.db"
    session_store = SessionStore(db_path)
    session_service = SessionService(session_store)
    original = session_store.get_request(session_id, "req-digest")
    assert original is not None
    stored_request = DigestRequest(
        topics=["ai"],
        timeframe="today",
        connector_names=["juya"],
        items_per_source=1,
    )
    session_service.set_request_interpretation(
        session_id,
        "req-digest",
        {
            "intent": "digest",
            "request": request_payload(stored_request),
            "public": request_metadata(stored_request),
        },
    )

    missing = client.post(
        f"/api/v1/sessions/{session_id}/messages",
        json={
            "content": "Run again",
            "client_request_id": "repeat-missing",
            "repeat_of_user_message_id": 9999,
        },
    )
    assert missing.status_code == 400
    assert missing.json()["detail"]["code"] == "repeat_resolution_missing"

    bad_source = client.post(
        f"/api/v1/sessions/{session_id}/messages",
        json={
            "content": "Run again",
            "client_request_id": "repeat-bad-source",
            "repeat_of_user_message_id": original.user_message_id,
            "replace_source": "arxiv",
        },
    )
    assert bad_source.status_code == 400

    with client.stream(
        "POST",
        f"/api/v1/sessions/{session_id}/messages",
        json={
            "content": "Run again from Juya",
            "client_request_id": "repeat-1",
            "repeat_of_user_message_id": original.user_message_id,
            "replace_source": "juya",
        },
    ) as response:
        assert response.status_code == 200
        body = response.read().decode()
    events = _parse_sse_events(body)
    started = next(payload for name, payload in events if name == "started")
    assert started["intent"] == "digest"
    assert started["request"]["sources"] == ["juya"]
    assert any(name == "digest" for name, _ in events)

    conflict = client.post(
        f"/api/v1/sessions/{session_id}/messages",
        json={
            "content": "Run again from Juya",
            "client_request_id": "repeat-1",
            "repeat_of_user_message_id": original.user_message_id,
            "replace_source": "github",
        },
    )
    assert conflict.status_code == 409


def test_post_message_unknown_field_returns_400(tmp_path: Path) -> None:
    client = _build_test_client(fake=True, db_path=tmp_path / "validation-400.db")
    session_id = client.post("/api/v1/sessions").json()["id"]

    response = client.post(
        f"/api/v1/sessions/{session_id}/messages",
        json={"content": "hello", "unexpected": True},
    )

    assert response.status_code == 400


def test_openapi_documents_session_message_stream_as_sse(tmp_path: Path) -> None:
    client = _build_test_client(fake=True, db_path=tmp_path / "openapi-sse.db")
    schema = client.get("/openapi.json").json()
    post = schema["paths"]["/api/v1/sessions/{session_id}/messages"]["post"]
    success = post["responses"]["200"]
    assert "text/event-stream" in success["content"]
    stream_schema = success["content"]["text/event-stream"]["schema"]
    if "oneOf" in stream_schema:
        assert stream_schema.get("discriminator", {}).get("propertyName") == "event"
        assert len(stream_schema["oneOf"]) >= 6
    elif "$ref" in stream_schema:
        ref_name = stream_schema["$ref"].rsplit("/", 1)[-1]
        event_schema = schema["components"]["schemas"][ref_name]
        assert "event" in event_schema.get("properties", {})
    else:
        assert "event" in stream_schema.get("properties", {})
    schema_names = schema["components"]["schemas"]
    assert any(name.endswith("Payload") for name in schema_names)
    assert any("DigestView" in json.dumps(schema_names[name]) for name in schema_names)


def test_openapi_lists_milestone_8b_contract_fields(tmp_path: Path) -> None:
    client = _build_test_client(fake=True, db_path=tmp_path / "openapi-8b.db")
    schemas = client.get("/openapi.json").json()["components"]["schemas"]

    def properties(name: str) -> set[str]:
        return set(schemas[name]["properties"])

    assert {"digest_id", "warnings"} <= properties("MessageOut")
    assert {"digest_id", "warnings"} <= properties("DigestPayload")
    assert {"digest_count", "active_request_id"} <= properties("SessionOut")
    assert {"source", "status", "count"} <= properties("ProgressPayload")
    assert "stars_today" in properties("GitHubDigestEntryView")
    assert "base_model" in properties("HuggingFaceDigestEntryView")
    assert "topics" in properties("HistorySearchMatchOut")


def _schema_enum(schema: dict, name: str) -> set[str]:
    """Collect string enum values for one property, including nullable anyOf."""
    prop = schema["properties"][name]
    values: set[str] = set()
    candidates = [prop, *prop.get("anyOf", []), *prop.get("allOf", [])]
    for candidate in candidates:
        if "$ref" in candidate:
            continue
        values.update(candidate.get("enum", []))
    return values


def test_openapi_lists_followup_and_settings_contracts(tmp_path: Path) -> None:
    client = _build_test_client(fake=True, db_path=tmp_path / "openapi-b12.db")
    document = client.get("/openapi.json").json()
    schemas = document["components"]["schemas"]
    paths = document["paths"]

    message = schemas["MessageOut"]
    body = schemas["PostMessageBody"]
    assert {"followup_target", "followup_action", "collection_outcome"} <= set(
        message["properties"]
    )
    assert {
        "followup_target",
        "followup_action",
        "repeat_of_user_message_id",
        "replace_source",
        "research_target",
        "research_continuation_of",
    } <= set(body["properties"])
    assert _schema_enum(message, "followup_action") == {"deep_dive", "ask"}
    assert _schema_enum(body, "followup_action") == {"deep_dive", "ask"}
    assert _schema_enum(message, "collection_outcome") == {
        "results",
        "no_eligible",
        "failed",
        "partial",
    }

    for path, methods in {
        "/api/v1/settings/sources": {"get"},
        "/api/v1/settings/sources/{name}": {"put"},
        "/api/v1/settings/language": {"get", "put"},
        "/api/v1/settings/credentials": {"get"},
        "/api/v1/settings/credentials/llm": {"put", "delete"},
        "/api/v1/settings/credentials/{name}": {"put", "delete"},
        "/api/v1/settings/credentials/{name}/test": {"post"},
    }.items():
        assert methods <= set(paths[path])


def test_fastapi_shell_surface_importable() -> None:
    from ai_news_agent.api.app import create_app
    from ai_news_agent.services.composition import Application, build_application

    assert Application is not None
    assert callable(build_application)
    assert callable(create_app)


def test_root_returns_service_pointers(tmp_path: Path) -> None:
    client = _build_test_client(fake=True, db_path=tmp_path / "root.db")

    response = client.get("/")

    assert response.status_code == 200
    assert response.json() == {
        "service": "ai-news-agent",
        "health": "/api/v1/health",
        "docs": "/docs",
        "app": "http://localhost:5173",
    }


def test_api_v1_health_reports_status_and_fake_mode(tmp_path: Path) -> None:
    db_path = tmp_path / "digest.db"
    client = _build_test_client(fake=True, db_path=db_path)

    response = client.get("/api/v1/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok", "fake": True}


def test_api_v1_sources_default_hides_bilibili_and_lists_openrouter(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv("AI_NEWS_AGENT_HIDDEN_SOURCES", raising=False)
    client = _build_test_client(fake=True, db_path=tmp_path / "digest.db")

    response = client.get("/api/v1/sources")

    assert response.status_code == 200
    payload = response.json()
    assert payload["defaults"] == ["juya"]
    assert payload["hidden"] == ["bilibili"]
    assert [item["name"] for item in payload["sources"]] == [
        "juya",
        "huggingface",
        "openrouter",
        "github",
        "zhihu",
    ]
    by_name = {item["name"]: item for item in payload["sources"]}
    _unchecked = {
        "current": None,
        "stale": False,
        "credential_version": "unset",
        "observed_at": None,
        "kind": None,
    }
    assert by_name["juya"] == {
        "name": "juya",
        "default": True,
        "opt_in": False,
        "health": _unchecked,
    }
    assert by_name["github"] == {
        "name": "github",
        "default": False,
        "opt_in": True,
        "health": _unchecked,
    }


def test_api_v1_sources_empty_hidden_env_lists_all_catalog_names(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("AI_NEWS_AGENT_HIDDEN_SOURCES", "")
    client = _build_test_client(fake=True, db_path=tmp_path / "digest.db")
    response = client.get("/api/v1/sources")
    payload = response.json()
    assert payload["hidden"] == []
    assert [item["name"] for item in payload["sources"]] == [
        "juya",
        "huggingface",
        "openrouter",
        "github",
        "zhihu",
        "bilibili",
    ]


def test_api_v1_sources_custom_hidden_list(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("AI_NEWS_AGENT_HIDDEN_SOURCES", "bilibili,zhihu")
    client = _build_test_client(fake=True, db_path=tmp_path / "digest.db")
    response = client.get("/api/v1/sources")
    payload = response.json()
    assert payload["hidden"] == ["zhihu", "bilibili"]
    assert [item["name"] for item in payload["sources"]] == [
        "juya",
        "huggingface",
        "openrouter",
        "github",
    ]


def test_api_v1_allows_loopback_cors_origins_only(tmp_path: Path) -> None:
    client = _build_test_client(fake=True, db_path=tmp_path / "digest.db")

    for origin in ("http://127.0.0.1:5173", "http://localhost:5173"):
        response = client.options(
            "/api/v1/health",
            headers={
                "Origin": origin,
                "Access-Control-Request-Method": "GET",
            },
        )
        assert response.headers.get("access-control-allow-origin") == origin

    blocked = client.options(
        "/api/v1/health",
        headers={
            "Origin": "http://evil.example",
            "Access-Control-Request-Method": "GET",
        },
    )
    assert blocked.headers.get("access-control-allow-origin") is None

    wildcard = client.options(
        "/api/v1/health",
        headers={
            "Origin": "http://127.0.0.1:5173",
            "Access-Control-Request-Method": "GET",
        },
    )
    assert wildcard.headers.get("access-control-allow-origin") != "*"


def test_build_application_fake_skips_live_model_factory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ai_news_agent.services.composition import build_application

    calls: list[str] = []

    def _track_build_chat_model() -> object:
        calls.append("build_chat_model")
        return object()

    monkeypatch.setattr(
        "ai_news_agent.services.composition.build_chat_model",
        _track_build_chat_model,
    )

    application = build_application(fake=True, db_path=tmp_path / "digest.db")

    assert application.fake is True
    assert calls == []
    assert application.chat_service is not None
    assert application.session_service is not None


def test_encode_sse_formats_event_frame() -> None:
    from ai_news_agent.api.sse import encode_sse

    frame = encode_sse("started", {"request_id": "req-1", "user_message_id": 7})

    assert frame == (
        'event: started\ndata: {"request_id":"req-1","user_message_id":7}\n\n'
    )


def test_post_and_get_session(tmp_path: Path) -> None:
    client = _build_test_client(fake=True, db_path=tmp_path / "sessions-crud.db")

    create = client.post("/api/v1/sessions")
    assert create.status_code == 201
    payload = create.json()
    assert payload["id"]
    assert payload["title"] is None
    assert payload["connector_names"] is None
    assert payload["items_per_source"] is None
    assert payload["created_at"]
    assert payload["updated_at"]

    fetched = client.get(f"/api/v1/sessions/{payload['id']}")
    assert fetched.status_code == 200
    assert fetched.json()["id"] == payload["id"]

    missing = client.get("/api/v1/sessions/00000000-0000-0000-0000-000000000000")
    assert missing.status_code == 404


def test_list_sessions_cursor_page(tmp_path: Path) -> None:
    client = _build_test_client(fake=True, db_path=tmp_path / "sessions-page.db")
    ids: list[str] = []
    for idx in range(3):
        response = client.post("/api/v1/sessions")
        ids.append(response.json()["id"])
        client.patch(
            f"/api/v1/sessions/{ids[-1]}",
            json={"title": f"Session {idx}"},
        )

    first = client.get("/api/v1/sessions", params={"limit": 2})
    assert first.status_code == 200
    page = first.json()
    assert "sessions" in page
    assert "next_cursor" in page
    assert len(page["sessions"]) == 2
    assert page["next_cursor"] is not None
    first_ids = {item["id"] for item in page["sessions"]}
    assert len(first_ids) == 2

    second = client.get(
        "/api/v1/sessions",
        params={"limit": 2, "cursor": page["next_cursor"]},
    )
    assert second.status_code == 200
    page2 = second.json()
    assert len(page2["sessions"]) == 1
    assert page2["next_cursor"] is None
    assert page2["sessions"][0]["id"] not in first_ids


def test_patch_session_rename_and_preferences_validation(tmp_path: Path) -> None:
    client = _build_test_client(fake=True, db_path=tmp_path / "sessions-patch.db")
    session_id = client.post("/api/v1/sessions").json()["id"]

    patched = client.patch(
        f"/api/v1/sessions/{session_id}",
        json={
            "title": "Renamed",
            "connector_names": ["github", "juya"],
            "items_per_source": 5,
        },
    )
    assert patched.status_code == 200
    body = patched.json()
    assert body["title"] == "Renamed"
    assert body["connector_names"] == ["github", "juya"]
    assert body["items_per_source"] == 5

    invalid_source = client.patch(
        f"/api/v1/sessions/{session_id}",
        json={"connector_names": ["not-a-source"]},
    )
    assert invalid_source.status_code == 400

    invalid_items = client.patch(
        f"/api/v1/sessions/{session_id}",
        json={"items_per_source": 21},
    )
    assert invalid_items.status_code == 400

    missing = client.patch(
        "/api/v1/sessions/00000000-0000-0000-0000-000000000000",
        json={"title": "Nope"},
    )
    assert missing.status_code == 404


def test_patch_session_partial_preferences_preserve_sibling(tmp_path: Path) -> None:
    client = _build_test_client(fake=True, db_path=tmp_path / "sessions-partial-patch.db")
    session_id = client.post("/api/v1/sessions").json()["id"]

    both = client.patch(
        f"/api/v1/sessions/{session_id}",
        json={"connector_names": ["github", "juya"], "items_per_source": 5},
    )
    assert both.status_code == 200
    assert both.json()["connector_names"] == ["github", "juya"]
    assert both.json()["items_per_source"] == 5

    only_items = client.patch(
        f"/api/v1/sessions/{session_id}",
        json={"items_per_source": 7},
    )
    assert only_items.status_code == 200
    items_body = only_items.json()
    assert items_body["items_per_source"] == 7
    assert items_body["connector_names"] == ["github", "juya"]

    only_names = client.patch(
        f"/api/v1/sessions/{session_id}",
        json={"connector_names": ["zhihu"]},
    )
    assert only_names.status_code == 200
    names_body = only_names.json()
    assert names_body["connector_names"] == ["zhihu"]
    assert names_body["items_per_source"] == 7

    title_only = client.patch(
        f"/api/v1/sessions/{session_id}",
        json={"title": "Renamed only"},
    )
    assert title_only.status_code == 200
    title_body = title_only.json()
    assert title_body["title"] == "Renamed only"
    assert title_body["connector_names"] == ["zhihu"]
    assert title_body["items_per_source"] == 7


def test_delete_session_rules(tmp_path: Path) -> None:
    from ai_news_agent.services.composition import build_application

    db_path = tmp_path / "sessions-delete.db"
    application = build_application(fake=True, db_path=db_path)
    client = _build_test_client(fake=True, db_path=db_path)
    session_id = client.post("/api/v1/sessions").json()["id"]

    application.session_service.begin_request(
        session_id,
        content="busy",
        request_id="active-req",
    )
    busy = client.delete(f"/api/v1/sessions/{session_id}")
    assert busy.status_code == 409
    assert busy.json()["detail"]["code"] == "session_busy"

    application.session_service.complete_request(
        session_id,
        "active-req",
        status="succeeded",
        content="done",
    )
    deleted = client.delete(f"/api/v1/sessions/{session_id}")
    assert deleted.status_code == 204

    missing = client.delete(f"/api/v1/sessions/{session_id}")
    assert missing.status_code == 404


def test_session_responses_include_digest_count_and_active_request_id(
    tmp_path: Path,
) -> None:
    from ai_news_agent.services.composition import build_application

    db_path = tmp_path / "sessions-stats.db"
    application = build_application(fake=True, db_path=db_path)
    client = _build_test_client(fake=True, db_path=db_path)

    created = client.post("/api/v1/sessions")
    assert created.status_code == 201
    created_body = created.json()
    session_id = created_body["id"]
    assert created_body["digest_count"] == 0
    assert created_body["active_request_id"] is None

    application.session_service.begin_request(
        session_id,
        content="first digest",
        request_id="req-stats-1",
    )
    active = client.get(f"/api/v1/sessions/{session_id}").json()
    assert active["digest_count"] == 0
    assert active["active_request_id"] == "req-stats-1"

    run_id = application.digest_store.save_run(
        requested_at=datetime(2026, 5, 17, 12, 0, tzinfo=UTC),
        timeframe="today",
        topics=["ai"],
        connector_names=["github"],
    )
    application.session_service.complete_request(
        session_id,
        "req-stats-1",
        status="succeeded",
        content="digest text",
        run_id=run_id,
    )
    completed = client.get(f"/api/v1/sessions/{session_id}").json()
    assert completed["digest_count"] == 1
    assert completed["active_request_id"] is None

    application.session_service.begin_request(
        session_id,
        content="tell me more",
        request_id="req-stats-2",
    )
    application.session_service.complete_request(
        session_id,
        "req-stats-2",
        status="succeeded",
        content="follow-up text",
    )
    application.session_service.begin_request(
        session_id,
        content="something failing",
        request_id="req-stats-3",
    )
    application.session_service.complete_request(
        session_id,
        "req-stats-3",
        status="failed",
        content="error text",
        error_code="provider_error",
    )
    application.session_service.begin_request(
        session_id,
        content="cancel this",
        request_id="req-stats-4",
    )
    assert application.session_service.cancel_request(session_id, "req-stats-4") is True

    non_digest = client.get(f"/api/v1/sessions/{session_id}").json()
    assert non_digest["digest_count"] == 1
    assert non_digest["active_request_id"] is None

    application.session_service.begin_request(
        session_id,
        content="another digest",
        request_id="req-stats-5",
    )
    listed = client.get("/api/v1/sessions").json()
    entry = next(item for item in listed["sessions"] if item["id"] == session_id)
    assert entry["digest_count"] == 1
    assert entry["active_request_id"] == "req-stats-5"

    application.session_service.interrupt_active_requests()
    interrupted = client.get(f"/api/v1/sessions/{session_id}").json()
    assert interrupted["digest_count"] == 1
    assert interrupted["active_request_id"] is None

    patched = client.patch(
        f"/api/v1/sessions/{session_id}",
        json={"title": "Stats"},
    ).json()
    assert patched["digest_count"] == 1
    assert patched["active_request_id"] is None


def _seed_digest_transcript(tmp_path: Path) -> tuple[object, str, int]:
    from ai_news_agent.models import Digest, DigestEntry, FollowUpAction, SourceKind
    from ai_news_agent.repositories.session_store import SessionStore
    from ai_news_agent.services.composition import build_application
    from ai_news_agent.storage import DigestStore
    from fastapi.testclient import TestClient

    from ai_news_agent.api.app import create_app

    db_path = tmp_path / "messages-digest.db"
    application = build_application(fake=True, db_path=db_path)
    client = TestClient(create_app(application))
    session_id = client.post("/api/v1/sessions").json()["id"]

    store = DigestStore(db_path)
    collected = datetime(2026, 5, 17, 12, 0, tzinfo=UTC)
    run_id = store.save_run(
        requested_at=collected,
        timeframe="today",
        topics=["ai"],
        connector_names=["github"],
        session_id=session_id,
    )
    digest = Digest(
        generated_at=collected,
        entries=[
            DigestEntry(
                source_kind=SourceKind.GITHUB,
                source_id="repo-1",
                title="Repo 1",
                source_name="GitHub",
                source_url="https://example.com/repo-1",
                summary="summary",
                why_it_matters="why",
                background_knowledge="bg",
                follow_up_action=FollowUpAction.READ,
            )
        ],
        topics=["ai"],
        timeframe="today",
    )
    store.save_digest(run_id, digest)

    session_store = SessionStore(db_path)
    session_store.insert_message(session_id, role="user", content="Give me a digest")
    session_store.insert_message(
        session_id,
        role="assistant",
        content="Digest text",
        run_id=run_id,
    )
    return client, session_id, run_id


def test_list_messages_page_includes_digest_view(tmp_path: Path) -> None:
    client, session_id, run_id = _seed_digest_transcript(tmp_path)

    response = client.get(f"/api/v1/sessions/{session_id}/messages")
    assert response.status_code == 200
    page = response.json()
    assert "messages" in page
    assert "next_cursor" in page
    assert len(page["messages"]) >= 1
    sequences = [message["sequence"] for message in page["messages"]]
    assert sequences == sorted(sequences)

    assistant = next(
        message for message in page["messages"] if message["role"] == "assistant"
    )
    assert assistant["run_id"] == run_id
    assert assistant["digest"] is not None
    assert assistant["digest"]["entries"][0]["display_rank"] == 1

    missing = client.get(
        "/api/v1/sessions/00000000-0000-0000-0000-000000000000/messages"
    )
    assert missing.status_code == 404


def test_list_messages_digest_message_exposes_digest_id_and_warnings(
    tmp_path: Path,
) -> None:
    from ai_news_agent.models import ConnectorWarning
    from ai_news_agent.repositories.session_store import SessionStore
    from ai_news_agent.storage import DigestStore

    client, session_id, run_id = _seed_digest_transcript(tmp_path)
    db_path = tmp_path / "messages-digest.db"
    store = DigestStore(db_path)
    store.save_connector_warnings(
        run_id,
        [
            ConnectorWarning(
                connector="github",
                code="rate_limited",
                message="github rate limited",
                detail="retry later",
            )
        ],
    )
    SessionStore(db_path).insert_message(
        session_id,
        role="assistant",
        content="Follow-up answer",
    )

    response = client.get(f"/api/v1/sessions/{session_id}/messages")
    assert response.status_code == 200
    messages = response.json()["messages"]

    assistant = next(
        message
        for message in messages
        if message["role"] == "assistant" and message["digest"] is not None
    )
    assert assistant["digest_id"] == store.get_digest_id_for_run(run_id)
    assert assistant["warnings"] == [
        {
            "connector": "github",
            "code": "rate_limited",
            "message": "github rate limited",
            "detail": "retry later",
        }
    ]

    user = next(message for message in messages if message["role"] == "user")
    assert user["digest_id"] is None
    assert user["warnings"] == []

    non_digest = next(
        message
        for message in messages
        if message["role"] == "assistant" and message["digest"] is None
    )
    assert non_digest["digest_id"] is None
    assert non_digest["warnings"] == []


def test_list_messages_digest_without_warnings_returns_empty_list(tmp_path: Path) -> None:
    client, session_id, _run_id = _seed_digest_transcript(tmp_path)

    response = client.get(f"/api/v1/sessions/{session_id}/messages")
    assert response.status_code == 200
    assistant = next(
        message
        for message in response.json()["messages"]
        if message["role"] == "assistant"
    )

    assert assistant["digest_id"] is not None
    assert assistant["warnings"] == []


def test_list_messages_reports_collection_outcome_per_digest_run(tmp_path: Path) -> None:
    from fastapi.testclient import TestClient

    from ai_news_agent.api.app import create_app
    from ai_news_agent.models import (
        ConnectorWarning,
        Digest,
        DigestEntry,
        FollowUpAction,
        SourceKind,
    )
    from ai_news_agent.repositories.session_store import SessionStore
    from ai_news_agent.services.composition import build_application
    from ai_news_agent.storage import DigestStore

    db_path = tmp_path / "collection-outcomes.db"
    application = build_application(fake=True, db_path=db_path)
    client = TestClient(create_app(application))
    session_id = client.post("/api/v1/sessions").json()["id"]

    store = DigestStore(db_path)
    session_store = SessionStore(db_path)
    collected = datetime(2026, 5, 17, 12, 0, tzinfo=UTC)

    def seed_run(entry_count: int, warning_codes: tuple[str, ...]) -> int:
        run_id = store.save_run(
            requested_at=collected,
            timeframe="today",
            topics=["ai"],
            connector_names=["juya"],
            session_id=session_id,
        )
        store.save_digest(
            run_id,
            Digest(
                generated_at=collected,
                entries=[
                    DigestEntry(
                        source_kind=SourceKind.JUYA,
                        source_id=f"story-{index}",
                        title=f"Story {index}",
                        source_name="Juya",
                        source_url=f"https://example.com/story-{index}",
                        summary="summary",
                        why_it_matters="why",
                        background_knowledge="bg",
                        follow_up_action=FollowUpAction.READ,
                    )
                    for index in range(entry_count)
                ],
                topics=["ai"],
                timeframe="today",
            ),
        )
        store.save_connector_warnings(
            run_id,
            [
                ConnectorWarning(
                    connector="juya", code=code, message=f"{code} happened"
                )
                for code in warning_codes
            ],
        )
        session_store.insert_message(
            session_id, role="user", content="Give me a digest"
        )
        session_store.insert_message(
            session_id, role="assistant", content="Digest text", run_id=run_id
        )
        return run_id

    results_run = seed_run(2, ())
    no_eligible_run = seed_run(0, ("juya_no_topic_matches",))
    failed_run = seed_run(0, ("juya_rss_unavailable",))
    partial_run = seed_run(1, ("juya_rss_unavailable",))
    session_store.insert_message(
        session_id, role="assistant", content="Plain answer without a digest"
    )

    response = client.get(f"/api/v1/sessions/{session_id}/messages")
    assert response.status_code == 200
    messages = response.json()["messages"]

    outcomes = {message["run_id"]: message["collection_outcome"] for message in messages}
    assert outcomes[results_run] == "results"
    assert outcomes[no_eligible_run] == "no_eligible"
    assert outcomes[failed_run] == "failed"
    assert outcomes[partial_run] == "partial"

    plain = next(
        message
        for message in messages
        if message["role"] == "assistant" and message["run_id"] is None
    )
    assert plain["collection_outcome"] is None
    user = next(message for message in messages if message["role"] == "user")
    assert user["collection_outcome"] is None


def test_post_message_progress_structured_fields_on_sse(tmp_path: Path) -> None:
    client = _build_test_client(fake=True, db_path=tmp_path / "sse-progress-structured.db")
    session_id = client.post("/api/v1/sessions").json()["id"]

    with client.stream(
        "POST",
        f"/api/v1/sessions/{session_id}/messages",
        json={
            "content": "Give me today's AI digest",
            "client_request_id": "req-progress-structured",
        },
    ) as response:
        assert response.status_code == 200
        body = response.read().decode()

    progress_payloads = [
        payload for name, payload in _parse_sse_events(body) if name == "progress"
    ]
    assert progress_payloads

    calling = next(
        payload
        for payload in progress_payloads
        if payload["stage"].startswith("Calling ")
    )
    assert calling["source"] is not None
    assert calling["status"] == "running"
    assert calling["count"] is None

    done = next(
        payload
        for payload in progress_payloads
        if payload["stage"].startswith("Done ")
    )
    assert done["source"] is not None
    assert done["status"] == "done"
    assert isinstance(done["count"], int)

    parsing = next(
        payload for payload in progress_payloads if payload["stage"] == "Parsing request…"
    )
    assert parsing["source"] is None
    assert parsing["status"] is None
    assert parsing["count"] is None


def test_post_message_streams_sse_and_persists_transcript(tmp_path: Path) -> None:
    client = _build_test_client(fake=True, db_path=tmp_path / "sse-happy.db")
    session_id = client.post("/api/v1/sessions").json()["id"]

    with client.stream(
        "POST",
        f"/api/v1/sessions/{session_id}/messages",
        json={
            "content": "Give me today's AI digest",
            "client_request_id": "req-digest-1",
        },
    ) as response:
        assert response.status_code == 200
        assert "text/event-stream" in response.headers["content-type"]
        body = response.read().decode()

    events = _parse_sse_events(body)
    event_names = [name for name, _ in events]
    assert "started" in event_names
    assert "progress" in event_names or "delta" in event_names
    assert "digest" in event_names
    assert "done" in event_names

    started = next(payload for name, payload in events if name == "started")
    assert started["request_id"] == "req-digest-1"

    transcript = client.get(f"/api/v1/sessions/{session_id}/messages").json()
    roles = [message["role"] for message in transcript["messages"]]
    assert roles.count("user") == 1
    assert roles.count("assistant") == 1


def test_post_message_digest_sse_event_includes_digest_id(tmp_path: Path) -> None:
    client = _build_test_client(fake=True, db_path=tmp_path / "sse-digest-id.db")
    session_id = client.post("/api/v1/sessions").json()["id"]

    with client.stream(
        "POST",
        f"/api/v1/sessions/{session_id}/messages",
        json={
            "content": "Give me today's AI digest",
            "client_request_id": "req-digest-id",
        },
    ) as response:
        assert response.status_code == 200
        body = response.read().decode()

    digest_payload = next(
        payload for name, payload in _parse_sse_events(body) if name == "digest"
    )
    transcript = client.get(f"/api/v1/sessions/{session_id}/messages").json()
    assistant = next(
        message
        for message in transcript["messages"]
        if message["role"] == "assistant"
    )

    assert isinstance(digest_payload["digest_id"], int)
    assert digest_payload["digest_id"] == assistant["digest_id"]
    assert digest_payload["warnings"] == assistant["warnings"]


def test_session_digest_links_run_and_request_to_session(tmp_path: Path) -> None:
    import sqlite3

    from ai_news_agent.storage import DigestStore

    db_path = tmp_path / "sse-session-link.db"
    client = _build_test_client(fake=True, db_path=db_path)
    store = DigestStore(db_path)
    shared_run_id = store.save_run(
        requested_at=datetime(2026, 5, 17, 12, 0, tzinfo=UTC),
        timeframe="today",
        topics=["ai"],
        connector_names=["github"],
    )

    session_id = client.post("/api/v1/sessions").json()["id"]
    with client.stream(
        "POST",
        f"/api/v1/sessions/{session_id}/messages",
        json={
            "content": "Give me today's AI digest",
            "client_request_id": "req-linked-1",
        },
    ) as response:
        assert response.status_code == 200
        response.read()

    with sqlite3.connect(db_path) as conn:
        conn.row_factory = sqlite3.Row
        run_row = conn.execute(
            "SELECT id, session_id FROM runs WHERE id != ? ORDER BY id DESC LIMIT 1",
            (shared_run_id,),
        ).fetchone()
        request_row = conn.execute(
            "SELECT run_id, status FROM session_requests WHERE id = ?",
            ("req-linked-1",),
        ).fetchone()

    assert run_row is not None
    assert run_row["session_id"] == session_id
    assert request_row is not None
    assert request_row["run_id"] == run_row["id"]
    assert request_row["status"] == "succeeded"

    shared_ctx = store.get_latest_followup_context()
    assert shared_ctx.run_id == shared_run_id

    session_ctx = store.get_followup_context_for_session(session_id)
    assert session_ctx.run_id == run_row["id"]
    assert session_ctx.digest is not None


def test_post_message_status_mapping(tmp_path: Path) -> None:
    from ai_news_agent.services.composition import build_application

    db_path = tmp_path / "sse-status.db"
    application = build_application(fake=True, db_path=db_path)
    client = _build_test_client(fake=True, db_path=db_path)
    session_id = client.post("/api/v1/sessions").json()["id"]

    unknown = client.post(
        "/api/v1/sessions/00000000-0000-0000-0000-000000000000/messages",
        json={"content": "hello"},
    )
    assert unknown.status_code == 404

    blank = client.post(
        f"/api/v1/sessions/{session_id}/messages",
        json={"content": "   "},
    )
    assert blank.status_code == 400

    application.session_service.begin_request(
        session_id,
        content="first",
        request_id="active-one",
    )
    busy = client.post(
        f"/api/v1/sessions/{session_id}/messages",
        json={"content": "second", "client_request_id": "active-two"},
    )
    assert busy.status_code == 409
    assert busy.json()["detail"]["code"] == "session_busy"

    duplicate = client.post(
        f"/api/v1/sessions/{session_id}/messages",
        json={"content": "retry", "client_request_id": "active-one"},
    )
    assert duplicate.status_code == 409
    assert duplicate.json()["detail"]["code"] == "request_in_progress"


def test_post_message_request_conflict_when_client_request_id_reused_with_different_body(
    tmp_path: Path,
) -> None:
    client, session_id, digest_id = _seed_session_owned_digest(tmp_path)

    payload = {
        "content": "follow up on item 1",
        "client_request_id": "req-conflict",
        "followup_target": {"digest_id": digest_id, "display_rank": 1},
        "followup_action": "deep_dive",
    }
    with client.stream(
        "POST",
        f"/api/v1/sessions/{session_id}/messages",
        json=payload,
    ) as first:
        assert first.status_code == 200
        first.read()

    before = client.get(f"/api/v1/sessions/{session_id}/messages").json()
    message_count_before = len(before["messages"])

    conflict = client.post(
        f"/api/v1/sessions/{session_id}/messages",
        json={
            **payload,
            "content": "different submission",
        },
    )
    assert conflict.status_code == 409
    assert conflict.json()["detail"] == {"code": "request_conflict"}

    after = client.get(f"/api/v1/sessions/{session_id}/messages").json()
    assert len(after["messages"]) == message_count_before


def test_post_message_terminal_request_id_replays_without_new_messages(
    tmp_path: Path,
) -> None:
    client = _build_test_client(fake=True, db_path=tmp_path / "sse-replay.db")
    session_id = client.post("/api/v1/sessions").json()["id"]

    with client.stream(
        "POST",
        f"/api/v1/sessions/{session_id}/messages",
        json={"content": "list sources", "client_request_id": "req-replay"},
    ) as first:
        assert first.status_code == 200
        first.read()

    before = client.get(f"/api/v1/sessions/{session_id}/messages").json()
    assert len(before["messages"]) == 2

    with client.stream(
        "POST",
        f"/api/v1/sessions/{session_id}/messages",
        json={"content": "list sources", "client_request_id": "req-replay"},
    ) as replay:
        assert replay.status_code == 200
        body = replay.read().decode()

    events = _parse_sse_events(body)
    assert any(name == "started" for name, _ in events)
    assert any(name == "done" for name, _ in events)

    after = client.get(f"/api/v1/sessions/{session_id}/messages").json()
    assert len(after["messages"]) == 2


def test_post_message_terminal_digest_replay_emits_digest_sse_event(
    tmp_path: Path,
) -> None:
    client = _build_test_client(fake=True, db_path=tmp_path / "sse-digest-replay.db")
    session_id = client.post("/api/v1/sessions").json()["id"]

    with client.stream(
        "POST",
        f"/api/v1/sessions/{session_id}/messages",
        json={
            "content": "Give me today's AI digest",
            "client_request_id": "req-digest-replay",
        },
    ) as first:
        assert first.status_code == 200
        first_body = first.read().decode()
    first_events = _parse_sse_events(first_body)
    assert "digest" in [name for name, _ in first_events]

    with client.stream(
        "POST",
        f"/api/v1/sessions/{session_id}/messages",
        json={
            "content": "Give me today's AI digest",
            "client_request_id": "req-digest-replay",
        },
    ) as replay:
        assert replay.status_code == 200
        replay_body = replay.read().decode()

    replay_events = _parse_sse_events(replay_body)
    event_names = [name for name, _ in replay_events]
    assert "started" in event_names
    assert "delta" in event_names
    assert "digest" in event_names
    assert "done" in event_names
    digest_payload = next(payload for name, payload in replay_events if name == "digest")
    assert "run_id" in digest_payload
    assert "digest" in digest_payload
    assert "markdown" in digest_payload
    assert isinstance(digest_payload["digest_id"], int)


def test_shielded_sse_pump_persists_after_consumer_disconnect(tmp_path: Path) -> None:
    from ai_news_agent.api.routers.sessions import shielded_event_stream
    from ai_news_agent.services.chat import StartedEvent
    from ai_news_agent.services.composition import build_application

    db_path = tmp_path / "sse-pump.db"
    application = build_application(fake=True, db_path=db_path)
    session_id = application.session_service.create_session().id

    async def _consume_partially() -> None:
        stream = application.chat_service.stream_events(
            "list sources",
            session_id=session_id,
            request_id="pump-req",
            chunk_size=1000,
            chunk_delay_s=0,
        )
        shielded = shielded_event_stream(stream)
        event = await anext(shielded)
        assert isinstance(event, StartedEvent)
        await shielded.aclose()

    asyncio.run(_consume_partially())

    # Allow detached pump from partial consume to finish
    for _ in range(50):
        messages = application.session_service.list_messages(session_id)
        if any(message.role == "assistant" for message in messages):
            break
        asyncio.run(asyncio.sleep(0.05))
    else:
        pytest.fail("assistant message was not persisted after consumer disconnect")

    assistant = next(
        message
        for message in application.session_service.list_messages(session_id)
        if message.role == "assistant"
    )
    assert assistant.content


def test_get_request_status_returns_durable_fields(tmp_path: Path) -> None:
    from ai_news_agent.services.composition import build_application

    db_path = tmp_path / "request-status.db"
    application = build_application(fake=True, db_path=db_path)
    client = _build_test_client(fake=True, db_path=db_path)
    session_id = client.post("/api/v1/sessions").json()["id"]

    application.session_service.begin_request(
        session_id,
        content="Give me a digest",
        request_id="req-active",
    )
    active = client.get(f"/api/v1/sessions/{session_id}/requests/req-active")
    assert active.status_code == 200
    active_body = active.json()
    assert active_body["id"] == "req-active"
    assert active_body["session_id"] == session_id
    assert active_body["status"] == "active"
    assert active_body["user_message_id"] == 1
    assert active_body["assistant_message_id"] is None
    assert active_body["run_id"] is None

    application.session_service.complete_request(
        session_id,
        "req-active",
        status="succeeded",
        content="Done",
        run_id=None,
    )
    terminal = client.get(f"/api/v1/sessions/{session_id}/requests/req-active")
    assert terminal.status_code == 200
    terminal_body = terminal.json()
    assert terminal_body["status"] == "succeeded"
    assert terminal_body["assistant_message_id"] == 2

    missing_session = client.get(
        "/api/v1/sessions/00000000-0000-0000-0000-000000000000/requests/req-active"
    )
    assert missing_session.status_code == 404

    missing_request = client.get(
        f"/api/v1/sessions/{session_id}/requests/missing-req"
    )
    assert missing_request.status_code == 404


def test_post_cancel_request_status_codes(tmp_path: Path) -> None:
    from datetime import UTC, datetime

    from ai_news_agent.repositories.session_store import SessionStore
    from ai_news_agent.services.composition import build_application

    db_path = tmp_path / "request-cancel.db"
    application = build_application(fake=True, db_path=db_path)
    client = _build_test_client(fake=True, db_path=db_path)
    session_id = client.post("/api/v1/sessions").json()["id"]

    application.session_service.begin_request(
        session_id,
        content="Please cancel me",
        request_id="req-cancel",
    )
    accepted = client.post(
        f"/api/v1/sessions/{session_id}/requests/req-cancel/cancel"
    )
    assert accepted.status_code == 202
    assert accepted.content == b""

    status = client.get(f"/api/v1/sessions/{session_id}/requests/req-cancel")
    assert status.json()["status"] == "cancelled"

    application.session_service.begin_request(
        session_id,
        content="Post persistence",
        request_id="req-active-run",
    )
    collected = datetime(2026, 5, 7, 10, 0, 0, tzinfo=UTC)
    run_id = application.digest_store.save_run(
        requested_at=collected,
        timeframe="today",
        topics=["RAG"],
        connector_names=["github"],
    )
    SessionStore(db_path).update_request_run_id(
        session_id,
        "req-active-run",
        run_id,
    )
    post_persistence = client.post(
        f"/api/v1/sessions/{session_id}/requests/req-active-run/cancel"
    )
    assert post_persistence.status_code == 204

    application.session_service.complete_request(
        session_id,
        "req-active-run",
        status="succeeded",
        content="Done",
        run_id=run_id,
    )
    terminal = client.post(
        f"/api/v1/sessions/{session_id}/requests/req-active-run/cancel"
    )
    assert terminal.status_code == 204

    unknown_request = client.post(
        f"/api/v1/sessions/{session_id}/requests/missing/cancel"
    )
    assert unknown_request.status_code == 204

    missing_session = client.post(
        "/api/v1/sessions/00000000-0000-0000-0000-000000000000/requests/req-cancel/cancel"
    )
    assert missing_session.status_code == 404


def test_get_session_search_returns_ranked_hits(tmp_path: Path) -> None:
    client = _build_test_client(fake=True, db_path=tmp_path / "session-search.db")

    title_session = client.post("/api/v1/sessions").json()["id"]
    client.patch(
        f"/api/v1/sessions/{title_session}",
        json={"title": "Weekly digest planning"},
    )
    user_session = client.post("/api/v1/sessions").json()["id"]
    client.patch(
        f"/api/v1/sessions/{user_session}",
        json={"title": "Other notes"},
    )
    with client.stream(
        "POST",
        f"/api/v1/sessions/{user_session}/messages",
        json={"content": "Weekly digest please", "client_request_id": "search-user"},
    ) as response:
        response.read()

    response = client.get("/api/v1/sessions/search", params={"q": "Weekly digest"})
    assert response.status_code == 200
    payload = response.json()
    assert "hits" in payload
    assert "next_cursor" in payload
    assert len(payload["hits"]) == 2
    by_session = {hit["session_id"]: hit for hit in payload["hits"]}
    assert by_session[title_session]["match_kind"] == "title"
    assert by_session[title_session]["message_id"] is None
    assert "Weekly digest" in by_session[title_session]["excerpt"]
    assert by_session[user_session]["match_kind"] == "user"
    assert by_session[user_session]["message_id"] is not None

    blank = client.get("/api/v1/sessions/search", params={"q": "   "})
    assert blank.status_code == 200
    assert blank.json() == {"hits": [], "next_cursor": None}


def test_get_session_search_cursor_pagination_and_invalid_cursor(
    tmp_path: Path,
) -> None:
    client = _build_test_client(fake=True, db_path=tmp_path / "session-search-page.db")

    for idx in range(3):
        session_id = client.post("/api/v1/sessions").json()["id"]
        client.patch(
            f"/api/v1/sessions/{session_id}",
            json={"title": f"Weekly digest note {idx}"},
        )

    first = client.get(
        "/api/v1/sessions/search",
        params={"q": "Weekly digest", "limit": 2},
    )
    assert first.status_code == 200
    page = first.json()
    assert len(page["hits"]) == 2
    assert page["next_cursor"] is not None
    first_ids = {hit["session_id"] for hit in page["hits"]}

    second = client.get(
        "/api/v1/sessions/search",
        params={
            "q": "Weekly digest",
            "limit": 2,
            "cursor": page["next_cursor"],
        },
    )
    assert second.status_code == 200
    page2 = second.json()
    assert len(page2["hits"]) == 1
    assert page2["next_cursor"] is None
    assert page2["hits"][0]["session_id"] not in first_ids

    invalid = client.get(
        "/api/v1/sessions/search",
        params={"q": "Weekly digest", "cursor": "not-a-cursor"},
    )
    assert invalid.status_code == 400


def test_build_application_live_uses_model_factory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ai_news_agent.services.composition import build_application

    calls: list[str] = []

    def _track_build_chat_model(**_kwargs: object) -> object:
        calls.append("build_chat_model")
        return object()

    def _track_build_tool_chat_model(**_kwargs: object) -> object:
        calls.append("build_tool_chat_model")
        return object()

    monkeypatch.setattr(
        "ai_news_agent.services.composition.build_chat_model",
        _track_build_chat_model,
    )
    monkeypatch.setattr(
        "ai_news_agent.services.composition.build_tool_chat_model",
        _track_build_tool_chat_model,
    )
    monkeypatch.setattr(
        "ai_news_agent.services.composition.build_connector_factory",
        lambda **kw: object(),
    )
    monkeypatch.setattr(
        "ai_news_agent.services.composition.build_interface_tool_router",
        lambda **kwargs: object(),
    )
    monkeypatch.setattr("ai_news_agent.services.composition.load_local_env", lambda **_: None)
    monkeypatch.setattr(
        "ai_news_agent.services.composition.configure_bilibili_network_from_env",
        lambda _: None,
    )

    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-key")
    application = build_application(fake=False, db_path=tmp_path / "digest.db")

    assert application.fake is False
    assert application.chat_service is not None
    application.chat_service._chat_model._holder.get()
    assert "build_chat_model" in calls
    assert "build_tool_chat_model" in calls
    assert application.chat_service._huggingface_connector_factory is not None


def test_build_application_fake_has_no_huggingface_connector_factory(
    tmp_path: Path,
) -> None:
    from ai_news_agent.services.composition import build_application

    application = build_application(fake=True, db_path=tmp_path / "digest.db")
    assert application.chat_service._huggingface_connector_factory is None


def test_natural_digest_report_exposes_its_resolved_request(tmp_path: Path) -> None:
    client = _build_test_client(fake=True, db_path=tmp_path / "resolved-request.db")
    session_id = client.post("/api/v1/sessions").json()["id"]

    with client.stream(
        "POST",
        f"/api/v1/sessions/{session_id}/messages",
        json={"content": "Trending agent tooling on GitHub, 5 per source"},
    ) as response:
        assert response.status_code == 200
        body = response.read().decode()

    events = _parse_sse_events(body)
    started = next(payload for name, payload in events if name == "started")
    assert started["intent"] == "digest"
    assert started["request"]["sources"] == ["github"]
    assert started["request"]["per_source"] == 5

    transcript = client.get(f"/api/v1/sessions/{session_id}/messages").json()
    user = next(m for m in transcript["messages"] if m["role"] == "user")
    assert user["request"]["sources"] == ["github"]
    assert user["request"]["per_source"] == 5


def test_saved_profile_count_resolves_not_session_items_per_source(
    tmp_path: Path,
) -> None:
    client = _build_test_client(fake=True, db_path=tmp_path / "session-default-count.db")
    session_id = client.post("/api/v1/sessions").json()["id"]
    patched = client.patch(
        f"/api/v1/sessions/{session_id}",
        json={"items_per_source": 20},
    )
    assert patched.status_code == 200

    with client.stream(
        "POST",
        f"/api/v1/sessions/{session_id}/messages",
        json={"content": "Trending agent tooling on GitHub"},
    ) as response:
        assert response.status_code == 200
        body = response.read().decode()

    events = _parse_sse_events(body)
    started = next(payload for name, payload in events if name == "started")
    assert started["intent"] == "digest"
    assert started["request"]["per_source"] == 5
    assert started["request"]["counts"] == {"github": "5"}

    transcript = client.get(f"/api/v1/sessions/{session_id}/messages").json()
    user = next(m for m in transcript["messages"] if m["role"] == "user")
    assert user["request"]["per_source"] == 5
    assert user["request"]["counts"]["github"].endswith("5")


def test_clarification_report_carries_no_source_chips(tmp_path: Path) -> None:
    client = _build_test_client(fake=True, db_path=tmp_path / "clarify-chips.db")
    session_id = client.post("/api/v1/sessions").json()["id"]

    with client.stream(
        "POST",
        f"/api/v1/sessions/{session_id}/messages",
        json={"content": "Tell me about Qwen"},
    ) as response:
        body = response.read().decode()

    started = next(
        payload for name, payload in _parse_sse_events(body) if name == "started"
    )
    assert started["intent"] == "general"
    assert started["request"] is None

    transcript = client.get(f"/api/v1/sessions/{session_id}/messages").json()
    user = next(m for m in transcript["messages"] if m["role"] == "user")
    assert user["request"] is None


def test_clarification_reply_after_reload_completes_the_original_request(
    tmp_path: Path,
) -> None:
    client = _build_test_client(fake=True, db_path=tmp_path / "clarify-resume.db")
    session_id = client.post("/api/v1/sessions").json()["id"]
    patched = client.patch(
        f"/api/v1/sessions/{session_id}",
        json={"connector_names": ["github"]},
    )
    assert patched.status_code == 200

    with client.stream(
        "POST",
        f"/api/v1/sessions/{session_id}/messages",
        json={"content": "What about agents"},
    ) as response:
        first_body = response.read().decode()
    assert any(name == "delta" for name, _ in _parse_sse_events(first_body))
    assert "agents" in first_body

    with client.stream(
        "POST",
        f"/api/v1/sessions/{session_id}/messages",
        json={"content": "Recent updates"},
    ) as response:
        second_body = response.read().decode()

    started = next(
        payload
        for name, payload in _parse_sse_events(second_body)
        if name == "started"
    )
    assert started["intent"] == "digest"
    assert started["request"]["sources"] == ["github"]
    assert started["request"]["topics"] == ["agents"]

    transcript = client.get(f"/api/v1/sessions/{session_id}/messages").json()
    user_messages = [m for m in transcript["messages"] if m["role"] == "user"]
    assert user_messages[0]["request"] is None
    assert user_messages[1]["request"]["topics"] == ["agents"]


def test_post_juya_confirmation_cancel_cancels_active_request(tmp_path: Path) -> None:
    from ai_news_agent.services.composition import build_application

    db_path = tmp_path / "juya-cancel-api.db"
    application = build_application(fake=True, db_path=db_path)
    client = _build_test_client(fake=True, db_path=db_path)
    session_id = client.post("/api/v1/sessions").json()["id"]

    application.session_service.begin_request(
        session_id,
        content="Digest juya all",
        request_id="req-juya-cancel",
    )
    application.session_service.set_request_interpretation(
        session_id,
        "req-juya-cancel",
        {
            "juya_confirmation": {
                "story_count": 25,
                "issue": "2026-06-16",
                "issue_number": "juya-rss-1",
            },
        },
    )

    response = client.post(
        f"/api/v1/sessions/{session_id}/requests/req-juya-cancel/juya-confirmation",
        json={"action": "cancel"},
    )
    assert response.status_code == 202

    status = client.get(f"/api/v1/sessions/{session_id}/requests/req-juya-cancel")
    assert status.json()["status"] == "cancelled"


def test_research_reply_carries_structured_view_on_an_older_page(tmp_path: Path) -> None:
    from datetime import UTC, datetime
    from ai_news_agent.repositories.digest_store import ResearchRecord
    from ai_news_agent.research_evidence import ResearchObservation, ResearchPassage
    from ai_news_agent.research_loop import ResearchAnswer, ResearchFinding
    from ai_news_agent.tools.schemas import ToolObservationStatus

    client, session_id, digest_id = _seed_session_owned_digest(tmp_path)
    service = client.app.state.application.session_service
    created = service.begin_request(
        session_id,
        content="Research this entry",
        request_id="req-view",
        research_target={"digest_id": digest_id, "display_rank": 1},
    )
    service.set_request_interpretation(
        session_id,
        created.id,
        {
            "intent": "research",
            "research": {
                "target": {"digest_id": digest_id, "display_rank": 1},
                "question": "Research this entry",
                "subject": None,
                "continuation_of": None,
            },
        },
    )
    page = ResearchObservation(
        status=ToolObservationStatus.OK, summary="Read.",
        requested_url="https://huggingface.co/acme/widget",
        final_url="https://huggingface.co/acme/widget", evidence_id="ev2-api",
        retrieval_outcome="retrieved", extraction_completeness="complete",
        retrieved_at=datetime(2026, 12, 1, 8, 0, tzinfo=UTC), fresh=True,
        passages=[ResearchPassage(passage_id="ev2-api:p1", text="Needs 16 GB.")],
    )
    service.complete_request(
        session_id,
        created.id,
        status="succeeded",
        content="Structured research answer.",
        research_record=ResearchRecord(
            session_id=session_id, request_id="req-view", question="Research this entry",
            digest_id=digest_id, display_rank=1, evidence=[page],
            stop_reason="model_stop", continuation_available=False,
            answer=ResearchAnswer(summary="Needs 16 GB.", findings=[
                ResearchFinding(kind="documented", claim="Needs 16 GB.",
                                passage_ids=["ev2-api:p1"]),
            ]),
        ),
    )
    for index in range(3):
        filler = service.begin_request(
            session_id, content=f"Later question {index}", request_id=f"view-later-{index}"
        )
        service.complete_request(
            session_id, filler.id, status="succeeded", content=f"Later answer {index}"
        )

    newest = client.get(f"/api/v1/sessions/{session_id}/messages?limit=2").json()
    older = client.get(
        f"/api/v1/sessions/{session_id}/messages?limit=20&cursor={newest['next_cursor']}"
    ).json()
    reply = next(
        message for message in older["messages"]
        if message["content"] == "Structured research answer."
    )

    view = reply["research_view"]
    assert view["kind"] == "research"
    assert view["summary"] == "Needs 16 GB."
    assert view["documented"][0]["citations"] == [{"source_number": 1, "passage_id": "ev2-api:p1"}]
    assert view["sources"][0]["url"] == "https://huggingface.co/acme/widget"
    assert view["sources"][0]["passages"] == [{"passage_id": "ev2-api:p1", "text": "Needs 16 GB."}]
    assert reply["content"] == "Structured research answer."
    for message in older["messages"]:
        if message["id"] != reply["id"]:
            assert message["research_view"] is None


def test_research_reload_hides_saved_ids_only_in_visible_content(tmp_path: Path) -> None:
    from datetime import UTC, datetime
    from ai_news_agent.repositories.digest_store import ResearchRecord
    from ai_news_agent.research_evidence import ResearchObservation, ResearchPassage
    from ai_news_agent.research_loop import ResearchAnswer, ResearchFinding
    from ai_news_agent.tools.schemas import ToolObservationStatus

    saved_id = "saved-98516753014dac23"
    client, session_id, digest_id = _seed_session_owned_digest(tmp_path)
    service = client.app.state.application.session_service
    created = service.begin_request(
        session_id,
        content="Research this entry",
        request_id="req-legacy-id-view",
        research_target={"digest_id": digest_id, "display_rank": 1},
    )
    service.set_request_interpretation(
        session_id,
        created.id,
        {
            "intent": "research",
            "research": {
                "target": {"digest_id": digest_id, "display_rank": 1},
                "question": "Research this entry",
                "subject": None,
                "continuation_of": None,
            },
        },
    )
    page = ResearchObservation(
        status=ToolObservationStatus.OK,
        summary="Saved excerpt.",
        requested_url="https://huggingface.co/acme/widget",
        evidence_id=saved_id,
        retrieval_outcome="retrieved",
        extraction_completeness="truncated",
        fresh=False,
        snapshot_at=datetime(2026, 12, 1, 8, 0, tzinfo=UTC),
        passages=[ResearchPassage(passage_id=f"{saved_id}:p1", text="Needs 16 GB.")],
    )
    service.complete_request(
        session_id,
        created.id,
        status="succeeded",
        content=f"According to {saved_id}:p1, it needs 16 GB.",
        research_record=ResearchRecord(
            session_id=session_id,
            request_id="req-legacy-id-view",
            question="Research this entry",
            digest_id=digest_id,
            display_rank=1,
            evidence=[page],
            stop_reason="model_stop",
            continuation_available=False,
            limitations=[f"Only {saved_id} was available."],
            answer=ResearchAnswer(
                summary=f"Needs 16 GB ({saved_id}:p1).",
                findings=[
                    ResearchFinding(
                        kind="documented",
                        claim="Needs 16 GB.",
                        passage_ids=[f"{saved_id}:p1"],
                    )
                ],
                qualifications=[f"{saved_id} is saved evidence."],
            ),
        ),
    )

    messages = client.get(f"/api/v1/sessions/{session_id}/messages?limit=20").json()["messages"]
    reply = next(message for message in messages if message["research_view"] is not None)

    assert saved_id not in reply["content"]
    assert "saved digest excerpt" in reply["content"]
    view = reply["research_view"]
    assert saved_id not in view["summary"]
    assert saved_id not in view["qualifications"][0]
    assert saved_id not in view["limitations"][0]
    assert view["documented"][0]["citations"] == [
        {"source_number": 1, "passage_id": f"{saved_id}:p1"}
    ]
    assert view["sources"][0]["passages"] == [
        {"passage_id": f"{saved_id}:p1", "text": "Needs 16 GB."}
    ]


def test_saved_evidence_reply_reloads_as_a_saved_view(tmp_path: Path) -> None:
    from datetime import UTC, datetime
    from ai_news_agent.repositories.digest_store import ResearchRecord
    from ai_news_agent.research_evidence import ResearchObservation, ResearchPassage
    from ai_news_agent.research_loop import ResearchAnswer, ResearchFinding
    from ai_news_agent.services.research_view import SavedReply
    from ai_news_agent.tools.schemas import ToolObservationStatus

    client, session_id, digest_id = _seed_session_owned_digest(tmp_path)
    service = client.app.state.application.session_service
    original = service.begin_request(
        session_id, content="Research this entry", request_id="req-orig",
        research_target={"digest_id": digest_id, "display_rank": 1},
    )
    service.set_request_interpretation(session_id, original.id, {
        "intent": "research",
        "research": {
            "target": {"digest_id": digest_id, "display_rank": 1},
            "question": "Research this entry",
            "subject": None,
            "continuation_of": None,
        },
    })
    page = ResearchObservation(
        status=ToolObservationStatus.OK, summary="Read.",
        requested_url="https://huggingface.co/acme/widget",
        final_url="https://huggingface.co/acme/widget", evidence_id="ev2-orig",
        retrieval_outcome="retrieved", extraction_completeness="complete",
        retrieved_at=datetime(2026, 12, 1, 8, 0, tzinfo=UTC), fresh=True,
        passages=[ResearchPassage(passage_id="ev2-orig:p1", text="Needs 16 GB.")],
    )
    service.complete_request(
        session_id, original.id, status="succeeded", content="Original research answer.",
        research_record=ResearchRecord(
            session_id=session_id, request_id="req-orig", question="Research this entry",
            digest_id=digest_id, display_rank=1, evidence=[page],
            stop_reason="retrieval_limit", continuation_available=True,
            answer=ResearchAnswer(summary="Original answer.", findings=[
                ResearchFinding(kind="documented", claim="Needs 16 GB.",
                                passage_ids=["ev2-orig:p1"]),
            ]),
        ),
    )
    follow = service.begin_request(
        session_id, content='Research record "req-orig": Is 8 GB enough?', request_id="req-follow",
    )
    reply = SavedReply(
        record_request_id="req-orig",
        answer=ResearchAnswer(summary="Saved follow-up answer.", findings=[
            ResearchFinding(kind="documented", claim="Needs 16 GB.",
                            passage_ids=["ev2-orig:p1"]),
        ]),
        stop_reason="model_stop",
    )
    service.set_request_interpretation(session_id, follow.id, {
        "intent": "research_followup",
        "research_followup": {"record_request_id": "req-orig"},
        "saved_reply": reply.model_dump(mode="json"),
    })
    service.complete_request(
        session_id, follow.id, status="succeeded", content="Saved follow-up text.",
    )

    messages = client.get(f"/api/v1/sessions/{session_id}/messages").json()["messages"]
    saved = next(m for m in messages if m["content"] == "Saved follow-up text.")

    view = saved["research_view"]
    assert view["kind"] == "saved"
    assert view["record_request_id"] == "req-orig"
    assert view["summary"] == "Saved follow-up answer."
    assert view["continuation_available"] is False
    assert [s["reused"] for s in view["sources"]] == [True]
    assert view["sources"][0]["passages"] == [{"passage_id": "ev2-orig:p1", "text": "Needs 16 GB."}]


def test_corrupt_stored_saved_reply_leaves_the_page_loadable(tmp_path: Path) -> None:
    client, session_id, _digest_id = _seed_session_owned_digest(tmp_path)
    service = client.app.state.application.session_service
    follow = service.begin_request(
        session_id, content='Research record "req-gone": What now?', request_id="req-broken",
    )
    service.set_request_interpretation(session_id, follow.id, {
        "intent": "research_followup",
        "saved_reply": {"record_request_id": "req-gone", "stop_reason": 7, "unexpected": True},
    })
    service.complete_request(
        session_id, follow.id, status="succeeded", content="Broken follow-up text.",
    )

    response = client.get(f"/api/v1/sessions/{session_id}/messages")

    assert response.status_code == 200
    reply = next(
        m for m in response.json()["messages"] if m["content"] == "Broken follow-up text."
    )
    assert reply["research_view"] is None


def _record_research_request(
    client: object,
    session_id: str,
    digest_id: int,
    *,
    request_id: str = "req-identity",
    content: str = "Research this entry",
    continuation_of: str | None = None,
) -> object:
    service = client.app.state.application.session_service
    created = service.begin_request(
        session_id,
        content=content,
        request_id=request_id,
        research_target={"digest_id": digest_id, "display_rank": 1},
    )
    service.set_request_interpretation(
        session_id,
        created.id,
        {
            "intent": "research",
            "research": {
                "target": {"digest_id": digest_id, "display_rank": 1},
                "question": content,
                "subject": None,
                "continuation_of": continuation_of,
            },
        },
    )
    service.complete_request(
        session_id, created.id, status="succeeded", content=f"Answer to {content}"
    )
    return created


def test_research_request_projects_on_its_user_and_assistant_messages(
    tmp_path: Path,
) -> None:
    client, session_id, digest_id = _seed_session_owned_digest(tmp_path)
    created = _record_research_request(client, session_id, digest_id)

    messages = client.get(f"/api/v1/sessions/{session_id}/messages").json()["messages"]
    user = next(m for m in messages if m["content"] == "Research this entry")
    reply = next(
        m for m in messages if m["content"] == "Answer to Research this entry"
    )

    for message in (user, reply):
        request = message["research_request"]
        assert request is not None
        assert request["kind"] == "research"
        assert request["target"] == {"digest_id": digest_id, "display_rank": 1}
        assert request["question"] == "Research this entry"
        assert request["retrieves"] is True
        assert request["record_request_id"] == created.id
        assert request["continues_message_id"] is None


def test_research_request_language_is_the_target_entry_language(
    tmp_path: Path,
) -> None:
    client, session_id, digest_id = _seed_session_owned_digest(
        tmp_path, languages=("zh-CN",)
    )
    _record_research_request(client, session_id, digest_id)

    messages = client.get(f"/api/v1/sessions/{session_id}/messages").json()["messages"]
    user = next(m for m in messages if m["content"] == "Research this entry")

    assert user["research_request"]["language"] == "zh-CN"


def test_research_request_language_is_none_when_the_target_does_not_resolve(
    tmp_path: Path,
) -> None:
    client, session_id, digest_id = _seed_session_owned_digest(tmp_path)
    service = client.app.state.application.session_service
    created = service.begin_request(
        session_id,
        content="Research it",
        request_id="req-lost",
        research_target={"digest_id": digest_id, "display_rank": 1},
    )
    service.set_request_interpretation(
        session_id,
        created.id,
        {
            "intent": "research",
            "research": {
                "target": {"digest_id": digest_id + 99, "display_rank": 1},
                "question": "Research it",
                "subject": None,
                "continuation_of": None,
            },
        },
    )
    service.complete_request(
        session_id, created.id, status="succeeded", content="Lost answer."
    )

    messages = client.get(f"/api/v1/sessions/{session_id}/messages").json()["messages"]
    user = next(m for m in messages if m["content"] == "Research it")

    assert user["research_request"]["language"] is None


def test_a_bare_refresh_rereads_the_prior_question() -> None:
    from ai_news_agent.services.session_service import continuation_question

    assert continuation_question("Refresh", "Can it run?") == ("Can it run?", True)
    assert continuation_question("Refresh: Newer?", "Can it run?") == ("Newer?", True)


def test_research_continuation_kind_comes_from_its_stored_submission(
    tmp_path: Path,
) -> None:
    client, session_id, digest_id = _seed_session_owned_digest(tmp_path)
    service = client.app.state.application.session_service
    original = _record_research_request(client, session_id, digest_id)
    messages = client.get(f"/api/v1/sessions/{session_id}/messages").json()["messages"]
    original_reply = next(
        m for m in messages if m["content"] == "Answer to Research this entry"
    )

    cases = (
        ("Continue", "req-continue", "reanswer", False),
        ("Refresh", "req-refresh", "read_more", True),
        ("What about pricing?", "req-free", "continuation", False),
    )
    for content, request_id, _kind, _retrieves in cases:
        created = service.begin_request(
            session_id,
            content=content,
            request_id=request_id,
            research_continuation_of=original.id,
        )
        service.set_request_interpretation(
            session_id,
            created.id,
            {
                "intent": "research",
                "research": {
                    "target": {"digest_id": digest_id, "display_rank": 1},
                    "question": content,
                    "subject": None,
                    "continuation_of": original.id,
                },
            },
        )
        service.complete_request(
            session_id,
            created.id,
            status="succeeded",
            content=f"Continuation answer {request_id}.",
        )

    messages = client.get(f"/api/v1/sessions/{session_id}/messages").json()["messages"]
    for content, _request_id, kind, retrieves in cases:
        user = next(m for m in messages if m["content"] == content)
        request = user["research_request"]
        assert request["kind"] == kind
        assert request["retrieves"] is retrieves
        assert request["continues_message_id"] == original_reply["id"]
        assert request["continuation_of"] == original.id


def _seed_original_research_record(
    client: object, session_id: str, digest_id: int
) -> None:
    from datetime import UTC, datetime

    from ai_news_agent.repositories.digest_store import ResearchRecord
    from ai_news_agent.research_evidence import ResearchObservation, ResearchPassage
    from ai_news_agent.research_loop import ResearchAnswer, ResearchFinding
    from ai_news_agent.tools.schemas import ToolObservationStatus

    service = client.app.state.application.session_service
    original = service.begin_request(
        session_id,
        content="Research this entry",
        request_id="req-orig",
        research_target={"digest_id": digest_id, "display_rank": 1},
    )
    service.set_request_interpretation(
        session_id,
        original.id,
        {
            "intent": "research",
            "research": {
                "target": {"digest_id": digest_id, "display_rank": 1},
                "question": "Research this entry",
                "subject": None,
                "continuation_of": None,
            },
        },
    )
    page = ResearchObservation(
        status=ToolObservationStatus.OK,
        summary="Read.",
        requested_url="https://huggingface.co/acme/widget",
        final_url="https://huggingface.co/acme/widget",
        evidence_id="ev2-orig",
        retrieval_outcome="retrieved",
        extraction_completeness="complete",
        retrieved_at=datetime(2026, 12, 1, 8, 0, tzinfo=UTC),
        fresh=True,
        passages=[ResearchPassage(passage_id="ev2-orig:p1", text="Needs 16 GB.")],
    )
    service.complete_request(
        session_id,
        original.id,
        status="succeeded",
        content="Original research answer.",
        research_record=ResearchRecord(
            session_id=session_id,
            request_id="req-orig",
            question="Research this entry",
            digest_id=digest_id,
            display_rank=1,
            evidence=[page],
            stop_reason="retrieval_limit",
            continuation_available=True,
            answer=ResearchAnswer(
                summary="Original answer.",
                findings=[
                    ResearchFinding(
                        kind="documented",
                        claim="Needs 16 GB.",
                        passage_ids=["ev2-orig:p1"],
                    )
                ],
            ),
        ),
    )


def test_saved_record_question_projects_the_record_target_and_question(
    tmp_path: Path,
) -> None:
    client, session_id, digest_id = _seed_session_owned_digest(tmp_path)
    service = client.app.state.application.session_service
    _seed_original_research_record(client, session_id, digest_id)
    content = 'Research record "req-orig": Is 8 GB enough?'
    follow = service.begin_request(session_id, content=content, request_id="req-follow")
    service.set_request_interpretation(
        session_id,
        follow.id,
        {
            "intent": "research_followup",
            "research_followup": {"record_request_id": "req-orig"},
        },
    )
    service.complete_request(
        session_id, follow.id, status="succeeded", content="Saved follow-up text."
    )

    messages = client.get(f"/api/v1/sessions/{session_id}/messages").json()["messages"]
    user = next(m for m in messages if m["content"] == content)

    request = user["research_request"]
    assert request["kind"] == "saved_question"
    assert request["target"] == {"digest_id": digest_id, "display_rank": 1}
    assert request["question"] == "Is 8 GB enough?"
    assert request["retrieves"] is False
    assert request["record_request_id"] == "req-orig"
    assert request["continues_message_id"] is None


def test_saved_record_question_without_a_record_has_no_request(
    tmp_path: Path,
) -> None:
    client, session_id, _digest_id = _seed_session_owned_digest(tmp_path)
    service = client.app.state.application.session_service
    cases = (
        ('Research record "req-gone": What now?', "req-gone-question", {"record_request_id": "req-gone"}),
        ("Research record", "req-malformed-question", {"malformed": True}),
    )
    for content, request_id, payload in cases:
        created = service.begin_request(session_id, content=content, request_id=request_id)
        service.set_request_interpretation(
            session_id,
            created.id,
            {"intent": "research_followup", "research_followup": payload},
        )
        service.complete_request(
            session_id, created.id, status="succeeded", content=f"Reply {request_id}."
        )

    messages = client.get(f"/api/v1/sessions/{session_id}/messages").json()["messages"]
    for content, _request_id, _payload in cases:
        user = next(m for m in messages if m["content"] == content)
        assert user["research_request"] is None


def _record_clarification(
    client: object,
    session_id: str,
    *,
    request_id: str,
    content: str,
    reply: str,
    pending: dict[str, object],
) -> None:
    service = client.app.state.application.session_service
    created = service.begin_request(session_id, content=content, request_id=request_id)
    service.set_request_interpretation(
        session_id, created.id, {"intent": "clarify", "pending": pending}
    )
    service.complete_request(session_id, created.id, status="succeeded", content=reply)


def test_research_clarification_projects_its_kind_and_choices(tmp_path: Path) -> None:
    client, session_id, digest_id = _seed_session_owned_digest(
        tmp_path, languages=("zh-CN",)
    )
    target = {"digest_id": digest_id, "display_rank": 1}
    cases = (
        (
            "Which exact saved model variant should I research?",
            "req-variant",
            {
                "kind": "research_subject",
                "choice_kind": "variant",
                "target": target,
                "question": "Research Model-8B",
                "subjects": ["Org/Model-7B", "Org/Model-14B"],
            },
            "variant",
            ["Org/Model-7B", "Org/Model-14B"],
        ),
        (
            "Which story should I research?",
            "req-story",
            {
                "kind": "research_subject",
                "target": target,
                "question": "Research this issue",
                "subjects": ["Alpha launches", "Beta launches"],
            },
            "story",
            ["Alpha launches", "Beta launches"],
        ),
        (
            "Which saved entry should I research?",
            "req-entry",
            {"kind": "research_entry", "digest_id": digest_id, "question": "Research this entry"},
            "entry",
            [],
        ),
    )
    for reply, request_id, pending, _kind, _choices in cases:
        _record_clarification(
            client, session_id,
            request_id=request_id, content=f"Ask {request_id}", reply=reply, pending=pending,
        )

    messages = client.get(f"/api/v1/sessions/{session_id}/messages").json()["messages"]
    for reply, _request_id, _pending, kind, choices in cases:
        assistant = next(m for m in messages if m["content"] == reply)
        clarification = assistant["research_clarification"]
        assert clarification is not None
        assert clarification["kind"] == kind
        assert clarification["choices"] == choices
        # The chrome follows the entry; an entry clarification names no target.
        assert clarification["language"] == ("zh-CN" if kind != "entry" else None)


def test_research_clarification_is_active_only_while_it_is_pending(
    tmp_path: Path,
) -> None:
    client, session_id, digest_id = _seed_session_owned_digest(tmp_path)
    target = {"digest_id": digest_id, "display_rank": 1}
    pending = {
        "kind": "research_subject",
        "choice_kind": "story",
        "target": target,
        "question": "Research this issue",
        "subjects": ["Alpha launches", "Beta launches"],
    }
    _record_clarification(
        client, session_id, request_id="clar-first", content="Research this issue",
        reply="Which story should I research? Alpha; Beta", pending=pending,
    )
    _record_clarification(
        client, session_id, request_id="clar-second", content="The other one",
        reply="Which story should I research? Alpha; Beta (still)", pending=pending,
    )

    messages = client.get(f"/api/v1/sessions/{session_id}/messages").json()["messages"]
    first = next(m for m in messages if m["content"] == "Which story should I research? Alpha; Beta")
    second = next(m for m in messages if m["content"].endswith("(still)"))
    assert first["research_clarification"]["active"] is False
    assert second["research_clarification"]["active"] is True

    service = client.app.state.application.session_service
    later = service.begin_request(session_id, content="Thanks", request_id="later")
    service.complete_request(
        session_id, later.id, status="succeeded", content="You're welcome."
    )

    messages = client.get(f"/api/v1/sessions/{session_id}/messages").json()["messages"]
    second = next(m for m in messages if m["content"].endswith("(still)"))
    assert second["research_clarification"]["active"] is False


def test_research_offer_is_active_only_on_the_newest_reply(tmp_path: Path) -> None:
    client, session_id, digest_id = _seed_session_owned_digest(
        tmp_path, languages=("zh-CN",)
    )
    service = client.app.state.application.session_service
    target = {"digest_id": digest_id, "display_rank": 1}
    ask = service.begin_request(
        session_id,
        content="Can it run?",
        request_id="ask",
        followup_target=target,
        followup_action="ask",
    )
    service.set_request_interpretation(
        session_id,
        ask.id,
        {
            "intent": "followup",
            "followup": {"digest_id": digest_id, "display_rank": 1, "action": "ask"},
            "research_offer": {"target": target, "question": "Can it run?"},
        },
    )
    service.complete_request(
        session_id, ask.id, status="succeeded", content="Not enough evidence."
    )

    messages = client.get(f"/api/v1/sessions/{session_id}/messages").json()["messages"]
    reply = next(m for m in messages if m["content"] == "Not enough evidence.")
    assert reply["research_offer"] == {
        "target": target,
        "question": "Can it run?",
        "active": True,
        "language": "zh-CN",
    }

    service.begin_request(session_id, content="Thanks", request_id="later")

    messages = client.get(f"/api/v1/sessions/{session_id}/messages").json()["messages"]
    reply = next(m for m in messages if m["content"] == "Not enough evidence.")
    assert reply["research_offer"]["active"] is False


def test_research_unavailable_is_projected_on_its_reply(tmp_path: Path) -> None:
    client, session_id, digest_id = _seed_session_owned_digest(tmp_path)
    service = client.app.state.application.session_service
    created = service.begin_request(
        session_id, content="Research this entry", request_id="req-tokenizer",
        research_target={"digest_id": digest_id, "display_rank": 1},
    )
    service.set_request_interpretation(
        session_id,
        created.id,
        {
            "intent": "research",
            "research": {
                "target": {"digest_id": digest_id, "display_rank": 1},
                "question": "Research this entry",
                "subject": None,
                "continuation_of": None,
            },
            "research_unavailable": "tokenizer",
        },
    )
    service.complete_request(
        session_id, created.id, status="succeeded",
        content="Research could not start: the tokenizer could not be loaded.",
    )

    messages = client.get(f"/api/v1/sessions/{session_id}/messages").json()["messages"]
    reply = next(
        m for m in messages
        if m["content"].startswith("Research could not start")
    )
    user = next(m for m in messages if m["content"] == "Research this entry")

    assert reply["research_unavailable"] == "tokenizer"
    assert user["research_unavailable"] is None


def test_failed_cancelled_and_interrupted_research_requests_keep_their_identity(
    tmp_path: Path,
) -> None:
    from ai_news_agent.repositories.session_store import SessionStore

    client, session_id, digest_id = _seed_session_owned_digest(tmp_path)
    service = client.app.state.application.session_service
    session_store = SessionStore(tmp_path / "target-digest.db")
    for status in ("failed", "cancelled", "interrupted"):
        content = f"Research the {status} entry"
        created = service.begin_request(
            session_id, content=content, request_id=f"req-{status}",
            research_target={"digest_id": digest_id, "display_rank": 1},
        )
        service.set_request_interpretation(
            session_id,
            created.id,
            {
                "intent": "research",
                "research": {
                    "target": {"digest_id": digest_id, "display_rank": 1},
                    "question": content,
                    "subject": None,
                    "continuation_of": None,
                },
            },
        )
        session_store.mark_terminal(session_id, created.id, status=status)

    messages = client.get(f"/api/v1/sessions/{session_id}/messages").json()["messages"]
    for status in ("failed", "cancelled", "interrupted"):
        user = next(m for m in messages if m["content"] == f"Research the {status} entry")
        request = user["research_request"]
        assert request is not None
        assert request["kind"] == "research"
        assert request["record_request_id"] == f"req-{status}"


def test_other_messages_carry_no_research_identity(tmp_path: Path) -> None:
    client, session_id, digest_id = _seed_session_owned_digest(tmp_path)
    service = client.app.state.application.session_service
    plain = service.begin_request(session_id, content="Hello there", request_id="req-plain")
    service.complete_request(
        session_id, plain.id, status="succeeded", content="Hi."
    )
    followup = service.begin_request(
        session_id, content="Can it run?", request_id="req-followup",
        followup_target={"digest_id": digest_id, "display_rank": 1},
        followup_action="ask",
    )
    service.set_request_interpretation(
        session_id,
        followup.id,
        {
            "intent": "followup",
            "followup": {"digest_id": digest_id, "display_rank": 1, "action": "ask"},
        },
    )
    service.complete_request(
        session_id, followup.id, status="succeeded", content="Not enough evidence."
    )

    messages = client.get(f"/api/v1/sessions/{session_id}/messages").json()["messages"]

    assert messages
    for message in messages:
        assert message["research_request"] is None
        assert message["research_clarification"] is None
        assert message["research_offer"] is None
        assert message["research_unavailable"] is None
