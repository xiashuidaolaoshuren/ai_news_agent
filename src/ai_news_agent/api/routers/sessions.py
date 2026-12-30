"""Session CRUD, transcript pages, and message SSE (Milestone 8A.1 T14)."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
from collections.abc import AsyncIterator
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import Response, StreamingResponse
from pydantic import ValidationError

from ai_news_agent.api.deps import get_application
from ai_news_agent.api.schemas.digests import build_digest_view
from ai_news_agent.api.schemas.sessions import (
    FollowupAction,
    FollowupTarget,
    JuyaConfirmationBody,
    JuyaConfirmationOut,
    MessageListPage,
    MessageOut,
    PostMessageBody,
    RequestOut,
    ResearchClarificationOut,
    ResearchOfferOut,
    ResearchRequestOut,
    ResearchSummaryOut,
    ResearchViewOut,
    ResolvedRequestOut,
    SessionListPage,
    SessionOut,
    SessionPatch,
    SessionSearchHitOut,
    SessionSearchPageOut,
)
from ai_news_agent.api.schemas.streaming import (
    DeltaPayload,
    DigestPayload,
    DonePayload,
    ErrorPayload,
    ProgressPayload,
    StartedPayload,
    WorkflowErrorPayload,
    session_message_stream_openapi_schema,
)
from ai_news_agent.api.sse import encode_sse
from ai_news_agent.collection_outcomes import (
    CollectionOutcome,
    collection_outcome as classify_collection_outcome,
)
from ai_news_agent.graph.nodes.collect import parse_connector_progress
from ai_news_agent.models import ConnectorWarning
from ai_news_agent.services.chat import (
    ChatEvent,
    DeltaEvent,
    DigestEvent,
    DoneEvent,
    ErrorEvent,
    ProgressEvent,
    StartedEvent,
)
from ai_news_agent.services.composition import Application
from ai_news_agent.services.conversation import request_from_payload
from ai_news_agent.services.digest_views import build_digest_view_payload
from ai_news_agent.services.research_view import (
    SavedReply,
    apply_saved_reply,
    build_research_view,
    replace_saved_evidence_ids,
)
from ai_news_agent.services.session_search import SessionSearchHit, search_sessions
from ai_news_agent.services.session_records import (
    MessageRecord,
    SessionRecord,
    SessionRequestRecord,
    SessionRequestStats,
)
from ai_news_agent.services.session_service import (
    RequestConflictError,
    RequestInProgressError,
    SessionBusyError,
    SessionService,
    resolve_session_entry,
)
from ai_news_agent.sources import ALLOWED_SOURCES
from ai_news_agent.storage import DigestStore

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/sessions", tags=["sessions"])

_STREAM_SENTINEL = object()
_DEFAULT_PAGE_LIMIT = 20
_MAX_PAGE_LIMIT = 100


_EMPTY_SESSION_STATS = SessionRequestStats(digest_count=0, active_request_id=None)


def _session_out(record: SessionRecord, stats: SessionRequestStats) -> SessionOut:
    return SessionOut(
        id=record.id,
        title=record.title,
        connector_names=record.connector_names,
        items_per_source=record.items_per_source,
        created_at=record.created_at,
        updated_at=record.updated_at,
        digest_count=stats.digest_count,
        active_request_id=stats.active_request_id,
        scheduled_digest_id=stats.scheduled_digest_id,
    )


def _stats_for_session(service: SessionService, session_id: str) -> SessionRequestStats:
    return service.get_session_request_stats([session_id]).get(
        session_id, _EMPTY_SESSION_STATS
    )


def _search_hit_out(hit: SessionSearchHit) -> SessionSearchHitOut:
    return SessionSearchHitOut(
        session_id=hit.session_id,
        title=hit.title,
        updated_at=hit.updated_at,
        match_kind=hit.match_kind,
        message_id=hit.message_id,
        excerpt=hit.excerpt,
    )


def _request_out(record: SessionRequestRecord) -> RequestOut:
    return RequestOut(
        id=record.id,
        session_id=record.session_id,
        status=record.status,
        user_message_id=record.user_message_id,
        assistant_message_id=record.assistant_message_id,
        run_id=record.run_id,
        error_code=record.error_code,
        error_message=record.error_message,
        started_at=record.started_at,
        completed_at=record.completed_at,
    )


def _session_sort_key(record: SessionRecord) -> tuple[float, tuple[int, ...]]:
    return (-record.updated_at.timestamp(), tuple(-ord(char) for char in record.id))


def _encode_session_cursor(record: SessionRecord) -> str:
    payload = {
        "u": record.updated_at.isoformat(),
        "s": record.id,
    }
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii")


def _decode_session_cursor(cursor: str) -> tuple[float, tuple[int, ...]]:
    try:
        raw = base64.urlsafe_b64decode(cursor.encode("ascii"))
        payload: dict[str, Any] = json.loads(raw.decode("utf-8"))
        updated_at = payload["u"]
        session_id = payload["s"]
        ts = datetime.fromisoformat(str(updated_at).replace("Z", "+00:00")).timestamp()
    except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail="invalid cursor") from exc
    return (-ts, tuple(-ord(char) for char in str(session_id)))


def _encode_message_cursor(sequence: int) -> str:
    payload = {"q": sequence}
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii")


def _decode_message_cursor(cursor: str) -> int:
    try:
        raw = base64.urlsafe_b64decode(cursor.encode("ascii"))
        payload: dict[str, Any] = json.loads(raw.decode("utf-8"))
        return int(payload["q"])
    except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail="invalid cursor") from exc


def _chat_event_payload(event: ChatEvent, digest_store: DigestStore) -> tuple[str, dict[str, Any]]:
    if isinstance(event, StartedEvent):
        return "started", StartedPayload(
            request_id=event.request_id,
            user_message_id=event.user_message_id,
            request=(
                ResolvedRequestOut(**event.request) if event.request else None
            ),
            intent=event.intent,
        ).model_dump(mode="json")
    if isinstance(event, ProgressEvent):
        parsed = parse_connector_progress(event.stage)
        if parsed is None:
            return "progress", ProgressPayload(stage=event.stage).model_dump(mode="json")
        source, status, count = parsed
        return "progress", ProgressPayload(
            stage=event.stage,
            source=source,
            status=status,
            count=count,
        ).model_dump(mode="json")
    if isinstance(event, DeltaEvent):
        return "delta", DeltaPayload(text=event.text).model_dump(mode="json")
    if isinstance(event, DigestEvent):
        digest_view = build_digest_view(
            event.digest,
            news_items=digest_store.get_news_items_for_run(event.run_id),
            **digest_store.get_scheduled_times(event.run_id),
        )
        digest_id = digest_store.get_digest_id_for_run(event.run_id)
        assert digest_id is not None
        return "digest", DigestPayload(
            run_id=event.run_id,
            digest_id=digest_id,
            digest=digest_view,
            markdown=event.markdown,
            warnings=event.warnings,
            errors=[
                WorkflowErrorPayload(
                    stage=error.stage,
                    message=error.message,
                )
                for error in event.errors
            ],
        ).model_dump(mode="json")
    if isinstance(event, DoneEvent):
        return "done", DonePayload(
            request_id=event.request_id,
            message_id=event.message_id,
            run_id=event.run_id,
            path=event.path,
            research=(
                None
                if event.research is None
                else ResearchSummaryOut(
                    record_request_id=event.research.record_request_id,
                    stop_reason=event.research.stop_reason,
                    continuation_available=event.research.continuation_available,
                )
            ),
        ).model_dump(mode="json")
    if isinstance(event, ErrorEvent):
        return "error", ErrorPayload(
            request_id=event.request_id,
            code=event.code,
            message=event.message,
            correlation_id=event.correlation_id,
        ).model_dump(mode="json")
    raise TypeError(f"unsupported chat event: {type(event)!r}")


async def _pump_events(source: AsyncIterator[ChatEvent], queue: asyncio.Queue[Any]) -> None:
    try:
        async for event in source:
            await queue.put(event)
    except Exception:
        logger.exception("SSE event pump failed")
        raise
    finally:
        await queue.put(_STREAM_SENTINEL)


async def shielded_event_stream(
    source: AsyncIterator[ChatEvent],
) -> AsyncIterator[ChatEvent]:
    """Yield events from *source* while a background pump survives consumer cancel."""
    queue: asyncio.Queue[Any] = asyncio.Queue()
    pump_task = asyncio.create_task(_pump_events(source, queue))

    def _log_pump_failure(task: asyncio.Task[None]) -> None:
        if task.cancelled():
            return
        try:
            task.result()
        except Exception:
            logger.exception("Detached SSE pump failed")

    pump_task.add_done_callback(_log_pump_failure)

    try:
        while True:
            item = await queue.get()
            if item is _STREAM_SENTINEL:
                break
            yield item
    finally:
        if not pump_task.done():
            return
        await pump_task


def _validate_followup_target(
    application: Application,
    session_id: str,
    target: FollowupTarget,
) -> None:
    try:
        resolve_session_entry(
            application.digest_store,
            application.session_service,
            session_id,
            target.model_dump(),
        )
    except ValueError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail=f"follow-up {exc}") from exc


def _validate_repeat(
    application: Application,
    session_id: str,
    body: PostMessageBody,
) -> None:
    """Reject a repeat that names no stored resolution or an unknown source."""

    if body.repeat_of_user_message_id is None:
        return
    if body.replace_source is not None and body.replace_source not in ALLOWED_SOURCES:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            detail={"code": "repeat_source_unknown"},
        )
    stored = application.session_service.stored_digest_request(
        session_id, body.repeat_of_user_message_id
    )
    if request_from_payload(stored) is None:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            detail={"code": "repeat_resolution_missing"},
        )


def _target_related_ranks(
    digest_store: DigestStore,
    target: FollowupTarget,
    cache: dict[int, dict[int, list[int]]],
) -> list[int]:
    """Related ranks of the targeted entry; each digest is loaded once per page."""
    by_rank = cache.get(target.digest_id)
    if by_rank is None:
        by_rank = {}
        context = digest_store.get_followup_context_for_digest(target.digest_id)
        if context is not None:
            payload = build_digest_view_payload(context.digest, news_items=context.news_items)
            for entry in payload["entries"]:
                by_rank[int(entry["display_rank"])] = list(
                    entry.get("related_display_ranks") or []
                )
        cache[target.digest_id] = by_rank
    return list(by_rank.get(target.display_rank, []))


def _message_out(
    message: MessageRecord,
    digest_store: DigestStore,
    request: dict[str, Any] | None = None,
    followup: dict[str, Any] | None = None,
    juya_confirmation: dict[str, Any] | None = None,
    related_cache: dict[int, dict[int, list[int]]] | None = None,
    research: dict[str, object] | None = None,
    research_view: dict[str, Any] | None = None,
    research_meta: dict[str, Any] | None = None,
) -> MessageOut:
    digest = None
    digest_id = None
    warnings: list[ConnectorWarning] = []
    collection_outcome: CollectionOutcome | None = None
    if message.role == "assistant" and message.run_id is not None:
        stored = digest_store.get_digest_by_run_id(message.run_id)
        if stored is not None:
            digest_id = digest_store.get_digest_id_for_run(message.run_id)
            warnings = digest_store.get_connector_warnings_for_run(message.run_id)
            collection_outcome = classify_collection_outcome(
                entry_count=len(stored.entries), warnings=warnings
            )
            digest = build_digest_view(
                stored,
                news_items=digest_store.get_news_items_for_run(message.run_id),
                **digest_store.get_scheduled_times(message.run_id),
            )
    followup_target = None
    followup_action: FollowupAction | None = None
    if followup is not None:
        raw_target = followup.get("followup_target")
        raw_action = followup.get("followup_action")
        if isinstance(raw_target, dict):
            followup_target = FollowupTarget(**raw_target)
        if raw_action in ("deep_dive", "ask"):
            followup_action = raw_action

    followup_related: list[int] = []
    if (
        message.role == "assistant"
        and followup_action == "deep_dive"
        and followup_target is not None
    ):
        followup_related = _target_related_ranks(
            digest_store,
            followup_target,
            related_cache if related_cache is not None else {},
        )

    juya_out = None
    if juya_confirmation is not None:
        confirm_view = {
            key: value
            for key, value in juya_confirmation.items()
            if key != "request"
        }
        try:
            juya_out = JuyaConfirmationOut(
                story_count=int(confirm_view["story_count"]),
                issue=str(confirm_view["issue"]),
                issue_number=str(confirm_view["issue_number"]),
                issues=confirm_view.get("issues"),
            )
        except (KeyError, TypeError, ValueError):
            juya_out = None

    research_request_out = _research_out(
        ResearchRequestOut, research_meta, "research_request"
    )
    clarification_out = _research_out(
        ResearchClarificationOut, research_meta, "research_clarification"
    )
    offer_out = _research_out(ResearchOfferOut, research_meta, "research_offer")
    unavailable_raw = (research_meta or {}).get("research_unavailable")
    unavailable_out = (
        unavailable_raw
        if unavailable_raw in ("no_model", "tokenizer", "no_handoff")
        else None
    )

    content = message.content
    if research_view is not None:
        content = replace_saved_evidence_ids(content)
    return MessageOut(
        id=message.id,
        session_id=message.session_id,
        sequence=message.sequence,
        role=message.role,
        content=content,
        run_id=message.run_id,
        created_at=message.created_at,
        digest_id=digest_id,
        warnings=warnings,
        digest=digest,
        request=ResolvedRequestOut(**request) if request else None,
        followup_target=followup_target,
        followup_action=followup_action,
        followup_related_display_ranks=followup_related,
        juya_confirmation=juya_out,
        collection_outcome=collection_outcome,
        research=ResearchSummaryOut(**research) if research else None,
        research_view=ResearchViewOut(**research_view) if research_view else None,
        research_request=research_request_out,
        research_clarification=clarification_out,
        research_offer=offer_out,
        research_unavailable=unavailable_out,
    )


def _research_out(
    model: type[Any], meta: dict[str, Any] | None, key: str
) -> Any:
    """One research identity payload as its output model; None when absent or unusable."""
    raw = (meta or {}).get(key)
    if not isinstance(raw, dict):
        return None
    try:
        return model(**raw)
    except ValidationError:
        return None


def _saved_reply_view(
    digest_store: DigestStore, session_id: str, payload: object
) -> dict[str, Any] | None:
    """The saved-evidence view, rebuilt from the record it reuses; None if unusable."""
    if not isinstance(payload, dict):
        return None
    try:
        reply = SavedReply.model_validate(payload)
    except ValidationError:
        return None
    record = digest_store.get_research_record(session_id, reply.record_request_id)
    if record is None:
        return None
    return build_research_view(apply_saved_reply(record, reply), kind="saved")


def _page_messages(
    messages: list[MessageRecord],
    *,
    limit: int,
    cursor: str | None,
    digest_store: DigestStore,
    requests: dict[int, dict[str, Any]] | None = None,
    followups: dict[int, dict[str, Any]] | None = None,
    juya_confirmations: dict[int, dict[str, Any]] | None = None,
    research_meta: dict[int, dict[str, Any]] | None = None,
) -> MessageListPage:
    ordered = sorted(messages, key=lambda message: message.sequence, reverse=True)
    if cursor is not None:
        cursor_sequence = _decode_message_cursor(cursor)
        ordered = [message for message in ordered if message.sequence < cursor_sequence]
    page_desc = ordered[:limit]
    page = list(reversed(page_desc))
    next_cursor = (
        _encode_message_cursor(page_desc[-1].sequence)
        if len(ordered) > len(page_desc)
        else None
    )
    related_cache: dict[int, dict[int, list[int]]] = {}
    session_id = page[0].session_id if page else ""
    assistant_ids = [message.id for message in page if message.role == "assistant"]
    research = digest_store.research_summaries_for_messages(session_id, assistant_ids)
    research_views = {
        message_id: build_research_view(record, kind="research")
        for message_id, record in digest_store.research_records_for_messages(
            session_id, assistant_ids
        ).items()
    }
    for message_id, projected in (research_meta or {}).items():
        if message_id not in assistant_ids:
            continue
        view = _saved_reply_view(digest_store, session_id, projected.get("saved_reply"))
        if view is not None:
            research_views[message_id] = view
    return MessageListPage(
        messages=[
            _message_out(
                message,
                digest_store,
                (requests or {}).get(message.id),
                (followups or {}).get(message.id),
                (juya_confirmations or {}).get(message.id),
                related_cache,
                research.get(message.id),
                research_views.get(message.id),
                (research_meta or {}).get(message.id),
            )
            for message in page
        ],
        next_cursor=next_cursor,
    )


@router.post("", status_code=status.HTTP_201_CREATED, response_model=SessionOut)
def create_session(application: Application = Depends(get_application)) -> SessionOut:
    record = application.session_service.create_session()
    return _session_out(record, _EMPTY_SESSION_STATS)


@router.get("", response_model=SessionListPage)
def list_sessions(
    limit: int = Query(default=_DEFAULT_PAGE_LIMIT, ge=1, le=_MAX_PAGE_LIMIT),
    cursor: str | None = Query(default=None),
    application: Application = Depends(get_application),
) -> SessionListPage:
    sessions = application.session_service.list_sessions()
    sessions.sort(key=_session_sort_key)
    if cursor is not None:
        cursor_key = _decode_session_cursor(cursor)
        sessions = [session for session in sessions if _session_sort_key(session) > cursor_key]
    page = sessions[:limit]
    next_cursor = (
        _encode_session_cursor(page[-1]) if len(sessions) > len(page) else None
    )
    stats_by_id = application.session_service.get_session_request_stats(
        [record.id for record in page]
    )
    return SessionListPage(
        sessions=[
            _session_out(record, stats_by_id.get(record.id, _EMPTY_SESSION_STATS))
            for record in page
        ],
        next_cursor=next_cursor,
    )


@router.get("/search", response_model=SessionSearchPageOut)
def search(
    q: str = Query(...),
    limit: int = Query(default=_DEFAULT_PAGE_LIMIT, ge=1, le=_MAX_PAGE_LIMIT),
    cursor: str | None = Query(default=None),
    application: Application = Depends(get_application),
) -> SessionSearchPageOut:
    try:
        page = search_sessions(
            application.session_service.list_sessions(),
            application.session_service.list_all_messages(),
            q,
            limit=limit,
            cursor=cursor,
        )
    except ValueError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    return SessionSearchPageOut(
        hits=[_search_hit_out(hit) for hit in page.hits],
        next_cursor=page.next_cursor,
    )


@router.get("/{session_id}", response_model=SessionOut)
def get_session(
    session_id: str,
    application: Application = Depends(get_application),
) -> SessionOut:
    record = application.session_service.get_session(session_id)
    if record is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="session not found")
    return _session_out(
        record,
        _stats_for_session(application.session_service, session_id),
    )


@router.patch("/{session_id}", response_model=SessionOut)
def patch_session(
    session_id: str,
    body: SessionPatch,
    application: Application = Depends(get_application),
) -> SessionOut:
    if application.session_service.get_session(session_id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="session not found")

    if body.connector_names is not None:
        if not body.connector_names:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                detail="connector_names must be non-empty when provided",
            )
        invalid = [name for name in body.connector_names if name not in ALLOWED_SOURCES]
        if invalid:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                detail=f"invalid source: {invalid[0]}",
            )

    if body.items_per_source is not None and not 1 <= body.items_per_source <= 20:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            detail="items_per_source must be between 1 and 20",
        )

    if body.title is not None:
        application.session_service.rename_session(session_id, body.title)
    if body.connector_names is not None or body.items_per_source is not None:
        current = application.session_service.get_session(session_id)
        assert current is not None
        application.session_service.update_preferences(
            session_id,
            connector_names=(
                body.connector_names
                if body.connector_names is not None
                else current.connector_names
            ),
            items_per_source=(
                body.items_per_source
                if body.items_per_source is not None
                else current.items_per_source
            ),
        )

    record = application.session_service.get_session(session_id)
    assert record is not None
    return _session_out(
        record,
        _stats_for_session(application.session_service, session_id),
    )


@router.delete("/{session_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_session(
    session_id: str,
    application: Application = Depends(get_application),
) -> None:
    if application.session_service.get_session(session_id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="session not found")
    try:
        application.session_service.delete_session(session_id)
    except SessionBusyError as exc:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail={"code": "session_busy"},
        ) from exc


@router.get(
    "/{session_id}/requests/{request_id}",
    response_model=RequestOut,
)
def get_request_status(
    session_id: str,
    request_id: str,
    application: Application = Depends(get_application),
) -> RequestOut:
    if application.session_service.get_session(session_id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="session not found")
    record = application.session_service.get_request(session_id, request_id)
    if record is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="request not found")
    return _request_out(record)


@router.post(
    "/{session_id}/requests/{request_id}/juya-confirmation",
    response_model=None,
    responses={
        status.HTTP_200_OK: {
            "description": "Continue streams digest events; cancel returns empty body",
            "content": {
                "text/event-stream": {
                    "schema": session_message_stream_openapi_schema(),
                },
            },
        },
    },
)
async def post_juya_confirmation(
    session_id: str,
    request_id: str,
    body: JuyaConfirmationBody,
    application: Application = Depends(get_application),
):
    if application.session_service.get_session(session_id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="session not found")
    if body.action == "cancel":
        accepted = application.session_service.cancel_request(session_id, request_id)
        if accepted:
            return Response(status_code=status.HTTP_202_ACCEPTED)
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    try:
        stream = application.chat_service.continue_juya_all(
            session_id,
            request_id,
        )
        first_event = await anext(stream)
    except StopAsyncIteration as exc:
        raise HTTPException(
            status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="stream ended before first event",
        ) from exc
    except KeyError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="request not found") from exc

    async def all_events() -> AsyncIterator[ChatEvent]:
        yield first_event
        async for event in stream:
            yield event

    async def sse_body() -> AsyncIterator[str]:
        async for event in shielded_event_stream(all_events()):
            event_name, payload = _chat_event_payload(event, application.digest_store)
            yield encode_sse(event_name, payload)

    return StreamingResponse(sse_body(), media_type="text/event-stream")


@router.post(
    "/{session_id}/requests/{request_id}/cancel",
    status_code=status.HTTP_202_ACCEPTED,
    response_class=Response,
)
def cancel_request(
    session_id: str,
    request_id: str,
    application: Application = Depends(get_application),
) -> Response:
    if application.session_service.get_session(session_id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="session not found")
    accepted = application.session_service.cancel_request(session_id, request_id)
    if accepted:
        return Response(status_code=status.HTTP_202_ACCEPTED)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/{session_id}/messages", response_model=MessageListPage)
def list_messages(
    session_id: str,
    limit: int = Query(default=_DEFAULT_PAGE_LIMIT, ge=1, le=_MAX_PAGE_LIMIT),
    cursor: str | None = Query(default=None),
    application: Application = Depends(get_application),
) -> MessageListPage:
    if application.session_service.get_session(session_id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="session not found")

    messages = application.session_service.list_messages(session_id)
    return _page_messages(
        messages,
        limit=limit,
        cursor=cursor,
        digest_store=application.digest_store,
        requests=application.session_service.request_interpretations(session_id),
        followups=application.session_service.followup_projection(session_id),
        juya_confirmations=application.session_service.juya_confirmation_projection(
            session_id
        ),
        research_meta=application.session_service.research_projection(
            session_id, digest_store=application.digest_store
        ),
    )


@router.post(
    "/{session_id}/messages",
    response_class=StreamingResponse,
    responses={
        status.HTTP_200_OK: {
            "description": "Session chat event stream",
            "content": {
                "text/event-stream": {
                    "schema": session_message_stream_openapi_schema(),
                },
            },
        },
    },
)
async def post_message(
    session_id: str,
    body: PostMessageBody,
    application: Application = Depends(get_application),
) -> StreamingResponse:
    if not body.content.strip():
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail="content must not be blank")

    if application.session_service.get_session(session_id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="session not found")

    if body.followup_target is not None:
        _validate_followup_target(application, session_id, body.followup_target)

    _validate_repeat(application, session_id, body)

    stream = application.chat_service.stream_events(
        body.content,
        session_id=session_id,
        request_id=body.client_request_id,
        juya_item_mode=body.juya_item_mode,
        followup_target=body.followup_target,
        followup_action=body.followup_action,
        research_target=body.research_target,
        research_continuation_of=body.research_continuation_of,
        repeat_of_user_message_id=body.repeat_of_user_message_id,
        replace_source=body.replace_source,
    )

    try:
        first_event = await anext(stream)
    except StopAsyncIteration as exc:
        raise HTTPException(
            status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="stream ended before first event",
        ) from exc
    except KeyError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="session not found") from exc
    except ValueError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except SessionBusyError as exc:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail={"code": "session_busy"},
        ) from exc
    except RequestInProgressError as exc:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail={"code": "request_in_progress"},
        ) from exc
    except RequestConflictError as exc:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail={"code": "request_conflict"},
        ) from exc

    async def all_events() -> AsyncIterator[ChatEvent]:
        yield first_event
        async for event in stream:
            yield event

    async def sse_body() -> AsyncIterator[str]:
        async for event in shielded_event_stream(all_events()):
            event_name, payload = _chat_event_payload(event, application.digest_store)
            yield encode_sse(event_name, payload)

    return StreamingResponse(sse_body(), media_type="text/event-stream")
