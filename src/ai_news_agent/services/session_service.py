"""Session use cases: CRUD, preferences, titles, and delete rules (8A.1 T7)."""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import Callable
from dataclasses import replace

from ai_news_agent.digest_request_builder import resolve_digest_request
from ai_news_agent.models import DigestEntry
from ai_news_agent.repositories.digest_store import (
    DigestStore,
    FollowupContext,
    ResearchRecord,
)
from ai_news_agent.repositories.session_store import SessionStore
from ai_news_agent.repositories.unit_of_work import SqliteUnitOfWork
from ai_news_agent.request import DigestRequest
from ai_news_agent.source_settings import SourceSettingsService
from ai_news_agent.telemetry import new_correlation_id
from ai_news_agent.services.session_records import (
    MessageRecord,
    SessionRecord,
    SessionRequestRecord,
    SessionRequestStats,
    initial_session_title,
)


class SessionBusyError(Exception):
    """A session-scoped operation was rejected because a request is active."""


class RequestInProgressError(Exception):
    """The same request ID is already active for this session."""


class RequestConflictError(Exception):
    """The same request ID was reused with a different submission."""


_RESEARCH_RECORD_COMMAND = re.compile(
    r'^\s*research\s+record\s+("(?:[^"\\]|\\.)*")\s*:\s*(\S.*)$',
    re.I | re.S,
)
_RESEARCH_RECORD_PREFIX = re.compile(r"^\s*research\s+record\b", re.I)
_REFRESH_COMMAND = re.compile(r"^\s*refresh\s*(?::\s*(.+))?$", re.I | re.S)
_CONTINUE_COMMAND = re.compile(r"^\s*continue\s*[.!]?\s*$", re.I)


def continuation_kind(message: str) -> str:
    """How one continuation submission dispatches: Refresh reads, Continue reuses, else free text."""
    stripped = message.strip()
    if _REFRESH_COMMAND.match(stripped) is not None:
        return "read_more"
    if _CONTINUE_COMMAND.match(stripped) is not None:
        return "reanswer"
    return "continuation"


def continuation_question(message: str, prior_question: str) -> tuple[str, bool]:
    """Resolve continuation text into (question, explicit_refresh)."""
    stripped = message.strip()
    refresh = _REFRESH_COMMAND.match(stripped)
    if refresh is not None:
        # A bare "Refresh" has no question of its own and re-reads the prior one.
        return ((refresh.group(1) or "").strip() or prior_question), True
    if _CONTINUE_COMMAND.match(stripped):
        return prior_question, False
    return stripped, False


def parse_research_record_reference(message: str) -> tuple[str, str] | None:
    """Return ``(request_id, question)``, ``("", "")`` when malformed, else None."""
    match = _RESEARCH_RECORD_COMMAND.match(message)
    if match is None:
        return ("", "") if _RESEARCH_RECORD_PREFIX.match(message) else None
    try:
        reference_id = json.loads(match.group(1))
    except ValueError:
        return ("", "")
    question = match.group(2).strip()
    if not isinstance(reference_id, str) or not reference_id.strip() or not question:
        return ("", "")
    return reference_id, question


def resolve_session_entry(
    digest_store: DigestStore,
    session_service: SessionService,
    session_id: str,
    target: dict[str, int],
) -> tuple[FollowupContext, DigestEntry]:
    """Resolve a saved entry only when its digest belongs to the session."""
    ctx = digest_store.get_followup_context_for_digest(target["digest_id"])
    if ctx is None or ctx.digest is None:
        raise ValueError("target digest not found")
    rank = target["display_rank"]
    if rank < 1 or rank > len(ctx.digest.entries):
        raise ValueError("target rank not found on digest")
    run_ids = {
        request.run_id
        for request in session_service.list_requests(session_id)
        if request.run_id is not None
    }
    if ctx.run_id not in run_ids:
        raise ValueError("target digest not in session")
    return ctx, ctx.digest.entries[rank - 1]


