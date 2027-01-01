"""Research record persistence (plan R6)."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import pytest
from pydantic import ValidationError

from ai_news_agent.models import SourceKind
from ai_news_agent.repositories.session_store import SessionStore
from ai_news_agent.repositories.unit_of_work import SqliteUnitOfWork
from ai_news_agent.research_evidence import ResearchObservation, ResearchPassage
from ai_news_agent.research_loop import ResearchAnswer, ResearchFinding, SourceOutcome
from ai_news_agent.research_scope import ApprovedResearchScope
from ai_news_agent.storage import SCHEMA_VERSION, DigestStore
from ai_news_agent.tools.schemas import ToolObservationStatus


def _table_names(db_path: Path) -> set[str]:
    con = sqlite3.connect(db_path)
    try:
        return {
            row[0]
            for row in con.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
    finally:
        con.close()


def _stored_schema_version(db_path: Path) -> str | None:
    con = sqlite3.connect(db_path)
    try:
        row = con.execute(
            "SELECT value FROM schema_meta WHERE key = 'schema_version'"
        ).fetchone()
        return row[0] if row else None
    finally:
        con.close()


def _foreign_keys(db_path: Path, table: str) -> list[sqlite3.Row]:
    con = sqlite3.connect(db_path)
    con.row_factory = sqlite3.Row
    try:
        return list(con.execute(f"PRAGMA foreign_key_list({table})"))
    finally:
        con.close()


_V3_SCHEMA_SQL = """
CREATE TABLE schema_meta (
  key TEXT PRIMARY KEY NOT NULL,
  value TEXT NOT NULL
);
CREATE TABLE sessions (
  id TEXT PRIMARY KEY NOT NULL,
  title TEXT,
  connector_names TEXT,
  items_per_source INTEGER,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE TABLE runs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  requested_at TEXT NOT NULL,
  timeframe TEXT,
  request_topics_json TEXT NOT NULL,
  connector_names_json TEXT NOT NULL,
  session_id TEXT REFERENCES sessions(id) ON DELETE SET NULL
);
CREATE TABLE news_items (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  run_id INTEGER NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
  source TEXT NOT NULL,
  source_id TEXT NOT NULL,
  url TEXT NOT NULL,
  title TEXT NOT NULL,
  published_at TEXT,
  collected_at TEXT NOT NULL,
  author TEXT,
  stars_or_views INTEGER,
  language TEXT,
  metadata_completeness REAL NOT NULL,
  raw_snippet TEXT,
  tags_json TEXT NOT NULL,
  topic_matches_json TEXT NOT NULL,
  content_confidence TEXT,
  raw_payload_json TEXT NOT NULL,
  UNIQUE (run_id, source, source_id)
);
CREATE TABLE ranked_items (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  run_id INTEGER NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
  news_item_id INTEGER NOT NULL REFERENCES news_items(id) ON DELETE CASCADE,
  score_total REAL NOT NULL,
  selected INTEGER NOT NULL,
  selection_reason TEXT NOT NULL,
  score_breakdown_json TEXT NOT NULL
);
CREATE TABLE digests (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  run_id INTEGER NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
  generated_at TEXT NOT NULL,
  topics_json TEXT NOT NULL,
  timeframe TEXT
);
CREATE TABLE digest_entries (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  digest_id INTEGER NOT NULL REFERENCES digests(id) ON DELETE CASCADE,
  source_kind TEXT NOT NULL,
  source_id TEXT NOT NULL,
  title TEXT NOT NULL,
  source_name TEXT NOT NULL,
  source_url TEXT NOT NULL,
  summary TEXT NOT NULL,
  why_it_matters TEXT NOT NULL,
  background_knowledge TEXT NOT NULL,
  follow_up_action TEXT NOT NULL,
  confidence_caveat TEXT
);
CREATE TABLE connector_warnings (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  run_id INTEGER NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
  connector TEXT NOT NULL,
  code TEXT NOT NULL,
  message TEXT NOT NULL,
  detail TEXT
);
CREATE TABLE session_messages (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
  sequence INTEGER NOT NULL,
  role TEXT NOT NULL CHECK (role IN ('user', 'assistant')),
  content TEXT NOT NULL,
  run_id INTEGER REFERENCES runs(id) ON DELETE SET NULL,
  created_at TEXT NOT NULL,
  UNIQUE (session_id, sequence)
);
CREATE TABLE session_requests (
  id TEXT NOT NULL,
  session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
  status TEXT NOT NULL CHECK (
    status IN ('active', 'succeeded', 'failed', 'cancelled', 'interrupted')
  ),
  user_message_id INTEGER NOT NULL REFERENCES session_messages(id) ON DELETE RESTRICT,
  assistant_message_id INTEGER REFERENCES session_messages(id) ON DELETE RESTRICT,
  run_id INTEGER REFERENCES runs(id) ON DELETE SET NULL,
  correlation_id TEXT NOT NULL,
  error_code TEXT,
  error_message TEXT,
  interpretation_json TEXT,
  started_at TEXT NOT NULL,
  completed_at TEXT,
  PRIMARY KEY (session_id, id)
);
INSERT INTO schema_meta (key, value) VALUES ('schema_version', '3');
"""


def _seed_v4_database(db_path: Path) -> tuple[str, str]:
    """Build a genuine schema-4 database using the v3 fixture and v4 DDL."""
    con = sqlite3.connect(db_path)
    try:
        con.executescript(_V3_SCHEMA_SQL)
        store = DigestStore(db_path)
        store._apply_v4_ddl(con)
        con.execute("UPDATE schema_meta SET value = '4' WHERE key = 'schema_version'")
        con.commit()
    finally:
        con.close()
    assert _stored_schema_version(db_path) == "4"
    assert "research_records" not in _table_names(db_path)
    assert "digest_schedule" not in _table_names(db_path)
    session_id = "sess-v4"
    sessions = SessionStore(db_path)
    sessions.create_session(session_id, title="Kept session")
    message_id = sessions.insert_message(session_id, role="user", content="kept")
    sessions.create_request(
        session_id, "req-v4", user_message_id=message_id, correlation_id="corr-v4"
    )
    return session_id, "req-v4"


def test_fresh_and_v4_databases_gain_research_records(tmp_path: Path) -> None:
    fresh = tmp_path / "fresh.db"
    DigestStore(fresh).init_schema()

    upgraded = tmp_path / "v4.db"
    session_id, request_id = _seed_v4_database(upgraded)
    DigestStore(upgraded).init_schema()

    for db_path in (fresh, upgraded):
        assert SCHEMA_VERSION == "7"
        assert _stored_schema_version(db_path) == "7"
        assert "research_records" in _table_names(db_path)
        keys = _foreign_keys(db_path, "research_records")
        assert any(
            row["table"] == "session_requests" and row["on_delete"] == "CASCADE"
            for row in keys
        )

    kept = SessionStore(upgraded).get_request(session_id, request_id)
    assert kept is not None
    assert kept.status == "active"
    DigestStore(upgraded).init_schema()
    assert _stored_schema_version(upgraded) == "7"


class _FailingV5Store(DigestStore):
    fail_after = "ddl"

    def _apply_v5_ddl(self, conn: sqlite3.Connection) -> None:
        super()._apply_v5_ddl(conn)
        if self.fail_after == "ddl":
            raise RuntimeError("v5 migration failed")

    def init_schema(self) -> None:
        if self.fail_after != "version":
            return super().init_schema()
        original = sqlite3.connect

        def connect(*args, **kwargs):  # type: ignore[no-untyped-def]
            conn = original(*args, **kwargs)

            def authorize(action, arg1, arg2, db_name, source):  # type: ignore[no-untyped-def]
                if action == sqlite3.SQLITE_INSERT and arg1 == "schema_meta":
                    return sqlite3.SQLITE_DENY
                return sqlite3.SQLITE_OK

            conn.set_authorizer(authorize)
            return conn

        sqlite3.connect = connect  # type: ignore[assignment]
        try:
            super().init_schema()
        finally:
            sqlite3.connect = original  # type: ignore[assignment]


def test_failed_v5_migration_leaves_database_usable_at_v4(tmp_path: Path) -> None:
    for stage in ("ddl", "version"):
        db_path = tmp_path / f"{stage}.db"
        _seed_v4_database(db_path)
        _FailingV5Store.fail_after = stage
        store = _FailingV5Store(db_path)

        with pytest.raises((RuntimeError, sqlite3.DatabaseError)):
            store.init_schema()

        assert _stored_schema_version(db_path) == "4"
        assert "research_records" not in _table_names(db_path)
        kept = SessionStore(db_path).get_request("sess-v4", "req-v4")
        assert kept is not None
        DigestStore(db_path).init_schema()
        assert _stored_schema_version(db_path) == "7"
        assert "research_records" in _table_names(db_path)


def _active_request(db_path: Path, session_id: str, request_id: str) -> None:
    SessionStore(db_path).create_session(session_id, title="Research")
    _request_in_session(db_path, session_id, request_id)


def _request_in_session(db_path: Path, session_id: str, request_id: str) -> None:
    sessions = SessionStore(db_path)
    message_id = sessions.insert_message(session_id, role="user", content="research it")
    sessions.create_request(
        session_id,
        request_id,
        user_message_id=message_id,
        correlation_id=f"corr-{request_id}",
    )


def _record(**overrides):
    from ai_news_agent.repositories.digest_store import ResearchRecord

    when = datetime(2026, 3, 1, 12, tzinfo=UTC)
    scope = ApprovedResearchScope(
        source_kind=SourceKind.GITHUB,
        source_id="acme/widget",
        subject_id="acme/widget",
        publisher="Acme docs",
        relationship="original_developer",
        entry_point="https://acme.example/docs/widget",
        project_path="/docs/widget",
    )
    evidence = [
        ResearchObservation(
            status=ToolObservationStatus.OK,
            summary="Read the install page.",
            requested_url="https://acme.example/docs/widget",
            final_url="https://acme.example/docs/widget/install",
            evidence_id="ev-1",
            retrieval_outcome="retrieved",
            extraction_completeness="truncated",
            publisher="Acme docs",
            relationship="original_developer",
            approved_scope=scope,
            retrieved_at=when,
            fresh=True,
            passages=[
                ResearchPassage(passage_id="p1", text="Needs 16 GB."),
                ResearchPassage(passage_id="p2", text="No measured total."),
            ],
            caveats=["Some source passages were omitted."],
            candidate_links=["https://other.example/unapproved"],
            data={"formatted_text": "Install: 16 GB", "raw_html": "<secret>"},
        )
    ]
    values = {
        "session_id": "sess-a",
        "request_id": "req-a",
        "question": "Can it run?",
        "digest_id": 7,
        "display_rank": 3,
        "subject": "acme/widget",
        "continuation_of": None,
        "evidence": evidence,
        "answer": ResearchAnswer(
            summary="Documented requirement only.",
            findings=[
                ResearchFinding(
                    kind="documented", claim="Needs 16 GB.", passage_ids=["p1"]
                )
            ],
            qualifications=["The measurement was not found."],
        ),
        "outcomes": [
            SourceOutcome(
                requested_url="https://acme.example/docs/widget",
                final_url="https://acme.example/docs/widget/install",
                retrieval_outcome="retrieved",
                extraction_completeness="truncated",
                evidence_id="ev-1",
            )
        ],
        "limitations": ["Some source passages were omitted."],
        "unresolved_gap": None,
        "stop_reason": "model_stop",
        "continuation_available": False,
    }
    values.update(overrides)
    return ResearchRecord(**values)


def test_saved_excerpt_snapshot_survives_record_reload(tmp_path: Path) -> None:
    db_path = tmp_path / "saved-excerpt.db"
    DigestStore(db_path).init_schema()
    _active_request(db_path, "sess-a", "req-a")
    snapshot = datetime(2025, 1, 2, tzinfo=UTC)
    observation = _record().evidence[0].model_copy(update={
        "evidence_id": "saved-test", "snapshot_at": snapshot,
        "retrieved_at": None, "fresh": False,
    })
    with SqliteUnitOfWork(db_path) as uow:
        uow.digest_store.save_research_record(_record(evidence=[observation]))
    loaded = DigestStore(db_path).get_research_record("sess-a", "req-a")
    assert loaded is not None
    assert loaded.evidence[0].snapshot_at == snapshot
    assert loaded.evidence[0].retrieved_at is None
    assert not loaded.evidence[0].fresh


def test_saved_record_keeps_supplied_evidence_without_auxiliary_text(tmp_path: Path) -> None:
    db_path = tmp_path / "records.db"
    DigestStore(db_path).init_schema()
    _active_request(db_path, "sess-a", "req-a")
    record = _record()

    with SqliteUnitOfWork(db_path) as uow:
        uow.digest_store.save_research_record(record)
    loaded = DigestStore(db_path).get_research_record("sess-a", "req-a")

    assert loaded == record.model_copy(
        update={
            "evidence": [
                record.evidence[0].model_copy(
                    update={"candidate_links": [], "data": {"formatted_text": "Install: 16 GB"}}
                )
            ]
        }
    )
    assert loaded.evidence[0].passages[1].text == "No measured total."
    assert loaded.evidence[0].retrieved_at == datetime(2026, 3, 1, 12, tzinfo=UTC)
    assert loaded.evidence[0].approved_scope == record.evidence[0].approved_scope
    assert "<secret>" not in loaded.model_dump_json()
    assert "other.example" not in loaded.model_dump_json()

    fallback = _record(
        request_id="req-fallback",
        answer=None,
        unresolved_gap="The question could not be concluded.",
        stop_reason="final_failure",
        continuation_available=True,
    )
    _request_in_session(db_path, "sess-a", "req-fallback")
    with SqliteUnitOfWork(db_path) as uow:
        uow.digest_store.save_research_record(fallback)
    loaded_fallback = DigestStore(db_path).get_research_record("sess-a", "req-fallback")
    assert loaded_fallback.answer is None
    assert loaded_fallback.continuation_available is True

    with pytest.raises((RuntimeError, ValidationError)):
        DigestStore(db_path).save_research_record(_record(request_id="req-unbound"))
    _request_in_session(db_path, "sess-a", "req-done")
    SessionStore(db_path).mark_terminal_if_active(
        "sess-a", "req-done", status="succeeded"
    )
    with SqliteUnitOfWork(db_path) as uow:
        with pytest.raises((RuntimeError, sqlite3.IntegrityError)):
            uow.digest_store.save_research_record(_record(request_id="req-done"))
    assert DigestStore(db_path).get_research_record("sess-a", "req-done") is None


def test_completion_commits_reply_success_and_record_together(tmp_path: Path) -> None:
    from ai_news_agent.models import Digest, DigestEntry, FollowUpAction
    from ai_news_agent.services.session_service import SessionService

    db_path = tmp_path / "completion.db"
    store = DigestStore(db_path)
    store.init_schema()
    generated = datetime(2026, 3, 1, tzinfo=UTC)
    run_id = store.save_run(
        requested_at=generated, timeframe="today", topics=["GPU"], connector_names=["github"]
    )
    store.save_digest(
        run_id,
        Digest(
            generated_at=generated,
            entries=[
                DigestEntry(
                    source_kind=SourceKind.GITHUB, source_id="acme/widget", title="Widget",
                    source_name="GitHub", source_url="https://github.com/acme/widget",
                    summary="S", why_it_matters="W", background_knowledge="B",
                    follow_up_action=FollowUpAction.READ,
                )
            ],
            topics=["GPU"], timeframe="today",
        ),
    )
    service = SessionService(SessionStore(db_path))
    session_id = service.create_session().id
    request = service.begin_request(
        session_id, content="Research item 1", request_id="req-complete"
    )
    service.set_request_interpretation(
        session_id,
        request.id,
        {
            "intent": "research",
            "research": {
                "target": {"digest_id": 1, "display_rank": 1},
                "question": "Can it run?",
                "subject": "acme/widget",
                "continuation_of": None,
            },
        },
    )
    record = _record(
        session_id=session_id,
        request_id=request.id,
        digest_id=1,
        display_rank=1,
    )

    message_id = service.complete_request(
        session_id,
        request.id,
        status="succeeded",
        content="Documented requirement only.",
        research_record=record,
    )

    completed = service.get_request(session_id, request.id)
    assert message_id > 0
    assert completed is not None and completed.status == "succeeded"
    assert completed.assistant_message_id == message_id
    assert service.get_research_record(session_id, request.id) == record.model_copy(
        update={
            "evidence": [
                record.evidence[0].model_copy(
                    update={"candidate_links": [], "data": {"formatted_text": "Install: 16 GB"}}
                )
            ]
        }
    )
    before = store.get_latest_followup_context()
    after = store.get_latest_followup_context()
    assert after.digest == before.digest
    assert after.run_id == before.run_id

    failing = SessionService(SessionStore(db_path))
    failed_request = failing.begin_request(
        session_id, content="Research again", request_id="req-fails"
    )
    failing.set_request_interpretation(
        session_id,
        failed_request.id,
        {
            "intent": "research",
            "research": {
                "target": {"digest_id": 7, "display_rank": 3},
                "question": "Can it run?",
                "subject": "acme/widget",
                "continuation_of": None,
            },
        },
    )
    original = DigestStore.save_research_record

    def fail_after_insert(self, candidate):  # type: ignore[no-untyped-def]
        original(self, candidate)
        raise RuntimeError("record write failed")

    DigestStore.save_research_record = fail_after_insert  # type: ignore[method-assign]
    try:
        with pytest.raises(RuntimeError, match="record write failed"):
            failing.complete_request(
                session_id, failed_request.id, status="succeeded", content="Must not remain.",
                research_record=_record(session_id=session_id, request_id=failed_request.id),
            )
    finally:
        DigestStore.save_research_record = original  # type: ignore[method-assign]
    left = failing.get_request(session_id, failed_request.id)
    assert left is not None and left.status == "active"
    assert left.assistant_message_id is None
    assert failing.get_research_record(session_id, failed_request.id) is None


def test_completion_rejects_record_without_matching_research_binding(
    tmp_path: Path,
) -> None:
    from ai_news_agent.services.session_service import SessionService

    db_path = tmp_path / "binding.db"
    DigestStore(db_path).init_schema()
    service = SessionService(SessionStore(db_path))
    session_id = service.create_session().id
    request = service.begin_request(session_id, content="Research item 1", request_id="req-bound")
    service.set_request_interpretation(
        session_id,
        request.id,
        {
            "intent": "research",
            "research": {
                "target": {"digest_id": 1, "display_rank": 1},
                "question": "Can it run?",
                "subject": "acme/widget",
                "continuation_of": None,
            },
        },
    )
    _request_in_session(db_path, session_id, "req-plain")
    other = service.get_request(session_id, "req-plain")
    assert other is not None
    candidates = (
        _record(session_id=session_id, request_id=request.id, digest_id=9),
        _record(session_id=session_id, request_id=request.id, display_rank=2),
        _record(session_id=session_id, request_id=request.id, question="Different question"),
        _record(session_id=session_id, request_id=request.id, subject="other/model"),
        _record(session_id=session_id, request_id=request.id, continuation_of="req-missing"),
        _record(session_id="other-session", request_id=request.id),
        _record(session_id=session_id, request_id=other.id),
    )

    for candidate in candidates:
        with pytest.raises((RuntimeError, ValueError, KeyError)):
            service.complete_request(
                session_id,
                request.id,
                status="succeeded",
                content="Must not remain.",
                research_record=candidate,
            )
        with pytest.raises((RuntimeError, ValueError, KeyError)):
            service.complete_request(
                session_id,
                request.id,
                status="failed",
                content="A failure cannot own research evidence.",
                error_code="research_failed",
                research_record=_record(session_id=session_id, request_id=request.id),
            )

    left = service.get_request(session_id, request.id)
    assert left is not None and left.status == "active"
    assert left.assistant_message_id is None
    assert service.get_research_record(session_id, request.id) is None
    assert service.get_research_record(session_id, other.id) is None


def _bind_research(
    service, session_id: str, request_id: str, **research
) -> None:
    binding = {
        "target": {"digest_id": 1, "display_rank": 1},
        "question": "Can it run?",
        "subject": "acme/widget",
        "continuation_of": None,
    }
    binding.update(research)
    service.set_request_interpretation(
        session_id, request_id, {"intent": "research", "research": binding}
    )


def test_continuation_links_only_matching_saved_record(tmp_path: Path) -> None:
    from ai_news_agent.services.session_service import SessionService

    db_path = tmp_path / "continuation.db"
    DigestStore(db_path).init_schema()
    service = SessionService(SessionStore(db_path))
    session_id = service.create_session().id
    other_session = service.create_session().id
    prior = service.begin_request(session_id, content="Research item 1", request_id="req-prior")
    _bind_research(service, session_id, prior.id)
    service.complete_request(
        session_id, prior.id, status="succeeded", content="Saved findings.",
        research_record=_record(
            session_id=session_id, request_id=prior.id, digest_id=1, display_rank=1
        ),
    )
    recordless = service.begin_request(
        session_id, content="Research without saving", request_id="req-recordless"
    )
    _bind_research(service, session_id, recordless.id, question="Different question")
    service.complete_request(
        session_id, recordless.id, status="succeeded", content="No record saved."
    )
    foreign = service.begin_request(
        other_session, content="Research item 1", request_id="req-foreign"
    )
    _bind_research(service, other_session, foreign.id)
    service.complete_request(
        other_session, foreign.id, status="succeeded", content="Foreign findings.",
        research_record=_record(
            session_id=other_session, request_id=foreign.id, digest_id=1, display_rank=1
        ),
    )

    invalid = (
        {"continuation_of": "req-missing"},
        {"continuation_of": "req-recordless"},
        {"continuation_of": "req-foreign"},
        {"continuation_of": "req-self", "request_id": "req-self"},
        {"continuation_of": "req-prior", "subject": "other/model"},
        {"continuation_of": "req-prior", "digest_id": 8},
    )
    for index, change in enumerate(invalid):
        request_id = str(change.get("request_id", f"req-bad-{index}"))
        request = service.begin_request(
            session_id, content=f"Continue {index}", request_id=request_id
        )
        _bind_research(
            service,
            session_id,
            request.id,
            continuation_of=change["continuation_of"],
            question="What changed?",
            subject=change.get("subject", "acme/widget"),
            target={
                "digest_id": change.get("digest_id", 1),
                "display_rank": 1,
            },
        )
        with pytest.raises((RuntimeError, ValueError, sqlite3.IntegrityError), match="continuation") as rejected:
            service.complete_request(
                session_id,
                request.id,
                status="succeeded",
                content="Must not remain.",
                research_record=_record(
                    session_id=session_id,
                    request_id=request.id,
                    digest_id=change.get("digest_id", 1),
                    display_rank=1,
                    subject=change.get("subject", "acme/widget"),
                    continuation_of=change["continuation_of"],
                    question="What changed?",
                ),
            )
        assert request.id in str(rejected.value)
        left = service.get_request(session_id, request.id)
        assert left is not None and left.status == "active"
        assert left.assistant_message_id is None
        assert service.get_research_record(session_id, request.id) is None
        service.complete_request(
            session_id, request.id, status="failed", content="The continuation was not saved.",
            error_code="research_not_saved",
        )

    follow = service.begin_request(
        session_id, content="Continue the research", request_id="req-follow"
    )
    _bind_research(
        service, session_id, follow.id, continuation_of="req-prior", question="What changed?"
    )
    follow_record = _record(
        session_id=session_id,
        request_id=follow.id,
        digest_id=1,
        display_rank=1,
        continuation_of="req-prior",
        question="What changed?",
    )
    service.complete_request(
        session_id, follow.id, status="succeeded", content="Continued findings.",
        research_record=follow_record,
    )
    loaded = service.get_research_record(session_id, follow.id)
    assert loaded is not None and loaded.continuation_of == "req-prior"
    assert loaded.question == "What changed?"
    assert service.get_research_record(session_id, prior.id).question == "Can it run?"


def test_records_follow_existing_request_lifecycle(tmp_path: Path) -> None:
    from ai_news_agent.services.session_service import (
        RequestConflictError,
        RequestInProgressError,
        SessionService,
    )

    db_path = tmp_path / "lifecycle.db"
    DigestStore(db_path).init_schema()
    service = SessionService(SessionStore(db_path))
    first = service.create_session().id
    second = service.create_session().id
    original = service.begin_request(first, content="Research item 1", request_id="req-shared")
    _bind_research(service, first, original.id)
    service.complete_request(
        first, original.id, status="succeeded", content="Original findings.",
        research_record=_record(
            session_id=first, request_id=original.id, digest_id=1, display_rank=1
        ),
    )
    replay = service.begin_request(first, content="Research item 1", request_id="req-shared")
    assert replay.id == original.id
    assert service.get_research_record(first, "req-shared").question == "Can it run?"
    with pytest.raises(RequestConflictError):
        service.begin_request(first, content="Research item 2", request_id="req-shared")
    assert service.get_research_record(first, "req-shared").question == "Can it run?"

    independent = service.begin_request(
        second, content="Research item 1", request_id="req-shared"
    )
    _bind_research(service, second, independent.id, question="Another session")
    service.complete_request(
        second, independent.id, status="succeeded", content="Independent findings.",
        research_record=_record(
            session_id=second, request_id=independent.id, digest_id=1, display_rank=1,
            question="Another session",
        ),
    )
    assert service.get_research_record(first, "req-shared").question == "Can it run?"
    assert service.get_research_record(second, "req-shared").question == "Another session"
    with pytest.raises(RuntimeError, match="active request"):
        with SqliteUnitOfWork(db_path) as uow:
            uow.digest_store.save_research_record(
                _record(session_id=first, request_id="req-shared", digest_id=1, display_rank=1)
            )

    active = service.begin_request(first, content="Research again", request_id="req-active")
    with pytest.raises(RequestInProgressError):
        service.begin_request(first, content="Research again", request_id="req-active")
    service.cancel_request(first, active.id)
    cancelled = service.get_request(first, active.id)
    assert cancelled is not None and cancelled.status == "cancelled"
    assert service.get_research_record(first, active.id) is None

    interrupted = service.begin_request(
        first, content="Research after restart", request_id="req-interrupted"
    )
    assert service.interrupt_active_requests() == 1
    assert service.get_request(first, interrupted.id).status == "interrupted"
    assert service.get_research_record(first, interrupted.id) is None

    committed = service.begin_request(first, content="Research then cancel", request_id="req-won")
    _bind_research(service, first, committed.id, question="Committed first")
    service.complete_request(
        first, committed.id, status="succeeded", content="Committed findings.",
        research_record=_record(
            session_id=first, request_id=committed.id, digest_id=1, display_rank=1,
            question="Committed first",
        ),
    )
    assert service.cancel_request(first, committed.id) is False
    assert service.get_request(first, committed.id).status == "succeeded"
    assert service.get_research_record(first, committed.id) is not None

    failed = service.begin_request(first, content="Research save fails", request_id="req-failed")
    _bind_research(service, first, failed.id, question="Not saved")
    service.complete_request(
        first, failed.id, status="failed", content="The research evidence was not saved.",
        error_code="research_not_saved",
    )
    assert service.get_request(first, failed.id).status == "failed"
    assert service.get_research_record(first, failed.id) is None

    service.delete_session(first)
    assert service.get_research_record(first, "req-shared") is None
    assert service.get_research_record(first, committed.id) is None
    assert service.get_research_record(second, "req-shared") is not None


def test_records_load_by_assistant_message_within_the_session_only(tmp_path: Path) -> None:
    from ai_news_agent.services.session_service import SessionService

    db_path = tmp_path / "records-by-message.db"
    store = DigestStore(db_path)
    store.init_schema()
    service = SessionService(SessionStore(db_path))
    session_id = service.create_session().id
    other_session = service.create_session().id

    saved = service.begin_request(session_id, content="Research item 1", request_id="req-saved")
    _bind_research(service, session_id, saved.id)
    saved_message = service.complete_request(
        session_id, saved.id, status="succeeded", content="Saved findings.",
        research_record=_record(session_id=session_id, request_id=saved.id,
                                digest_id=1, display_rank=1),
    )
    recordless = service.begin_request(session_id, content="Plain", request_id="req-plain")
    recordless_message = service.complete_request(
        session_id, recordless.id, status="succeeded", content="No record saved."
    )
    foreign = service.begin_request(other_session, content="Research item 1", request_id="req-foreign")
    _bind_research(service, other_session, foreign.id)
    foreign_message = service.complete_request(
        other_session, foreign.id, status="succeeded", content="Foreign findings.",
        research_record=_record(session_id=other_session, request_id=foreign.id,
                                digest_id=1, display_rank=1),
    )

    records = store.research_records_for_messages(
        session_id, [saved_message, recordless_message, foreign_message]
    )

    assert set(records) == {saved_message}
    assert records[saved_message].request_id == "req-saved"
    assert records[saved_message].evidence[0].passages[0].text == "Needs 16 GB."
    assert store.research_records_for_messages(session_id, []) == {}
