"""Tests for follow-up chat service (Task T11)."""

from __future__ import annotations

import asyncio
import sqlite3
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from ai_news_agent.services.chat import ChatService
from ai_news_agent.repositories.session_store import SessionStore
from ai_news_agent.services.chat import (
    DeltaEvent,
    DigestEvent,
    DoneEvent,
    ErrorEvent,
    ProgressEvent,
    StartedEvent,
)
from ai_news_agent.services.session_service import SessionService
from ai_news_agent.connectors.base import ConnectorResult
from ai_news_agent.connectors.huggingface import HuggingFaceConnector
from ai_news_agent.graph.state import DigestResult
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
from ai_news_agent.request import DigestRequest
from ai_news_agent.storage import DigestStore
from ai_news_agent.tools.schemas import (
    InterfaceAgentResult,
    InterfaceAgentResultKind,
)


def _bilibili_anti_bot_warning() -> ConnectorWarning:
    return ConnectorWarning(
        connector="bilibili",
        code="anti_bot_blocked",
        message=(
            "Bilibili keyword search blocked (anti-bot). "
            "Set BILIBILI_SESSDATA, BILIBILI_BILI_JCT, and BILIBILI_BUVID3 "
            "in .env, or use video URLs/channels."
        ),
    )


def test_resolve_digest_request_timeframe_defaults_last_7_days_for_bilibili_channel() -> None:
    from ai_news_agent.digest_request_builder import resolve_digest_request

    req = resolve_digest_request("Digest bilibili channel 285286947")

    assert req.bilibili_target_channels == ["285286947"]
    assert req.timeframe == "last_7_days"


def test_resolve_digest_request_preserves_explicit_timeframe_for_bilibili_channel() -> (
    None
):
    from ai_news_agent.digest_request_builder import resolve_digest_request

    req = resolve_digest_request("Digest bilibili channel 285286947 last 30 days")

    assert req.timeframe == "last_30_days"


def test_resolve_digest_request_no_timeframe_default_for_github_channel() -> None:
    from ai_news_agent.digest_request_builder import resolve_digest_request

    req = resolve_digest_request("Digest github user acme")

    assert req.github_target_channels == ["acme"]
    assert req.timeframe is None


def test_services_chat_surface_importable() -> None:
    from ai_news_agent.services.chat import (
        ChatService,
        DeltaEvent,
        DigestEvent,
        DoneEvent,
        ErrorEvent,
        ProgressEvent,
        StartedEvent,
    )

    assert ChatService.__name__ == "ChatService"
    assert StartedEvent.__name__ == "StartedEvent"
    assert ProgressEvent.__name__ == "ProgressEvent"
    assert DeltaEvent.__name__ == "DeltaEvent"
    assert DigestEvent.__name__ == "DigestEvent"
    assert DoneEvent.__name__ == "DoneEvent"
    assert ErrorEvent.__name__ == "ErrorEvent"


async def _collect_stream_events(service: ChatService, message: str, *, session_id: str, **kwargs):  # noqa: ANN003
    events: list = []
    async for event in service.stream_events(message, session_id=session_id, **kwargs):
        events.append(event)
    return events


def test_stream_events_digest_happy_path_sets_session_id(tmp_path: Path) -> None:
    db_path = tmp_path / "stream-digest.db"
    store = DigestStore(db_path)
    store.init_schema()
    session_store = SessionStore(db_path)
    session_service = SessionService(session_store)
    created = session_service.create_session()

    async def fake_streaming_runner(
        req: DigestRequest,
        *,
        session_id: str | None = None,
        request_id: str | None = None,
    ):
        del request_id
        yield "Collecting items…", False, None
        collected = datetime(2026, 5, 17, 12, 0, tzinfo=UTC)
        run_id = store.save_run(
            requested_at=collected,
            timeframe=req.timeframe,
            topics=list(req.topics),
            connector_names=list(req.connector_names or ["github"]),
        )
        if session_id is not None:
            with sqlite3.connect(db_path) as conn:
                conn.execute(
                    "UPDATE runs SET session_id = ? WHERE id = ?",
                    (session_id, run_id),
                )
                conn.commit()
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
            topics=list(req.topics),
            timeframe=req.timeframe,
        )
        item = NewsItem(
            source=SourceKind.GITHUB,
            source_id="repo-1",
            url="https://example.com/repo-1",
            title="Repo 1",
            collected_at=collected,
        )
        store.save_connector_result(run_id, ConnectorResult(items=[item], warnings=[]))
        store.save_ranked_items(run_id, [])
        store.save_digest(run_id, digest)
        yield "", True, DigestResult(
            request=req,
            digest=digest,
            run_id=run_id,
            markdown="# Session digest\n",
            text="# Session digest\n",
            ranked_items=[],
            warnings=[],
            errors=[],
            started_at=collected,
            finished_at=collected,
        )

    svc = ChatService(
        store=store,
        workflow_runner=fake_streaming_runner,
        streaming_workflow_runner=fake_streaming_runner,
        session_service=session_service,
    )

    events = asyncio.run(
        _collect_stream_events(
            svc,
            "Give me today's AI digest",
            session_id=created.id,
            request_id="req-digest-1",
            chunk_size=1000,
            chunk_delay_s=0,
        )
    )

    assert any(isinstance(e, StartedEvent) for e in events)
    assert any(isinstance(e, ProgressEvent) for e in events)
    assert any(isinstance(e, DeltaEvent) for e in events)
    assert any(isinstance(e, DigestEvent) for e in events)
    assert any(isinstance(e, DoneEvent) for e in events)

    started = next(e for e in events if isinstance(e, StartedEvent))
    assert started.request_id == "req-digest-1"

    done = next(e for e in events if isinstance(e, DoneEvent))
    assert done.path == "digest"
    assert done.run_id is not None

    with sqlite3.connect(db_path) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT session_id FROM runs WHERE id = ?",
            (done.run_id,),
        ).fetchone()
    assert row is not None
    assert row["session_id"] == created.id


class _SessionFollowupRouter:
    """Router double exposing the session-scoped follow-up hook."""

    def __init__(self, *, text: str = "router tool answer") -> None:
        self.text = text
        self.calls: list[dict[str, object]] = []

    async def run_session_followup(
        self,
        *,
        session_id: str,
        message: str,
        correlation_id: str | None = None,
    ) -> InterfaceAgentResult:
        self.calls.append(
            {
                "session_id": session_id,
                "message": message,
                "correlation_id": correlation_id,
            }
        )
        return InterfaceAgentResult(
            kind=InterfaceAgentResultKind.CONVERSATIONAL,
            text=self.text,
        )


def _save_session_digest(
    store: DigestStore,
    session_store: SessionStore,
    *,
    session_id: str,
    topics: list[str],
    request_id: str,
    ensure_session: bool = True,
) -> int:
    collected = datetime(2026, 5, 7, 10, 0, 0, tzinfo=UTC)
    run_id = store.save_run(
        requested_at=collected,
        timeframe="today",
        topics=topics,
        connector_names=["github"],
    )
    with sqlite3.connect(store.db_path) as conn:
        conn.execute(
            "UPDATE runs SET session_id = ? WHERE id = ?",
            (session_id, run_id),
        )
        conn.commit()
    item = NewsItem(
        source=SourceKind.GITHUB,
        source_id=f"repo-{topics[0]}",
        url=f"https://example.com/{topics[0]}",
        title=f"Repo {topics[0]}",
        collected_at=collected,
    )
    digest = Digest(
        generated_at=collected,
        entries=[
            DigestEntry(
                source_kind=SourceKind.GITHUB,
                source_id=item.source_id,
                title=item.title,
                source_name="GitHub",
                source_url=item.url,
                summary="summary",
                why_it_matters="why",
                background_knowledge="bg",
                follow_up_action=FollowUpAction.READ,
            )
        ],
        topics=topics,
        timeframe="today",
    )
    store.save_connector_result(run_id, ConnectorResult(items=[item], warnings=[]))
    store.save_ranked_items(run_id, [])
    store.save_digest(run_id, digest)
    if ensure_session:
        session_store.create_session(session_id)
    user_message_id = session_store.insert_message(
        session_id,
        role="user",
        content="digest please",
    )
    session_store.create_request(
        session_id,
        request_id,
        user_message_id=user_message_id,
        correlation_id=f"corr-{request_id}",
    )
    session_store.update_request_run_id(session_id, request_id, run_id)
    session_store.mark_terminal(session_id, request_id, status="succeeded")
    return run_id


def _save_session_digest_ids(
    store: DigestStore,
    session_store: SessionStore,
    *,
    session_id: str,
    topics: list[str],
    request_id: str,
    ensure_session: bool = True,
) -> tuple[int, int]:
    run_id = _save_session_digest(
        store,
        session_store,
        session_id=session_id,
        topics=topics,
        request_id=request_id,
        ensure_session=ensure_session,
    )
    digest_id = store.get_digest_id_for_run(run_id)
    assert digest_id is not None
    return run_id, digest_id


def _seed_repeatable_digest_request(
    store: DigestStore,
    session_store: SessionStore,
    session_service: SessionService,
    *,
    session_id: str,
    topics: list[str],
    request_id: str,
) -> tuple[int, int, DigestRequest]:
    """Seed a succeeded digest whose request row keeps its resolved request."""

    from ai_news_agent.services.conversation import request_metadata, request_payload

    stored_request = DigestRequest(
        topics=topics,
        timeframe="today",
        connector_names=["github"],
        items_per_source=2,
        output_language="en",
        audience="engineer",
    )
    run_id = _save_session_digest(
        store,
        session_store,
        session_id=session_id,
        topics=topics,
        request_id=request_id,
        ensure_session=False,
    )
    original = session_store.get_request(session_id, request_id)
    assert original is not None
    session_service.set_request_interpretation(
        session_id,
        request_id,
        {
            "intent": "digest",
            "request": request_payload(stored_request),
            "public": request_metadata(stored_request),
        },
    )
    return run_id, original.user_message_id, stored_request


def _repeat_streaming_runner(store: DigestStore, db_path: Path, seen: list[DigestRequest]):
    """Streaming runner double that saves a fresh run and records the request."""

    async def runner(
        req: DigestRequest,
        *,
        session_id: str | None = None,
        request_id: str | None = None,
    ):
        del request_id
        seen.append(req)
        collected = datetime(2026, 5, 18, 9, 0, tzinfo=UTC)
        run_id = store.save_run(
            requested_at=collected,
            timeframe=req.timeframe,
            topics=list(req.topics or []),
            connector_names=list(req.connector_names or ["github"]),
        )
        if session_id is not None:
            with sqlite3.connect(db_path) as conn:
                conn.execute(
                    "UPDATE runs SET session_id = ? WHERE id = ?",
                    (session_id, run_id),
                )
                conn.commit()
        item = NewsItem(
            source=SourceKind.GITHUB,
            source_id=f"repo-fresh-{run_id}",
            url=f"https://example.com/fresh-{run_id}",
            title="Repo fresh",
            collected_at=collected,
        )
        digest = Digest(
            generated_at=collected,
            entries=[
                DigestEntry(
                    source_kind=SourceKind.GITHUB,
                    source_id=item.source_id,
                    title=item.title,
                    source_name="GitHub",
                    source_url=item.url,
                    summary="summary",
                    why_it_matters="why",
                    background_knowledge="bg",
                    follow_up_action=FollowUpAction.READ,
                )
            ],
            topics=list(req.topics or []),
            timeframe=req.timeframe,
        )
        store.save_connector_result(run_id, ConnectorResult(items=[item], warnings=[]))
        store.save_ranked_items(run_id, [])
        store.save_digest(run_id, digest)
        yield "", True, DigestResult(
            request=req,
            digest=digest,
            run_id=run_id,
            markdown="# Repeated digest\n",
            text="# Repeated digest\n",
            ranked_items=[],
            warnings=[],
            errors=[],
            started_at=collected,
            finished_at=collected,
        )

    return runner


def test_repeat_turn_is_not_hijacked_by_research_wording(tmp_path: Path) -> None:
    db_path = tmp_path / "repeat-research-wording.db"
    store = DigestStore(db_path)
    store.init_schema()
    session_store = SessionStore(db_path)
    session_service = SessionService(session_store)
    created = session_service.create_session()
    _run_id, user_message_id, _stored = _seed_repeatable_digest_request(
        store, session_store, session_service, session_id=created.id,
        topics=["agents"], request_id="req-original",
    )
    calls = []

    async def handoff(**kwargs):
        calls.append(kwargs)
        return "Bound"

    seen: list[DigestRequest] = []
    svc = ChatService(
        store=store,
        workflow_runner=_repeat_streaming_runner(store, db_path, seen),
        streaming_workflow_runner=_repeat_streaming_runner(store, db_path, seen),
        session_service=session_service,
        research_handoff=handoff,
    )
    events = asyncio.run(
        _collect_stream_events(
            svc, "Research item 1", session_id=created.id, request_id="req-repeat-research",
            repeat_of_user_message_id=user_message_id, chunk_size=1000, chunk_delay_s=0,
        )
    )
    assert calls == []
    assert next(e for e in events if isinstance(e, StartedEvent)).intent == "digest"
    assert len(seen) == 1


def test_stream_events_repeat_reuses_stored_resolution_and_starts_fresh_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ai_news_agent.services import chat as chat_module
    from ai_news_agent.services.conversation import request_metadata

    db_path = tmp_path / "stream-repeat.db"
    store = DigestStore(db_path)
    store.init_schema()
    session_store = SessionStore(db_path)
    session_service = SessionService(session_store)
    created = session_service.create_session()
    first_run_id, user_message_id, stored_request = _seed_repeatable_digest_request(
        store,
        session_store,
        session_service,
        session_id=created.id,
        topics=["agents"],
        request_id="req-original",
    )

    def fail_interpret(*_args, **_kwargs):  # noqa: ANN002, ANN003
        raise AssertionError("repeat must not re-interpret the message")

    monkeypatch.setattr(chat_module, "interpret_message", fail_interpret)

    seen: list[DigestRequest] = []
    svc = ChatService(
        store=store,
        workflow_runner=_repeat_streaming_runner(store, db_path, seen),
        streaming_workflow_runner=_repeat_streaming_runner(store, db_path, seen),
        session_service=session_service,
    )

    events = asyncio.run(
        _collect_stream_events(
            svc,
            "Run again",
            session_id=created.id,
            request_id="req-repeat",
            repeat_of_user_message_id=user_message_id,
            chunk_size=1000,
            chunk_delay_s=0,
        )
    )

    assert len(seen) == 1
    repeated = seen[0]
    assert repeated.topics == ["agents"]
    assert repeated.timeframe == "today"
    assert repeated.connector_names == ["github"]
    assert repeated.items_per_source == 2
    assert repeated.output_language == "en"
    assert repeated.audience == "engineer"

    started = next(event for event in events if isinstance(event, StartedEvent))
    assert started.intent == "digest"
    assert started.request == request_metadata(stored_request)

    done = next(event for event in events if isinstance(event, DoneEvent))
    assert done.run_id is not None
    assert done.run_id != first_run_id