def _target_language(
    service: SessionService,
    digest_store: DigestStore | None,
    session_id: str,
    cache: dict[tuple[int, int], str | None],
) -> Callable[[dict[str, int]], str | None]:
    """The target entry's language, resolved once per target; None when it does not resolve."""

    def language(target: dict[str, int]) -> str | None:
        key = (target["digest_id"], target["display_rank"])
        if key not in cache:
            if digest_store is None:
                cache[key] = None
            else:
                try:
                    _ctx, entry = resolve_session_entry(
                        digest_store, service, session_id, target
                    )
                except ValueError:
                    cache[key] = None
                else:
                    cache[key] = entry.language
        return cache[key]

    return language


def _research_request_of(
    request: SessionRequestRecord,
    interpretation: dict[str, object],
    *,
    language: Callable[[dict[str, int]], str | None],
    submission: Callable[[int], str],
    assistant_message_of: Callable[[str], int | None],
    record_of: Callable[[str], ResearchRecord | None],
) -> dict[str, object] | None:
    """What one stored request asked research to do; None when it asked nothing."""
    intent = interpretation.get("intent")
    if intent == "research_followup":
        return _saved_question_of(
            request, interpretation,
            language=language, submission=submission, record_of=record_of,
        )
    if intent != "research":
        return None
    research = interpretation.get("research")
    if not isinstance(research, dict):
        return None
    target = research.get("target")
    question = research.get("question")
    if not isinstance(target, dict) or not isinstance(question, str):
        return None
    try:
        resolved = {
            "digest_id": int(target["digest_id"]),
            "display_rank": int(target["display_rank"]),
        }
    except (KeyError, TypeError, ValueError):
        return None
    continuation_of = research.get("continuation_of")
    kind = "research"
    continues_message_id = None
    continued_request_id = None
    if isinstance(continuation_of, str) and continuation_of:
        kind = continuation_kind(submission(request.user_message_id))
        continues_message_id = assistant_message_of(continuation_of)
        continued_request_id = continuation_of
    return {
        "kind": kind,
        "target": resolved,
        "question": question,
        "retrieves": kind in ("research", "read_more"),
        "language": language(resolved),
        "continues_message_id": continues_message_id,
        "record_request_id": request.id,
        "continuation_of": continued_request_id,
    }


def _saved_question_of(
    request: SessionRequestRecord,
    interpretation: dict[str, object],
    *,
    language: Callable[[dict[str, int]], str | None],
    submission: Callable[[int], str],
    record_of: Callable[[str], ResearchRecord | None],
) -> dict[str, object] | None:
    """A question about one saved record; None when the record does not resolve."""
    followup = interpretation.get("research_followup")
    record_id = followup.get("record_request_id") if isinstance(followup, dict) else None
    if not isinstance(record_id, str) or not record_id:
        return None
    record = record_of(record_id)
    if record is None:
        return None
    reference = parse_research_record_reference(submission(request.user_message_id))
    if reference is None or not reference[0]:
        return None
    target = {"digest_id": record.digest_id, "display_rank": record.display_rank}
    return {
        "kind": "saved_question",
        "target": target,
        "question": reference[1],
        "retrieves": False,
        "language": language(target),
        "continues_message_id": None,
        "record_request_id": record.request_id,
    }


def _resolved_target(target: object) -> dict[str, int] | None:
    """A stored `(digest_id, display_rank)` pair; None when it is not one."""
    if not isinstance(target, dict):
        return None
    try:
        return {
            "digest_id": int(target["digest_id"]),
            "display_rank": int(target["display_rank"]),
        }
    except (KeyError, TypeError, ValueError):
        return None


