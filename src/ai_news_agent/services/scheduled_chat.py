"""Start or continue the one chat that belongs to a scheduled digest (Slice 3 T12)."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC
from pathlib import Path

from ai_news_agent.models import utcnow
from ai_news_agent.rendering import render_digest_markdown
from ai_news_agent.repositories.digest_store import DigestStore
from ai_news_agent.repositories.unit_of_work import SqliteUnitOfWork
from ai_news_agent.services.session_service import SessionService
from ai_news_agent.telemetry import new_correlation_id


class DigestNotFoundError(Exception):
    """No saved digest has this id."""


class DigestNotScheduledError(Exception):
    """The saved digest did not come from a scheduled run."""


@dataclass(frozen=True)
class ScheduledChatResult:
    session_id: str
    created: bool


class _ChatExists(Exception):
    """Raised inside the unit of work so the speculative session is rolled back."""

    def __init__(self, session_id: str) -> None:
        super().__init__(session_id)
        self.session_id = session_id


def start_or_continue_chat(db_path: str | Path, digest_id: int) -> ScheduledChatResult:
    """Return the digest's chat, creating it from saved evidence on first use."""
    if digest_id < 1 or digest_id > (1 << 63) - 1:  # SQLite integer range
        raise DigestNotFoundError(digest_id)
    store = DigestStore(db_path)
    context = store.get_followup_context_for_digest(digest_id)
    if context is None or context.digest is None or context.run_id is None:
        raise DigestNotFoundError(digest_id)
    run_id = context.run_id
    day = store.get_scheduled_date_for_run(run_id)
    if day is None:
        raise DigestNotScheduledError(digest_id)

    digest = context.digest
    title = f"Scheduled digest for {day}"
    reply = render_digest_markdown(
        digest, warnings=context.warnings, news_items=context.news_items
    )
    generated_at = digest.generated_at
    if generated_at.tzinfo is None:
        generated_at = generated_at.replace(tzinfo=UTC)
    session_id = str(uuid.uuid4())
    request_id = str(uuid.uuid4())

    try:
        with SqliteUnitOfWork(db_path) as uow:
            sessions = uow.session_store
            # The insert takes the write lock, so the chat lookup below cannot race.
            sessions.create_session(session_id, title=title)
            existing = uow.schedule_store.get_chat(run_id)
            if existing is not None:
                raise _ChatExists(existing)
            user_message_id = sessions.insert_message(
                session_id, role="user", content=title
            )
            # Dated at generation, so any digest collected in this chat sorts newer.
            sessions.create_request(
                session_id,
                request_id,
                user_message_id=user_message_id,
                correlation_id=new_correlation_id(),
                started_at=min(generated_at.astimezone(UTC), utcnow()).isoformat(),
            )
            # The same stored shape as a typed message, without owning a second copy.
            submission = SessionService._normalize_submission(
                content=title,
                juya_item_mode=None,
                followup_target=None,
                followup_action=None,
            )
            sessions.set_request_interpretation(
                session_id, request_id, {"submission": submission}
            )
            assistant_message_id = sessions.insert_message(
                session_id, role="assistant", content=reply, run_id=run_id
            )
            sessions.update_request_run_id(session_id, request_id, run_id)
            sessions.mark_terminal_if_active(
                session_id,
                request_id,
                status="succeeded",
                assistant_message_id=assistant_message_id,
            )
            uow.schedule_store.link_chat(run_id, session_id)
    except _ChatExists as found:
        return ScheduledChatResult(session_id=found.session_id, created=False)
    return ScheduledChatResult(session_id=session_id, created=True)