def test_stream_events_repeat_replaces_only_the_source_list(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ai_news_agent.services import chat as chat_module
    from ai_news_agent.services.conversation import request_metadata

    db_path = tmp_path / "stream-repeat-source.db"
    store = DigestStore(db_path)
    store.init_schema()
    session_store = SessionStore(db_path)
    session_service = SessionService(session_store)
    created = session_service.create_session()
    _run_id, user_message_id, stored_request = _seed_repeatable_digest_request(
        store,
        session_store,
        session_service,
        session_id=created.id,
        topics=["agents"],
        request_id="req-original",
    )

    def fail_interpret(*_args, **_kwargs):  # noqa: ANN002, ANN003
        raise AssertionError("repeat must not re-interpret the message")

    monkeypatch.setattr(chat_module, "interpret_message", fail_interpret)

    seen: list[DigestRequest] = []
    svc = ChatService(
        store=store,
        workflow_runner=_repeat_streaming_runner(store, db_path, seen),
        streaming_workflow_runner=_repeat_streaming_runner(store, db_path, seen),
        session_service=session_service,
    )

    events = asyncio.run(
        _collect_stream_events(
            svc,
            "Same digest from Hugging Face",
            session_id=created.id,
            request_id="req-repeat-source",
            repeat_of_user_message_id=user_message_id,
            replace_source="huggingface",
            chunk_size=1000,
            chunk_delay_s=0,
        )
    )

    assert len(seen) == 1
    repeated = seen[0]
    assert repeated.connector_names == ["huggingface"]
    assert repeated.topics == ["agents"]
    assert repeated.timeframe == "today"

    started = next(event for event in events if isinstance(event, StartedEvent))
    expected = request_metadata(
        replace(
            stored_request,
            connector_names=["huggingface"],
            primary_source="huggingface",
        )
    )
    assert started.request == expected


def test_repeat_and_source_replacement_preserve_explicit_topic_filters(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ai_news_agent.services import chat as chat_module
    from ai_news_agent.services.conversation import request_metadata, request_payload

    db_path = tmp_path / "stream-repeat-topic-filters.db"
    store = DigestStore(db_path)
    store.init_schema()
    session_store = SessionStore(db_path)
    session_service = SessionService(session_store)
    created = session_service.create_session()
    _run_id, user_message_id, _ = _seed_repeatable_digest_request(
        store,
        session_store,
        session_service,
        session_id=created.id,
        topics=["agents"],
        request_id="req-original",
    )
    stored_request = DigestRequest(
        topics=["agents", "RAG"],
        topics_are_filters=True,
        timeframe="today",
        connector_names=["huggingface", "openrouter"],
        source_item_counts={"huggingface": 2, "openrouter": 2},
        output_language="en",
    )
    session_service.set_request_interpretation(
        created.id,
        "req-original",
        {
            "intent": "digest",
            "request": request_payload(stored_request),
            "public": request_metadata(stored_request),
        },
    )

    def fail_interpret(*_args, **_kwargs):  # noqa: ANN002, ANN003
        raise AssertionError("repeat must not re-interpret the message")

    monkeypatch.setattr(chat_module, "interpret_message", fail_interpret)
    seen: list[DigestRequest] = []
    svc = ChatService(
        store=store,
        workflow_runner=_repeat_streaming_runner(store, db_path, seen),
        streaming_workflow_runner=_repeat_streaming_runner(store, db_path, seen),
        session_service=session_service,
    )

    for request_id, replace_source in (("repeat-both", None), ("repeat-openrouter", "openrouter")):
        asyncio.run(
            _collect_stream_events(
                svc,
                "Repeat it",
                session_id=created.id,
                request_id=request_id,
                repeat_of_user_message_id=user_message_id,
                replace_source=replace_source,
                chunk_size=1000,
                chunk_delay_s=0,
            )
        )

    assert [req.connector_names for req in seen] == [
        ["huggingface", "openrouter"],
        ["openrouter"],
    ]
    assert all(req.topics == ["agents", "RAG"] for req in seen)
    assert all(req.topics_are_filters is True for req in seen)


def test_explicit_text_research_binds_latest_rank_without_confirmation(tmp_path: Path) -> None:
    db_path = tmp_path / "research-text.db"
    store = DigestStore(db_path)
    store.init_schema()
    sessions = SessionStore(db_path)
    service = SessionService(sessions)
    session = service.create_session()
    _, digest_id = _save_session_digest_ids(store, sessions, session_id=session.id, topics=["topic"], request_id="digest", ensure_session=False)
    calls = []

    async def handoff(**kwargs):
        calls.append(kwargs)
        return "Bound research"

    async def unused_runner(_):
        raise AssertionError("digest runner must not run")

    svc = ChatService(store=store, workflow_runner=unused_runner, session_service=service, research_handoff=handoff)
    events = asyncio.run(_collect_stream_events(svc, "Research whether item 1 can run on my 8 GB GPU", session_id=session.id, request_id="text", chunk_size=1000, chunk_delay_s=0))
    assert len(calls) == 1
    assert calls[0]["target"] == {"digest_id": digest_id, "display_rank": 1}
    assert next(e for e in events if isinstance(e, StartedEvent)).intent == "research"


def test_polite_explicit_research_request_routes_to_research(tmp_path: Path) -> None:
    db_path = tmp_path / "research-polite.db"
    store = DigestStore(db_path)
    store.init_schema()
    sessions = SessionStore(db_path)
    service = SessionService(sessions)
    session = service.create_session()
    _, digest_id = _save_session_digest_ids(store, sessions, session_id=session.id, topics=["topic"], request_id="digest", ensure_session=False)
    calls = []
    async def handoff(**kwargs):
        calls.append(kwargs)
        return "Bound"
    svc = ChatService(store=store, workflow_runner=handoff, session_service=service, research_handoff=handoff)
    asyncio.run(_collect_stream_events(svc, "Please research item 1", session_id=session.id, request_id="polite", chunk_size=1000, chunk_delay_s=0))
    assert len(calls) == 1
    assert calls[0]["target"] == {"digest_id": digest_id, "display_rank": 1}


def test_could_you_research_item_is_explicit_authorization(tmp_path: Path) -> None:
    db_path = tmp_path / "research-question-form.db"
    store = DigestStore(db_path)
    store.init_schema()
    sessions = SessionStore(db_path)
    service = SessionService(sessions)
    session = service.create_session()
    _, digest_id = _save_session_digest_ids(store, sessions, session_id=session.id, topics=["topic"], request_id="digest", ensure_session=False)
    calls = []
    async def handoff(**kwargs):
        calls.append(kwargs)
        return "Bound"
    svc = ChatService(store=store, workflow_runner=handoff, session_service=service, research_handoff=handoff)
    asyncio.run(_collect_stream_events(svc, "Could you research item 1?", session_id=session.id, request_id="question", chunk_size=1000, chunk_delay_s=0))
    assert len(calls) == 1
    assert calls[0]["target"] == {"digest_id": digest_id, "display_rank": 1}


def test_ambiguous_text_research_asks_for_entry_without_fetch(tmp_path: Path) -> None:
    db_path = tmp_path / "research-ambiguous.db"
    store = DigestStore(db_path)
    store.init_schema()
    sessions = SessionStore(db_path)
    service = SessionService(sessions)
    session = service.create_session()
    _save_session_digest_ids(store, sessions, session_id=session.id, topics=["topic"], request_id="digest", ensure_session=False)

    async def forbidden(*args, **kwargs):
        raise AssertionError("ambiguous research must not fetch")

    svc = ChatService(store=store, workflow_runner=forbidden, session_service=service, research_handoff=forbidden, tool_agent_runner=forbidden)
    events = asyncio.run(_collect_stream_events(svc, "Research this entry", session_id=session.id, request_id="ambiguous", chunk_size=1000, chunk_delay_s=0))
    assert next(e for e in events if isinstance(e, StartedEvent)).intent == "clarify"
    assert "entry" in "".join(e.text for e in events if isinstance(e, DeltaEvent)).lower()


def test_unbound_research_clarification_resumes_original_question(tmp_path: Path) -> None:
    db_path = tmp_path / "research-entry-clarify.db"
    store = DigestStore(db_path)
    store.init_schema()
    sessions = SessionStore(db_path)
    service = SessionService(sessions)
    session = service.create_session()
    _, digest_id = _save_session_digest_ids(store, sessions, session_id=session.id, topics=["topic"], request_id="digest", ensure_session=False)
    calls = []
    async def handoff(**kwargs):
        calls.append(kwargs)
        return "Bound"
    svc = ChatService(store=store, workflow_runner=handoff, session_service=service, research_handoff=handoff)
    common = dict(session_id=session.id, chunk_size=1000, chunk_delay_s=0)
    asyncio.run(_collect_stream_events(svc, "Research this entry", request_id="first", **common))
    asyncio.run(_collect_stream_events(svc, "item 1", request_id="reply", **common))
    assert len(calls) == 1
    assert calls[0]["target"] == {"digest_id": digest_id, "display_rank": 1}
    assert calls[0]["question"] == "Research this entry"


def test_research_clarifies_multi_story_issue_and_resumes_pinned_question(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db_path = tmp_path / "research-subject.db"
    store = DigestStore(db_path)
    store.init_schema()
    sessions = SessionStore(db_path)
    service = SessionService(sessions)
    session = service.create_session()
    _, digest_id = _save_session_digest_ids(store, sessions, session_id=session.id, topics=["issue"], request_id="digest", ensure_session=False)
    item = NewsItem(source=SourceKind.JUYA, source_id="juya-rss-1", url="https://daily.juya.uk/1", title="Issue", raw_snippet="Alpha model launches。Beta model launches。")
    monkeypatch.setattr("ai_news_agent.services.chat.match_news_item_for_digest_entry", lambda entry, items: item)
    calls = []

    async def handoff(**kwargs):
        calls.append(kwargs)
        return "Bound research"

    async def unused_runner(_):
        raise AssertionError("digest runner must not run")

    svc = ChatService(store=store, workflow_runner=unused_runner, session_service=service, research_handoff=handoff)
    kwargs = dict(session_id=session.id, chunk_size=1000, chunk_delay_s=0)
    first = asyncio.run(_collect_stream_events(svc, "Research this issue", request_id="research-issue", research_target={"digest_id": digest_id, "display_rank": 1}, **kwargs))
    assert next(e for e in first if isinstance(e, StartedEvent)).intent == "clarify"
    assert not calls
    asyncio.run(_collect_stream_events(svc, "Alpha model launches", request_id="clarified", **kwargs))
    assert len(calls) == 1
    assert calls[0]["target"] == {"digest_id": digest_id, "display_rank": 1}
    assert calls[0]["question"] == "Research this issue"
    assert calls[0]["subject"] == "Alpha model launches"


def test_research_issue_without_saved_stories_does_not_fetch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db_path = tmp_path / "research-empty-issue.db"
    store = DigestStore(db_path)
    store.init_schema()
    sessions = SessionStore(db_path)
    service = SessionService(sessions)
    session = service.create_session()
    _, digest_id = _save_session_digest_ids(store, sessions, session_id=session.id, topics=["issue"], request_id="digest", ensure_session=False)
    item = NewsItem(source=SourceKind.JUYA, source_id="juya-rss-1", url="https://daily.juya.uk/1", title="Issue")
    monkeypatch.setattr("ai_news_agent.services.chat.match_news_item_for_digest_entry", lambda entry, items: item)
    calls = []
    async def handoff(**kwargs):
        calls.append(kwargs)
        return "Bound"
    svc = ChatService(store=store, workflow_runner=handoff, session_service=service, research_handoff=handoff)
    events = asyncio.run(_collect_stream_events(svc, "Research this issue", session_id=session.id, request_id="issue", research_target={"digest_id": digest_id, "display_rank": 1}, chunk_size=1000, chunk_delay_s=0))
    assert next(e for e in events if isinstance(e, StartedEvent)).intent == "clarify"
    assert not calls


def test_unknown_research_subject_reply_stays_pending_without_fetch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db_path = tmp_path / "research-unknown-subject.db"
    store = DigestStore(db_path)
    store.init_schema()
    sessions = SessionStore(db_path)
    service = SessionService(sessions)
    session = service.create_session()
    _, digest_id = _save_session_digest_ids(store, sessions, session_id=session.id, topics=["issue"], request_id="digest", ensure_session=False)
    item = NewsItem(source=SourceKind.JUYA, source_id="juya-rss-1", url="https://daily.juya.uk/1", title="Issue", raw_snippet="Alpha model launches。Beta model launches。")
    monkeypatch.setattr("ai_news_agent.services.chat.match_news_item_for_digest_entry", lambda entry, items: item)
    async def forbidden(*args, **kwargs):
        raise AssertionError("ambiguous subject must not fetch")
    svc = ChatService(store=store, workflow_runner=forbidden, session_service=service, research_handoff=forbidden)
    common = dict(session_id=session.id, chunk_size=1000, chunk_delay_s=0)
    asyncio.run(_collect_stream_events(svc, "Research this issue", request_id="first", research_target={"digest_id": digest_id, "display_rank": 1}, **common))
    events = asyncio.run(_collect_stream_events(svc, "The other one", request_id="reply", **common))
    assert next(e for e in events if isinstance(e, StartedEvent)).intent == "clarify"
    assert service.pending_clarification(session.id)["target"] == {"digest_id": digest_id, "display_rank": 1}


def test_research_does_not_substitute_unsupported_model_variant(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db_path = tmp_path / "research-variant.db"
    store = DigestStore(db_path)
    store.init_schema()
    sessions = SessionStore(db_path)
    service = SessionService(sessions)
    session = service.create_session()
    _, digest_id = _save_session_digest_ids(store, sessions, session_id=session.id, topics=["model"], request_id="digest", ensure_session=False)
    item = NewsItem(source=SourceKind.HUGGINGFACE, source_id="Org/Model-7B", url="https://huggingface.co/Org/Model-7B", title="Model-7B", source_evidence={"family_variants": [{"source_id": "Org/Model-14B", "title": "Model-14B"}]})
    monkeypatch.setattr("ai_news_agent.services.chat.match_news_item_for_digest_entry", lambda entry, items: item)
    calls = []

    async def handoff(**kwargs):
        calls.append(kwargs)
        return "Bound research"

    svc = ChatService(store=store, workflow_runner=handoff, session_service=service, research_handoff=handoff)
    events = asyncio.run(_collect_stream_events(svc, "Research whether Model-8B works", session_id=session.id, request_id="variant", research_target={"digest_id": digest_id, "display_rank": 1}, chunk_size=1000, chunk_delay_s=0))
    assert next(e for e in events if isinstance(e, StartedEvent)).intent == "clarify"
    assert not calls


def test_research_rejects_unsaved_variant_with_same_model_size(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db_path = tmp_path / "research-unsaved-sku.db"
    store = DigestStore(db_path)
    store.init_schema()
    sessions = SessionStore(db_path)
    service = SessionService(sessions)
    session = service.create_session()
    _, digest_id = _save_session_digest_ids(store, sessions, session_id=session.id, topics=["model"], request_id="digest", ensure_session=False)
    item = NewsItem(source=SourceKind.HUGGINGFACE, source_id="Org/Model-7B-Base", url="https://huggingface.co/Org/Model-7B-Base", title="Model-7B-Base", source_evidence={"family_variants": [{"source_id": "Org/Model-7B-Instruct", "title": "Model-7B-Instruct"}]})
    monkeypatch.setattr("ai_news_agent.services.chat.match_news_item_for_digest_entry", lambda entry, items: item)
    calls = []
    async def handoff(**kwargs):
        calls.append(kwargs)
        return "Bound"
    svc = ChatService(store=store, workflow_runner=handoff, session_service=service, research_handoff=handoff)
    events = asyncio.run(_collect_stream_events(svc, "Research Model-7B-Chat", session_id=session.id, request_id="variant", research_target={"digest_id": digest_id, "display_rank": 1}, chunk_size=1000, chunk_delay_s=0))
    assert next(e for e in events if isinstance(e, StartedEvent)).intent == "clarify"
    assert calls == []


def test_research_variant_clarification_can_resume_with_saved_choice(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db_path = tmp_path / "research-variant-resume.db"
    store = DigestStore(db_path)
    store.init_schema()
    sessions = SessionStore(db_path)
    service = SessionService(sessions)
    session = service.create_session()
    _, digest_id = _save_session_digest_ids(store, sessions, session_id=session.id, topics=["model"], request_id="digest", ensure_session=False)
    item = NewsItem(source=SourceKind.HUGGINGFACE, source_id="Org/Model-7B-Base", url="https://huggingface.co/Org/Model-7B-Base", title="Model-7B-Base", source_evidence={"family_variants": [{"source_id": "Org/Model-7B-Instruct", "title": "Model-7B-Instruct"}]})
    monkeypatch.setattr("ai_news_agent.services.chat.match_news_item_for_digest_entry", lambda entry, items: item)
    calls = []
    async def handoff(**kwargs):
        calls.append(kwargs)
        return "Bound"
    svc = ChatService(store=store, workflow_runner=handoff, session_service=service, research_handoff=handoff)
    common = dict(session_id=session.id, chunk_size=1000, chunk_delay_s=0)
    asyncio.run(_collect_stream_events(svc, "Research Model-7B-Chat", request_id="variant", research_target={"digest_id": digest_id, "display_rank": 1}, **common))
    asyncio.run(_collect_stream_events(svc, "Org/Model-7B-Instruct", request_id="choice", **common))
    assert len(calls) == 1
    assert calls[0]["subject"] == "Org/Model-7B-Instruct"
    assert calls[0]["question"] == "Research Model-7B-Chat"


def test_research_preserves_named_saved_hf_variant(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db_path = tmp_path / "research-named-variant.db"
    store = DigestStore(db_path)
    store.init_schema()
    sessions = SessionStore(db_path)
    service = SessionService(sessions)
    session = service.create_session()
    _, digest_id = _save_session_digest_ids(store, sessions, session_id=session.id, topics=["model"], request_id="digest", ensure_session=False)
    item = NewsItem(source=SourceKind.HUGGINGFACE, source_id="Org/Model-7B-Base", url="https://huggingface.co/Org/Model-7B-Base", title="Model-7B-Base", source_evidence={"family_variants": [{"source_id": "Org/Model-7B-Instruct", "title": "Model-7B-Instruct"}]})
    monkeypatch.setattr("ai_news_agent.services.chat.match_news_item_for_digest_entry", lambda entry, items: item)
    calls = []
    async def handoff(**kwargs):
        calls.append(kwargs)
        return "Bound"
    svc = ChatService(store=store, workflow_runner=handoff, session_service=service, research_handoff=handoff)
    asyncio.run(_collect_stream_events(svc, "Research Model-7B-Instruct", session_id=session.id, request_id="variant", research_target={"digest_id": digest_id, "display_rank": 1}, chunk_size=1000, chunk_delay_s=0))
    assert len(calls) == 1
    assert calls[0]["subject"] == "Org/Model-7B-Instruct"


def test_targeted_ask_offers_research_without_fetch_when_available(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db_path = tmp_path / "research-offer.db"
    store = DigestStore(db_path)
    store.init_schema()
    sessions = SessionStore(db_path)
    service = SessionService(sessions)
    session = service.create_session()
    _, digest_id = _save_session_digest_ids(store, sessions, session_id=session.id, topics=["topic"], request_id="digest", ensure_session=False)
    calls = []

    async def handoff(**kwargs):
        calls.append(kwargs)
        return "Bound"

    async def ask(*args, **kwargs):
        return "Not enough evidence."

    svc = ChatService(store=store, workflow_runner=handoff, session_service=service, research_handoff=handoff)
    monkeypatch.setattr(svc, "_handle_targeted_followup_async", ask)
    events = asyncio.run(_collect_stream_events(svc, "Can it run?", session_id=session.id, request_id="ask", followup_target={"digest_id": digest_id, "display_rank": 1}, followup_action="ask", chunk_size=1000, chunk_delay_s=0))
    text = "".join(e.text for e in events if isinstance(e, DeltaEvent))
    assert text == "Not enough evidence."
    assert calls == []
    assert service.get_request(session.id, "ask").interpretation["research_offer"]["target"] == {"digest_id": digest_id, "display_rank": 1}


def test_accepting_specific_research_offer_reuses_binding(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db_path = tmp_path / "research-accept.db"
    store = DigestStore(db_path)
    store.init_schema()
    sessions = SessionStore(db_path)
    service = SessionService(sessions)
    session = service.create_session()
    _, digest_id = _save_session_digest_ids(store, sessions, session_id=session.id, topics=["topic"], request_id="digest", ensure_session=False)
    calls = []

    async def handoff(**kwargs):
        calls.append(kwargs)
        return "Bound"

    async def ask(*args, **kwargs):
        return "Not enough evidence."

    svc = ChatService(store=store, workflow_runner=handoff, session_service=service, research_handoff=handoff)
    monkeypatch.setattr(svc, "_handle_targeted_followup_async", ask)
    common = dict(session_id=session.id, chunk_size=1000, chunk_delay_s=0)
    asyncio.run(_collect_stream_events(svc, "Can it run?", request_id="ask", followup_target={"digest_id": digest_id, "display_rank": 1}, followup_action="ask", **common))
    events = asyncio.run(_collect_stream_events(svc, "Yes", request_id="accept", **common))
    assert len(calls) == 1
    assert calls[0]["question"] == "Can it run?"
    assert calls[0]["target"] == {"digest_id": digest_id, "display_rank": 1}
    assert next(e for e in events if isinstance(e, StartedEvent)).intent == "research"


def test_research_offer_cannot_be_accepted_after_intervening_failed_turn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db_path = tmp_path / "research-stale-offer.db"
    store = DigestStore(db_path)
    store.init_schema()
    sessions = SessionStore(db_path)
    service = SessionService(sessions)
    session = service.create_session()
    _, digest_id = _save_session_digest_ids(store, sessions, session_id=session.id, topics=["topic"], request_id="digest", ensure_session=False)
    calls = []
    async def handoff(**kwargs):
        calls.append(kwargs)
        return "Bound"
    async def ask(*args, **kwargs):
        return "Not enough evidence."
    svc = ChatService(store=store, workflow_runner=handoff, session_service=service, research_handoff=handoff)
    monkeypatch.setattr(svc, "_handle_targeted_followup_async", ask)
    common = dict(session_id=session.id, chunk_size=1000, chunk_delay_s=0)
    asyncio.run(_collect_stream_events(svc, "Can it run?", request_id="ask", followup_target={"digest_id": digest_id, "display_rank": 1}, followup_action="ask", **common))
    service.begin_request(session.id, content="Another question", request_id="failed")
    sessions.mark_terminal(session.id, "failed", status="failed")
    asyncio.run(_collect_stream_events(svc, "Yes", request_id="accept", **common))
    assert calls == []


def test_research_continuation_reuses_session_binding(tmp_path: Path) -> None:
    from ai_news_agent.repositories.digest_store import ResearchRecord
    from ai_news_agent.services.research import ResearchTurn

    db_path = tmp_path / "research-continuation.db"
    store = DigestStore(db_path)
    store.init_schema()
    sessions = SessionStore(db_path)
    service = SessionService(sessions)
    session = service.create_session()
    _, digest_id = _save_session_digest_ids(store, sessions, session_id=session.id, topics=["topic"], request_id="digest", ensure_session=False)
    calls = []

    async def handoff(**kwargs):
        calls.append(kwargs)
        return ResearchTurn(
            text="Bound",
            record=ResearchRecord(
                session_id=kwargs["session_id"],
                request_id=kwargs["request_id"],
                question=kwargs["question"],
                digest_id=kwargs["target"]["digest_id"],
                display_rank=kwargs["target"]["display_rank"],
                subject=kwargs["subject"],
                continuation_of=kwargs["continuation_of"],
                stop_reason="model_stop",
                continuation_available=False,
            ),
        )

    svc = ChatService(store=store, workflow_runner=handoff, session_service=service, research_handoff=handoff)
    common = dict(session_id=session.id, chunk_size=1000, chunk_delay_s=0)
    asyncio.run(_collect_stream_events(svc, "Research this", request_id="prior", research_target={"digest_id": digest_id, "display_rank": 1}, **common))
    asyncio.run(_collect_stream_events(svc, "Continue", request_id="next", research_continuation_of="prior", **common))
    assert len(calls) == 2
    assert calls[1]["target"] == {"digest_id": digest_id, "display_rank": 1}
    assert calls[1]["continuation_of"] == "prior"
    assert calls[1]["question"] == "Research this"
    assert calls[1]["seed_record"].request_id == "prior"
    assert calls[1]["refresh"] is False
    saved = service.get_research_record(session.id, "next")
    assert saved is not None and saved.continuation_of == "prior"


def test_continuation_rejects_a_succeeded_research_turn_without_a_record(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "research-continuation-missing.db"
    store = DigestStore(db_path)
    store.init_schema()
    sessions = SessionStore(db_path)
    service = SessionService(sessions)
    session = service.create_session()
    _, digest_id = _save_session_digest_ids(store, sessions, session_id=session.id, topics=["topic"], request_id="digest", ensure_session=False)
    prior = service.begin_request(session.id, content="Research this", request_id="prior")
    service.set_request_interpretation(
        session.id,
        prior.id,
        {
            "intent": "research",
            "research": {
                "target": {"digest_id": digest_id, "display_rank": 1},
                "question": "Research this",
                "subject": None,
                "continuation_of": None,
            },
        },
    )
    service.complete_request(session.id, prior.id, status="succeeded", content="No record.")

    async def forbidden(*args, **kwargs):
        raise AssertionError("a recordless continuation must not run")

    svc = ChatService(
        store=store,
        workflow_runner=forbidden,
        session_service=service,
        research_handoff=forbidden,
    )
    with pytest.raises(ValueError):
        asyncio.run(
            _collect_stream_events(
                svc,
                "Continue",
                session_id=session.id,
                request_id="next",
                research_continuation_of="prior",
                chunk_size=1000,
                chunk_delay_s=0,
            )
        )


def test_research_target_handoff_uses_older_digest_and_replays(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db_path = tmp_path / "research-target.db"
    store = DigestStore(db_path)
    store.init_schema()
    sessions = SessionStore(db_path)
    service = SessionService(sessions)
    session = service.create_session()
    _, old_id = _save_session_digest_ids(store, sessions, session_id=session.id, topics=["older"], request_id="old", ensure_session=False)
    newest, _ = _save_session_digest_ids(store, sessions, session_id=session.id, topics=["newer"], request_id="new", ensure_session=False)
    calls = []

    async def handoff(**kwargs):
        calls.append(kwargs)
        return "Bound research"

    async def unused_runner(_):
        raise AssertionError("digest runner must not run")

    def forbidden(*args, **kwargs):
        raise AssertionError("explicit research must bypass interpretation")

    monkeypatch.setattr("ai_news_agent.services.chat.interpret_message", forbidden)
    svc = ChatService(store=store, workflow_runner=unused_runner, session_service=service, research_handoff=handoff)
    kwargs = dict(session_id=session.id, request_id="research", research_target={"digest_id": old_id, "display_rank": 1}, chunk_size=1000, chunk_delay_s=0)
    first = asyncio.run(_collect_stream_events(svc, "Research this", **kwargs))
    second = asyncio.run(_collect_stream_events(svc, "Research this", **kwargs))
    assert len(calls) == 1
    assert calls[0]["target"] == {"digest_id": old_id, "display_rank": 1}
    assert next(e for e in first if isinstance(e, StartedEvent)).intent == "research"
    assert "Bound research" in "".join(e.text for e in second if isinstance(e, DeltaEvent))
    assert store.get_followup_context_for_session(session.id).run_id == newest


def test_research_live_and_legacy_replay_hide_saved_ids(tmp_path: Path) -> None:
    from ai_news_agent.repositories.digest_store import ResearchRecord
    from ai_news_agent.services.research import ResearchTurn

    saved_id = "saved-98516753014dac23"
    db_path = tmp_path / "research-display.db"
    store = DigestStore(db_path)
    store.init_schema()
    sessions = SessionStore(db_path)
    service = SessionService(sessions)
    session = service.create_session()
    _run_id, digest_id = _save_session_digest_ids(
        store,
        sessions,
        session_id=session.id,
        topics=["agents"],
        request_id="digest",
        ensure_session=False,
    )

    async def handoff(**kwargs):
        return ResearchTurn(
            text=f"According to {saved_id}:p1, it runs locally.",
            record=ResearchRecord(
                session_id=kwargs["session_id"],
                request_id=kwargs["request_id"],
                question=kwargs["question"],
                digest_id=kwargs["target"]["digest_id"],
                display_rank=kwargs["target"]["display_rank"],
                subject=kwargs["subject"],
                stop_reason="model_stop",
                continuation_available=False,
            ),
        )

    async def unused_runner(_):
        raise AssertionError("digest runner must not run")

    svc = ChatService(
        store=store,
        workflow_runner=unused_runner,
        session_service=service,
        research_handoff=handoff,
    )
    kwargs = dict(
        session_id=session.id,
        request_id="research-live-id",
        research_target={"digest_id": digest_id, "display_rank": 1},
        chunk_size=1000,
        chunk_delay_s=0,
    )
    events = asyncio.run(_collect_stream_events(svc, "Research this", **kwargs))
    live = "".join(e.text for e in events if isinstance(e, DeltaEvent))
    assert saved_id not in live
    assert "saved digest excerpt" in live

    legacy = service.begin_request(
        session.id,
        content="Research this legacy answer",
        request_id="research-legacy-id",
        research_target={"digest_id": digest_id, "display_rank": 1},
    )
    service.set_request_interpretation(
        session.id,
        legacy.id,
        {"intent": "research", "research": {"question": "Research this legacy answer"}},
    )
    service.complete_request(
        session.id,
        legacy.id,
        status="succeeded",
        content=f"Old reply mentions {saved_id}:p1 directly.",
    )
    replay = asyncio.run(
        _collect_stream_events(
            svc,
            "Research this legacy answer",
            session_id=session.id,
            request_id="research-legacy-id",
            research_target={"digest_id": digest_id, "display_rank": 1},
            chunk_size=1000,
            chunk_delay_s=0,
        )
    )
    replayed = "".join(e.text for e in replay if isinstance(e, DeltaEvent))
    assert saved_id not in replayed
    assert "saved digest excerpt" in replayed


def test_research_turn_commits_record_then_exposes_reference_and_replays(
    tmp_path: Path,
) -> None:
    from ai_news_agent.repositories.digest_store import ResearchRecord
    from ai_news_agent.services.research import ResearchTurn

    db_path = tmp_path / "research-atomic.db"
    store = DigestStore(db_path)
    store.init_schema()
    sessions = SessionStore(db_path)
    service = SessionService(sessions)
    session = service.create_session()
    newest, digest_id = _save_session_digest_ids(
        store,
        sessions,
        session_id=session.id,
        topics=["topic"],
        request_id="digest",
        ensure_session=False,
    )
    calls: list[dict] = []

    async def handoff(**kwargs):
        calls.append(kwargs)
        return ResearchTurn(
            text="Supported answer.",
            record=ResearchRecord(
                session_id=kwargs["session_id"],
                request_id=kwargs["request_id"],
                question=kwargs["question"],
                digest_id=kwargs["target"]["digest_id"],
                display_rank=kwargs["target"]["display_rank"],
                subject=kwargs["subject"],
                stop_reason="model_stop",
                continuation_available=True,
            ),
            continuation_available=True,
        )

    async def unused_runner(_):
        raise AssertionError("digest runner must not run")

    svc = ChatService(
        store=store,
        workflow_runner=unused_runner,
        session_service=service,
        research_handoff=handoff,
    )
    kwargs = dict(
        session_id=session.id,
        request_id="r1",
        research_target={"digest_id": digest_id, "display_rank": 1},
        chunk_size=1000,
        chunk_delay_s=0,
    )
    events = asyncio.run(_collect_stream_events(svc, "Research this", **kwargs))
    text = "".join(e.text for e in events if isinstance(e, DeltaEvent))
    assert "Supported answer." in text
    assert 'research record "r1"' in text.lower()
    assert service.get_research_record(session.id, "r1") is not None
    done = next(e for e in events if isinstance(e, DoneEvent))
    assert done.research is not None
    assert done.research.record_request_id == "r1"
    assert done.research.continuation_available is True

    replay = asyncio.run(_collect_stream_events(svc, "Research this", **kwargs))
    assert len(calls) == 1
    assert "Supported answer." in "".join(
        e.text for e in replay if isinstance(e, DeltaEvent)
    )
    replay_done = next(e for e in replay if isinstance(e, DoneEvent))
    assert replay_done.research is not None
    assert replay_done.research.record_request_id == "r1"
    assert store.get_followup_context_for_session(session.id).run_id == newest

    async def tampered_handoff(**kwargs):
        calls.append(kwargs)
        return ResearchTurn(
            text="Provisional answer.",
            record=ResearchRecord(
                session_id=kwargs["session_id"],
                request_id=kwargs["request_id"],
                question="a different question",
                digest_id=kwargs["target"]["digest_id"],
                display_rank=kwargs["target"]["display_rank"],
                subject=kwargs["subject"],
                stop_reason="model_stop",
                continuation_available=False,
            ),
        )

    svc._research_handoff = tampered_handoff
    failed = asyncio.run(
        _collect_stream_events(
            svc, "Research that", **{**kwargs, "request_id": "r2"}
        )
    )
    assert any(isinstance(e, ErrorEvent) for e in failed)
    assert 'research record "r2"' not in "".join(
        e.text for e in failed if isinstance(e, DeltaEvent)
    ).lower()
    assert service.get_research_record(session.id, "r2") is None
    assert service.get_request(session.id, "r2").status == "failed"


def test_cancelled_research_turn_saves_no_record_and_shows_no_footer(
    tmp_path: Path,
) -> None:
    from ai_news_agent.repositories.digest_store import ResearchRecord
    from ai_news_agent.services.research import ResearchTurn

    db_path = tmp_path / "research-cancel.db"
    store = DigestStore(db_path)
    store.init_schema()
    sessions = SessionStore(db_path)
    service = SessionService(sessions)
    session = service.create_session()
    _run_id, digest_id = _save_session_digest_ids(
        store,
        sessions,
        session_id=session.id,
        topics=["topic"],
        request_id="digest",
        ensure_session=False,
    )
    commits: list[dict] = []
    original_complete = service.complete_request

    def spy_complete(*args, **kwargs):
        commits.append(kwargs)
        return original_complete(*args, **kwargs)

    service.complete_request = spy_complete  # type: ignore[method-assign]

    async def handoff(**kwargs):
        assert service.cancel_request(kwargs["session_id"], kwargs["request_id"])
        return ResearchTurn(
            text="Provisional answer.",
            record=ResearchRecord(
                session_id=kwargs["session_id"],
                request_id=kwargs["request_id"],
                question=kwargs["question"],
                digest_id=kwargs["target"]["digest_id"],
                display_rank=kwargs["target"]["display_rank"],
                subject=kwargs["subject"],
                stop_reason="model_stop",
                continuation_available=False,
            ),
        )

    async def unused_runner(_):
        raise AssertionError("digest runner must not run")

    svc = ChatService(
        store=store,
        workflow_runner=unused_runner,
        session_service=service,
        research_handoff=handoff,
    )
    events = asyncio.run(
        _collect_stream_events(
            svc,
            "Research this",
            session_id=session.id,
            request_id="cancelled",
            research_target={"digest_id": digest_id, "display_rank": 1},
            chunk_size=1000,
            chunk_delay_s=0,
        )
    )
    cancelled = next(e for e in events if isinstance(e, ErrorEvent))
    assert cancelled.code == "cancelled"
    assert 'research record "cancelled"' not in "".join(
        e.text for e in events if isinstance(e, DeltaEvent)
    ).lower()
    assert service.get_research_record(session.id, "cancelled") is None
    assert service.get_request(session.id, "cancelled").status == "cancelled"
    assert not any(kwargs.get("research_record") is not None for kwargs in commits)


def _seed_saved_research_record(
    store: DigestStore,
    sessions: SessionStore,
    service: SessionService,
    *,
    session_id: str,
    digest_id: int,
    request_id: str = "req-research",
):
    from ai_news_agent.repositories.digest_store import ResearchRecord
    from ai_news_agent.research_evidence import ResearchObservation, ResearchPassage
    from ai_news_agent.tools.schemas import ToolObservationStatus

    question = "Can it run on my 8 GB GPU?"
    created = service.begin_request(
        session_id, content=question, request_id=request_id
    )
    service.set_request_interpretation(
        session_id,
        created.id,
        {
            "intent": "research",
            "research": {
                "target": {"digest_id": digest_id, "display_rank": 1},
                "question": question,
                "subject": "community/Model-7B",
                "continuation_of": None,
            },
        },
    )
    retrieved_at = datetime(2026, 11, 27, 9, 30, tzinfo=UTC)
    record = ResearchRecord(
        session_id=session_id,
        request_id=request_id,
        question=question,
        digest_id=digest_id,
        display_rank=1,
        subject="community/Model-7B",
        stop_reason="model_stop",
        continuation_available=False,
        evidence=[
            ResearchObservation(
                status=ToolObservationStatus.OK,
                summary="Read the source.",
                requested_url="https://huggingface.co/community/Model-7B",
                evidence_id="ev:original",
                retrieval_outcome="retrieved",
                extraction_completeness="complete",
                retrieved_at=retrieved_at,
                fresh=True,
                passages=[
                    ResearchPassage(passage_id="p1", text="Weights are 4-bit.")
                ],
            )
        ],
    )
    service.complete_request(
        session_id,
        request_id,
        status="succeeded",
        content="Saved answer.",
        research_record=record,
    )
    return record


def test_saved_record_reference_answers_without_retrieval_or_a_new_record(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "research-record-followup.db"
    store = DigestStore(db_path)
    store.init_schema()
    sessions = SessionStore(db_path)
    service = SessionService(sessions)
    session = service.create_session()
    _run_id, digest_id = _save_session_digest_ids(
        store,
        sessions,
        session_id=session.id,
        topics=["model"],
        request_id="digest",
        ensure_session=False,
    )
    record = _seed_saved_research_record(
        store, sessions, service, session_id=session.id, digest_id=digest_id
    )
    seen: list[dict] = []

    async def evidence_answer(**kwargs):
        seen.append(kwargs)
        return "Answered from saved evidence."

    async def forbidden(*args, **kwargs):
        raise AssertionError("a saved-record follow-up must not fetch or retrieve")

    svc = ChatService(
        store=store,
        workflow_runner=forbidden,
        session_service=service,
        research_handoff=forbidden,
        tool_agent_runner=forbidden,
        research_evidence_answer=evidence_answer,
    )
    events = asyncio.run(
        _collect_stream_events(
            svc,
            'Research record "req-research": Which format are the weights?',
            session_id=session.id,
            request_id="followup",
            chunk_size=1000,
            chunk_delay_s=0,
        )
    )

    assert len(seen) == 1
    assert seen[0]["record"].request_id == "req-research"
    assert seen[0]["question"] == "Which format are the weights?"
    text = "".join(e.text for e in events if isinstance(e, DeltaEvent))
    assert "Answered from saved evidence." in text
    assert "not freshly checked" in text.lower()
    assert service.get_research_record(session.id, "followup") is None
    started = next(e for e in events if isinstance(e, StartedEvent))
    assert started.intent == "research_followup"

    missing = asyncio.run(
        _collect_stream_events(
            svc,
            'Research record "req-unknown": What about it?',
            session_id=session.id,
            request_id="missing",
            chunk_size=1000,
            chunk_delay_s=0,
        )
    )
    missing_text = "".join(e.text for e in missing if isinstance(e, DeltaEvent))
    assert "no saved research record" in missing_text.lower()
    assert len(seen) == 1
    assert service.get_research_record(session.id, "missing") is None

    malformed = asyncio.run(
        _collect_stream_events(
            svc,
            "Research record req-research",
            session_id=session.id,
            request_id="malformed",
            chunk_size=1000,
            chunk_delay_s=0,
        )
    )
    malformed_text = "".join(e.text for e in malformed if isinstance(e, DeltaEvent))
    assert "Research record" in malformed_text
    assert len(seen) == 1


def test_explicit_refresh_is_the_only_continuation_that_may_fetch(tmp_path: Path) -> None:
    from ai_news_agent.repositories.digest_store import ResearchRecord
    from ai_news_agent.services.research import ResearchTurn
    from ai_news_agent.services.session_service import RequestConflictError

    db_path = tmp_path / "research-refresh.db"
    store = DigestStore(db_path)
    store.init_schema()
    sessions = SessionStore(db_path)
    service = SessionService(sessions)
    session = service.create_session()
    _run_id, digest_id = _save_session_digest_ids(
        store, sessions, session_id=session.id, topics=["model"],
        request_id="digest", ensure_session=False,
    )
    prior = _seed_saved_research_record(
        store, sessions, service, session_id=session.id, digest_id=digest_id
    )
    calls: list[dict] = []

    async def handoff(**kwargs):
        calls.append(kwargs)
        return ResearchTurn(
            text="Refreshed.",
            record=ResearchRecord(
                session_id=kwargs["session_id"],
                request_id=kwargs["request_id"],
                question=kwargs["question"],
                digest_id=kwargs["target"]["digest_id"],
                display_rank=kwargs["target"]["display_rank"],
                subject=kwargs["subject"],
                continuation_of=kwargs["continuation_of"],
                stop_reason="model_stop",
                continuation_available=False,
            ),
        )

    async def unused_runner(_):
        raise AssertionError("digest runner must not run")

    svc = ChatService(
        store=store, workflow_runner=unused_runner,
        session_service=service, research_handoff=handoff,
    )
    kwargs = dict(
        session_id=session.id, request_id="compare",
        research_continuation_of="req-research", chunk_size=1000, chunk_delay_s=0,
    )
    asyncio.run(
        _collect_stream_events(
            svc, "Refresh: Is there a newer deployment note?", **kwargs
        )
    )

    assert len(calls) == 1
    assert calls[0]["refresh"] is True
    assert calls[0]["question"] == "Is there a newer deployment note?"
    assert calls[0]["seed_record"].request_id == "req-research"
    assert service.get_research_record(session.id, "compare").continuation_of == "req-research"
    stored_prior = service.get_research_record(session.id, "req-research")
    assert stored_prior == prior

    with pytest.raises(RequestConflictError):
        asyncio.run(
            _collect_stream_events(
                svc, "Refresh: Same id, changed input", **kwargs
            )
        )
    assert len(calls) == 1


def test_stream_events_targeted_followup_uses_named_digest_skips_interpreter(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path = tmp_path / "stream-targeted-followup.db"
    store = DigestStore(db_path)
    store.init_schema()
    session_store = SessionStore(db_path)
    session_service = SessionService(session_store)
    created = session_service.create_session()

    old_run_id, old_digest_id = _save_session_digest_ids(
        store,
        session_store,
        session_id=created.id,
        topics=["older-topic"],
        request_id="req-old-digest",
        ensure_session=False,
    )
    new_run_id, _new_digest_id = _save_session_digest_ids(
        store,
        session_store,
        session_id=created.id,
        topics=["newer-topic"],
        request_id="req-new-digest",
        ensure_session=False,
    )

    def _forbid_interpret(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("interpret_message must not run for targeted follow-up")

    monkeypatch.setattr("ai_news_agent.services.chat.interpret_message", _forbid_interpret)

    async def unused_runner(_: DigestRequest) -> DigestResult:
        raise AssertionError("digest runner must not run for targeted follow-up")

    svc = ChatService(
        store=store,
        workflow_runner=unused_runner,
        session_service=session_service,
    )

    events = asyncio.run(
        _collect_stream_events(
            svc,
            "follow up on item 1",
            session_id=created.id,
            request_id="req-targeted",
            followup_target={"digest_id": old_digest_id, "display_rank": 1},
            followup_action="ask",
            chunk_size=1000,
            chunk_delay_s=0,
        )
    )

    started = next(e for e in events if isinstance(e, StartedEvent))
    assert started.intent == "followup"
    latest = store.get_followup_context_for_session(created.id)
    assert latest.run_id == new_run_id
    assert latest.run_id != old_run_id
    deltas = "".join(e.text for e in events if isinstance(e, DeltaEvent))
    assert "older-topic" in deltas or "Repo older-topic" in deltas
    assert "newer-topic" not in deltas


def test_stream_events_targeted_followup_replaces_pending_clarification(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "stream-targeted-clarify.db"
    store = DigestStore(db_path)
    store.init_schema()
    session_store = SessionStore(db_path)
    session_service = SessionService(session_store)
    created = session_service.create_session()
    _run_id, digest_id = _save_session_digest_ids(
        store,
        session_store,
        session_id=created.id,
        topics=["clarify-topic"],
        request_id="req-clarify-digest",
        ensure_session=False,
    )

    async def unused_runner(_: DigestRequest) -> DigestResult:
        raise AssertionError("digest runner must not run")

    svc = ChatService(
        store=store,
        workflow_runner=unused_runner,
        session_service=session_service,
    )

    asyncio.run(
        _collect_stream_events(
            svc,
            "What about Qwen",
            session_id=created.id,
            request_id="req-clarify",
            chunk_size=1000,
            chunk_delay_s=0,
        )
    )
    assert session_service.pending_clarification(created.id) is not None

    asyncio.run(
        _collect_stream_events(
            svc,
            "Deep dive",
            session_id=created.id,
            request_id="req-targeted-clarify",
            followup_target={"digest_id": digest_id, "display_rank": 1},
            followup_action="deep_dive",
            chunk_size=1000,
            chunk_delay_s=0,
        )
    )
    assert session_service.pending_clarification(created.id) is None


def test_stream_events_tell_me_about_streams_general_without_digest_runner(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "stream-general-qwen.db"
    store = DigestStore(db_path)
    store.init_schema()
    session_service = SessionService(SessionStore(db_path))
    created = session_service.create_session()
    _save_session_digest(
        store,
        SessionStore(db_path),
        session_id=created.id,
        topics=["existing-topic"],
        request_id="req-existing-digest",
        ensure_session=False,
    )

    async def forbid_runner(_: DigestRequest) -> DigestResult:
        raise AssertionError("digest runner must not run for general explanation")

    svc = ChatService(
        store=store,
        workflow_runner=forbid_runner,
        session_service=session_service,
    )

    events = asyncio.run(
        _collect_stream_events(
            svc,
            "Tell me about Qwen",
            session_id=created.id,
            request_id="req-general-qwen",
            chunk_size=1000,
            chunk_delay_s=0,
        )
    )
    started = next(e for e in events if isinstance(e, StartedEvent))
    assert started.intent == "general"
    deltas = "".join(e.text for e in events if isinstance(e, DeltaEvent))
    assert "general knowledge" in deltas.lower()


def test_stream_events_self_contained_digest_replaces_pending_clarification(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "stream-replace-clarify.db"
    store = DigestStore(db_path)
    store.init_schema()
    session_service = SessionService(SessionStore(db_path))
    created = session_service.create_session()

    async def fake_streaming_runner(
        req: DigestRequest,
        *,
        session_id: str | None = None,
        request_id: str | None = None,
    ):
        del request_id
        collected = datetime(2026, 5, 17, 12, 0, tzinfo=UTC)
        run_id = store.save_run(
            requested_at=collected,
            timeframe=req.timeframe,
            topics=list(req.topics),
            connector_names=list(req.connector_names or ["juya"]),
        )
        if session_id is not None:
            with sqlite3.connect(db_path) as conn:
                conn.execute(
                    "UPDATE runs SET session_id = ? WHERE id = ?",
                    (session_id, run_id),
                )
                conn.commit()
        digest = Digest(
            generated_at=collected,
            entries=[],
            topics=list(req.topics),
            timeframe=req.timeframe,
        )
        store.save_digest(run_id, digest)
        yield "", True, DigestResult(
            request=req,
            digest=digest,
            run_id=run_id,
            markdown="digest",
            text="digest",
            ranked_items=[],
            warnings=[],
            errors=[],
            started_at=collected,
            finished_at=collected,
        )

    svc = ChatService(
        store=store,
        workflow_runner=fake_streaming_runner,
        streaming_workflow_runner=fake_streaming_runner,
        session_service=session_service,
    )

    asyncio.run(
        _collect_stream_events(
            svc,
            "What about agents",
            session_id=created.id,
            request_id="req-clarify-agents",
            chunk_size=1000,
            chunk_delay_s=0,
        )
    )
    assert session_service.pending_clarification(created.id) is not None
    assert session_service.pending_clarification(created.id)["topic"] == "agents"

    asyncio.run(
        _collect_stream_events(
            svc,
            "Recent Llama updates",
            session_id=created.id,
            request_id="req-replace-digest",
            chunk_size=1000,
            chunk_delay_s=0,
        )
    )
    pending = session_service.pending_clarification(created.id)
    assert pending is None


def _save_session_hf_digest(
    store: DigestStore,
    session_store: SessionStore,
    *,
    session_id: str,
    topics: list[str],
    request_id: str,
    ensure_session: bool = True,
    raw_snippet: str | None = "Saved snippet.",
) -> tuple[int, int]:
    collected = datetime(2026, 5, 7, 10, 0, 0, tzinfo=UTC)
    source_id = f"Org/Model-{topics[0]}"
    item = NewsItem(
        source=SourceKind.HUGGINGFACE,
        source_id=source_id,
        url=f"https://huggingface.co/{source_id}",
        title=f"Model {topics[0]}",
        collected_at=collected,
        content_confidence=ConfidenceLevel.HIGH,
        raw_snippet=raw_snippet,
        source_evidence={"trending_score": 88.0, "downloads_30d": 100},
    )
    entry = DigestEntry(
        source_kind=SourceKind.HUGGINGFACE,
        source_id=source_id,
        title=item.title,
        source_name="Hugging Face",
        source_url=item.url,
        summary="HF summary",
        why_it_matters="why",
        background_knowledge="bg",
        follow_up_action=FollowUpAction.READ,
    )
    digest = Digest(
        generated_at=collected,
        entries=[entry],
        topics=topics,
        timeframe="today",
    )
    run_id = store.save_run(
        requested_at=collected,
        timeframe="today",
        topics=topics,
        connector_names=["huggingface"],
    )
    with sqlite3.connect(store.db_path) as conn:
        conn.execute(
            "UPDATE runs SET session_id = ? WHERE id = ?",
            (session_id, run_id),
        )
        conn.commit()
    store.save_connector_result(run_id, ConnectorResult(items=[item], warnings=[]))
    store.save_ranked_items(run_id, [RankedItem(item=item, score_total=1.0, selected=True)])
    store.save_digest(run_id, digest)
    digest_id = store.get_digest_id_for_run(run_id)
    assert digest_id is not None
    if ensure_session:
        session_store.create_session(session_id)
    user_message_id = session_store.insert_message(
        session_id,
        role="user",
        content="digest please",
    )
    session_store.create_request(
        session_id,
        request_id,
        user_message_id=user_message_id,
        correlation_id=f"corr-{request_id}",
    )
    session_store.update_request_run_id(session_id, request_id, run_id)
    session_store.mark_terminal(session_id, request_id, status="succeeded")
    return run_id, digest_id


def test_targeted_deep_dive_hf_returns_family_card(tmp_path: Path) -> None:
    db_path = tmp_path / "targeted-deep-dive-hf.db"
    store = DigestStore(db_path)
    store.init_schema()
    session_store = SessionStore(db_path)
    session_service = SessionService(session_store)
    created = session_service.create_session()
    _run_id, digest_id = _save_session_hf_digest(
        store,
        session_store,
        session_id=created.id,
        topics=["hf-card"],
        request_id="req-hf",
        ensure_session=False,
    )

    async def unused_runner(_: DigestRequest) -> DigestResult:
        raise AssertionError("digest runner must not run")

    svc = ChatService(
        store=store,
        workflow_runner=unused_runner,
        session_service=session_service,
    )

    events = asyncio.run(
        _collect_stream_events(
            svc,
            "Deep dive",
            session_id=created.id,
            request_id="req-deep-dive",
            followup_target={"digest_id": digest_id, "display_rank": 1},
            followup_action="deep_dive",
            chunk_size=1000,
            chunk_delay_s=0,
        )
    )
    deltas = "".join(e.text for e in events if isinstance(e, DeltaEvent))
    assert "Rank 1" in deltas
    assert "Model hf-card" in deltas
    assert "configured language model" not in deltas


def test_targeted_deep_dive_older_digest_does_not_fetch(tmp_path: Path) -> None:
    db_path = tmp_path / "targeted-deep-dive-old.db"
    store = DigestStore(db_path)
    store.init_schema()
    session_store = SessionStore(db_path)
    session_service = SessionService(session_store)
    created = session_service.create_session()
    _old_run, old_digest_id = _save_session_hf_digest(
        store,
        session_store,
        session_id=created.id,
        topics=["older-hf"],
        request_id="req-old-hf",
        ensure_session=False,
    )
    _new_run, _new_digest_id = _save_session_hf_digest(
        store,
        session_store,
        session_id=created.id,
        topics=["newer-hf"],
        request_id="req-new-hf",
        ensure_session=False,
    )

    factory = MagicMock(return_value=MagicMock())

    svc = ChatService(
        store=store,
        workflow_runner=AsyncMock(),
        session_service=session_service,
        huggingface_connector_factory=factory,
    )

    events = asyncio.run(
        _collect_stream_events(
            svc,
            "Deep dive",
            session_id=created.id,
            request_id="req-old-deep-dive",
            followup_target={"digest_id": old_digest_id, "display_rank": 1},
            followup_action="deep_dive",
            chunk_size=1000,
            chunk_delay_s=0,
        )
    )
    deltas = "".join(e.text for e in events if isinstance(e, DeltaEvent))
    assert "saved with this digest" in deltas.lower()
    factory.assert_not_called()


def test_targeted_deep_dive_latest_digest_fetches_once(tmp_path: Path) -> None:
    db_path = tmp_path / "targeted-deep-dive-fetch.db"
    store = DigestStore(db_path)
    store.init_schema()
    session_store = SessionStore(db_path)
    session_service = SessionService(session_store)
    created = session_service.create_session()
    _run_id, digest_id = _save_session_hf_digest(
        store,
        session_store,
        session_id=created.id,
        topics=["latest-hf"],
        request_id="req-latest-hf",
        ensure_session=False,
    )
    ctx = store.get_followup_context_for_digest(digest_id)
    assert ctx is not None
    base_item = ctx.news_items[0]
    enriched = NewsItem(
        source=base_item.source,
        source_id=base_item.source_id,
        url=base_item.url,
        title=base_item.title,
        collected_at=base_item.collected_at,
        content_confidence=ConfidenceLevel.HIGH,
        raw_snippet="Live README.",
        source_evidence={
            "trending_score": 88.0,
            "downloads_30d": 100,
            "model_card_live_fetched": True,
        },
    )
    mock_connector = MagicMock()
    mock_connector.enrich_news_item = AsyncMock(return_value=(enriched, []))
    mock_connector.aclose = AsyncMock()
    factory = MagicMock(return_value=mock_connector)

    svc = ChatService(
        store=store,
        workflow_runner=AsyncMock(),
        session_service=session_service,
        huggingface_connector_factory=factory,
    )

    events = asyncio.run(
        _collect_stream_events(
            svc,
            "Deep dive",
            session_id=created.id,
            request_id="req-fetch-deep-dive",
            followup_target={"digest_id": digest_id, "display_rank": 1},
            followup_action="deep_dive",
            chunk_size=1000,
            chunk_delay_s=0,
        )
    )
    deltas = "".join(e.text for e in events if isinstance(e, DeltaEvent))
    assert "Live README." in deltas
    assert "after digest" in deltas.lower()
    factory.assert_called_once()
    mock_connector.enrich_news_item.assert_awaited_once()


def test_targeted_deep_dive_cleans_kimi_style_card_and_reuses_it(tmp_path: Path) -> None:
    db_path = tmp_path / "targeted-kimi-card.db"
    store = DigestStore(db_path)
    store.init_schema()
    session_store = SessionStore(db_path)
    session_service = SessionService(session_store)
    created = session_service.create_session()
    _run_id, digest_id = _save_session_hf_digest(
        store,
        session_store,
        session_id=created.id,
        topics=["kimi"],
        request_id="req-kimi",
        ensure_session=False,
        raw_snippet=None,
    )
    readme = """\
<div align="center"><img src="assets/kimi-logo.png" alt="logo"></div>
<a href="https://img.shields.io/badge/Chat-Kimi"><img alt="Chat" src="badge.svg"></a>
<p>Kimi K3.1 Pro is an open-weight model.</p>
<table><tr><td><strong>Architecture</strong></td><td>Mixture-of-Experts</td></tr></table>
"""
    loads: list[str] = []

    def fake_load(repo_id: str) -> SimpleNamespace:
        loads.append(repo_id)
        return SimpleNamespace(content=readme)

    def factory() -> HuggingFaceConnector:
        return HuggingFaceConnector(load_model_card=fake_load)

    svc = ChatService(
        store=store,
        workflow_runner=AsyncMock(),
        session_service=session_service,
        huggingface_connector_factory=factory,
    )

    async def ask(request_id: str) -> str:
        events = await _collect_stream_events(
            svc,
            "Deep dive",
            session_id=created.id,
            request_id=request_id,
            followup_target={"digest_id": digest_id, "display_rank": 1},
            followup_action="deep_dive",
            chunk_size=4000,
            chunk_delay_s=0,
        )
        return "".join(event.text for event in events if isinstance(event, DeltaEvent))

    first = asyncio.run(ask("req-kimi-first"))
    second = asyncio.run(ask("req-kimi-second"))

    assert loads == ["Org/Model-kimi"]
    for text in (first, second):
        assert "Kimi K3.1 Pro is an open-weight model." in text
        assert "**Architecture**" in text
        assert "Mixture-of-Experts" in text
        assert "<div" not in text
        assert "kimi-logo.png" not in text
        assert "| Trending" in text and "88" in text
        assert "after digest" in text.lower()
        assert "popularity, not" in text


def test_targeted_ask_calls_generate_followup_reply_without_fetch(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "targeted-ask-model.db"
    store = DigestStore(db_path)
    store.init_schema()
    session_store = SessionStore(db_path)
    session_service = SessionService(session_store)
    created = session_service.create_session()
    _run_id, digest_id = _save_session_hf_digest(
        store,
        session_store,
        session_id=created.id,
        topics=["ask-hf"],
        request_id="req-ask-hf",
        ensure_session=False,
    )

    factory = MagicMock(return_value=MagicMock())
    calls: list[dict[str, object]] = []

    class _Model:
        def generate_followup_reply(self, *, question: str, grounding: dict) -> str:
            calls.append({"question": question, "grounding": grounding})
            return "Grounded answer."

    svc = ChatService(
        store=store,
        workflow_runner=AsyncMock(),
        session_service=session_service,
        chat_model=_Model(),
        huggingface_connector_factory=factory,
    )

    events = asyncio.run(
        _collect_stream_events(
            svc,
            "What is the download count?",
            session_id=created.id,
            request_id="req-ask",
            followup_target={"digest_id": digest_id, "display_rank": 1},
            followup_action="ask",
            chunk_size=1000,
            chunk_delay_s=0,
        )
    )
    deltas = "".join(e.text for e in events if isinstance(e, DeltaEvent))
    assert deltas == "Grounded answer."
    assert len(calls) == 1
    grounding = calls[0]["grounding"]
    assert "entries" not in grounding
    assert "ranked_items" not in grounding
    assert "news_items" not in grounding
    factory.assert_not_called()


def test_targeted_ask_without_model_returns_card_and_unavailable_note(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "targeted-ask-fallback.db"
    store = DigestStore(db_path)
    store.init_schema()
    session_store = SessionStore(db_path)
    session_service = SessionService(session_store)
    created = session_service.create_session()
    _run_id, digest_id = _save_session_hf_digest(
        store,
        session_store,
        session_id=created.id,
        topics=["ask-fallback"],
        request_id="req-ask-fallback",
        ensure_session=False,
    )

    svc = ChatService(
        store=store,
        workflow_runner=AsyncMock(),
        session_service=session_service,
    )

    events = asyncio.run(
        _collect_stream_events(
            svc,
            "What is trending?",
            session_id=created.id,
            request_id="req-ask-fallback-send",
            followup_target={"digest_id": digest_id, "display_rank": 1},
            followup_action="ask",
            chunk_size=1000,
            chunk_delay_s=0,
        )
    )
    deltas = "".join(e.text for e in events if isinstance(e, DeltaEvent))
    assert "Rank 1" in deltas
    assert "Question-specific answering is unavailable." in deltas


def test_targeted_ask_unconfigured_proxy_completes(
    tmp_path: Path,
) -> None:
    from ai_news_agent.credentials import CredentialsProvider
    from ai_news_agent.services.composition import _LazyLlmProxy, _LlmConfigHolder

    db_path = tmp_path / "targeted-ask-proxy.db"
    store = DigestStore(db_path)
    store.init_schema()
    session_store = SessionStore(db_path)
    session_service = SessionService(session_store)
    created = session_service.create_session()
    _run_id, digest_id = _save_session_hf_digest(
        store,
        session_store,
        session_id=created.id,
        topics=["ask-proxy"],
        request_id="req-ask-proxy",
        ensure_session=False,
    )
    holder = _LlmConfigHolder(CredentialsProvider(db_path))
    svc = ChatService(
        store=store,
        workflow_runner=AsyncMock(),
        session_service=session_service,
        chat_model=_LazyLlmProxy(holder),
    )

    events = asyncio.run(
        _collect_stream_events(
            svc,
            "What is the download count?",
            session_id=created.id,
            request_id="req-ask-proxy-send",
            followup_target={"digest_id": digest_id, "display_rank": 1},
            followup_action="ask",
            chunk_size=1000,
            chunk_delay_s=0,
        )
    )
    deltas = "".join(e.text for e in events if isinstance(e, DeltaEvent))
    assert "Question-specific answering is unavailable." in deltas
    assert any(isinstance(e, DoneEvent) for e in events)
    record = session_service.get_request(created.id, "req-ask-proxy-send")
    assert record is not None
    assert record.status == "succeeded"


def test_targeted_ask_unexpected_value_error_leaves_request_active(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "targeted-ask-value-error.db"
    store = DigestStore(db_path)
    store.init_schema()
    session_store = SessionStore(db_path)
    session_service = SessionService(session_store)
    created = session_service.create_session()
    _run_id, digest_id = _save_session_hf_digest(
        store,
        session_store,
        session_id=created.id,
        topics=["ask-bad"],
        request_id="req-ask-bad",
        ensure_session=False,
    )

    class _RaisingModel:
        def generate_followup_reply(self, *, question: str, grounding: dict) -> str:
            del question, grounding
            raise ValueError("unexpected failure")

    svc = ChatService(
        store=store,
        workflow_runner=AsyncMock(),
        session_service=session_service,
        chat_model=_RaisingModel(),
    )

    with pytest.raises(ValueError, match="unexpected failure"):
        asyncio.run(
            _collect_stream_events(
                svc,
                "Why?",
                session_id=created.id,
                request_id="req-ask-bad-send",
                followup_target={"digest_id": digest_id, "display_rank": 1},
                followup_action="ask",
                chunk_size=1000,
                chunk_delay_s=0,
            )
        )
    record = session_service.get_request(created.id, "req-ask-bad-send")
    assert record is not None
    assert record.status == "active"


def test_llm_config_holder_rebuilds_when_env_model_or_endpoint_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ai_news_agent.credentials import CredentialsProvider
    from ai_news_agent.services import composition
    from ai_news_agent.services.composition import _LlmConfigHolder

    db_path = tmp_path / "holder-env-cache.db"
    DigestStore(db_path).init_schema()
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-env")
    monkeypatch.setenv("OPENAI_MODEL", "model-a")
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    built: list[tuple[str, str | None, str | None]] = []

    def fake_chat(*, api_key, base_url, model, guard=None):
        built.append(("chat", model, base_url))
        return object()

    def fake_tool(*, api_key, base_url, model, guard=None):
        built.append(("tool", model, base_url))
        return object()

    monkeypatch.setattr(composition, "build_chat_model", fake_chat)
    monkeypatch.setattr(composition, "build_tool_chat_model", fake_tool)
    holder = _LlmConfigHolder(CredentialsProvider(db_path))

    first, _ = holder.get()
    again, _ = holder.get()
    assert again is first
    assert built == [("chat", "model-a", None), ("tool", "model-a", None)]

    monkeypatch.setenv("OPENAI_MODEL", "model-b")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://b.example/v1")
    updated, _ = holder.get()

    assert updated is not first
    assert built[-2:] == [
        ("chat", "model-b", "https://b.example/v1"),
        ("tool", "model-b", "https://b.example/v1"),
    ]


def test_general_answer_delegates_through_lazy_proxy(
    tmp_path: Path,
) -> None:
    from ai_news_agent.services.composition import _LazyLlmProxy

    db_path = tmp_path / "general-lazy-proxy.db"
    store = DigestStore(db_path)
    store.init_schema()
    session_service = SessionService(SessionStore(db_path))
    created = session_service.create_session()
    _save_session_digest(
        store,
        SessionStore(db_path),
        session_id=created.id,
        topics=["ctx"],
        request_id="req-ctx",
        ensure_session=False,
    )

    class _Inner:
        def generate_general_answer(self, *, question: str) -> str:
            assert "Qwen" in question
            return "Delegated answer."

        def interpret_conversation(self, *args, **kwargs) -> dict:
            del args, kwargs
            return {
                "intent": "general",
                "question": "Tell me about Qwen",
            }

    holder = MagicMock()
    holder.get.return_value = (_Inner(), None)
    proxy = _LazyLlmProxy(holder)

    svc = ChatService(
        store=store,
        workflow_runner=AsyncMock(),
        session_service=session_service,
        conversation_model=proxy,
    )

    events = asyncio.run(
        _collect_stream_events(
            svc,
            "Tell me about Qwen",
            session_id=created.id,
            request_id="req-general-proxy",
            chunk_size=1000,
            chunk_delay_s=0,
        )
    )
    deltas = "".join(e.text for e in events if isinstance(e, DeltaEvent))
    assert "Delegated answer." in deltas
    assert "General knowledge" in deltas
    record = session_service.get_request(created.id, "req-general-proxy")
    assert record is not None
    assert record.status == "succeeded"


def test_general_answer_unconfigured_lazy_proxy_uses_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ai_news_agent.credentials import CredentialsProvider
    from ai_news_agent.services import chat as chat_module
    from ai_news_agent.services.composition import _LazyLlmProxy, _LlmConfigHolder
    from ai_news_agent.services.conversation import ConversationDecision

    db_path = tmp_path / "general-unconfigured-proxy.db"
    store = DigestStore(db_path)
    store.init_schema()
    session_service = SessionService(SessionStore(db_path))
    created = session_service.create_session()
    _save_session_digest(
        store,
        SessionStore(db_path),
        session_id=created.id,
        topics=["ctx2"],
        request_id="req-ctx2",
        ensure_session=False,
    )
    holder = _LlmConfigHolder(CredentialsProvider(db_path))

    def fake_interpret(*_args, **_kwargs):
        return ConversationDecision(intent="general", question="What is RAG?")

    monkeypatch.setattr(chat_module, "interpret_message", fake_interpret)

    svc = ChatService(
        store=store,
        workflow_runner=AsyncMock(),
        session_service=session_service,
        conversation_model=_LazyLlmProxy(holder),
    )

    events = asyncio.run(
        _collect_stream_events(
            svc,
            "What is RAG?",
            session_id=created.id,
            request_id="req-general-fallback",
            chunk_size=1000,
            chunk_delay_s=0,
        )
    )
    deltas = "".join(e.text for e in events if isinstance(e, DeltaEvent))
    assert "general knowledge" in deltas.lower()
    assert "Configured" in deltas or "configured" in deltas
    record = session_service.get_request(created.id, "req-general-fallback")
    assert record is not None
    assert record.status == "succeeded"


def test_stream_events_repeat_replace_source_applies_destination_cap(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ai_news_agent.services import chat as chat_module
    from ai_news_agent.source_settings import SourceSettingsService

    db_path = tmp_path / "stream-repeat-apply-cap.db"
    store = DigestStore(db_path)
    store.init_schema()
    session_store = SessionStore(db_path)
    session_service = SessionService(session_store)
    created = session_service.create_session()
    settings = SourceSettingsService(db_path)
    settings.save_profile("huggingface", {"item_count": 7, "pipeline_tag": None})

    stored_request = DigestRequest(
        topics=["agents"],
        timeframe="today",
        connector_names=["github"],
        source_item_counts={"github": 3},
        output_language="en",
    )
    run_id = _save_session_digest(
        store,
        session_store,
        session_id=created.id,
        topics=["agents"],
        request_id="req-original-cap",
        ensure_session=False,
    )
    from ai_news_agent.services.conversation import request_metadata, request_payload

    original = session_store.get_request(created.id, "req-original-cap")
    assert original is not None
    session_service.set_request_interpretation(
        created.id,
        "req-original-cap",
        {
            "intent": "digest",
            "request": request_payload(stored_request),
            "public": request_metadata(stored_request),
        },
    )

    def fail_interpret(*_args, **_kwargs):  # noqa: ANN002, ANN003
        raise AssertionError("repeat must not re-interpret the message")

    monkeypatch.setattr(chat_module, "interpret_message", fail_interpret)

    seen: list[DigestRequest] = []
    svc = ChatService(
        store=store,
        workflow_runner=_repeat_streaming_runner(store, db_path, seen),
        streaming_workflow_runner=_repeat_streaming_runner(store, db_path, seen),
        session_service=session_service,
        source_settings_service=settings,
    )

    asyncio.run(
        _collect_stream_events(
            svc,
            "Try Hugging Face instead",
            session_id=created.id,
            request_id="req-repeat-apply",
            repeat_of_user_message_id=original.user_message_id,
            replace_source="huggingface",
            chunk_size=1000,
            chunk_delay_s=0,
        )
    )

    assert len(seen) == 1
    repeated = seen[0]
    assert repeated.connector_names == ["huggingface"]
    assert repeated.source_item_counts == {"huggingface": 7}
    assert repeated.topics == ["agents"]
    assert repeated.timeframe == "today"


def test_stream_events_followup_uses_session_context_not_shared_or_other_session(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "stream-followup.db"
    store = DigestStore(db_path)
    store.init_schema()
    session_store = SessionStore(db_path)
    session_service = SessionService(session_store)

    shared_run_id = _save_session_digest(
        store,
        session_store,
        session_id="unused-for-shared",
        topics=["shared-latest"],
        request_id="req-shared",
    )
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "UPDATE runs SET session_id = NULL WHERE id = ?",
            (shared_run_id,),
        )
        conn.commit()

    session_a = session_service.create_session()
    session_b = session_service.create_session()
    _save_session_digest(
        store,
        session_store,
        session_id=session_a.id,
        topics=["session-a-topic"],
        request_id="req-a",
        ensure_session=False,
    )
    _save_session_digest(
        store,
        session_store,
        session_id=session_b.id,
        topics=["session-b-topic"],
        request_id="req-b",
        ensure_session=False,
    )

    async def unused_runner(_: DigestRequest) -> DigestResult:
        raise AssertionError("digest runner must not run for follow-up")

    svc = ChatService(
        store=store,
        workflow_runner=unused_runner,
        session_service=session_service,
    )

    events = asyncio.run(
        _collect_stream_events(
            svc,
            "list sources",
            session_id=session_b.id,
            request_id="req-followup-b",
            chunk_size=1000,
            chunk_delay_s=0,
        )
    )

    deltas = [e.text for e in events if isinstance(e, DeltaEvent)]
    joined = "".join(deltas)
    assert "session-b-topic" in joined or "Repo session-b-topic" in joined
    assert "session-a-topic" not in joined
    assert "shared-latest" not in joined
    assert any(isinstance(e, DoneEvent) for e in events)
    done = next(e for e in events if isinstance(e, DoneEvent))
    assert done.path == "followup"


def test_stream_events_session_followup_uses_interface_router_tool_agent(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "router-followup.db"
    store = DigestStore(db_path)
    store.init_schema()
    session_store = SessionStore(db_path)
    session_service = SessionService(session_store)
    created = session_service.create_session()
    _save_session_digest(
        store,
        session_store,
        session_id=created.id,
        topics=["router-topic"],
        request_id="req-router",
        ensure_session=False,
    )

    router = _SessionFollowupRouter(text="router tool answer")

    async def unused_runner(_: DigestRequest) -> DigestResult:
        raise AssertionError("digest runner must not run for follow-up")

    svc = ChatService(
        store=store,
        workflow_runner=unused_runner,
        session_service=session_service,
        interface_router=router,
    )

    events = asyncio.run(
        _collect_stream_events(
            svc,
            "Why does the top item matter for my team?",
            session_id=created.id,
            request_id="req-router-followup",
            chunk_size=1000,
            chunk_delay_s=0,
        )
    )

    joined = "".join(e.text for e in events if isinstance(e, DeltaEvent))
    assert "router tool answer" in joined
    assert len(router.calls) == 1
    assert router.calls[0]["session_id"] == created.id
    assert router.calls[0]["message"] == "Why does the top item matter for my team?"
    assert any(isinstance(e, DoneEvent) for e in events)


def test_stream_events_session_structured_followup_skips_interface_router(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "router-structured.db"
    store = DigestStore(db_path)
    store.init_schema()
    session_store = SessionStore(db_path)
    session_service = SessionService(session_store)
    created = session_service.create_session()
    _save_session_digest(
        store,
        session_store,
        session_id=created.id,
        topics=["router-topic"],
        request_id="req-router-structured",
        ensure_session=False,
    )

    router = _SessionFollowupRouter()

    async def unused_runner(_: DigestRequest) -> DigestResult:
        raise AssertionError("digest runner must not run for follow-up")

    svc = ChatService(
        store=store,
        workflow_runner=unused_runner,
        session_service=session_service,
        interface_router=router,
    )

    events = asyncio.run(
        _collect_stream_events(
            svc,
            "show sources",
            session_id=created.id,
            request_id="req-router-structured-followup",
            chunk_size=1000,
            chunk_delay_s=0,
        )
    )

    joined = "".join(e.text for e in events if isinstance(e, DeltaEvent))
    assert "https://example.com/router-topic" in joined
    assert router.calls == []


def test_stream_events_digest_failure_emits_error_without_raw_exception_detail(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "stream-failure.db"
    store = DigestStore(db_path)
    store.init_schema()
    session_service = SessionService(SessionStore(db_path))
    created = session_service.create_session()

    async def failing_runner(_: DigestRequest, *, session_id: str | None = None):
        yield "Collecting items…", False, None
        raise RuntimeError("secret internal db password leak")

    svc = ChatService(
        store=store,
        workflow_runner=failing_runner,
        streaming_workflow_runner=failing_runner,
        session_service=session_service,
    )

    events = asyncio.run(
        _collect_stream_events(
            svc,
            "Give me today's AI digest",
            session_id=created.id,
            request_id="req-fail",
            chunk_size=1000,
            chunk_delay_s=0,
        )
    )

    error = next(e for e in events if isinstance(e, ErrorEvent))
    assert error.code == "workflow_error"
    assert "password" not in error.message
    assert "secret" not in error.message

    row = SessionStore(db_path).get_request(created.id, "req-fail")
    assert row is not None
    assert row.status == "failed"
    assert row.error_code == "workflow_error"
    assert row.error_message == error.message
    assert row.error_message is not None
    assert "password" not in row.error_message


async def _collect_stream_events_with_cancel(
    service: ChatService,
    message: str,
    *,
    session_id: str,
    session_service: SessionService,
    request_id: str,
    gate: asyncio.Event,
) -> list:
    events: list = []

    async def fake_streaming(_: DigestRequest, *, session_id: str | None = None):
        yield "Collecting items…", False, None
        await gate.wait()
        now = datetime(2026, 5, 17, 12, 0, tzinfo=UTC)
        req = DigestRequest(topics=["AI"])
        yield "", True, DigestResult(
            request=req,
            digest=None,
            run_id=999,
            markdown="should not persist",
            text="should not persist",
            ranked_items=[],
            warnings=[],
            errors=[],
            started_at=now,
            finished_at=now,
        )

    service._streaming_workflow_runner = fake_streaming  # noqa: SLF001
    service._workflow_runner = fake_streaming  # noqa: SLF001

    collect_task = asyncio.create_task(
        _collect_stream_events(
            service,
            message,
            session_id=session_id,
            request_id=request_id,
            chunk_size=1000,
            chunk_delay_s=0,
        )
    )
    await asyncio.sleep(0.05)
    session_service.cancel_request(session_id, request_id)
    gate.set()
    return await collect_task


def test_stream_events_cooperative_cancel_emits_error_without_digest_persist(
    tmp_path: Path,
) -> None:
    from ai_news_agent.services.session_service import CANCELLED_ASSISTANT_MESSAGE

    db_path = tmp_path / "stream-cancel.db"
    store = DigestStore(db_path)
    store.init_schema()
    session_service = SessionService(SessionStore(db_path))
    created = session_service.create_session()
    gate = asyncio.Event()

    svc = ChatService(
        store=store,
        workflow_runner=lambda _: None,
        session_service=session_service,
    )

    events = asyncio.run(
        _collect_stream_events_with_cancel(
            svc,
            "Give me today's AI digest",
            session_id=created.id,
            session_service=session_service,
            request_id="req-cancel",
            gate=gate,
        )
    )

    error = next(e for e in events if isinstance(e, ErrorEvent))
    assert error.code == "cancelled"
    assert error.message == CANCELLED_ASSISTANT_MESSAGE
    assert not any(isinstance(e, DigestEvent) for e in events)
    assert not any(isinstance(e, DoneEvent) for e in events)

    row = SessionStore(db_path).get_request(created.id, "req-cancel")
    assert row is not None
    assert row.status == "cancelled"
    assert row.run_id is None


def test_stream_events_terminal_replay_returns_stored_outcome_without_rerun(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "stream-replay.db"
    store = DigestStore(db_path)
    store.init_schema()
    session_service = SessionService(SessionStore(db_path))
    created = session_service.create_session()

    run_calls: list[str] = []

    async def counting_runner(_: DigestRequest, *, session_id: str | None = None):
        run_calls.append(session_id or "")
        yield "", True, None

    svc = ChatService(
        store=store,
        workflow_runner=counting_runner,
        streaming_workflow_runner=counting_runner,
        session_service=session_service,
    )

    first = asyncio.run(
        _collect_stream_events(
            svc,
            "list sources",
            session_id=created.id,
            request_id="req-replay",
            chunk_size=1000,
            chunk_delay_s=0,
        )
    )
    assert any(isinstance(e, DoneEvent) for e in first)
    assert run_calls == []

    replay = asyncio.run(
        _collect_stream_events(
            svc,
            "list sources",
            session_id=created.id,
            request_id="req-replay",
            chunk_size=1000,
            chunk_delay_s=0,
        )
    )

    assert any(isinstance(e, StartedEvent) for e in replay)
    assert any(isinstance(e, DeltaEvent) for e in replay)
    assert any(isinstance(e, DoneEvent) for e in replay)
    assert run_calls == []
    assert len(SessionStore(db_path).list_messages(created.id)) == 2


def test_stream_events_digest_deltas_and_persistence_use_markdown(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "stream-digest-markdown.db"
    store = DigestStore(db_path)
    store.init_schema()
    session_service = SessionService(SessionStore(db_path))
    created = session_service.create_session()
    warning = _bilibili_anti_bot_warning()
    notice = warning.message
    markdown = f"⚠ {notice}\n\n# Authoritative Markdown\n"
    plain_text = "Plain text body\n"
    now = datetime(2026, 5, 17, 12, 0, tzinfo=UTC)
    digest = Digest(
        generated_at=now,
        entries=[],
        topics=["AI"],
        timeframe="today",
    )

    async def markdown_streaming_runner(
        req: DigestRequest,
        *,
        session_id: str | None = None,
        request_id: str | None = None,
    ):
        del request_id
        yield "Collecting items…", False, None
        run_id = store.save_run(
            requested_at=now,
            timeframe=req.timeframe,
            topics=list(req.topics),
            connector_names=list(req.connector_names or ["github"]),
            session_id=session_id,
        )
        store.save_digest(run_id, digest)
        yield "", True, DigestResult(
            request=req,
            digest=digest,
            run_id=run_id,
            markdown=markdown,
            text=plain_text,
            ranked_items=[],
            warnings=[warning],
            errors=[],
            started_at=now,
            finished_at=now,
        )

    svc = ChatService(
        store=store,
        workflow_runner=lambda _: None,
        streaming_workflow_runner=markdown_streaming_runner,
        session_service=session_service,
    )

    first = asyncio.run(
        _collect_stream_events(
            svc,
            "Give me today's AI digest",
            session_id=created.id,
            request_id="req-md-digest",
            chunk_size=1000,
            chunk_delay_s=0,
        )
    )

    joined = "".join(e.text for e in first if isinstance(e, DeltaEvent))
    digest_event = next(e for e in first if isinstance(e, DigestEvent))
    assert joined == markdown
    assert digest_event.markdown == markdown
    assert joined != plain_text
    assert digest_event.markdown != plain_text

    messages = SessionStore(db_path).list_messages(created.id)
    assistant = messages[-1]
    assert assistant.role == "assistant"
    assert assistant.content == markdown

    replay = asyncio.run(
        _collect_stream_events(
            svc,
            "Give me today's AI digest",
            session_id=created.id,
            request_id="req-md-digest",
            chunk_size=1000,
            chunk_delay_s=0,
        )
    )
    replay_joined = "".join(e.text for e in replay if isinstance(e, DeltaEvent))
    replay_digest = next(e for e in replay if isinstance(e, DigestEvent))
    assert replay_joined == markdown
    assert replay_digest.markdown == markdown


def test_stream_events_terminal_digest_replay_emits_digest_event(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "stream-digest-replay.db"
    store = DigestStore(db_path)
    store.init_schema()
    session_store = SessionStore(db_path)
    session_service = SessionService(session_store)
    created = session_service.create_session()
    run_id = _save_session_digest(
        store,
        session_store,
        session_id=created.id,
        topics=["replay-topic"],
        request_id="req-digest-replay",
        ensure_session=False,
    )
    assistant_id = session_store.insert_message(
        created.id,
        role="assistant",
        content="Rendered digest markdown",
        run_id=run_id,
    )
    session_store.mark_terminal(
        created.id,
        "req-digest-replay",
        status="succeeded",
        assistant_message_id=assistant_id,
    )

    async def forbidden_runner(_: DigestRequest, *, session_id: str | None = None):
        raise AssertionError("digest runner must not run on replay")

    svc = ChatService(
        store=store,
        workflow_runner=forbidden_runner,
        streaming_workflow_runner=forbidden_runner,
        session_service=session_service,
    )

    replay = asyncio.run(
        _collect_stream_events(
            svc,
            "digest please",
            session_id=created.id,
            request_id="req-digest-replay",
            chunk_size=1000,
            chunk_delay_s=0,
        )
    )

    assert any(isinstance(e, StartedEvent) for e in replay)
    assert any(isinstance(e, DeltaEvent) for e in replay)
    digest_events = [e for e in replay if isinstance(e, DigestEvent)]
    assert len(digest_events) == 1
    assert digest_events[0].run_id == run_id
    assert digest_events[0].digest is not None
    assert digest_events[0].markdown == "Rendered digest markdown"
    done = next(e for e in replay if isinstance(e, DoneEvent))
    assert done.path == "digest"
    assert done.run_id == run_id


def test_stream_events_followup_cancel_emits_cancelled_error(
    tmp_path: Path,
) -> None:
    from ai_news_agent.services.session_service import CANCELLED_ASSISTANT_MESSAGE

    db_path = tmp_path / "stream-followup-cancel.db"
    store = DigestStore(db_path)
    store.init_schema()
    session_service = SessionService(SessionStore(db_path))
    created = session_service.create_session()
    gate = asyncio.Event()

    async def unused_runner(_: DigestRequest, *, session_id: str | None = None):
        raise AssertionError("digest runner must not run")

    svc = ChatService(
        store=store,
        workflow_runner=unused_runner,
        session_service=session_service,
    )

    async def slow_followup(
        session_id: str,
        message: str,
        **kwargs: object,
    ) -> str:
        del session_id, message, kwargs
        await gate.wait()
        return "too late"

    svc._handle_session_followup_message_async = slow_followup  # noqa: SLF001

    async def run() -> list:
        collect_task = asyncio.create_task(
            _collect_stream_events(
                svc,
                "show sources",
                session_id=created.id,
                request_id="req-cancel-followup",
                chunk_size=1000,
                chunk_delay_s=0,
            )
        )
        await asyncio.sleep(0.05)
        session_service.cancel_request(created.id, "req-cancel-followup")
        gate.set()
        return await collect_task

    events = asyncio.run(run())
    error = next(e for e in events if isinstance(e, ErrorEvent))
    assert error.code == "cancelled"
    assert error.message == CANCELLED_ASSISTANT_MESSAGE
    assert not any(isinstance(e, DoneEvent) for e in events)

    row = SessionStore(db_path).get_request(created.id, "req-cancel-followup")
    assert row is not None
    assert row.status == "cancelled"


def test_stream_events_history_failure_completes_failed_and_frees_session(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "stream-history-failure.db"
    store = DigestStore(db_path)
    store.init_schema()
    session_service = SessionService(SessionStore(db_path))
    created = session_service.create_session()

    async def unused_runner(_: DigestRequest, *, session_id: str | None = None):
        raise AssertionError("digest runner must not run")

    svc = ChatService(
        store=store,
        workflow_runner=unused_runner,
        session_service=session_service,
    )

    def boom_history(_cmd):  # noqa: ANN001
        raise RuntimeError("boom-token")

    svc._handle_history_command = boom_history  # noqa: SLF001

    events = asyncio.run(
        _collect_stream_events(
            svc,
            "search history for AI",
            session_id=created.id,
            request_id="req-history-fail",
            chunk_size=1000,
            chunk_delay_s=0,
        )
    )

    error = next(e for e in events if isinstance(e, ErrorEvent))
    assert error.code == "request_failed"
    assert error.message == "Request failed."
    assert "boom-token" not in error.message
    assert not any(isinstance(e, DoneEvent) for e in events)

    row = SessionStore(db_path).get_request(created.id, "req-history-fail")
    assert row is not None
    assert row.status == "failed"
    assert row.error_code == "request_failed"

    retry = session_service.begin_request(created.id, content="Next message")
    assert retry.status == "active"


def test_stream_events_followup_failure_completes_failed_and_frees_session(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "stream-followup-failure.db"
    store = DigestStore(db_path)
    store.init_schema()
    session_service = SessionService(SessionStore(db_path))
    created = session_service.create_session()

    async def unused_runner(_: DigestRequest, *, session_id: str | None = None):
        raise AssertionError("digest runner must not run")

    svc = ChatService(
        store=store,
        workflow_runner=unused_runner,
        session_service=session_service,
    )

    async def boom_followup(
        session_id: str,
        message: str,
        **kwargs: object,
    ) -> str:
        del session_id, message, kwargs
        raise RuntimeError("boom-token")

    svc._handle_session_followup_message_async = boom_followup  # noqa: SLF001

    events = asyncio.run(
        _collect_stream_events(
            svc,
            "show sources",
            session_id=created.id,
            request_id="req-followup-fail",
            chunk_size=1000,
            chunk_delay_s=0,
        )
    )

    error = next(e for e in events if isinstance(e, ErrorEvent))
    assert error.code == "request_failed"
    assert error.message == "Request failed."
    assert "boom-token" not in error.message
    assert not any(isinstance(e, DoneEvent) for e in events)

    row = SessionStore(db_path).get_request(created.id, "req-followup-fail")
    assert row is not None
    assert row.status == "failed"
    assert row.error_code == "request_failed"

    retry = session_service.begin_request(created.id, content="Next message")
    assert retry.status == "active"


def test_stream_events_unsaved_digest_completes_failed_not_succeeded(
    tmp_path: Path,
) -> None:
    from ai_news_agent.graph.state import WorkflowError

    db_path = tmp_path / "stream-unsaved-digest.db"
    store = DigestStore(db_path)
    store.init_schema()
    session_service = SessionService(SessionStore(db_path))
    created = session_service.create_session()
    now = datetime(2026, 5, 17, 12, 0, tzinfo=UTC)
    digest = Digest(
        generated_at=now,
        entries=[],
        topics=["AI"],
        timeframe="today",
    )

    async def unsaved_runner(
        req: DigestRequest,
        *,
        session_id: str | None = None,
        request_id: str | None = None,
    ):
        del req, session_id, request_id
        yield "Saving run…", False, None
        yield "", True, DigestResult(
            request=DigestRequest(topics=["AI"]),
            digest=digest,
            run_id=None,
            markdown="# Digest\n",
            text="# Digest\n",
            ranked_items=[],
            warnings=[],
            errors=[
                WorkflowError(
                    stage="store",
                    message="persistence failed: OperationalError",
                    detail="secret-token",
                )
            ],
            started_at=now,
            finished_at=now,
        )

    svc = ChatService(
        store=store,
        workflow_runner=lambda _: None,
        streaming_workflow_runner=unsaved_runner,
        session_service=session_service,
    )

    events = asyncio.run(
        _collect_stream_events(
            svc,
            "Give me today's AI digest",
            session_id=created.id,
            request_id="req-unsaved",
            chunk_size=1000,
            chunk_delay_s=0,
        )
    )

    error = next(e for e in events if isinstance(e, ErrorEvent))
    assert error.code == "workflow_error"
    assert "persistence failed" in error.message
    assert "secret-token" not in error.message
    assert not any(isinstance(e, DoneEvent) for e in events)
    assert not any(isinstance(e, DigestEvent) for e in events)
    assert not any(isinstance(e, DeltaEvent) for e in events)

    row = SessionStore(db_path).get_request(created.id, "req-unsaved")
    assert row is not None
    assert row.status == "failed"
    assert row.error_code == "workflow_error"
    assert row.error_message == error.message
    messages = SessionStore(db_path).list_messages(created.id)
    assistant = messages[-1]
    assert assistant.role == "assistant"
    assert assistant.content == error.message
    assert assistant.run_id is None


def test_stream_events_digest_passes_request_id_to_streaming_runner(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "stream-request-id.db"
    store = DigestStore(db_path)
    store.init_schema()
    session_service = SessionService(SessionStore(db_path))
    created = session_service.create_session()
    seen: dict[str, str | None] = {"request_id": None}

    async def fake_streaming_runner(
        req: DigestRequest,
        *,
        session_id: str | None = None,
        request_id: str | None = None,
    ):
        del req
        seen["request_id"] = request_id
        assert session_id == created.id
        now = datetime(2026, 5, 17, 12, 0, tzinfo=UTC)
        yield "Collecting items…", False, None
        yield "", True, DigestResult(
            request=DigestRequest(topics=["AI"]),
            digest=None,
            run_id=None,
            markdown="ok",
            text="ok\n",
            ranked_items=[],
            warnings=[],
            errors=[],
            started_at=now,
            finished_at=now,
        )

    svc = ChatService(
        store=store,
        workflow_runner=lambda _: None,
        streaming_workflow_runner=fake_streaming_runner,
        session_service=session_service,
    )

    asyncio.run(
        _collect_stream_events(
            svc,
            "Give me today's AI digest",
            session_id=created.id,
            request_id="req-pass-id",
            chunk_size=1000,
            chunk_delay_s=0,
        )
    )

    assert seen["request_id"] == "req-pass-id"


def test_stream_events_cancel_wins_at_completion_emits_cancelled_not_done(
    tmp_path: Path,
) -> None:
    from ai_news_agent.services.session_service import CANCELLED_ASSISTANT_MESSAGE

    db_path = tmp_path / "stream-complete-cancel-race.db"
    store = DigestStore(db_path)
    store.init_schema()
    session_service = SessionService(SessionStore(db_path))
    created = session_service.create_session()
    gate = asyncio.Event()

    async def unused_runner(_: DigestRequest, *, session_id: str | None = None):
        raise AssertionError("digest runner must not run")

    svc = ChatService(
        store=store,
        workflow_runner=unused_runner,
        session_service=session_service,
    )

    async def slow_followup(
        session_id: str,
        message: str,
        **kwargs: object,
    ) -> str:
        del session_id, message, kwargs
        await gate.wait()
        return "answer after cancel"

    svc._handle_session_followup_message_async = slow_followup  # noqa: SLF001

    async def run() -> list:
        collect_task = asyncio.create_task(
            _collect_stream_events(
                svc,
                "show sources",
                session_id=created.id,
                request_id="req-complete-race",
                chunk_size=1000,
                chunk_delay_s=0,
            )
        )
        await asyncio.sleep(0.05)
        session_service.cancel_request(created.id, "req-complete-race")
        gate.set()
        return await collect_task

    events = asyncio.run(run())
    error = next(e for e in events if isinstance(e, ErrorEvent))
    assert error.code == "cancelled"
    assert error.message == CANCELLED_ASSISTANT_MESSAGE
    assert not any(isinstance(e, DoneEvent) for e in events)


def test_stream_events_history_cancel_emits_cancelled_error(
    tmp_path: Path,
) -> None:
    from ai_news_agent.services.session_service import CANCELLED_ASSISTANT_MESSAGE

    db_path = tmp_path / "stream-history-cancel.db"
    store = DigestStore(db_path)
    store.init_schema()
    session_service = SessionService(SessionStore(db_path))
    created = session_service.create_session()
    gate = asyncio.Event()

    async def unused_runner(_: DigestRequest, *, session_id: str | None = None):
        raise AssertionError("digest runner must not run")

    svc = ChatService(
        store=store,
        workflow_runner=unused_runner,
        session_service=session_service,
    )
    original_stream = svc._stream_session_text_events

    async def gating_stream(**kwargs):  # noqa: ANN003
        await gate.wait()
        async for event in original_stream(**kwargs):
            yield event

    svc._stream_session_text_events = gating_stream  # noqa: SLF001

    async def run() -> list:
        collect_task = asyncio.create_task(
            _collect_stream_events(
                svc,
                "search history for AI",
                session_id=created.id,
                request_id="req-cancel-history",
                chunk_size=1000,
                chunk_delay_s=0,
            )
        )
        await asyncio.sleep(0.05)
        session_service.cancel_request(created.id, "req-cancel-history")
        gate.set()
        return await collect_task

    events = asyncio.run(run())
    error = next(e for e in events if isinstance(e, ErrorEvent))
    assert error.code == "cancelled"
    assert error.message == CANCELLED_ASSISTANT_MESSAGE
    assert not any(isinstance(e, DoneEvent) for e in events)


def _juya_story_items(count: int) -> list[NewsItem]:
    collected = datetime(2026, 6, 16, 12, 0, tzinfo=UTC)
    return [
        NewsItem(
            source=SourceKind.JUYA,
            source_id=f"juya-story-issue-1-{i}",
            url=f"https://daily.juya.uk/2026/06/16/#story-{i}",
            title=f"story {i}",
            collected_at=collected,
            source_evidence={
                "juya_item_type": "story",
                "story_number": i,
                "issue_id": "juya-rss-issue-1",
                "issue_lead_title": "2026-06-16",
            },
        )
        for i in range(1, count + 1)
    ]


def test_stream_events_juya_all_over_twenty_skips_workflow_runner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ai_news_agent.services import chat as chat_module
    from ai_news_agent.services.conversation import ConversationDecision

    db_path = tmp_path / "juya-confirm.db"
    store = DigestStore(db_path)
    store.init_schema()
    session_service = SessionService(SessionStore(db_path))
    created = session_service.create_session()

    runner_called = False

    async def fake_streaming_runner(
        req: DigestRequest,
        *,
        session_id: str | None = None,
        request_id: str | None = None,
    ):
        del req, session_id, request_id
        nonlocal runner_called
        runner_called = True
        if False:
            yield "", False, None

    def fake_juya_factory() -> object:
        class _Conn:
            async def collect(self, _request: object) -> ConnectorResult:
                return ConnectorResult(items=_juya_story_items(21))

            async def aclose(self) -> None:
                return None

        return _Conn()

    def fake_interpret(
        _message: str,
        *,
        context: object | None = None,
        model: object | None = None,
    ) -> ConversationDecision:
        del context, model
        return ConversationDecision(
            intent="digest",
            request=DigestRequest(
                connector_names=["juya"],
                juya_item_count_all=True,
            ),
        )

    monkeypatch.setattr(chat_module, "interpret_message", fake_interpret)

    svc = ChatService(
        store=store,
        workflow_runner=fake_streaming_runner,
        streaming_workflow_runner=fake_streaming_runner,
        session_service=session_service,
        juya_connector_factory=fake_juya_factory,
    )

    events = asyncio.run(
        _collect_stream_events(
            svc,
            "Digest juya all",
            session_id=created.id,
            request_id="req-juya-confirm",
            chunk_size=1000,
            chunk_delay_s=0,
        )
    )

    assert runner_called is False
    done = next(e for e in events if isinstance(e, DoneEvent))
    assert done.path == "juya_confirmation"
    record = session_service.get_request(created.id, "req-juya-confirm")
    assert record is not None
    assert record.status == "active"
    assert record.run_id is None
    confirmation = (record.interpretation or {}).get("juya_confirmation")
    assert confirmation["story_count"] == 21
    assert confirmation["issue_number"] == "juya-rss-issue-1"


def test_stream_events_repeat_juya_all_requests_confirmation(
    tmp_path: Path,
) -> None:
    from ai_news_agent.services.conversation import request_metadata, request_payload

    db_path = tmp_path / "juya-repeat-confirm.db"
    store = DigestStore(db_path)
    store.init_schema()
    session_store = SessionStore(db_path)
    session_service = SessionService(session_store)
    created = session_service.create_session()
    stored_request = DigestRequest(
        connector_names=["juya"],
        juya_item_count_all=True,
        juya_all_confirmed=False,
    )
    _save_session_digest(
        store,
        session_store,
        session_id=created.id,
        topics=["agents"],
        request_id="req-juya-original",
        ensure_session=False,
    )
    original = session_store.get_request(created.id, "req-juya-original")
    assert original is not None
    session_service.set_request_interpretation(
        created.id,
        "req-juya-original",
        {
            "intent": "digest",
            "request": request_payload(stored_request),
            "public": request_metadata(stored_request),
        },
    )

    runner_called = False

    async def fake_streaming_runner(
        req: DigestRequest,
        *,
        session_id: str | None = None,
        request_id: str | None = None,
    ):
        del req, session_id, request_id
        nonlocal runner_called
        runner_called = True
        if False:
            yield "", False, None

    def fake_juya_factory() -> object:
        class _Conn:
            async def collect(self, _request: object) -> ConnectorResult:
                return ConnectorResult(items=_juya_story_items(21))

            async def aclose(self) -> None:
                return None

        return _Conn()

    svc = ChatService(
        store=store,
        workflow_runner=fake_streaming_runner,
        streaming_workflow_runner=fake_streaming_runner,
        session_service=session_service,
        juya_connector_factory=fake_juya_factory,
    )

    events = asyncio.run(
        _collect_stream_events(
            svc,
            "Run again",
            session_id=created.id,
            request_id="req-juya-repeat",
            repeat_of_user_message_id=original.user_message_id,
            chunk_size=1000,
            chunk_delay_s=0,
        )
    )

    assert runner_called is False
    done = next(e for e in events if isinstance(e, DoneEvent))
    assert done.path == "juya_confirmation"
    record = session_service.get_request(created.id, "req-juya-repeat")
    assert record is not None
    assert record.status == "active"
    assert record.run_id is None
    confirmation = (record.interpretation or {}).get("juya_confirmation")
    assert confirmation["story_count"] == 21


def test_stream_events_juya_all_twenty_still_runs_digest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ai_news_agent.services import chat as chat_module
    from ai_news_agent.services.conversation import ConversationDecision

    db_path = tmp_path / "juya-twenty.db"
    store = DigestStore(db_path)
    store.init_schema()
    session_service = SessionService(SessionStore(db_path))
    created = session_service.create_session()
    runner_called = False

    async def fake_streaming_runner(
        req: DigestRequest,
        *,
        session_id: str | None = None,
        request_id: str | None = None,
    ):
        del session_id, request_id
        nonlocal runner_called
        runner_called = True
        collected = datetime(2026, 5, 17, 12, 0, tzinfo=UTC)
        run_id = store.save_run(
            requested_at=collected,
            timeframe=req.timeframe,
            topics=list(req.topics),
            connector_names=list(req.connector_names or ["juya"]),
        )
        yield "", True, DigestResult(
            request=req,
            digest=None,
            run_id=run_id,
            markdown="# ok",
            text="# ok",
            ranked_items=[],
            warnings=[],
            errors=[],
            started_at=collected,
            finished_at=collected,
        )

    def fake_juya_factory() -> object:
        class _Conn:
            async def collect(self, _request: object) -> ConnectorResult:
                return ConnectorResult(items=_juya_story_items(20))

            async def aclose(self) -> None:
                return None

        return _Conn()

    def fake_interpret(
        _message: str,
        *,
        context: object | None = None,
        model: object | None = None,
    ) -> ConversationDecision:
        del context, model
        return ConversationDecision(
            intent="digest",
            request=DigestRequest(
                connector_names=["juya"],
                juya_item_count_all=True,
            ),
        )

    monkeypatch.setattr(chat_module, "interpret_message", fake_interpret)

    svc = ChatService(
        store=store,
        workflow_runner=fake_streaming_runner,
        streaming_workflow_runner=fake_streaming_runner,
        session_service=session_service,
        juya_connector_factory=fake_juya_factory,
    )

    events = asyncio.run(
        _collect_stream_events(
            svc,
            "Digest juya all",
            session_id=created.id,
            request_id="req-juya-twenty",
            chunk_size=1000,
            chunk_delay_s=0,
        )
    )

    assert runner_called is True
    assert any(isinstance(e, DoneEvent) for e in events)


def test_continue_juya_all_runs_digest_on_same_request_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ai_news_agent.services import chat as chat_module
    from ai_news_agent.services.conversation import ConversationDecision

    db_path = tmp_path / "juya-continue.db"
    store = DigestStore(db_path)
    store.init_schema()
    session_service = SessionService(SessionStore(db_path))
    created = session_service.create_session()

    async def fake_streaming_runner(
        req: DigestRequest,
        *,
        session_id: str | None = None,
        request_id: str | None = None,
    ):
        assert req.juya_all_confirmed is True
        assert request_id == "req-juya-continue"
        collected = datetime(2026, 5, 17, 12, 0, tzinfo=UTC)
        run_id = store.save_run(
            requested_at=collected,
            timeframe=req.timeframe,
            topics=list(req.topics),
            connector_names=list(req.connector_names or ["juya"]),
        )
        yield "", True, DigestResult(
            request=req,
            digest=None,
            run_id=run_id,
            markdown="# continued",
            text="# continued",
            ranked_items=[],
            warnings=[],
            errors=[],
            started_at=collected,
            finished_at=collected,
        )

    def fake_juya_factory() -> object:
        class _Conn:
            async def collect(self, _request: object) -> ConnectorResult:
                return ConnectorResult(items=_juya_story_items(21))

            async def aclose(self) -> None:
                return None

        return _Conn()

    def fake_interpret(
        _message: str,
        *,
        context: object | None = None,
        model: object | None = None,
    ) -> ConversationDecision:
        del context, model
        return ConversationDecision(
            intent="digest",
            request=DigestRequest(
                connector_names=["juya"],
                juya_item_count_all=True,
            ),
        )

    monkeypatch.setattr(chat_module, "interpret_message", fake_interpret)

    svc = ChatService(
        store=store,
        workflow_runner=fake_streaming_runner,
        streaming_workflow_runner=fake_streaming_runner,
        session_service=session_service,
        juya_connector_factory=fake_juya_factory,
    )

    asyncio.run(
        _collect_stream_events(
            svc,
            "Digest juya all",
            session_id=created.id,
            request_id="req-juya-continue",
            chunk_size=1000,
            chunk_delay_s=0,
        )
    )

    async def collect_continue() -> list:
        events: list = []
        async for event in svc.continue_juya_all(
            created.id,
            "req-juya-continue",
            chunk_size=1000,
            chunk_delay_s=0,
        ):
            events.append(event)
        return events

    events = asyncio.run(collect_continue())
    assert any(isinstance(e, DoneEvent) for e in events)
    record = session_service.get_request(created.id, "req-juya-continue")
    assert record is not None
    assert record.status == "succeeded"
    assert record.run_id is not None


def test_continue_juya_all_duplicate_submission_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ai_news_agent.services import chat as chat_module
    from ai_news_agent.services.conversation import ConversationDecision

    db_path = tmp_path / "juya-continue-dup.db"
    store = DigestStore(db_path)
    store.init_schema()
    session_service = SessionService(SessionStore(db_path))
    created = session_service.create_session()
    runs = 0

    async def fake_streaming_runner(
        req: DigestRequest,
        *,
        session_id: str | None = None,
        request_id: str | None = None,
    ):
        del req, session_id, request_id
        nonlocal runs
        runs += 1
        if False:
            yield "", False, None

    def fake_juya_factory() -> object:
        class _Conn:
            async def collect(self, _request: object) -> ConnectorResult:
                return ConnectorResult(items=_juya_story_items(21))

            async def aclose(self) -> None:
                return None

        return _Conn()

    def fake_interpret(
        _message: str,
        *,
        context: object | None = None,
        model: object | None = None,
    ) -> ConversationDecision:
        del context, model
        return ConversationDecision(
            intent="digest",
            request=DigestRequest(
                connector_names=["juya"],
                juya_item_count_all=True,
            ),
        )

    monkeypatch.setattr(chat_module, "interpret_message", fake_interpret)

    svc = ChatService(
        store=store,
        workflow_runner=fake_streaming_runner,
        streaming_workflow_runner=fake_streaming_runner,
        session_service=session_service,
        juya_connector_factory=fake_juya_factory,
    )

    asyncio.run(
        _collect_stream_events(
            svc,
            "Digest juya all",
            session_id=created.id,
            request_id="req-juya-dup",
            chunk_size=1000,
            chunk_delay_s=0,
        )
    )

    async def race() -> None:
        first = svc.continue_juya_all(
            created.id, "req-juya-dup", chunk_size=1000, chunk_delay_s=0
        )
        await anext(first)
        with pytest.raises(KeyError):
            await anext(
                svc.continue_juya_all(
                    created.id, "req-juya-dup", chunk_size=1000, chunk_delay_s=0
                )
            )
        async for _event in first:
            pass

    asyncio.run(race())
    assert runs == 1



def test_saved_evidence_answer_persists_its_reply_for_reload(tmp_path: Path) -> None:
    from ai_news_agent.research_loop import ResearchAnswer
    from ai_news_agent.services.research import ResearchTurn
    from ai_news_agent.services.research_view import SavedReply

    db_path = tmp_path / "saved-reply-persist.db"
    store = DigestStore(db_path)
    store.init_schema()
    sessions = SessionStore(db_path)
    service = SessionService(sessions)
    session = service.create_session()
    _run_id, digest_id = _save_session_digest_ids(
        store,
        sessions,
        session_id=session.id,
        topics=["model"],
        request_id="digest",
        ensure_session=False,
    )
    _seed_saved_research_record(
        store, sessions, service, session_id=session.id, digest_id=digest_id
    )

    async def evidence_answer(**kwargs):
        return ResearchTurn(
            text="Answered from saved evidence.",
            saved_reply=SavedReply(
                record_request_id="req-research",
                answer=ResearchAnswer(summary="Follow-up answer.", findings=[]),
                stop_reason="model_stop",
            ),
        )

    async def forbidden(*args, **kwargs):
        raise AssertionError("a saved-record follow-up must not fetch or retrieve")

    svc = ChatService(
        store=store,
        workflow_runner=forbidden,
        session_service=service,
        research_handoff=forbidden,
        tool_agent_runner=forbidden,
        research_evidence_answer=evidence_answer,
    )
    asyncio.run(
        _collect_stream_events(
            svc,
            'Research record "req-research": Which format are the weights?',
            session_id=session.id,
            request_id="followup",
            chunk_size=1000,
            chunk_delay_s=0,
        )
    )

    saved = (service.get_request(session.id, "followup").interpretation or {}).get(
        "saved_reply"
    )
    assert saved is not None
    assert saved["record_request_id"] == "req-research"
    assert saved["answer"]["summary"] == "Follow-up answer."


def test_saved_evidence_reply_without_a_model_persists_the_saved_fallback(tmp_path: Path) -> None:
    db_path = tmp_path / "saved-reply-fallback.db"
    store = DigestStore(db_path)
    store.init_schema()
    sessions = SessionStore(db_path)
    service = SessionService(sessions)
    session = service.create_session()
    _run_id, digest_id = _save_session_digest_ids(
        store,
        sessions,
        session_id=session.id,
        topics=["model"],
        request_id="digest",
        ensure_session=False,
    )
    _seed_saved_research_record(
        store, sessions, service, session_id=session.id, digest_id=digest_id
    )

    async def forbidden(*args, **kwargs):
        raise AssertionError("a saved-record follow-up must not fetch or retrieve")

    svc = ChatService(
        store=store,
        workflow_runner=forbidden,
        session_service=service,
        research_handoff=forbidden,
        tool_agent_runner=forbidden,
    )
    asyncio.run(
        _collect_stream_events(
            svc,
            'Research record "req-research": Which format are the weights?',
            session_id=session.id,
            request_id="followup",
            chunk_size=1000,
            chunk_delay_s=0,
        )
    )

    saved = (service.get_request(session.id, "followup").interpretation or {}).get(
        "saved_reply"
    )
    assert saved is not None
    assert saved["record_request_id"] == "req-research"
    assert saved["stop_reason"] == "final_failure"


def test_research_subject_clarifications_record_their_choice_kind(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def forbidden(*args, **kwargs):
        raise AssertionError("a clarification must not fetch")

    variant_db = tmp_path / "research-choice-variant.db"
    variant_store = DigestStore(variant_db)
    variant_store.init_schema()
    variant_service = SessionService(SessionStore(variant_db))
    variant_session = variant_service.create_session()
    _, variant_digest_id = _save_session_digest_ids(
        variant_store, SessionStore(variant_db), session_id=variant_session.id,
        topics=["model"], request_id="digest", ensure_session=False,
    )
    variant_item = NewsItem(
        source=SourceKind.HUGGINGFACE, source_id="Org/Model-7B",
        url="https://huggingface.co/Org/Model-7B", title="Model-7B",
        source_evidence={"family_variants": [{"source_id": "Org/Model-14B", "title": "Model-14B"}]},
    )
    monkeypatch.setattr("ai_news_agent.services.chat.match_news_item_for_digest_entry", lambda entry, items: variant_item)
    variant_svc = ChatService(store=variant_store, workflow_runner=forbidden, session_service=variant_service, research_handoff=forbidden)
    asyncio.run(_collect_stream_events(
        variant_svc, "Research whether Model-8B works", session_id=variant_session.id,
        request_id="variant", research_target={"digest_id": variant_digest_id, "display_rank": 1},
        chunk_size=1000, chunk_delay_s=0,
    ))
    assert variant_service.pending_clarification(variant_session.id)["choice_kind"] == "variant"

    story_db = tmp_path / "research-choice-story.db"
    story_store = DigestStore(story_db)
    story_store.init_schema()
    story_service = SessionService(SessionStore(story_db))
    story_session = story_service.create_session()
    _, story_digest_id = _save_session_digest_ids(
        story_store, SessionStore(story_db), session_id=story_session.id,
        topics=["issue"], request_id="digest", ensure_session=False,
    )
    story_item = NewsItem(
        source=SourceKind.JUYA, source_id="juya-rss-1",
        url="https://daily.juya.uk/1", title="Issue",
        raw_snippet="Alpha model launches。Beta model launches。",
    )
    monkeypatch.setattr("ai_news_agent.services.chat.match_news_item_for_digest_entry", lambda entry, items: story_item)
    story_svc = ChatService(store=story_store, workflow_runner=forbidden, session_service=story_service, research_handoff=forbidden)
    asyncio.run(_collect_stream_events(
        story_svc, "Research this issue", session_id=story_session.id,
        request_id="story", research_target={"digest_id": story_digest_id, "display_rank": 1},
        chunk_size=1000, chunk_delay_s=0,
    ))
    assert story_service.pending_clarification(story_session.id)["choice_kind"] == "story"


def test_research_unavailable_cases_store_their_code_without_a_record(
    tmp_path: Path,
) -> None:
    from ai_news_agent.services.research import ResearchTurn

    cases = (
        ("no_model", ResearchTurn(text="No model.", unavailable="no_model")),
        ("tokenizer", ResearchTurn(text="No tokenizer.", unavailable="tokenizer")),
    )
    for code, turn in cases:
        db_path = tmp_path / f"research-unavailable-{code}.db"
        store = DigestStore(db_path)
        store.init_schema()
        sessions = SessionStore(db_path)
        service = SessionService(sessions)
        session = service.create_session()
        _, digest_id = _save_session_digest_ids(
            store, sessions, session_id=session.id, topics=["topic"],
            request_id="digest", ensure_session=False,
        )

        async def handoff(**kwargs):
            return turn

        svc = ChatService(
            store=store, workflow_runner=handoff,
            session_service=service, research_handoff=handoff,
        )
        asyncio.run(_collect_stream_events(
            svc, "Research this entry", session_id=session.id, request_id="unavailable",
            research_target={"digest_id": digest_id, "display_rank": 1},
            chunk_size=1000, chunk_delay_s=0,
        ))

        request = service.get_request(session.id, "unavailable")
        assert request.interpretation["research_unavailable"] == code
        assert service.get_research_record(session.id, "unavailable") is None

    db_path = tmp_path / "research-unavailable-no-handoff.db"
    store = DigestStore(db_path)
    store.init_schema()
    sessions = SessionStore(db_path)
    service = SessionService(sessions)
    session = service.create_session()
    _, digest_id = _save_session_digest_ids(
        store, sessions, session_id=session.id, topics=["topic"],
        request_id="digest", ensure_session=False,
    )
    svc = ChatService(store=store, workflow_runner=handoff, session_service=service)
    events = asyncio.run(_collect_stream_events(
        svc, "Research this entry", session_id=session.id, request_id="no-handoff",
        research_target={"digest_id": digest_id, "display_rank": 1},
        chunk_size=1000, chunk_delay_s=0,
    ))
    request = service.get_request(session.id, "no-handoff")
    assert request.interpretation["research_unavailable"] == "no_handoff"
    assert service.get_research_record(session.id, "no-handoff") is None
    assert "not available yet" in "".join(
        e.text for e in events if isinstance(e, DeltaEvent)
    )