def _clarification_of(
    interpretation: dict[str, object],
    active: bool,
    language: Callable[[dict[str, int]], str | None],
) -> dict[str, object] | None:
    """One stored pending research question; None when the request asked none."""
    pending = interpretation.get("pending")
    if interpretation.get("intent") != "clarify" or not isinstance(pending, dict):
        return None
    kind = pending.get("kind")
    if kind == "research_entry":
        return {"kind": "entry", "choices": [], "active": active, "language": None}
    if kind != "research_subject":
        return None
    subjects = pending.get("subjects")
    choices = (
        [value for value in subjects if isinstance(value, str)]
        if isinstance(subjects, list)
        else []
    )
    resolved = _resolved_target(pending.get("target"))
    return {
        "kind": "variant" if pending.get("choice_kind") == "variant" else "story",
        "choices": choices,
        "active": active,
        "language": None if resolved is None else language(resolved),
    }


def _offer_of(
    interpretation: dict[str, object],
    *,
    active: bool,
    language: Callable[[dict[str, int]], str | None],
) -> dict[str, object] | None:
    """One stored research offer; None when the reply made none."""
    offer = interpretation.get("research_offer")
    if not isinstance(offer, dict):
        return None
    question = offer.get("question")
    resolved = _resolved_target(offer.get("target"))
    if resolved is None or not isinstance(question, str):
        return None
    return {
        "target": resolved,
        "question": question,
        "active": active,
        "language": language(resolved),
    }


class _CancelRaceLost(Exception):
    """Internal signal: digest persistence committed before cancellation landed."""


CANCELLED_ASSISTANT_MESSAGE = "The request was cancelled."


def is_pending_juya_confirmation(record: SessionRequestRecord) -> bool:
    if record.status != "active" or record.run_id is not None:
        return False
    interpretation = record.interpretation or {}
    if interpretation.get("juya_confirmation_claimed"):
        return False
    return isinstance(interpretation.get("juya_confirmation"), dict)


class SessionService:
    """Session lifecycle use cases over :class:`SessionStore`."""

    def __init__(
        self,
        store: SessionStore,
        *,
        source_settings_service: SourceSettingsService | None = None,
    ) -> None:
        self._store = store
        self._source_settings = source_settings_service

    def create_session(self) -> SessionRecord:
        session_id = str(uuid.uuid4())
        self._store.create_session(session_id)
        record = self._store.get_session(session_id)
        assert record is not None
        return record

    def get_session(self, session_id: str) -> SessionRecord | None:
        return self._store.get_session(session_id)

    def list_sessions(self) -> list[SessionRecord]:
        return self._store.list_sessions()

    def get_session_request_stats(
        self,
        session_ids: list[str] | None = None,
    ) -> dict[str, SessionRequestStats]:
        return self._store.get_session_request_stats(session_ids)

    def list_messages(self, session_id: str) -> list[MessageRecord]:
        return self._store.list_messages(session_id)

    def list_all_messages(self) -> list[MessageRecord]:
        return self._store.list_all_messages()

    def get_request(
        self,
        session_id: str,
        request_id: str,
    ) -> SessionRequestRecord | None:
        return self._store.get_request(session_id, request_id)

    def list_requests(self, session_id: str) -> list[SessionRequestRecord]:
        return self._store.list_requests(session_id)

    def set_request_interpretation(
        self,
        session_id: str,
        request_id: str,
        interpretation: dict[str, object] | None,
    ) -> None:
        if interpretation is None:
            self._store.set_request_interpretation(session_id, request_id, None)
            return
        existing = self._store.get_request(session_id, request_id)
        merged = dict(existing.interpretation or {}) if existing is not None else {}
        merged.update(interpretation)
        self._store.set_request_interpretation(session_id, request_id, merged)

    def claim_juya_confirmation(
        self,
        session_id: str,
        request_id: str,
    ) -> dict[str, object] | None:
        """Claim a pending Juya confirmation; only the first caller gets the payload."""
        return self._store.claim_juya_confirmation(session_id, request_id)

    def pending_clarification(self, session_id: str) -> dict[str, object] | None:
        """The newest succeeded request's pending question, if it has one."""
        for request in self._store.list_requests(session_id):
            if request.status != "succeeded":
                continue
            pending = (request.interpretation or {}).get("pending")
            return pending if isinstance(pending, dict) and pending else None
        return None

    def _active_pending_request_id(self, session_id: str) -> str | None:
        """The request whose pending question is the session's current one."""
        pending = self.pending_clarification(session_id)
        if not pending:
            return None
        for request in self._store.list_requests(session_id):
            if request.status != "succeeded":
                continue
            if (request.interpretation or {}).get("pending") == pending:
                return request.id
        return None

    def last_digest_request(self, session_id: str) -> dict[str, object] | None:
        """The stored request of the latest succeeded digest in this session."""
        for request in self._store.list_requests(session_id):
            if request.status != "succeeded" or request.run_id is None:
                continue
            stored = (request.interpretation or {}).get("request")
            return stored if isinstance(stored, dict) else None
        return None

    def stored_digest_request(
        self, session_id: str, user_message_id: int
    ) -> dict[str, object] | None:
        """The resolved digest request stored for one user message, if any."""
        for request in self._store.list_requests(session_id):
            if request.user_message_id != user_message_id:
                continue
            stored = (request.interpretation or {}).get("request")
            return stored if isinstance(stored, dict) else None
        return None

    def request_interpretations(self, session_id: str) -> dict[int, dict[str, object]]:
        """Public resolved-request metadata keyed by the user message it answers."""
        out: dict[int, dict[str, object]] = {}
        for request in reversed(self._store.list_requests(session_id)):
            public = (request.interpretation or {}).get("public")
            if isinstance(public, dict) and public:
                out[request.user_message_id] = public
        return out

    def juya_confirmation_projection(
        self, session_id: str
    ) -> dict[int, dict[str, object]]:
        """The pending confirmation, so a settled request stops asking."""
        out: dict[int, dict[str, object]] = {}
        for request in self._store.list_requests(session_id):
            if not is_pending_juya_confirmation(request):
                continue
            payload = (request.interpretation or {}).get("juya_confirmation")
            if not isinstance(payload, dict):
                continue
            out[request.user_message_id] = payload
            if request.assistant_message_id is not None:
                out[request.assistant_message_id] = payload
        return out

    def followup_projection(self, session_id: str) -> dict[int, dict[str, object]]:
        """Follow-up target and action keyed by user and assistant message ids."""
        out: dict[int, dict[str, object]] = {}
        for request in self._store.list_requests(session_id):
            followup = (request.interpretation or {}).get("followup")
            if not isinstance(followup, dict):
                continue
            digest_id = followup.get("digest_id")
            display_rank = followup.get("display_rank")
            action = followup.get("action")
            if digest_id is None or display_rank is None or action is None:
                continue
            payload = {
                "followup_target": {
                    "digest_id": int(digest_id),
                    "display_rank": int(display_rank),
                },
                "followup_action": str(action),
            }
            out[request.user_message_id] = payload
            if request.assistant_message_id is not None:
                out[request.assistant_message_id] = payload
        return out

    def research_projection(
        self, session_id: str, *, digest_store: DigestStore | None = None
    ) -> dict[int, dict[str, object]]:
        """Research identity per message id; a value holds only the fields that apply."""
        out: dict[int, dict[str, object]] = {}
        languages: dict[tuple[int, int], str | None] = {}
        contents: dict[int, str] = {}
        active_pending_id = self._active_pending_request_id(session_id)

        def submission(message_id: int) -> str:
            if not contents:
                contents.update(
                    (message.id, message.content)
                    for message in self._store.list_messages(session_id)
                )
            return contents.get(message_id, "")

        def assistant_message_of(request_id: str) -> int | None:
            earlier = self._store.get_request(session_id, request_id)
            return earlier.assistant_message_id if earlier is not None else None

        records: dict[str, ResearchRecord | None] = {}

        def record_of(request_id: str) -> ResearchRecord | None:
            if request_id not in records:
                records[request_id] = (
                    digest_store.get_research_record(session_id, request_id)
                    if digest_store is not None
                    else None
                )
            return records[request_id]

        requests = self._store.list_requests(session_id)
        newest_id = requests[0].id if requests else None
        target_language = _target_language(self, digest_store, session_id, languages)
        for request in requests:
            interpretation = request.interpretation or {}
            research_request = _research_request_of(
                request,
                interpretation,
                language=target_language,
                submission=submission,
                assistant_message_of=assistant_message_of,
                record_of=record_of,
            )
            if research_request is not None:
                out.setdefault(request.user_message_id, {})["research_request"] = (
                    research_request
                )
                if request.assistant_message_id is not None:
                    out.setdefault(request.assistant_message_id, {})[
                        "research_request"
                    ] = research_request
            clarification = _clarification_of(
                interpretation, request.id == active_pending_id, target_language
            )
            if clarification is not None and request.assistant_message_id is not None:
                out.setdefault(request.assistant_message_id, {})[
                    "research_clarification"
                ] = clarification
            offer = _offer_of(
                interpretation,
                active=request.status == "succeeded" and request.id == newest_id,
                language=target_language,
            )
            if offer is not None and request.assistant_message_id is not None:
                out.setdefault(request.assistant_message_id, {})[
                    "research_offer"
                ] = offer
            unavailable = interpretation.get("research_unavailable")
            if (
                unavailable in ("no_model", "tokenizer", "no_handoff")
                and request.assistant_message_id is not None
            ):
                out.setdefault(request.assistant_message_id, {})[
                    "research_unavailable"
                ] = unavailable
            if request.status != "succeeded" or request.assistant_message_id is None:
                continue
            saved = interpretation.get("saved_reply")
            if isinstance(saved, dict) and saved:
                out.setdefault(request.assistant_message_id, {})["saved_reply"] = saved
        return out

    def rename_session(self, session_id: str, title: str) -> None:
        self._store.rename_session(session_id, title)

    def update_preferences(
        self,
        session_id: str,
        *,
        connector_names: list[str] | None,
        items_per_source: int | None,
    ) -> None:
        self._store.update_preferences(
            session_id,
            connector_names=connector_names,
            items_per_source=items_per_source,
        )

    def record_user_message(self, session_id: str, *, content: str) -> MessageRecord:
        self._store.insert_message(session_id, role="user", content=content)
        session = self._store.get_session(session_id)
        if session is not None and session.title is None:
            title = initial_session_title(content)
            if title is not None:
                self._store.rename_session(session_id, title)
        messages = self._store.list_messages(session_id)
        return messages[-1]

    def build_request(
        self,
        session_id: str,
        message: str,
        *,
        juya_item_mode: str | None = None,
    ) -> DigestRequest:
        """Compose a request where session preferences act only as defaults.

        Explicit message selectors win for this one request; the stored
        preference is never mutated.
        """
        session = self._store.get_session(session_id)
        if session is None:
            raise KeyError(f"session not found: {session_id}")
        req = resolve_digest_request(
            message,
            session_connector_names=session.connector_names,
        )
        if juya_item_mode is not None:
            req = replace(req, juya_item_mode=juya_item_mode)
        if self._source_settings is not None:
            req = self._source_settings.apply(req)
        return req

    def delete_session(self, session_id: str) -> None:
        """Delete an inactive session; reject deletion while a request is active."""
        active = [
            request
            for request in self._store.list_requests(session_id)
            if request.status == "active"
        ]
        if active:
            raise SessionBusyError(f"session {session_id} has an active request")
        self._store.delete_session(session_id)

    @staticmethod
    def _normalize_submission(
        *,
        content: str,
        juya_item_mode: str | None,
        followup_target: dict[str, object] | None,
        followup_action: str | None,
        research_target: dict[str, object] | None = None,
        research_continuation_of: str | None = None,
        repeat_of_user_message_id: int | None = None,
        replace_source: str | None = None,
    ) -> dict[str, object]:
        return {
            "content": content,
            "juya_item_mode": juya_item_mode if juya_item_mode is not None else "issue",
            "followup_target": followup_target,
            "followup_action": followup_action,
            "research_target": research_target,
            "research_continuation_of": research_continuation_of,
            "repeat_of_user_message_id": repeat_of_user_message_id,
            "replace_source": replace_source,
        }

    def _stored_submission(self, record: SessionRequestRecord) -> dict[str, object]:
        interpretation = record.interpretation or {}
        stored = interpretation.get("submission")
        if isinstance(stored, dict):
            # Rows written before repeat shipped carry no repeat keys; fill them
            # so an identical replay still matches.
            return {
                **stored,
                "research_target": stored.get("research_target"),
                "research_continuation_of": stored.get("research_continuation_of"),
                "repeat_of_user_message_id": stored.get(
                    "repeat_of_user_message_id"
                ),
                "replace_source": stored.get("replace_source"),
            }
        for message in self._store.list_messages(record.session_id):
            if message.id == record.user_message_id:
                return self._normalize_submission(
                    content=message.content,
                    juya_item_mode=None,
                    followup_target=None,
                    followup_action=None,
                )
        return self._normalize_submission(
            content="",
            juya_item_mode=None,
            followup_target=None,
            followup_action=None,
        )

    def begin_request(
        self,
        session_id: str,
        *,
        content: str,
        request_id: str | None = None,
        juya_item_mode: str | None = None,
        followup_target: dict[str, object] | None = None,
        followup_action: str | None = None,
        research_target: dict[str, object] | None = None,
        research_continuation_of: str | None = None,
        repeat_of_user_message_id: int | None = None,
        replace_source: str | None = None,
        validate_research_target: Callable[[], None] | None = None,
    ) -> SessionRequestRecord:
        if self._store.get_session(session_id) is None:
            raise KeyError(f"session not found: {session_id}")

        submission = self._normalize_submission(
            content=content,
            juya_item_mode=juya_item_mode,
            followup_target=followup_target,
            followup_action=followup_action,
            research_target=research_target,
            research_continuation_of=research_continuation_of,
            repeat_of_user_message_id=repeat_of_user_message_id,
            replace_source=replace_source,
        )

        if request_id is not None:
            existing = self._store.get_request(session_id, request_id)
            if existing is not None:
                if existing.status == "active":
                    raise RequestInProgressError(
                        f"request {request_id!r} is already active for session {session_id!r}"
                    )
                if self._stored_submission(existing) != submission:
                    raise RequestConflictError(
                        f"request {request_id!r} submission does not match for session {session_id!r}"
                    )
                return existing

        if validate_research_target is not None:
            validate_research_target()

        active_requests = [
            request
            for request in self._store.list_requests(session_id)
            if request.status == "active"
        ]
        pending_juya = [
            request
            for request in active_requests
            if is_pending_juya_confirmation(request)
        ]
        blocking = [
            request
            for request in active_requests
            if request not in pending_juya
        ]
        if blocking:
            raise SessionBusyError(f"session {session_id} has an active request")
        for pending in pending_juya:
            self.cancel_request(session_id, pending.id)

        resolved_id = request_id if request_id is not None else str(uuid.uuid4())
        message = self.record_user_message(session_id, content=content)
        self._store.create_request(
            session_id,
            resolved_id,
            user_message_id=message.id,
            correlation_id=new_correlation_id(),
        )
        record = self._store.get_request(session_id, resolved_id)
        assert record is not None
        self.set_request_interpretation(
            session_id,
            resolved_id,
            {"submission": submission},
        )
        record = self._store.get_request(session_id, resolved_id)
        assert record is not None
        return record

    def interrupt_active_requests(self) -> int:
        """Mark leftover active requests interrupted after startup or crash."""
        return self._store.interrupt_active_requests()

    def attach_interim_assistant(
        self,
        session_id: str,
        request_id: str,
        *,
        content: str,
    ) -> int:
        request = self._store.get_request(session_id, request_id)
        if request is None or request.status != "active":
            raise KeyError(
                f"active request not found: session={session_id!r} request={request_id!r}"
            )
        with SqliteUnitOfWork(self._store.db_path) as uow:
            assistant_message_id = uow.session_store.insert_message(
                session_id,
                role="assistant",
                content=content,
            )
            if not uow.session_store.set_assistant_message_if_active(
                session_id,
                request_id,
                assistant_message_id=assistant_message_id,
            ):
                raise KeyError(
                    f"active request not found: session={session_id!r} request={request_id!r}"
                )
        return assistant_message_id

    def cancel_request(self, session_id: str, request_id: str) -> bool:
        request = self._store.get_request(session_id, request_id)
        if (
            request is None
            or request.status != "active"
            or request.run_id is not None
        ):
            return False

        try:
            with SqliteUnitOfWork(self._store.db_path) as uow:
                assistant_message_id = uow.session_store.insert_message(
                    session_id,
                    role="assistant",
                    content=CANCELLED_ASSISTANT_MESSAGE,
                )
                if not uow.session_store.mark_cancelled_if_active(
                    session_id,
                    request_id,
                    assistant_message_id=assistant_message_id,
                ):
                    raise _CancelRaceLost
        except _CancelRaceLost:
            return False
        return True

    def complete_request(
        self,
        session_id: str,
        request_id: str,
        *,
        status: str,
        content: str,
        run_id: int | None = None,
        error_code: str | None = None,
        error_message: str | None = None,
        research_record: ResearchRecord | None = None,
    ) -> int:
        request = self._store.get_request(session_id, request_id)
        if request is None or request.status != "active":
            raise KeyError(
                f"active request not found: session={session_id!r} request={request_id!r}"
            )

        with SqliteUnitOfWork(self._store.db_path) as uow:
            assistant_message_id = uow.session_store.insert_message(
                session_id,
                role="assistant",
                content=content,
                run_id=run_id,
            )
            if research_record is not None:
                if status != "succeeded" or run_id is not None:
                    raise RuntimeError("a research record requires successful research completion")
                persisted = uow.session_store.get_request(session_id, request_id)
                binding = (persisted.interpretation or {}).get("research") if persisted else None
                target = binding.get("target") if isinstance(binding, dict) else None
                if (
                    research_record.session_id != session_id
                    or research_record.request_id != request_id
                    or not isinstance(binding, dict)
                    or not isinstance(target, dict)
                    or research_record.digest_id != target.get("digest_id")
                    or research_record.display_rank != target.get("display_rank")
                    or research_record.question != binding.get("question")
                    or research_record.subject != binding.get("subject")
                    or research_record.continuation_of != binding.get("continuation_of")
                ):
                    raise RuntimeError("research record does not match its request")
                if research_record.continuation_of is not None:
                    prior = uow.digest_store.get_research_record(
                        session_id, research_record.continuation_of
                    )
                    if (
                        prior is None
                        or prior.request_id == request_id
                        or prior.digest_id != research_record.digest_id
                        or prior.display_rank != research_record.display_rank
                        or prior.subject != research_record.subject
                    ):
                        raise RuntimeError(
                            f"invalid continuation for request {request_id}"
                        )
                uow.digest_store.save_research_record(research_record)
            if not uow.session_store.mark_terminal_if_active(
                session_id,
                request_id,
                status=status,
                assistant_message_id=assistant_message_id,
                error_code=error_code,
                error_message=error_message,
            ):
                raise KeyError(
                    f"active request not found: session={session_id!r} request={request_id!r}"
                )
            if run_id is not None:
                uow.session_store.update_request_run_id(
                    session_id,
                    request_id,
                    run_id,
                )
        return assistant_message_id

    def get_research_record(
        self, session_id: str, request_id: str
    ) -> ResearchRecord | None:
        """Load the investigation saved for one session request."""
        return DigestStore(self._store.db_path).get_research_record(session_id, request_id)


__all__ = [
    "CANCELLED_ASSISTANT_MESSAGE",
    "RequestConflictError",
    "RequestInProgressError",
    "SessionBusyError",
    "SessionService",
]
