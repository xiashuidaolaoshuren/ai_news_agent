"""Scheduled digest generation tests (T4)."""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path

import pytest

from ai_news_agent.models import SourceKind
from ai_news_agent.scheduling.models import DigestSchedule
from ai_news_agent.source_settings import SourceSettingsService
from ai_news_agent.storage import DigestStore


def _db_with_schema(tmp_path: Path) -> Path:
    db_path = tmp_path / "scheduled.db"
    DigestStore(db_path).init_schema()
    return db_path


def multi_github_composition(db_path, request):  # noqa: ANN001
    db = Path(db_path)
    name = (request.connector_names or ["github"])[0]
    items = [_github_item(f"gh-{i}") for i in range(1, 6)]
    connector = _StubConnector(
        name,
        items=items,
        counter_label="collect",
        db_path=str(db),
    )
    return [connector], _StubDigestModel()


def juya_all_composition(db_path, request):  # noqa: ANN001
    db = Path(db_path)
    name = (request.connector_names or ["juya"])[0]
    connector = _StubConnector(
        name,
        items=_juya_story_items(34),
        counter_label="collect",
        db_path=str(db),
    )
    return [connector], _StubDigestModel()


def test_build_scheduled_request_uses_schedule_sources_topic_and_story_mode(
    tmp_path: Path,
) -> None:
    from ai_news_agent.scheduling.request import build_scheduled_request

    db_path = _db_with_schema(tmp_path)
    settings = SourceSettingsService(db_path)
    schedule = DigestSchedule(
        enabled=True,
        sources=(SourceKind.GITHUB, SourceKind.JUYA),
        topic="  agents  ",
    )

    req = build_scheduled_request(schedule, settings)

    assert req.connector_names == ["github", "juya"]
    assert req.primary_source == "github"
    assert req.topics == ["agents"]
    assert req.topics_are_filters is True
    assert req.timeframe is None
    assert req.juya_item_mode == "stories"


def test_build_scheduled_request_without_topic_keeps_default_topics(
    tmp_path: Path,
) -> None:
    from ai_news_agent.scheduling.request import build_scheduled_request
    from ai_news_agent.topics import DEFAULT_TOPICS

    db_path = _db_with_schema(tmp_path)
    settings = SourceSettingsService(db_path)
    schedule = DigestSchedule(
        enabled=True,
        sources=(SourceKind.JUYA,),
        topic="   ",
    )

    req = build_scheduled_request(schedule, settings)

    assert req.connector_names == ["juya"]
    assert req.primary_source == "juya"
    assert req.topics == list(DEFAULT_TOPICS)
    assert req.topics_are_filters is False


def test_build_scheduled_request_maps_topic_to_huggingface_filtered_deterministically(
    tmp_path: Path,
) -> None:
    from ai_news_agent.scheduling.request import build_scheduled_request

    db_path = _db_with_schema(tmp_path)
    settings = SourceSettingsService(db_path)
    schedule = DigestSchedule(
        enabled=True,
        sources=(SourceKind.HUGGINGFACE,),
        topic="retrieval",
    )

    req = build_scheduled_request(schedule, settings)

    assert req.huggingface_discovery_mode == "filtered"
    assert req.huggingface_search == "retrieval"


def test_build_scheduled_request_applies_live_profiles_counts_and_language(
    tmp_path: Path,
) -> None:
    from ai_news_agent.scheduling.request import build_scheduled_request

    db_path = _db_with_schema(tmp_path)
    settings = SourceSettingsService(db_path)
    settings.save_profile("juya", {"item_count": 3})
    settings.save_profile("github", {"item_count": 7})
    settings.save_language("zh-CN")
    schedule = DigestSchedule(
        enabled=True,
        sources=(SourceKind.JUYA, SourceKind.GITHUB),
    )

    first = build_scheduled_request(schedule, settings)
    assert first.source_item_counts == {"juya": 3, "github": 7}
    assert first.output_language == "zh-CN"
    assert first.juya_item_mode == "stories"
    assert first.juya_item_count_all is False

    settings.save_profile("juya", {"item_count": 9})
    settings.save_language("en")
    second = build_scheduled_request(schedule, settings)
    assert second.source_item_counts == {"juya": 9, "github": 7}
    assert second.output_language == "en"


def test_build_scheduled_request_enables_capped_juya_all_from_live_profile(
    tmp_path: Path,
) -> None:
    from ai_news_agent.scheduling.request import build_scheduled_request
    from ai_news_agent.source_settings import JUYA_ALL_CONFIRMATION_THRESHOLD

    db_path = _db_with_schema(tmp_path)
    settings = SourceSettingsService(db_path)
    settings.save_profile("juya", {"item_count": "all"})

    req = build_scheduled_request(
        DigestSchedule(enabled=True, sources=(SourceKind.JUYA,)), settings
    )

    assert req.juya_item_count_all is True
    assert req.juya_item_mode == "stories"
    assert req.juya_all_selection_limit == JUYA_ALL_CONFIRMATION_THRESHOLD
    assert req.juya_all_confirmed is False


def _juya_story_items(count: int) -> list:
    from ai_news_agent.models import NewsItem

    now = datetime(2026, 6, 16, 12, 0, tzinfo=UTC)
    return [
        NewsItem(
            source=SourceKind.JUYA,
            source_id=f"juya-story-issue-1-{i}",
            url=f"https://daily.juya.uk/2026/06/16/#story-{i}",
            title=f"story {i}",
            collected_at=now,
            raw_snippet=f"Evidence for story {i}",
            source_evidence={
                "juya_item_type": "story",
                "story_number": i,
                "issue_id": "juya-rss-issue-1",
                "issue_lead_title": "2026-06-16",
            },
        )
        for i in range(1, count + 1)
    ]


def empty_composition(db_path, request):  # noqa: ANN001, ARG001
    db = Path(db_path)
    name = (request.connector_names or ["github"])[0]
    connector = _StubConnector(
        name,
        items=[],
        counter_label="collect",
        db_path=str(db),
    )
    return [connector], _StubDigestModel()


def test_rank_items_node_forwards_juya_all_selection_limit() -> None:
    from ai_news_agent.graph.nodes import make_rank_items_node
    from ai_news_agent.graph.state import initial_state
    from ai_news_agent.request import DigestRequest

    now = datetime(2026, 6, 16, 12, 0, tzinfo=UTC)
    req = DigestRequest(
        connector_names=["juya"],
        juya_item_count_all=True,
        juya_item_mode="stories",
        juya_all_selection_limit=20,
    )
    node = make_rank_items_node(now_provider=lambda: now)
    state = initial_state(req, now=now)
    state["collected_items"] = _juya_story_items(34)

    out = node(state)

    ranked = out["ranked_items"]
    selected = [row for row in ranked if row.selected]
    assert len(ranked) == 34
    assert len(selected) == 20
    assert out.get("errors") is None


# ---------------------------------------------------------------------------
# Offline composition helpers (top-level so spawn workers can unpickle them).
# ---------------------------------------------------------------------------


def _bump_counter(db_path: Path, label: str) -> int:
    path = Path(db_path).with_name(f"{Path(db_path).name}.{label}.calls")
    with path.open("a", encoding="utf-8") as handle:
        handle.write("1\n")
    return sum(1 for _ in path.open(encoding="utf-8"))


def _read_counter(db_path: Path, label: str) -> int:
    path = Path(db_path).with_name(f"{Path(db_path).name}.{label}.calls")
    if not path.exists():
        return 0
    return sum(1 for _ in path.open(encoding="utf-8"))


class _StubConnector:
    def __init__(
        self,
        name: str,
        items: list | None = None,
        warnings: list | None = None,
        error: Exception | None = None,
        *,
        sleep_seconds: float = 0.0,
        counter_label: str | None = None,
        db_path: str | None = None,
    ) -> None:
        self._name = name
        self._items = list(items or [])
        self._warnings = list(warnings or [])
        self._error = error
        self._sleep_seconds = sleep_seconds
        self._counter_label = counter_label
        self._db_path = db_path

    def name(self) -> str:
        return self._name

    async def collect(self, request):  # noqa: ANN001, ARG002
        import asyncio

        if self._counter_label and self._db_path:
            _bump_counter(Path(self._db_path), self._counter_label)
        if self._sleep_seconds:
            await asyncio.sleep(self._sleep_seconds)
        if self._error is not None:
            raise self._error
        from ai_news_agent.connectors.base import ConnectorResult

        return ConnectorResult(
            items=list(self._items),
            warnings=list(self._warnings),
            raw_count=len(self._items),
        )

    async def aclose(self) -> None:
        return None


class _StubModel:
    def __init__(self, *, sleep_seconds: float = 0.0) -> None:
        self._sleep_seconds = sleep_seconds

    def generate_entry_fields(self, context: dict) -> dict:  # noqa: ARG002
        import time as _time

        if self._sleep_seconds:
            _time.sleep(self._sleep_seconds)
        return {
            "summary": "Stub summary",
            "why_it_matters": "Stub why",
            "background_knowledge": "Stub background",
            "follow_up_action": "read",
        }


class _StubDigestModel(_StubModel):
    pass


def _github_item(source_id: str = "gh-1") -> object:
    from ai_news_agent.models import ConfidenceLevel, NewsItem

    return NewsItem(
        source=SourceKind.GITHUB,
        source_id=source_id,
        url=f"https://github.com/demo/{source_id}",
        title=f"Repo {source_id}",
        collected_at=datetime(2026, 12, 26, 7, 0, tzinfo=UTC),
        metadata_completeness=0.9,
        content_confidence=ConfidenceLevel.HIGH,
        raw_snippet="Repo description",
    )


class _StubConnectorRequest:
    """Unused placeholder kept for readability of composition factories."""


def github_digest_composition(db_path, request):  # noqa: ANN001, ARG001
    db = Path(db_path)
    name = (request.connector_names or ["github"])[0]
    connector = _StubConnector(
        name,
        items=[_github_item()],
        counter_label="collect",
        db_path=str(db),
    )
    return [connector], _StubDigestModel()


def _seed_due_schedule(
    db_path: Path,
    *,
    sources: tuple[SourceKind, ...] = (SourceKind.GITHUB,),
    time_of_day: time = time(8, 0),
    timezone: str = "UTC",
    active_from: datetime | None = None,
    topic: str | None = None,
) -> None:
    from ai_news_agent.scheduling import ScheduleStore

    store = ScheduleStore(db_path)
    store.save_schedule(
        DigestSchedule(
            enabled=True,
            time_of_day=time_of_day,
            timezone=timezone,
            sources=sources,
            topic=topic,
            active_from=active_from,
        )
    )


def _set_llm_env(monkeypatch) -> None:
    monkeypatch.delenv("AI_NEWS_AGENT_SECRET_KEY", raising=False)
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    monkeypatch.delenv("OPENAI_MODEL", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")


def test_scheduled_check_generates_one_digest_and_is_idempotent_same_day(
    tmp_path: Path, monkeypatch
) -> None:
    from ai_news_agent.scheduling import ScheduleStore
    from ai_news_agent.scheduling.runner import run_scheduled_check

    _set_llm_env(monkeypatch)
    db_path = _db_with_schema(tmp_path)
    _seed_due_schedule(db_path)
    day = date(2026, 12, 26)
    now = datetime(2026, 12, 26, 8, 5, tzinfo=UTC)

    outcome = run_scheduled_check(
        db_path,
        now=now,
        invocation_started=_monotonic(),
        composition=github_digest_composition,
    )

    assert outcome.status == "generated"
    assert outcome.scheduled_date == day
    assert outcome.run_id is not None
    schedule_store = ScheduleStore(db_path)
    row = schedule_store.get_run(day)
    assert row is not None
    assert row.status == "generated"
    assert row.generation_attempts == 1
    assert row.run_id == outcome.run_id
    assert row.scheduled_for == datetime(2026, 12, 26, 8, 0, tzinfo=UTC)
    assert row.collected_at == now
    assert row.failed_sources == ()
    assert row.juya_omitted_count == 0
    assert row.reason is None
    assert schedule_store.find_usable_run_id(day) == outcome.run_id
    assert _read_counter(db_path, "collect") == 1

    digest_store = DigestStore(db_path)
    digest_id = digest_store.get_digest_id_for_run(outcome.run_id)
    assert digest_id is not None
    context = digest_store.get_followup_context_for_digest(digest_id)
    assert context is not None
    assert context.digest is not None
    assert len(context.digest.entries) == 1
    assert digest_store.get_latest_followup_context().digest is None

    second = run_scheduled_check(
        db_path,
        now=datetime(2026, 12, 26, 9, 0, tzinfo=UTC),
        invocation_started=_monotonic(),
        composition=github_digest_composition,
    )
    assert second.status == "not_due"
    assert _read_counter(db_path, "collect") == 1
    after = schedule_store.get_run(day)
    assert after is not None
    assert after.generation_attempts == 1
    assert schedule_store.find_usable_run_id(day) == outcome.run_id
    con = __import__("sqlite3").connect(db_path)
    try:
        run_count = con.execute(
            "SELECT COUNT(*) FROM runs WHERE scheduled_date = ?",
            (day.isoformat(),),
        ).fetchone()[0]
    finally:
        con.close()
    assert run_count == 1


def _monotonic() -> float:
    import time as _time

    return _time.monotonic()


def _clear_llm_env(monkeypatch) -> None:
    monkeypatch.delenv("AI_NEWS_AGENT_SECRET_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    monkeypatch.delenv("OPENAI_MODEL", raising=False)


def test_missing_llm_records_reason_without_attempt_and_repair_generates(
    tmp_path: Path, monkeypatch
) -> None:
    from ai_news_agent.scheduling import ScheduledRun, ScheduleStore
    from ai_news_agent.scheduling.runner import run_scheduled_check

    _clear_llm_env(monkeypatch)
    db_path = _db_with_schema(tmp_path)
    _seed_due_schedule(db_path)
    day = date(2026, 12, 26)

    outcome = run_scheduled_check(
        db_path,
        now=datetime(2026, 12, 26, 8, 5, tzinfo=UTC),
        invocation_started=_monotonic(),
        composition=github_digest_composition,
    )

    assert outcome.status == "failed"
    assert outcome.reason == "llm_unset"
    assert outcome.scheduled_date == day
    assert outcome.run_id is None
    store = ScheduleStore(db_path)
    row = store.get_run(day)
    assert row is not None
    assert row.status == "failed"
    assert row.generation_attempts == 0
    assert row.reason == "llm_unset"
    assert row.collected_at is None
    assert _read_counter(db_path, "collect") == 0
    con = __import__("sqlite3").connect(db_path)
    try:
        run_count = con.execute("SELECT COUNT(*) FROM runs").fetchone()[0]
    finally:
        con.close()
    assert run_count == 0

    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    repaired = run_scheduled_check(
        db_path,
        now=datetime(2026, 12, 26, 8, 10, tzinfo=UTC),
        invocation_started=_monotonic(),
        composition=github_digest_composition,
    )
    assert repaired.status == "generated"
    assert repaired.scheduled_date == day
    after = store.get_run(day)
    assert after is not None
    assert after.status == "generated"
    assert after.generation_attempts == 1
    assert after.reason is None
    assert _read_counter(db_path, "collect") == 1


def test_unreadable_saved_llm_never_falls_back_and_preserves_attempts(
    tmp_path: Path, monkeypatch
) -> None:
    from cryptography.fernet import Fernet

    from ai_news_agent.credentials import CredentialsProvider, key_file_path_for
    from ai_news_agent.scheduling import ScheduledRun, ScheduleStore
    from ai_news_agent.scheduling.runner import run_scheduled_check

    _clear_llm_env(monkeypatch)
    db_path = _db_with_schema(tmp_path)
    _seed_due_schedule(db_path)
    day = date(2026, 12, 26)
    key_file = key_file_path_for(db_path)
    key_bytes = Fernet.generate_key()
    key_file.write_bytes(key_bytes)
    CredentialsProvider(db_path, environ={}, key_file=key_file).save_llm(
        api_key="saved-secret-value", base_url=None, model=None
    )
    key_file.unlink()
    monkeypatch.setenv("OPENAI_API_KEY", "environment-fallback-value")
    store = ScheduleStore(db_path)
    store.save_run(
        ScheduledRun(
            scheduled_date=day,
            status="failed",
            generation_attempts=1,
            scheduled_for=datetime(2026, 12, 26, 8, 0, tzinfo=UTC),
            reason="source_failed",
        )
    )

    outcome = run_scheduled_check(
        db_path,
        now=datetime(2026, 12, 26, 8, 5, tzinfo=UTC),
        invocation_started=_monotonic(),
        composition=github_digest_composition,
    )

    assert outcome.status == "failed"
    assert outcome.reason == "llm_unreadable"
    assert outcome.scheduled_date == day
    row = store.get_run(day)
    assert row is not None
    assert row.status == "failed"
    assert row.generation_attempts == 1
    assert row.reason == "llm_unreadable"
    assert _read_counter(db_path, "collect") == 0
    assert "saved-secret-value" not in (outcome.reason or "")
    assert "environment-fallback-value" not in (outcome.reason or "")

    key_file.write_bytes(key_bytes)
    repaired = run_scheduled_check(
        db_path,
        now=datetime(2026, 12, 26, 8, 10, tzinfo=UTC),
        invocation_started=_monotonic(),
        composition=github_digest_composition,
    )
    assert repaired.status == "generated"
    assert repaired.scheduled_date == day
    after = store.get_run(day)
    assert after is not None
    assert after.generation_attempts == 2
    assert after.status == "generated"


def _juya_item(source_id: str = "juya-1", *, story: bool = True) -> object:
    from ai_news_agent.models import ConfidenceLevel, NewsItem

    evidence = (
        {
            "juya_item_type": "story",
            "story_number": 1,
            "issue_id": "juya-rss-issue-1",
        }
        if story
        else {"juya_item_type": "issue"}
    )
    return NewsItem(
        source=SourceKind.JUYA,
        source_id=source_id,
        url=f"https://daily.juya.uk/issue#story-1",
        title=f"Juya story {source_id}",
        collected_at=datetime(2026, 12, 26, 7, 0, tzinfo=UTC),
        metadata_completeness=0.9,
        content_confidence=ConfidenceLevel.HIGH,
        raw_snippet="Juya story evidence",
        source_evidence=evidence,
    )


def partial_and_raising_composition(db_path, request):  # noqa: ANN001
    from ai_news_agent.models import ConnectorWarning

    secret = "SECRET-LEAK-123"
    connectors = []
    for name in request.connector_names or ["github"]:
        if name == "juya":
            connectors.append(
                _StubConnector(
                    "juya",
                    items=[_juya_item()],
                    warnings=[
                        ConnectorWarning(
                            connector="juya",
                            code="auth_rejected",
                            message=f"juya rejected auth with {secret}",
                            detail=f"provider body {secret}",
                        )
                    ],
                )
            )
        else:
            connectors.append(
                _StubConnector(
                    name,
                    error=RuntimeError(f"provider exploded with {secret}"),
                )
            )
    return connectors, _StubDigestModel()


def test_partial_digest_names_failed_sources_and_redacts_secrets(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    _set_llm_env(monkeypatch)
    db_path = _db_with_schema(tmp_path)
    _seed_due_schedule(db_path, sources=(SourceKind.JUYA, SourceKind.GITHUB))
    day = date(2026, 12, 26)

    from ai_news_agent.scheduling import ScheduleStore
    from ai_news_agent.scheduling.runner import run_scheduled_check

    outcome = run_scheduled_check(
        db_path,
        now=datetime(2026, 12, 26, 8, 5, tzinfo=UTC),
        invocation_started=_monotonic(),
        composition=partial_and_raising_composition,
    )

    assert outcome.status == "generated"
    assert outcome.scheduled_date == day
    assert outcome.run_id is not None
    store = ScheduleStore(db_path)
    row = store.get_run(day)
    assert row is not None
    assert row.status == "generated"
    assert row.failed_sources == (SourceKind.GITHUB, SourceKind.JUYA)
    assert row.juya_omitted_count == 0
    captured = capsys.readouterr()
    assert "SECRET-LEAK-123" not in captured.out
    assert "SECRET-LEAK-123" not in captured.err

    digest_store = DigestStore(db_path)
    warning_rows = digest_store.get_connector_warnings_for_run(outcome.run_id)
    codes_by_connector = {(w.connector, w.code) for w in warning_rows}
    assert ("juya", "auth_rejected") in codes_by_connector
    assert ("github", "request_failed") in codes_by_connector
    for warning in warning_rows:
        assert "SECRET-LEAK-123" not in warning.message
        assert warning.detail is None or "SECRET-LEAK-123" not in warning.detail

    con = __import__("sqlite3").connect(db_path)
    try:
        health = {
            row[0]: row[1]
            for row in con.execute(
                """
                SELECT source, result FROM credential_health
                WHERE id IN (SELECT MAX(id) FROM credential_health GROUP BY source)
                """
            ).fetchall()
        }
        raw_warnings = con.execute(
            "SELECT message, detail FROM connector_warnings"
        ).fetchall()
    finally:
        con.close()
    assert health.get("github") != "ok"
    assert health.get("juya") != "ok"
    for message, detail in raw_warnings:
        assert "SECRET-LEAK-123" not in (message or "")
        assert "SECRET-LEAK-123" not in (detail or "")


def test_scheduled_collect_sanitizes_warnings_and_errors_directly(
    monkeypatch, caplog
) -> None:
    import asyncio
    import logging

    from ai_news_agent.connectors.base import ConnectorRequest
    from ai_news_agent.graph.nodes import make_collect_sources_node
    from ai_news_agent.graph.state import initial_state
    from ai_news_agent.models import ConnectorWarning
    from ai_news_agent.request import DigestRequest

    secret = "DIRECT-SECRET-456"
    juya = _StubConnector(
        "juya",
        items=[_juya_item()],
        warnings=[
            ConnectorWarning(
                connector="juya",
                code="credential_unreadable",
                message=f"raw message {secret}",
                detail=f"raw detail {secret}",
            )
        ],
    )
    github = _StubConnector(
        "github", error=RuntimeError(f"boom {secret}")
    )
    req = DigestRequest(connector_names=["juya", "github"])
    state = initial_state(
        req,
        now=datetime(2026, 12, 26, 8, 0, tzinfo=UTC),
        scheduled_date=date(2026, 12, 26),
    )
    state["connector_request"] = ConnectorRequest(topics=list(req.topics))
    node = make_collect_sources_node([juya, github])

    logger = logging.getLogger("ai_news_agent.graph.nodes.collect")
    logger.addHandler(caplog.handler)
    try:
        with caplog.at_level(logging.DEBUG, logger=logger.name):
            out = asyncio.run(node(state))
    finally:
        logger.removeHandler(caplog.handler)

    warnings = out.get("warnings", [])
    errors = out.get("errors", [])
    assert any(
        w.connector == "juya" and w.code == "credential_unreadable"
        for w in warnings
    )
    assert any(
        w.connector == "github" and w.code == "request_failed"
        for w in warnings
    )
    for warning in warnings:
        assert secret not in warning.message
        assert warning.detail is None or secret not in warning.detail
    assert errors
    assert all(error.connector is not None for error in errors)
    assert any(error.connector is SourceKind.GITHUB for error in errors)
    for error in errors:
        assert secret not in error.message
        assert error.detail is None or secret not in error.detail
    assert secret not in caplog.text
    collect_records = [
        record
        for record in caplog.records
        if record.name == "ai_news_agent.graph.nodes.collect"
    ]
    assert all(record.exc_info is None for record in collect_records)


def test_non_scheduled_collect_keeps_raw_error_detail_and_warnings() -> None:
    import asyncio

    from ai_news_agent.connectors.base import ConnectorRequest
    from ai_news_agent.graph.nodes import make_collect_sources_node
    from ai_news_agent.graph.state import initial_state
    from ai_news_agent.models import ConnectorWarning
    from ai_news_agent.request import DigestRequest

    secret = "PLAIN-SECRET"
    juya = _StubConnector(
        "juya",
        items=[_juya_item()],
        warnings=[
            ConnectorWarning(
                connector="juya",
                code="auth_rejected",
                message=f"raw warning {secret}",
                detail=f"raw detail {secret}",
            )
        ],
    )
    github = _StubConnector("github", error=RuntimeError(f"plain boom {secret}"))
    req = DigestRequest(connector_names=["juya", "github"])
    state = initial_state(req, now=datetime(2026, 12, 26, 8, 0, tzinfo=UTC))
    state["connector_request"] = ConnectorRequest(topics=list(req.topics))
    node = make_collect_sources_node([juya, github])

    out = asyncio.run(node(state))

    warnings = out["warnings"]
    assert any(secret in w.message for w in warnings)
    errors = out["errors"]
    assert any(error.connector is SourceKind.GITHUB for error in errors)
    assert any(secret in (error.detail or "") for error in errors)


def failing_empty_composition(db_path, request):  # noqa: ANN001
    from ai_news_agent.models import ConnectorWarning

    db = Path(db_path)
    name = (request.connector_names or ["github"])[0]
    connector = _StubConnector(
        name,
        items=[],
        warnings=[
            ConnectorWarning(
                connector=name,
                code="search_failed",
                message="search failed SECRET-EMPTY-789",
                detail="SECRET-EMPTY-789",
            )
        ],
        counter_label="collect",
        db_path=str(db),
    )
    return [connector], _StubDigestModel()


class _RaisingModel:
    def generate_entry_fields(self, context: dict) -> dict:  # noqa: ARG002
        raise RuntimeError("model exploded SECRET-MODEL-999")


def raising_model_composition(db_path, request):  # noqa: ANN001, ARG001
    db = Path(db_path)
    name = (request.connector_names or ["github"])[0]
    connector = _StubConnector(
        name,
        items=[_github_item()],
        counter_label="collect",
        db_path=str(db),
    )
    return [connector], _RaisingModel()


def crashing_once_composition(db_path, request):  # noqa: ANN001
    import os

    db = Path(db_path)
    calls = _bump_counter(db, "crash")
    if calls == 1:
        os._exit(7)
    return github_digest_composition(db, request)


def test_stale_generating_row_without_marker_consumes_attempt(
    tmp_path: Path, monkeypatch
) -> None:
    from ai_news_agent.scheduling import ScheduledRun, ScheduleStore
    from ai_news_agent.scheduling.runner import run_scheduled_check

    _set_llm_env(monkeypatch)
    db_path = _db_with_schema(tmp_path)
    _seed_due_schedule(db_path)
    day = date(2026, 12, 26)
    store = ScheduleStore(db_path)
    store.save_run(
        ScheduledRun(
            scheduled_date=day,
            status="generating",
            generation_attempts=1,
            scheduled_for=datetime(2026, 12, 26, 8, 0, tzinfo=UTC),
            collected_at=datetime(2026, 12, 26, 8, 0, tzinfo=UTC),
        )
    )

    outcome = run_scheduled_check(
        db_path,
        now=datetime(2026, 12, 26, 8, 30, tzinfo=UTC),
        invocation_started=_monotonic(),
        composition=github_digest_composition,
    )

    assert outcome.status == "generated"
    assert outcome.scheduled_date == day
    row = store.get_run(day)
    assert row is not None
    assert row.status == "generated"
    assert row.generation_attempts == 2
    assert _read_counter(db_path, "collect") == 1


def test_stale_generating_row_at_attempt_limit_does_not_collect(
    tmp_path: Path, monkeypatch
) -> None:
    from ai_news_agent.scheduling import ScheduledRun, ScheduleStore
    from ai_news_agent.scheduling.runner import run_scheduled_check

    _set_llm_env(monkeypatch)
    db_path = _db_with_schema(tmp_path)
    _seed_due_schedule(db_path)
    day = date(2026, 12, 26)
    store = ScheduleStore(db_path)
    store.save_run(
        ScheduledRun(
            scheduled_date=day,
            status="generating",
            generation_attempts=2,
            scheduled_for=datetime(2026, 12, 26, 8, 0, tzinfo=UTC),
            collected_at=datetime(2026, 12, 26, 8, 0, tzinfo=UTC),
        )
    )

    outcome = run_scheduled_check(
        db_path,
        now=datetime(2026, 12, 26, 8, 30, tzinfo=UTC),
        invocation_started=_monotonic(),
        composition=github_digest_composition,
    )

    assert outcome.status == "not_due"
    assert outcome.reason == "attempts_exhausted"
    assert outcome.scheduled_date == day
    assert _read_counter(db_path, "collect") == 0
    row = store.get_run(day)
    assert row is not None
    assert row.status == "failed"
    assert row.generation_attempts == 2
    assert row.reason == "interrupted"


def _persist_committed_bundle(
    db_path: Path, *, day: date
) -> tuple[int, datetime]:
    from ai_news_agent.models import (
        ConnectorWarning,
        Digest,
        DigestEntry,
        FollowUpAction,
        RankedItem,
    )
    from ai_news_agent.ranking import (
        JUYA_ALL_CAP_SELECTION_REASON,
        rank_items,
    )

    generated_at = datetime(2026, 12, 26, 8, 1, tzinfo=UTC)
    items = _juya_story_items(34)
    ranked = rank_items(
        items,
        top_n=5,
        source_item_counts={},
        juya_item_count_all=True,
        juya_all_selection_limit=20,
        now=generated_at,
    )
    assert sum(1 for r in ranked if r.selection_reason == JUYA_ALL_CAP_SELECTION_REASON) == 14
    entries = [
        DigestEntry(
            source_kind=SourceKind.JUYA,
            source_id=row.item.source_id,
            title=row.item.title,
            source_name="Juya",
            source_url=row.item.url,
            summary="Saved summary",
            why_it_matters="Saved why",
            background_knowledge="Saved bg",
            follow_up_action=FollowUpAction.READ,
        )
        for row in ranked
        if row.selected
    ]
    warnings = [
        ConnectorWarning(
            connector="github",
            code="request_failed",
            message="github collection failed",
            detail=None,
        ),
        ConnectorWarning(
            connector="juya",
            code="auth_rejected",
            message="juya reported auth_rejected",
            detail=None,
        ),
    ]
    digest = Digest(
        generated_at=generated_at,
        entries=entries,
        topics=[],
        timeframe=None,
    )
    store = DigestStore(db_path)
    run_id = store.save_digest_bundle(
        requested_at=generated_at,
        timeframe=None,
        topics=[],
        connector_names=["juya", "github"],
        items=items,
        warnings=warnings,
        ranked=ranked,
        digest=digest,
        scheduled_date=day,
    )
    return run_id, generated_at


def test_post_commit_crash_recovery_reuses_digest_at_attempt_limit_despite_config_change(
    tmp_path: Path, monkeypatch
) -> None:
    from ai_news_agent.scheduling import DigestSchedule, ScheduledRun, ScheduleStore
    from ai_news_agent.scheduling.runner import run_scheduled_check

    _clear_llm_env(monkeypatch)
    db_path = _db_with_schema(tmp_path)
    day = date(2026, 12, 26)
    collected_at = datetime(2026, 12, 26, 8, 0, 30, tzinfo=UTC)
    schedule_store = ScheduleStore(db_path)
    schedule_store.save_schedule(
        DigestSchedule(
            enabled=True,
            time_of_day=time(8, 0),
            timezone="UTC",
            sources=(SourceKind.GITHUB, SourceKind.JUYA),
        )
    )
    marker_run_id, _generated_at = _persist_committed_bundle(db_path, day=day)
    schedule_store.save_run(
        ScheduledRun(
            scheduled_date=day,
            status="generating",
            generation_attempts=2,
            scheduled_for=datetime(2026, 12, 26, 8, 0, tzinfo=UTC),
            collected_at=collected_at,
        )
    )
    settings = SourceSettingsService(db_path)
    settings.save_profile("juya", {"item_count": 5})
    settings.save_language("zh-CN")
    schedule_store.save_schedule(
        DigestSchedule(
            enabled=True,
            time_of_day=time(8, 0),
            timezone="UTC",
            sources=(SourceKind.JUYA,),
        )
    )

    outcome = run_scheduled_check(
        db_path,
        now=datetime(2026, 12, 26, 8, 30, tzinfo=UTC),
        invocation_started=_monotonic(),
        composition=github_digest_composition,
    )

    assert outcome.status == "generated"
    assert outcome.scheduled_date == day
    assert outcome.run_id == marker_run_id
    assert _read_counter(db_path, "collect") == 0
    row = schedule_store.get_run(day)
    assert row is not None
    assert row.status == "generated"
    assert row.generation_attempts == 2
    assert row.run_id == marker_run_id
    assert row.scheduled_for == datetime(2026, 12, 26, 8, 0, tzinfo=UTC)
    assert row.collected_at == collected_at
    assert row.failed_sources == (SourceKind.GITHUB, SourceKind.JUYA)
    assert row.juya_omitted_count == 14
    assert row.reason is None
    con = __import__("sqlite3").connect(db_path)
    try:
        run_count = con.execute(
            "SELECT COUNT(*) FROM runs WHERE scheduled_date = ?", (day.isoformat(),)
        ).fetchone()[0]
    finally:
        con.close()
    assert run_count == 1


def test_post_commit_recovery_falls_back_to_digest_generated_at(
    tmp_path: Path, monkeypatch
) -> None:
    from ai_news_agent.scheduling import DigestSchedule, ScheduledRun, ScheduleStore
    from ai_news_agent.scheduling.runner import run_scheduled_check

    _clear_llm_env(monkeypatch)
    db_path = _db_with_schema(tmp_path)
    day = date(2026, 12, 26)
    schedule_store = ScheduleStore(db_path)
    schedule_store.save_schedule(
        DigestSchedule(
            enabled=True,
            time_of_day=time(8, 0),
            timezone="UTC",
            sources=(SourceKind.JUYA,),
        )
    )
    marker_run_id, generated_at = _persist_committed_bundle(db_path, day=day)
    schedule_store.save_run(
        ScheduledRun(
            scheduled_date=day,
            status="generating",
            generation_attempts=1,
            scheduled_for=datetime(2026, 12, 26, 8, 0, tzinfo=UTC),
            collected_at=None,
        )
    )

    outcome = run_scheduled_check(
        db_path,
        now=datetime(2026, 12, 26, 8, 30, tzinfo=UTC),
        invocation_started=_monotonic(),
        composition=github_digest_composition,
    )

    assert outcome.status == "generated"
    assert outcome.run_id == marker_run_id
    row = schedule_store.get_run(day)
    assert row is not None
    assert row.status == "generated"
    assert row.generation_attempts == 1
    assert row.collected_at == generated_at
    assert row.juya_omitted_count == 14


@pytest.mark.parametrize(
    ("status", "attempts"),
    [("failed", 1), ("pending", 0)],
)
def test_non_terminal_row_with_committed_digest_is_reconciled_without_regenerating(
    tmp_path: Path, monkeypatch, status: str, attempts: int
) -> None:
    from ai_news_agent.scheduling import DigestSchedule, ScheduledRun, ScheduleStore
    from ai_news_agent.scheduling.runner import run_scheduled_check

    _set_llm_env(monkeypatch)
    db_path = _db_with_schema(tmp_path)
    day = date(2026, 12, 26)
    schedule_store = ScheduleStore(db_path)
    schedule_store.save_schedule(
        DigestSchedule(
            enabled=True,
            time_of_day=time(8, 0),
            timezone="UTC",
            sources=(SourceKind.GITHUB, SourceKind.JUYA),
        )
    )
    _persist_committed_bundle(db_path, day=day)
    marker_run_id = schedule_store.find_usable_run_id(day)
    assert marker_run_id is not None
    collected_at = datetime(2026, 12, 26, 8, 0, 30, tzinfo=UTC)
    schedule_store.save_run(
        ScheduledRun(
            scheduled_date=day,
            status=status,  # type: ignore[arg-type]
            generation_attempts=attempts,
            run_id=None,
            scheduled_for=datetime(2026, 12, 26, 8, 0, tzinfo=UTC),
            collected_at=collected_at,
            reason="store_failed" if status == "failed" else None,
        )
    )

    outcome = run_scheduled_check(
        db_path,
        now=datetime(2026, 12, 26, 8, 30, tzinfo=UTC),
        invocation_started=_monotonic(),
        composition=github_digest_composition,
    )

    assert outcome.status == "generated"
    assert outcome.scheduled_date == day
    assert outcome.run_id == marker_run_id
    assert _read_counter(db_path, "collect") == 0
    row = schedule_store.get_run(day)
    assert row is not None
    assert row.status == "generated"
    assert row.generation_attempts == attempts
    assert row.run_id == marker_run_id
    assert row.reason is None
    assert row.collected_at == collected_at
    assert row.failed_sources == (SourceKind.GITHUB, SourceKind.JUYA)
    assert row.juya_omitted_count == 14


def test_usable_digest_without_run_row_is_reconciled_before_generation(
    tmp_path: Path, monkeypatch
) -> None:
    from ai_news_agent.scheduling import DigestSchedule, ScheduleStore
    from ai_news_agent.scheduling.runner import run_scheduled_check

    _set_llm_env(monkeypatch)
    db_path = _db_with_schema(tmp_path)
    day = date(2026, 12, 26)
    schedule_store = ScheduleStore(db_path)
    schedule_store.save_schedule(
        DigestSchedule(
            enabled=True,
            time_of_day=time(8, 0),
            timezone="UTC",
            sources=(SourceKind.GITHUB, SourceKind.JUYA),
        )
    )
    _persist_committed_bundle(db_path, day=day)
    marker_run_id = schedule_store.find_usable_run_id(day)
    assert marker_run_id is not None

    outcome = run_scheduled_check(
        db_path,
        now=datetime(2026, 12, 26, 8, 30, tzinfo=UTC),
        invocation_started=_monotonic(),
        composition=github_digest_composition,
    )

    assert outcome.status == "generated"
    assert outcome.scheduled_date == day
    assert outcome.run_id == marker_run_id
    assert _read_counter(db_path, "collect") == 0
    row = schedule_store.get_run(day)
    assert row is not None
    assert row.status == "generated"
    assert row.run_id == marker_run_id
    assert row.failed_sources == (SourceKind.GITHUB, SourceKind.JUYA)
    assert row.juya_omitted_count == 14


def after_midnight_composition(db_path, request):  # noqa: ANN001
    import ai_news_agent.graph.workflow as workflow_module

    workflow_module.utcnow = lambda: datetime(  # type: ignore[assignment]
        2026, 12, 27, 0, 5, tzinfo=UTC
    )
    return github_digest_composition(db_path, request)


def test_catch_up_same_day_runs_with_original_scheduled_for(
    tmp_path: Path, monkeypatch
) -> None:
    from ai_news_agent.scheduling import ScheduleStore
    from ai_news_agent.scheduling.runner import run_scheduled_check

    _set_llm_env(monkeypatch)
    db_path = _db_with_schema(tmp_path)
    _seed_due_schedule(db_path, time_of_day=time(8, 0))
    day = date(2026, 12, 26)

    outcome = run_scheduled_check(
        db_path,
        now=datetime(2026, 12, 26, 14, 0, tzinfo=UTC),
        invocation_started=_monotonic(),
        composition=github_digest_composition,
    )

    assert outcome.status == "generated"
    assert outcome.scheduled_date == day
    row = ScheduleStore(db_path).get_run(day)
    assert row is not None
    assert row.status == "generated"
    assert row.scheduled_for == datetime(2026, 12, 26, 8, 0, tzinfo=UTC)
    assert row.collected_at == datetime(2026, 12, 26, 14, 0, tzinfo=UTC)


def test_retry_after_schedule_edit_keeps_original_scheduled_for(
    tmp_path: Path, monkeypatch
) -> None:
    from ai_news_agent.scheduling import DigestSchedule, ScheduleStore
    from ai_news_agent.scheduling.runner import run_scheduled_check

    _set_llm_env(monkeypatch)
    db_path = _db_with_schema(tmp_path)
    _seed_due_schedule(db_path, time_of_day=time(8, 0))
    day = date(2026, 12, 26)
    first = run_scheduled_check(
        db_path,
        now=datetime(2026, 12, 26, 8, 5, tzinfo=UTC),
        invocation_started=_monotonic(),
        composition=failing_empty_composition,
    )
    assert first.status == "failed"
    store = ScheduleStore(db_path)
    store.save_schedule(
        DigestSchedule(
            enabled=True,
            time_of_day=time(9, 0),
            timezone="UTC",
            sources=(SourceKind.GITHUB,),
        )
    )

    second = run_scheduled_check(
        db_path,
        now=datetime(2026, 12, 26, 14, 0, tzinfo=UTC),
        invocation_started=_monotonic(),
        composition=github_digest_composition,
    )

    assert second.status == "generated"
    row = store.get_run(day)
    assert row is not None
    assert row.status == "generated"
    assert row.generation_attempts == 2
    assert row.scheduled_for == datetime(2026, 12, 26, 8, 0, tzinfo=UTC)


def test_check_started_at_2350_finishes_under_original_date(
    tmp_path: Path, monkeypatch
) -> None:
    from ai_news_agent.scheduling import ScheduleStore
    from ai_news_agent.scheduling.runner import run_scheduled_check

    _set_llm_env(monkeypatch)
    db_path = _db_with_schema(tmp_path)
    _seed_due_schedule(db_path, time_of_day=time(23, 0))
    day = date(2026, 12, 26)

    outcome = run_scheduled_check(
        db_path,
        now=datetime(2026, 12, 26, 23, 50, tzinfo=UTC),
        invocation_started=_monotonic(),
        composition=after_midnight_composition,
    )

    assert outcome.status == "generated"
    assert outcome.scheduled_date == day
    assert outcome.run_id is not None
    store = ScheduleStore(db_path)
    row = store.get_run(day)
    assert row is not None
    assert row.status == "generated"
    assert row.collected_at == datetime(2026, 12, 26, 23, 50, tzinfo=UTC)
    assert store.get_run(date(2026, 12, 27)) is None
    digest_store = DigestStore(db_path)
    digest_id = digest_store.get_digest_id_for_run(outcome.run_id)
    assert digest_id is not None
    context = digest_store.get_followup_context_for_digest(digest_id)
    assert context is not None
    assert context.digest is not None
    assert context.digest.generated_at == datetime(2026, 12, 27, 0, 5, tzinfo=UTC)
    con = __import__("sqlite3").connect(db_path)
    try:
        scheduled_dates = [
            row[0] for row in con.execute("SELECT scheduled_date FROM runs").fetchall()
        ]
    finally:
        con.close()
    assert scheduled_dates == [day.isoformat()]


def test_check_after_midnight_does_not_start_previous_date_and_marks_missed(
    tmp_path: Path, monkeypatch
) -> None:
    from ai_news_agent.scheduling import ScheduleStore
    from ai_news_agent.scheduling.runner import run_scheduled_check

    _set_llm_env(monkeypatch)
    db_path = _db_with_schema(tmp_path)
    _seed_due_schedule(
        db_path,
        time_of_day=time(8, 0),
        active_from=datetime(2026, 12, 25, 0, 0, tzinfo=UTC),
    )
    store = ScheduleStore(db_path)

    outcome = run_scheduled_check(
        db_path,
        now=datetime(2026, 12, 27, 0, 5, tzinfo=UTC),
        invocation_started=_monotonic(),
        composition=github_digest_composition,
    )

    assert outcome.status == "not_due"
    assert _read_counter(db_path, "collect") == 0
    assert store.get_run(date(2026, 12, 27)) is None
    for missed_day in (date(2026, 12, 25), date(2026, 12, 26)):
        row = store.get_run(missed_day)
        assert row is not None
        assert row.status == "missed"
        assert row.generation_attempts == 0
    assert store.find_usable_run_id(date(2026, 12, 26)) is None


def test_earlier_pending_row_becomes_missed_without_collection(
    tmp_path: Path, monkeypatch
) -> None:
    from ai_news_agent.scheduling import ScheduledRun, ScheduleStore
    from ai_news_agent.scheduling.runner import run_scheduled_check

    _set_llm_env(monkeypatch)
    db_path = _db_with_schema(tmp_path)
    _seed_due_schedule(db_path, time_of_day=time(8, 0))
    store = ScheduleStore(db_path)
    store.save_run(
        ScheduledRun(
            scheduled_date=date(2026, 12, 26),
            status="pending",
            generation_attempts=0,
            scheduled_for=datetime(2026, 12, 26, 8, 0, tzinfo=UTC),
        )
    )

    outcome = run_scheduled_check(
        db_path,
        now=datetime(2026, 12, 27, 0, 5, tzinfo=UTC),
        invocation_started=_monotonic(),
        composition=github_digest_composition,
    )

    assert outcome.status == "not_due"
    assert _read_counter(db_path, "collect") == 0
    row = store.get_run(date(2026, 12, 26))
    assert row is not None
    assert row.status == "missed"
    assert row.generation_attempts == 0


def test_worker_crash_counts_as_one_attempt_and_retries(
    tmp_path: Path, monkeypatch
) -> None:
    from ai_news_agent.scheduling import ScheduleStore
    from ai_news_agent.scheduling.runner import run_scheduled_check

    _set_llm_env(monkeypatch)
    db_path = _db_with_schema(tmp_path)
    _seed_due_schedule(db_path)
    day = date(2026, 12, 26)
    store = ScheduleStore(db_path)

    crashed = run_scheduled_check(
        db_path,
        now=datetime(2026, 12, 26, 8, 5, tzinfo=UTC),
        invocation_started=_monotonic(),
        composition=crashing_once_composition,
    )
    assert crashed.status == "failed"
    assert crashed.reason == "worker_crashed"
    assert crashed.scheduled_date == day
    row = store.get_run(day)
    assert row is not None
    assert row.status == "failed"
    assert row.generation_attempts == 1
    assert row.reason == "worker_crashed"
    assert _read_counter(db_path, "collect") == 0

    retried = run_scheduled_check(
        db_path,
        now=datetime(2026, 12, 26, 8, 15, tzinfo=UTC),
        invocation_started=_monotonic(),
        composition=crashing_once_composition,
    )
    assert retried.status == "generated"
    assert retried.scheduled_date == day
    row = store.get_run(day)
    assert row is not None
    assert row.status == "generated"
    assert row.generation_attempts == 2
    assert _read_counter(db_path, "collect") == 1


def test_empty_run_with_source_failure_retries_only_twice(
    tmp_path: Path, monkeypatch
) -> None:
    from ai_news_agent.scheduling import ScheduleStore
    from ai_news_agent.scheduling.runner import run_scheduled_check

    _set_llm_env(monkeypatch)
    db_path = _db_with_schema(tmp_path)
    _seed_due_schedule(db_path)
    day = date(2026, 12, 26)
    store = ScheduleStore(db_path)

    first = run_scheduled_check(
        db_path,
        now=datetime(2026, 12, 26, 8, 5, tzinfo=UTC),
        invocation_started=_monotonic(),
        composition=failing_empty_composition,
    )
    assert first.status == "failed"
    assert first.reason == "source_failed"
    assert first.scheduled_date == day
    row = store.get_run(day)
    assert row is not None
    assert row.status == "failed"
    assert row.generation_attempts == 1
    assert row.failed_sources == (SourceKind.GITHUB,)
    assert row.reason == "source_failed"
    assert row.run_id is None
    assert _read_counter(db_path, "collect") == 1

    second = run_scheduled_check(
        db_path,
        now=datetime(2026, 12, 26, 8, 15, tzinfo=UTC),
        invocation_started=_monotonic(),
        composition=failing_empty_composition,
    )
    assert second.status == "failed"
    assert second.reason == "source_failed"
    row = store.get_run(day)
    assert row is not None
    assert row.status == "failed"
    assert row.generation_attempts == 2
    assert row.failed_sources == (SourceKind.GITHUB,)
    assert _read_counter(db_path, "collect") == 2

    third = run_scheduled_check(
        db_path,
        now=datetime(2026, 12, 26, 8, 25, tzinfo=UTC),
        invocation_started=_monotonic(),
        composition=failing_empty_composition,
    )
    assert third.status == "not_due"
    assert third.reason == "attempts_exhausted"
    assert third.scheduled_date == day
    assert _read_counter(db_path, "collect") == 2
    row = store.get_run(day)
    assert row is not None
    assert row.generation_attempts == 2
    assert row.status == "failed"
    assert row.reason == "source_failed"
    assert row.failed_sources == (SourceKind.GITHUB,)
    assert store.find_usable_run_id(day) is None


def test_error_without_entries_is_transient_failure(tmp_path: Path, monkeypatch) -> None:
    from ai_news_agent.scheduling import ScheduleStore
    from ai_news_agent.scheduling.runner import run_scheduled_check

    _set_llm_env(monkeypatch)
    db_path = _db_with_schema(tmp_path)
    _seed_due_schedule(db_path)
    day = date(2026, 12, 26)

    outcome = run_scheduled_check(
        db_path,
        now=datetime(2026, 12, 26, 8, 5, tzinfo=UTC),
        invocation_started=_monotonic(),
        composition=raising_model_composition,
    )
    assert outcome.status == "failed"
    assert outcome.reason == "summarize_failed"
    assert outcome.scheduled_date == day
    row = ScheduleStore(db_path).get_run(day)
    assert row is not None
    assert row.status == "failed"
    assert row.generation_attempts == 1
    assert row.failed_sources == ()
    assert "SECRET-MODEL-999" not in (row.reason or "")
    assert _read_counter(db_path, "collect") == 1


def test_clean_empty_run_is_quiet_and_ends_the_date(
    tmp_path: Path, monkeypatch
) -> None:
    from ai_news_agent.scheduling import ScheduleStore
    from ai_news_agent.scheduling.runner import run_scheduled_check

    _set_llm_env(monkeypatch)
    db_path = _db_with_schema(tmp_path)
    _seed_due_schedule(db_path)
    day = date(2026, 12, 26)

    outcome = run_scheduled_check(
        db_path,
        now=datetime(2026, 12, 26, 8, 5, tzinfo=UTC),
        invocation_started=_monotonic(),
        composition=empty_composition,
    )

    assert outcome.status == "quiet"
    assert outcome.scheduled_date == day
    assert _read_counter(db_path, "collect") == 1
    store = ScheduleStore(db_path)
    row = store.get_run(day)
    assert row is not None
    assert row.status == "quiet"
    assert row.generation_attempts == 1
    assert row.failed_sources == ()
    assert row.juya_omitted_count == 0
    assert store.find_usable_run_id(day) is None

    second = run_scheduled_check(
        db_path,
        now=datetime(2026, 12, 26, 9, 0, tzinfo=UTC),
        invocation_started=_monotonic(),
        composition=empty_composition,
    )
    assert second.status == "not_due"
    assert _read_counter(db_path, "collect") == 1
    after = store.get_run(day)
    assert after is not None
    assert after.status == "quiet"
    assert after.generation_attempts == 1


def _write_worker_pid(db_path: Path, label: str) -> None:
    import os

    Path(db_path).with_name(f"{Path(db_path).name}.{label}.pid").write_text(
        str(os.getpid()), encoding="utf-8"
    )


def _read_worker_pid(db_path: Path, label: str) -> int:
    return int(
        Path(db_path)
        .with_name(f"{Path(db_path).name}.{label}.pid")
        .read_text(encoding="utf-8")
    )


def _pid_alive(pid: int) -> bool:
    import os
    import time as _time

    if os.name == "nt":
        import ctypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        handle = kernel32.OpenProcess(0x1000, False, int(pid))
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == 259
        finally:
            kernel32.CloseHandle(handle)
    for _ in range(20):
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            _time.sleep(0.05)
    return False


def hang_once_collection_composition(db_path, request):  # noqa: ANN001
    db = Path(db_path)
    calls = _bump_counter(db, "attempt")
    _write_worker_pid(db, "hang")
    if calls == 1:
        name = (request.connector_names or ["github"])[0]
        connector = _StubConnector(
            name,
            items=[_github_item()],
            sleep_seconds=60.0,
            counter_label="collect",
            db_path=str(db),
        )
        return [connector], _StubDigestModel()
    return github_digest_composition(db, request)


def hang_summary_composition(db_path, request):  # noqa: ANN001
    db = Path(db_path)
    _write_worker_pid(db, "hang")
    name = (request.connector_names or ["github"])[0]
    connector = _StubConnector(
        name,
        items=[_github_item()],
        counter_label="collect",
        db_path=str(db),
    )
    return [connector], _StubModel(sleep_seconds=60.0)


def test_hung_collection_is_killed_records_failure_and_retries(
    tmp_path: Path, monkeypatch
) -> None:
    import time as _time

    from ai_news_agent.scheduling import ScheduleStore
    from ai_news_agent.scheduling.runner import run_scheduled_check

    _set_llm_env(monkeypatch)
    db_path = _db_with_schema(tmp_path)
    _seed_due_schedule(db_path)
    day = date(2026, 12, 26)
    store = ScheduleStore(db_path)

    started = _time.monotonic()
    outcome = run_scheduled_check(
        db_path,
        now=datetime(2026, 12, 26, 8, 5, tzinfo=UTC),
        invocation_started=started,
        timeout_seconds=3.0,
        composition=hang_once_collection_composition,
    )
    elapsed = _time.monotonic() - started

    assert elapsed < 15.0
    assert outcome.status == "failed"
    assert outcome.reason == "timeout"
    assert outcome.scheduled_date == day
    assert _read_counter(db_path, "collect") == 1
    worker_pid = _read_worker_pid(db_path, "hang")
    assert not _pid_alive(worker_pid)
    row = store.get_run(day)
    assert row is not None
    assert row.status == "failed"
    assert row.generation_attempts == 1
    assert row.reason == "timeout"
    assert store.find_usable_run_id(day) is None

    retried = run_scheduled_check(
        db_path,
        now=datetime(2026, 12, 26, 8, 15, tzinfo=UTC),
        invocation_started=_time.monotonic(),
        timeout_seconds=20.0,
        composition=hang_once_collection_composition,
    )
    assert retried.status == "generated"
    assert retried.scheduled_date == day
    assert _read_counter(db_path, "collect") == 2
    row = store.get_run(day)
    assert row is not None
    assert row.status == "generated"
    assert row.generation_attempts == 2


def test_hung_sync_summary_is_killed_at_deadline(
    tmp_path: Path, monkeypatch
) -> None:
    import time as _time

    from ai_news_agent.scheduling import ScheduleStore
    from ai_news_agent.scheduling.runner import run_scheduled_check

    _set_llm_env(monkeypatch)
    db_path = _db_with_schema(tmp_path)
    _seed_due_schedule(db_path)
    day = date(2026, 12, 26)

    started = _time.monotonic()
    outcome = run_scheduled_check(
        db_path,
        now=datetime(2026, 12, 26, 8, 5, tzinfo=UTC),
        invocation_started=started,
        timeout_seconds=3.0,
        composition=hang_summary_composition,
    )
    elapsed = _time.monotonic() - started

    assert elapsed < 15.0
    assert outcome.status == "failed"
    assert outcome.reason == "timeout"
    assert outcome.scheduled_date == day
    assert _read_counter(db_path, "collect") == 1
    worker_pid = _read_worker_pid(db_path, "hang")
    assert not _pid_alive(worker_pid)
    row = ScheduleStore(db_path).get_run(day)
    assert row is not None
    assert row.status == "failed"
    assert row.generation_attempts == 1
    assert row.reason == "timeout"


def test_expired_invocation_budget_is_not_reset_and_does_not_collect(
    tmp_path: Path, monkeypatch
) -> None:
    import time as _time

    from ai_news_agent.scheduling import ScheduleStore
    from ai_news_agent.scheduling.runner import run_scheduled_check

    _set_llm_env(monkeypatch)
    db_path = _db_with_schema(tmp_path)
    _seed_due_schedule(db_path)
    day = date(2026, 12, 26)

    started = _time.monotonic()
    outcome = run_scheduled_check(
        db_path,
        now=datetime(2026, 12, 26, 8, 5, tzinfo=UTC),
        invocation_started=started - 5.0,
        timeout_seconds=1.0,
        composition=github_digest_composition,
    )

    assert _time.monotonic() - started < 5.0
    assert outcome.status == "failed"
    assert outcome.reason == "timeout"
    assert outcome.scheduled_date == day
    assert _read_counter(db_path, "collect") == 0
    row = ScheduleStore(db_path).get_run(day)
    assert row is not None
    # The deadline was already gone, so cleanup must not touch the store:
    # the committed generating row is left for the next check to reconcile.
    assert row.status == "generating"
    assert row.generation_attempts == 1
    assert row.reason is None


def _kill_pid(pid: int) -> None:
    import os

    if os.name == "nt":
        import ctypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        handle = kernel32.OpenProcess(0x0001, False, int(pid))
        if handle:
            try:
                kernel32.TerminateProcess(handle, 1)
            finally:
                kernel32.CloseHandle(handle)
        return
    try:
        os.kill(pid, 9)
    except OSError:
        pass


def hanging_pid_factory(db_path, request):  # noqa: ANN001, ARG001
    import time as _time

    _write_worker_pid(Path(db_path), "orphan")
    while True:
        _time.sleep(1.0)


def test_parent_kill_releases_lock_and_kills_worker(tmp_path: Path) -> None:
    import os
    import subprocess
    import sys
    import time as _time

    if os.name != "nt":
        pytest.skip("Windows Job Object parent-kill safety test")

    from ai_news_agent.scheduling.lock import acquire_run_lock

    db_path = _db_with_schema(tmp_path)
    _seed_due_schedule(db_path, time_of_day=time(0, 0), timezone="UTC")
    repo_root = Path(__file__).resolve().parents[1]
    env = dict(os.environ)
    env.pop("AI_NEWS_AGENT_SECRET_KEY", None)
    env["OPENAI_API_KEY"] = "test-key"
    env.pop("OPENAI_BASE_URL", None)
    env.pop("OPENAI_MODEL", None)
    paths = [str(repo_root), str(repo_root / "src"), str(repo_root / "tests")]
    existing = env.get("PYTHONPATH")
    if existing:
        paths.append(existing)
    env["PYTHONPATH"] = os.pathsep.join(paths)
    script = (
        "import sys\n"
        "import ai_news_agent.cli as cli\n"
        "import ai_news_agent.scheduling.runner as runner\n"
        "from test_scheduled_runner import hanging_pid_factory\n"
        "cli.load_local_env = lambda **kwargs: None\n"
        "cli.compose_scheduled_runtime = hanging_pid_factory\n"
        "runner.DEFAULT_SCHEDULED_TIMEOUT_SECONDS = 60.0\n"
        "raise SystemExit(cli.main(['scheduled-run', '--db-path', sys.argv[1]]))\n"
    )
    parent = subprocess.Popen(
        [sys.executable, "-c", script, str(db_path)],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    worker_pid: int | None = None
    try:
        pid_file = db_path.with_name(f"{db_path.name}.orphan.pid")
        deadline = _time.monotonic() + 30.0
        while _time.monotonic() < deadline and not pid_file.exists():
            if parent.poll() is not None:
                out, err = parent.communicate()
                raise AssertionError(
                    f"parent exited early code={parent.returncode} "
                    f"out={out!r} err={err!r}"
                )
            _time.sleep(0.1)
        assert pid_file.exists(), "worker never started"
        worker_pid = int(pid_file.read_text(encoding="utf-8"))
        assert _pid_alive(worker_pid)

        parent.kill()
        parent.wait(timeout=15)

        freed = False
        lock_deadline = _time.monotonic() + 10.0
        while _time.monotonic() < lock_deadline:
            with acquire_run_lock(db_path) as acquired:
                if acquired:
                    freed = True
                    break
            _time.sleep(0.1)
        assert freed, "lock was not released after parent was killed"

        worker_deadline = _time.monotonic() + 10.0
        while _time.monotonic() < worker_deadline and _pid_alive(worker_pid):
            _time.sleep(0.1)
        assert not _pid_alive(worker_pid), "worker survived parent kill"
    finally:
        if worker_pid is not None and _pid_alive(worker_pid):
            _kill_pid(worker_pid)
        if parent.poll() is None:
            parent.kill()
            parent.wait(timeout=10)


def test_scheduled_juya_all_generates_twenty_entries_and_records_fourteen_omitted(
    tmp_path: Path, monkeypatch
) -> None:
    from ai_news_agent.scheduling import ScheduleStore
    from ai_news_agent.scheduling.runner import run_scheduled_check

    _set_llm_env(monkeypatch)
    db_path = _db_with_schema(tmp_path)
    _seed_due_schedule(db_path, sources=(SourceKind.JUYA,))
    settings = SourceSettingsService(db_path)
    settings.save_profile("juya", {"item_count": "all"})
    day = date(2026, 12, 26)

    outcome = run_scheduled_check(
        db_path,
        now=datetime(2026, 12, 26, 8, 5, tzinfo=UTC),
        invocation_started=_monotonic(),
        composition=juya_all_composition,
    )

    assert outcome.status == "generated"
    assert outcome.scheduled_date == day
    assert outcome.run_id is not None
    row = ScheduleStore(db_path).get_run(day)
    assert row is not None
    assert row.status == "generated"
    assert row.failed_sources == ()
    assert row.juya_omitted_count == 14
    context = DigestStore(db_path).get_followup_context_for_digest(
        DigestStore(db_path).get_digest_id_for_run(outcome.run_id)
    )
    assert context is not None
    assert context.digest is not None
    assert len(context.digest.entries) == 20
    assert len(context.ranked_items) == 34


def test_live_item_count_and_language_changes_apply_to_next_digest(
    tmp_path: Path, monkeypatch
) -> None:
    from ai_news_agent.scheduling import ScheduleStore
    from ai_news_agent.scheduling.runner import run_scheduled_check

    _set_llm_env(monkeypatch)
    db_path = _db_with_schema(tmp_path)
    _seed_due_schedule(db_path, sources=(SourceKind.GITHUB,))
    settings = SourceSettingsService(db_path)
    settings.save_profile("github", {"item_count": 2})
    settings.save_language("zh-CN")

    first = run_scheduled_check(
        db_path,
        now=datetime(2026, 12, 26, 8, 5, tzinfo=UTC),
        invocation_started=_monotonic(),
        composition=multi_github_composition,
    )
    assert first.status == "generated"
    assert first.run_id is not None
    digest_store = DigestStore(db_path)
    first_context = digest_store.get_followup_context_for_digest(
        digest_store.get_digest_id_for_run(first.run_id)
    )
    assert first_context is not None
    assert first_context.digest is not None
    assert len(first_context.digest.entries) == 2
    assert {entry.language for entry in first_context.digest.entries} == {"zh-CN"}

    settings.save_profile("github", {"item_count": 4})
    settings.save_language("en")
    second = run_scheduled_check(
        db_path,
        now=datetime(2026, 12, 27, 8, 5, tzinfo=UTC),
        invocation_started=_monotonic(),
        composition=multi_github_composition,
    )
    assert second.status == "generated"
    assert second.run_id is not None
    second_context = digest_store.get_followup_context_for_digest(
        digest_store.get_digest_id_for_run(second.run_id)
    )
    assert second_context is not None
    assert second_context.digest is not None
    assert len(second_context.digest.entries) == 4
    assert {entry.language for entry in second_context.digest.entries} == {"en"}
    schedule = ScheduleStore(db_path).get_schedule()
    assert schedule is not None
    assert schedule.sources == (SourceKind.GITHUB,)
    assert schedule.time_of_day == time(8, 0)


def test_classification_failure_still_reconciles_persisted_marker(
    tmp_path: Path, monkeypatch
) -> None:
    from ai_news_agent.scheduling import ScheduleStore
    from ai_news_agent.scheduling import runner as runner_module
    from ai_news_agent.scheduling.runner import run_scheduled_check

    _set_llm_env(monkeypatch)
    db_path = _db_with_schema(tmp_path)
    _seed_due_schedule(db_path)
    day = date(2026, 12, 26)

    def broken_classification(*args, **kwargs):  # noqa: ANN002, ANN003
        raise RuntimeError("store connection closed")

    monkeypatch.setattr(
        runner_module, "_reconcile_marker_and_finish", broken_classification
    )

    outcome = run_scheduled_check(
        db_path,
        now=datetime(2026, 12, 26, 8, 5, tzinfo=UTC),
        invocation_started=_monotonic(),
        composition=github_digest_composition,
    )

    assert outcome.status == "generated"
    assert outcome.scheduled_date == day
    assert outcome.run_id is not None
    assert ScheduleStore(db_path).find_usable_run_id(day) == outcome.run_id
    row = ScheduleStore(db_path).get_run(day)
    assert row is not None
    assert row.status == "generated"
    assert row.generation_attempts == 1


def bilibili_keyword_failed_composition(db_path, request):  # noqa: ANN001
    from ai_news_agent.models import ConnectorWarning

    db = Path(db_path)
    name = (request.connector_names or ["bilibili"])[0]
    connector = _StubConnector(
        name,
        items=[],
        warnings=[
            ConnectorWarning(
                connector=name,
                code="keyword_search_failed",
                message="Bilibili keyword search failed",
            )
        ],
        counter_label="collect",
        db_path=str(db),
    )
    return [connector], _StubDigestModel()


def bilibili_keyword_failed_partial_composition(db_path, request):  # noqa: ANN001
    from ai_news_agent.models import ConnectorWarning

    db = Path(db_path)
    connectors = []
    for name in request.connector_names or ["github"]:
        if name == "bilibili":
            connectors.append(
                _StubConnector(
                    "bilibili",
                    items=[],
                    warnings=[
                        ConnectorWarning(
                            connector="bilibili",
                            code="keyword_search_failed",
                            message="Bilibili keyword search failed",
                        )
                    ],
                )
            )
        else:
            connectors.append(
                _StubConnector(
                    name,
                    items=[_github_item()],
                    counter_label="collect",
                    db_path=str(db),
                )
            )
    return connectors, _StubDigestModel()


def test_bilibili_keyword_search_failed_without_entries_is_transient_failure(
    tmp_path: Path, monkeypatch
) -> None:
    from ai_news_agent.scheduling import ScheduleStore
    from ai_news_agent.scheduling.runner import run_scheduled_check

    _set_llm_env(monkeypatch)
    db_path = _db_with_schema(tmp_path)
    _seed_due_schedule(db_path, sources=(SourceKind.BILIBILI,))
    day = date(2026, 12, 26)

    outcome = run_scheduled_check(
        db_path,
        now=datetime(2026, 12, 26, 8, 5, tzinfo=UTC),
        invocation_started=_monotonic(),
        composition=bilibili_keyword_failed_composition,
    )

    assert outcome.status == "failed"
    assert outcome.reason == "source_failed"
    assert outcome.scheduled_date == day
    assert _read_counter(db_path, "collect") == 1
    row = ScheduleStore(db_path).get_run(day)
    assert row is not None
    assert row.status == "failed"
    assert row.generation_attempts == 1
    assert row.failed_sources == (SourceKind.BILIBILI,)
    assert row.reason == "source_failed"


def test_partial_digest_names_bilibili_keyword_search_failure(
    tmp_path: Path, monkeypatch
) -> None:
    from ai_news_agent.scheduling import ScheduleStore
    from ai_news_agent.scheduling.runner import run_scheduled_check

    _set_llm_env(monkeypatch)
    db_path = _db_with_schema(tmp_path)
    _seed_due_schedule(db_path, sources=(SourceKind.GITHUB, SourceKind.BILIBILI))
    day = date(2026, 12, 26)

    outcome = run_scheduled_check(
        db_path,
        now=datetime(2026, 12, 26, 8, 5, tzinfo=UTC),
        invocation_started=_monotonic(),
        composition=bilibili_keyword_failed_partial_composition,
    )

    assert outcome.status == "generated"
    assert outcome.scheduled_date == day
    row = ScheduleStore(db_path).get_run(day)
    assert row is not None
    assert row.status == "generated"
    assert row.failed_sources == (SourceKind.BILIBILI,)


def child_llm_unset_composition(db_path, request):  # noqa: ANN001
    import os

    os.environ.pop("OPENAI_API_KEY", None)
    os.environ.pop("AI_NEWS_AGENT_SECRET_KEY", None)
    from ai_news_agent.cli import compose_scheduled_runtime

    return compose_scheduled_runtime(Path(db_path), request)


def child_llm_unreadable_composition(db_path, request):  # noqa: ANN001
    import os

    os.environ.pop("AI_NEWS_AGENT_SECRET_KEY", None)
    from ai_news_agent.cli import compose_scheduled_runtime

    return compose_scheduled_runtime(Path(db_path), request)


def test_child_llm_unset_rolls_back_attempt_and_records_zero_attempts(
    tmp_path: Path, monkeypatch
) -> None:
    from ai_news_agent.scheduling import ScheduleStore
    from ai_news_agent.scheduling.runner import run_scheduled_check

    _set_llm_env(monkeypatch)
    db_path = _db_with_schema(tmp_path)
    _seed_due_schedule(db_path)
    day = date(2026, 12, 26)

    outcome = run_scheduled_check(
        db_path,
        now=datetime(2026, 12, 26, 8, 5, tzinfo=UTC),
        invocation_started=_monotonic(),
        composition=child_llm_unset_composition,
    )

    assert outcome.status == "failed"
    assert outcome.reason == "llm_unset"
    assert outcome.scheduled_date == day
    assert outcome.run_id is None
    assert _read_counter(db_path, "collect") == 0
    row = ScheduleStore(db_path).get_run(day)
    assert row is not None
    assert row.status == "failed"
    assert row.generation_attempts == 0
    assert row.reason == "llm_unset"
    assert row.collected_at is None
    con = __import__("sqlite3").connect(db_path)
    try:
        run_count = con.execute("SELECT COUNT(*) FROM runs").fetchone()[0]
    finally:
        con.close()
    assert run_count == 0


def test_child_llm_unreadable_rolls_back_attempt_and_records_zero_attempts(
    tmp_path: Path, monkeypatch
) -> None:
    from cryptography.fernet import Fernet

    from ai_news_agent.credentials import CredentialsProvider, key_file_path_for
    from ai_news_agent.scheduling import ScheduleStore
    from ai_news_agent.scheduling.runner import run_scheduled_check

    _clear_llm_env(monkeypatch)
    secret_key = Fernet.generate_key().decode()
    monkeypatch.setenv("AI_NEWS_AGENT_SECRET_KEY", secret_key)
    db_path = _db_with_schema(tmp_path)
    _seed_due_schedule(db_path)
    day = date(2026, 12, 26)
    key_file = key_file_path_for(db_path)
    CredentialsProvider(
        db_path,
        environ={"AI_NEWS_AGENT_SECRET_KEY": secret_key},
        key_file=key_file,
    ).save_llm(api_key="saved-secret-value", base_url=None, model=None)
    assert not key_file.exists()

    outcome = run_scheduled_check(
        db_path,
        now=datetime(2026, 12, 26, 8, 5, tzinfo=UTC),
        invocation_started=_monotonic(),
        composition=child_llm_unreadable_composition,
    )

    assert outcome.status == "failed"
    assert outcome.reason == "llm_unreadable"
    assert outcome.scheduled_date == day
    assert _read_counter(db_path, "collect") == 0
    row = ScheduleStore(db_path).get_run(day)
    assert row is not None
    assert row.status == "failed"
    assert row.generation_attempts == 0
    assert row.reason == "llm_unreadable"
    assert row.collected_at is None


def test_child_llm_unavailable_restores_previous_attempt_count(
    tmp_path: Path, monkeypatch
) -> None:
    from ai_news_agent.scheduling import ScheduledRun, ScheduleStore
    from ai_news_agent.scheduling.runner import run_scheduled_check

    _set_llm_env(monkeypatch)
    db_path = _db_with_schema(tmp_path)
    _seed_due_schedule(db_path)
    day = date(2026, 12, 26)
    store = ScheduleStore(db_path)
    store.save_run(
        ScheduledRun(
            scheduled_date=day,
            status="failed",
            generation_attempts=1,
            scheduled_for=datetime(2026, 12, 26, 8, 0, tzinfo=UTC),
            collected_at=datetime(2026, 12, 26, 8, 5, tzinfo=UTC),
            reason="source_failed",
        )
    )

    failed = run_scheduled_check(
        db_path,
        now=datetime(2026, 12, 26, 8, 15, tzinfo=UTC),
        invocation_started=_monotonic(),
        composition=child_llm_unset_composition,
    )

    assert failed.status == "failed"
    assert failed.reason == "llm_unset"
    assert failed.scheduled_date == day
    row = store.get_run(day)
    assert row is not None
    assert row.status == "failed"
    assert row.generation_attempts == 1
    assert row.reason == "llm_unset"
    assert _read_counter(db_path, "collect") == 0

    repaired = run_scheduled_check(
        db_path,
        now=datetime(2026, 12, 26, 8, 25, tzinfo=UTC),
        invocation_started=_monotonic(),
        composition=github_digest_composition,
    )
    assert repaired.status == "generated"
    assert repaired.scheduled_date == day
    after = store.get_run(day)
    assert after is not None
    assert after.status == "generated"
    assert after.generation_attempts == 2
    assert _read_counter(db_path, "collect") == 1


def test_fresh_clock_after_midnight_blocks_previous_date_attempt(
    tmp_path: Path, monkeypatch
) -> None:
    from ai_news_agent.scheduling import ScheduleStore
    from ai_news_agent.scheduling.runner import run_scheduled_check

    _set_llm_env(monkeypatch)
    db_path = _db_with_schema(tmp_path)
    _seed_due_schedule(db_path, time_of_day=time(23, 0))
    store = ScheduleStore(db_path)

    outcome = run_scheduled_check(
        db_path,
        now=datetime(2026, 12, 26, 23, 59, tzinfo=UTC),
        now_fn=lambda: datetime(2026, 12, 27, 0, 1, tzinfo=UTC),
        invocation_started=_monotonic(),
        composition=github_digest_composition,
    )

    assert outcome.status == "not_due"
    assert outcome.reason == "not_due"
    assert _read_counter(db_path, "collect") == 0
    assert store.get_run(date(2026, 12, 26)) is None
    assert store.get_run(date(2026, 12, 27)) is None


def test_midnight_crossing_during_llm_preflight_marks_day_missed_without_attempt(
    tmp_path: Path, monkeypatch
) -> None:
    from ai_news_agent.scheduling import ScheduleStore
    from ai_news_agent.scheduling.runner import run_scheduled_check

    _set_llm_env(monkeypatch)
    db_path = _db_with_schema(tmp_path)
    _seed_due_schedule(db_path, time_of_day=time(23, 0))
    day = date(2026, 12, 26)
    clock = iter(
        [
            datetime(2026, 12, 26, 23, 59, 59, tzinfo=UTC),
            datetime(2026, 12, 27, 0, 0, 1, tzinfo=UTC),
        ]
    )
    last = datetime(2026, 12, 26, 23, 59, 59, tzinfo=UTC)

    def fake_now() -> datetime:
        nonlocal last
        try:
            last = next(clock)
        except StopIteration:
            pass
        return last

    outcome = run_scheduled_check(
        db_path,
        now=datetime(2026, 12, 26, 23, 59, 59, tzinfo=UTC),
        now_fn=fake_now,
        invocation_started=_monotonic(),
        composition=github_digest_composition,
    )

    assert outcome.status == "not_due"
    assert outcome.reason == "not_due"
    assert outcome.scheduled_date is None
    assert _read_counter(db_path, "collect") == 0
    store = ScheduleStore(db_path)
    row = store.get_run(day)
    assert row is not None
    assert row.status == "missed"
    assert row.generation_attempts == 0
    assert store.get_run(date(2026, 12, 27)) is None


@pytest.mark.parametrize("existing_attempts", [None, 1])
def test_midnight_crossing_before_admission_does_not_start_or_consume_attempt(
    tmp_path: Path, monkeypatch, existing_attempts: int | None
) -> None:
    from ai_news_agent.scheduling import ScheduledRun, ScheduleStore
    from ai_news_agent.scheduling.runner import run_scheduled_check

    _set_llm_env(monkeypatch)
    db_path = _db_with_schema(tmp_path)
    _seed_due_schedule(db_path, time_of_day=time(23, 0))
    day = date(2026, 12, 26)
    store = ScheduleStore(db_path)
    if existing_attempts is not None:
        store.save_run(
            ScheduledRun(
                scheduled_date=day,
                status="failed",
                generation_attempts=existing_attempts,
                run_id=None,
                scheduled_for=datetime(2026, 12, 26, 23, 0, tzinfo=UTC),
                collected_at=datetime(2026, 12, 26, 23, 0, 5, tzinfo=UTC),
                reason="timeout",
            )
        )
    clock = iter(
        [
            datetime(2026, 12, 26, 23, 59, 59, tzinfo=UTC),
            datetime(2026, 12, 26, 23, 59, 59, tzinfo=UTC),
            datetime(2026, 12, 27, 0, 0, 1, tzinfo=UTC),
        ]
    )
    last = datetime(2026, 12, 26, 23, 59, 59, tzinfo=UTC)

    def fake_now() -> datetime:
        nonlocal last
        try:
            last = next(clock)
        except StopIteration:
            pass
        return last

    outcome = run_scheduled_check(
        db_path,
        now=datetime(2026, 12, 26, 23, 59, 59, tzinfo=UTC),
        now_fn=fake_now,
        invocation_started=_monotonic(),
        composition=github_digest_composition,
    )

    assert outcome.status == "not_due"
    assert outcome.reason == "not_due"
    assert _read_counter(db_path, "collect") == 0
    row = store.get_run(day)
    assert row is not None
    assert row.status == "missed"
    assert row.generation_attempts == (existing_attempts or 0)
    assert store.find_usable_run_id(day) is None


def test_fresh_clock_instant_is_recorded_as_collected_at(
    tmp_path: Path, monkeypatch
) -> None:
    from ai_news_agent.scheduling import ScheduleStore
    from ai_news_agent.scheduling.runner import run_scheduled_check

    _set_llm_env(monkeypatch)
    db_path = _db_with_schema(tmp_path)
    _seed_due_schedule(db_path, time_of_day=time(8, 0))
    day = date(2026, 12, 26)
    fresh = datetime(2026, 12, 26, 8, 12, tzinfo=UTC)

    outcome = run_scheduled_check(
        db_path,
        now=datetime(2026, 12, 26, 8, 5, tzinfo=UTC),
        now_fn=lambda: fresh,
        invocation_started=_monotonic(),
        composition=github_digest_composition,
    )

    assert outcome.status == "generated"
    assert outcome.scheduled_date == day
    row = ScheduleStore(db_path).get_run(day)
    assert row is not None
    assert row.status == "generated"
    assert row.collected_at == fresh


def test_stop_worker_respects_deadline_when_reaping_slow_process() -> None:
    import time as _time

    from ai_news_agent.scheduling import runner as runner_module

    class _SlowReapProcess:
        def __init__(self) -> None:
            self.kill_calls = 0

        def is_alive(self) -> bool:
            return True

        def kill(self) -> None:
            self.kill_calls += 1

        def join(self, timeout=None) -> None:  # noqa: ANN001
            if timeout:
                _time.sleep(min(timeout, 0.05))

    proc = _SlowReapProcess()
    started = _time.monotonic()
    runner_module._stop_worker(proc, deadline=started + 0.2)
    elapsed = _time.monotonic() - started

    assert proc.kill_calls >= 1
    assert elapsed < 0.5


def test_timeout_cleanup_passes_bounded_deadline_to_stop_worker(
    tmp_path: Path, monkeypatch
) -> None:
    import time as _time

    from ai_news_agent.scheduling import runner as runner_module
    from ai_news_agent.scheduling.runner import run_scheduled_check

    _set_llm_env(monkeypatch)
    db_path = _db_with_schema(tmp_path)
    _seed_due_schedule(db_path)
    observed: list[float | None] = []
    original = runner_module._stop_worker

    def spy_stop(proc, *args, **kwargs):  # noqa: ANN002, ANN003
        observed.append(kwargs.get("deadline"))
        return original(proc, *args, **kwargs)

    monkeypatch.setattr(runner_module, "_stop_worker", spy_stop)
    started = _time.monotonic()
    timeout_seconds = 2.0
    outcome = run_scheduled_check(
        db_path,
        now=datetime(2026, 12, 26, 8, 5, tzinfo=UTC),
        invocation_started=started,
        timeout_seconds=timeout_seconds,
        composition=hang_summary_composition,
    )
    elapsed = _time.monotonic() - started

    assert outcome.status == "failed"
    assert outcome.reason == "timeout"
    assert observed, "stop worker was not invoked on timeout"
    for deadline in observed:
        assert deadline is not None
        assert deadline <= started + timeout_seconds + 0.001
    assert elapsed < timeout_seconds + 2.0


def test_classification_fallback_skips_db_work_after_deadline(
    tmp_path: Path, monkeypatch
) -> None:
    import time as _time

    from ai_news_agent.scheduling import runner as runner_module

    db_path = _db_with_schema(tmp_path)
    day = date(2026, 12, 26)

    def broken_primary(*args, **kwargs):  # noqa: ANN002, ANN003
        raise RuntimeError("classification failed")

    class _SlowStore:
        def __init__(self, *args, **kwargs):  # noqa: ANN002, ANN003
            pass

        def find_usable_run_id(self, *args, **kwargs):  # noqa: ANN002, ANN003
            _time.sleep(0.5)
            return None

        def get_run(self, *args, **kwargs):  # noqa: ANN002, ANN003
            _time.sleep(0.5)
            return None

        def save_run(self, *args, **kwargs):  # noqa: ANN002, ANN003
            _time.sleep(0.5)

    monkeypatch.setattr(
        runner_module, "_reconcile_marker_and_finish", broken_primary
    )
    monkeypatch.setattr(runner_module, "ScheduleStore", _SlowStore)
    started = _time.monotonic()

    outcome = runner_module._classify_or_recover(
        db_path,
        day,
        None,
        process_failed=True,
        timed_out=True,
        deadline=started - 0.1,
    )

    elapsed = _time.monotonic() - started
    assert outcome.status == "failed"
    assert outcome.reason == "timeout"
    assert elapsed < 0.25


def test_classification_fails_closed_without_db_work_when_deadline_expired(
    tmp_path: Path, monkeypatch
) -> None:
    import time as _time

    from ai_news_agent.scheduling import runner as runner_module

    db_path = _db_with_schema(tmp_path)
    day = date(2026, 12, 26)
    calls: list[str] = []

    class _RecordingStore:
        def __init__(self, *args, **kwargs) -> None:  # noqa: ANN002, ANN003
            calls.append("init")

        def find_usable_run_id(self, *args, **kwargs):  # noqa: ANN002, ANN003
            calls.append("find_usable_run_id")
            return None

        def get_run(self, *args, **kwargs):  # noqa: ANN002, ANN003
            calls.append("get_run")
            return None

        def save_run(self, *args, **kwargs) -> None:  # noqa: ANN002, ANN003
            calls.append("save_run")

    monkeypatch.setattr(runner_module, "ScheduleStore", _RecordingStore)
    started = _time.monotonic()

    outcome = runner_module._classify_or_recover(
        db_path,
        day,
        None,
        process_failed=True,
        timed_out=True,
        deadline=started - 0.1,
    )

    elapsed = _time.monotonic() - started
    assert calls == []
    assert outcome.status == "failed"
    assert outcome.reason == "timeout"
    assert outcome.scheduled_date == day
    assert elapsed < 0.25


def test_classification_bounds_store_timeout_to_remaining_cleanup_budget(
    tmp_path: Path, monkeypatch
) -> None:
    import time as _time

    from ai_news_agent.scheduling import runner as runner_module

    db_path = _db_with_schema(tmp_path)
    day = date(2026, 12, 26)
    timeouts: list[float | None] = []

    class _BoundedStore:
        def __init__(self, *args, timeout: float | None = None, **kwargs) -> None:  # noqa: ANN002, ANN003
            timeouts.append(timeout)

        def find_usable_run_id(self, *args, **kwargs):  # noqa: ANN002, ANN003
            return None

        def get_run(self, *args, **kwargs):  # noqa: ANN002, ANN003
            return None

        def save_run(self, *args, **kwargs) -> None:  # noqa: ANN002, ANN003
            return None

    monkeypatch.setattr(runner_module, "ScheduleStore", _BoundedStore)
    deadline = _time.monotonic() + 2.0

    outcome = runner_module._classify_or_recover(
        db_path,
        day,
        None,
        process_failed=True,
        timed_out=True,
        deadline=deadline,
    )

    assert outcome.status == "failed"
    assert outcome.reason == "timeout"
    assert timeouts
    assert all(
        timeout is not None and 0 < timeout <= 0.25 for timeout in timeouts
    )


def test_schedule_store_timeout_option_bounds_locked_connection_wait(
    tmp_path: Path,
) -> None:
    import sqlite3
    import time as _time

    from ai_news_agent.scheduling import DigestSchedule, ScheduleStore

    db_path = _db_with_schema(tmp_path)
    ScheduleStore(db_path).save_schedule(
        DigestSchedule(
            enabled=True,
            time_of_day=time(8, 0),
            timezone="UTC",
            sources=(SourceKind.GITHUB,),
        )
    )
    locker = sqlite3.connect(db_path)
    try:
        locker.execute("BEGIN EXCLUSIVE")
        started = _time.monotonic()
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            ScheduleStore(db_path, timeout=0.1).save_schedule(
                DigestSchedule(
                    enabled=True,
                    time_of_day=time(8, 50),
                    timezone="UTC",
                    sources=(SourceKind.GITHUB,),
                )
            )
        elapsed = _time.monotonic() - started
    finally:
        locker.rollback()
        locker.close()
    assert elapsed < 1.0


class _RotatingCredentialModel(_StubModel):
    def __init__(self, db_path: str) -> None:
        super().__init__()
        self._db_path = db_path
        self._rotated = False

    def generate_entry_fields(self, context: dict) -> dict:
        if not self._rotated:
            from ai_news_agent.credentials import (
                CredentialsProvider,
                key_file_path_for,
            )

            db = Path(self._db_path)
            CredentialsProvider(db, key_file=key_file_path_for(db)).save(
                "GITHUB_TOKEN", "rotated-token"
            )
            self._rotated = True
        return super().generate_entry_fields(context)


def rotating_credential_composition(db_path, request):  # noqa: ANN001
    db = Path(db_path)
    name = (request.connector_names or ["github"])[0]
    connector = _StubConnector(
        name,
        items=[_github_item()],
        counter_label="collect",
        db_path=str(db),
    )
    return [connector], _RotatingCredentialModel(str(db))


def rotating_in_composition(db_path, request):  # noqa: ANN001
    from ai_news_agent.credentials import CredentialsProvider, key_file_path_for

    db = Path(db_path)
    CredentialsProvider(db, key_file=key_file_path_for(db)).save(
        "GITHUB_TOKEN", "rotated-token"
    )
    name = (request.connector_names or ["github"])[0]
    connector = _StubConnector(
        name,
        items=[_github_item()],
        counter_label="collect",
        db_path=str(db),
    )
    return [connector], _StubDigestModel()


def test_record_connector_health_skips_sources_missing_from_snapshot(
    tmp_path: Path,
) -> None:
    from ai_news_agent.credential_health import (
        CredentialHealthStore,
        health_version_for_source,
        record_connector_health_from_digest,
    )
    from ai_news_agent.credentials import CredentialsProvider, key_file_path_for

    db_path = _db_with_schema(tmp_path)
    key_file = key_file_path_for(db_path)
    provider = CredentialsProvider(db_path, environ={}, key_file=key_file)
    assert provider.bootstrap_key_file() == "created"
    provider.save("GITHUB_TOKEN", "original-token")
    live_version = health_version_for_source(provider, "github")

    health_store = CredentialHealthStore(db_path)
    record_connector_health_from_digest(
        store=health_store,
        provider=provider,
        warnings=[],
        connector_names={"github"},
        credential_versions={},
    )

    assert health_store.has_any_for_source("github") is False
    assert health_store.latest_for_version("github", live_version) is None


def test_record_connector_health_uses_supplied_credential_version(
    tmp_path: Path,
) -> None:
    from ai_news_agent.credential_health import (
        CredentialHealthStore,
        health_version_for_source,
        record_connector_health_from_digest,
    )
    from ai_news_agent.credentials import CredentialsProvider, key_file_path_for

    db_path = _db_with_schema(tmp_path)
    key_file = key_file_path_for(db_path)
    provider = CredentialsProvider(db_path, environ={}, key_file=key_file)
    assert provider.bootstrap_key_file() == "created"
    provider.save("GITHUB_TOKEN", "original-token")
    original_version = health_version_for_source(provider, "github")
    provider.save("GITHUB_TOKEN", "rotated-token")
    rotated_version = health_version_for_source(provider, "github")
    assert original_version != rotated_version

    health_store = CredentialHealthStore(db_path)
    record_connector_health_from_digest(
        store=health_store,
        provider=provider,
        warnings=[],
        connector_names={"github"},
        credential_versions={"github": original_version},
    )

    recorded = health_store.latest_for_version("github", original_version)
    assert recorded is not None
    assert recorded.result == "ok"
    assert recorded.credential_version == original_version
    assert health_store.latest_for_version("github", rotated_version) is None


def test_scheduled_worker_binds_health_to_credential_version_used_before_generation(
    tmp_path: Path, monkeypatch
) -> None:
    from cryptography.fernet import Fernet

    from ai_news_agent.credential_health import (
        CredentialHealthStore,
        health_version_for_source,
    )
    from ai_news_agent.credentials import CredentialsProvider, key_file_path_for
    from ai_news_agent.scheduling.runner import run_scheduled_check

    _set_llm_env(monkeypatch)
    monkeypatch.setenv("AI_NEWS_AGENT_SECRET_KEY", Fernet.generate_key().decode())
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    db_path = _db_with_schema(tmp_path)
    _seed_due_schedule(db_path)
    day = date(2026, 12, 26)
    key_file = key_file_path_for(db_path)
    provider = CredentialsProvider(db_path, key_file=key_file)
    provider.save("GITHUB_TOKEN", "original-token")
    original_version = health_version_for_source(provider, "github")

    outcome = run_scheduled_check(
        db_path,
        now=datetime(2026, 12, 26, 8, 5, tzinfo=UTC),
        invocation_started=_monotonic(),
        composition=rotating_credential_composition,
    )

    assert outcome.status == "generated"
    assert outcome.scheduled_date == day
    rotated_version = health_version_for_source(
        CredentialsProvider(db_path, key_file=key_file), "github"
    )
    assert rotated_version != original_version
    health_store = CredentialHealthStore(db_path)
    recorded = health_store.latest_for_version("github", original_version)
    assert recorded is not None
    assert recorded.result == "ok"
    assert recorded.credential_version == original_version
    assert health_store.latest_for_version("github", rotated_version) is None


def test_scheduled_worker_snapshots_credential_version_before_composition(
    tmp_path: Path, monkeypatch
) -> None:
    from cryptography.fernet import Fernet

    from ai_news_agent.credential_health import (
        CredentialHealthStore,
        health_version_for_source,
    )
    from ai_news_agent.credentials import CredentialsProvider, key_file_path_for
    from ai_news_agent.scheduling.runner import run_scheduled_check

    _set_llm_env(monkeypatch)
    monkeypatch.setenv("AI_NEWS_AGENT_SECRET_KEY", Fernet.generate_key().decode())
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    db_path = _db_with_schema(tmp_path)
    _seed_due_schedule(db_path)
    day = date(2026, 12, 26)
    key_file = key_file_path_for(db_path)
    provider = CredentialsProvider(db_path, key_file=key_file)
    provider.save("GITHUB_TOKEN", "original-token")
    original_version = health_version_for_source(provider, "github")

    outcome = run_scheduled_check(
        db_path,
        now=datetime(2026, 12, 26, 8, 5, tzinfo=UTC),
        invocation_started=_monotonic(),
        composition=rotating_in_composition,
    )

    assert outcome.status == "generated"
    assert outcome.scheduled_date == day
    rotated_version = health_version_for_source(
        CredentialsProvider(db_path, key_file=key_file), "github"
    )
    assert rotated_version != original_version
    health_store = CredentialHealthStore(db_path)
    recorded = health_store.latest_for_version("github", original_version)
    assert recorded is not None
    assert recorded.result == "ok"
    assert recorded.credential_version == original_version
    assert health_store.latest_for_version("github", rotated_version) is None


def test_scheduled_worker_skips_health_when_credential_snapshot_capture_fails(
    tmp_path: Path, monkeypatch
) -> None:
    import logging

    from ai_news_agent import credential_health as health_module
    from ai_news_agent.credential_health import CredentialHealthStore
    from ai_news_agent.scheduling import runner as runner_module

    _set_llm_env(monkeypatch)
    db_path = _db_with_schema(tmp_path)
    _seed_due_schedule(db_path)
    day = date(2026, 12, 26)
    real_version = health_module.health_version_for_source
    calls: list[str] = []

    def flaky_version(provider, source):  # noqa: ANN001
        calls.append(source)
        if len(calls) == 1:
            raise RuntimeError("credential snapshot unavailable")
        return real_version(provider, source)

    monkeypatch.setattr(health_module, "health_version_for_source", flaky_version)

    class _FakeRecv:
        def recv_bytes(self, _size: int) -> bytes:
            return b"1"

        def close(self) -> None:
            return None

    class _FakeSend:
        def __init__(self) -> None:
            self.messages: list[dict[str, object]] = []
            self.closed = False

        def send(self, payload: dict[str, object]) -> None:
            self.messages.append(payload)

        def close(self) -> None:
            self.closed = True

    result_send = _FakeSend()
    previous_level = logging.root.manager.disable
    try:
        runner_module._scheduled_worker_main(
            str(db_path),
            day,
            github_digest_composition,
            result_send,
            _FakeRecv(),
        )
    finally:
        logging.disable(previous_level)

    assert result_send.messages
    assert result_send.messages[0]["outcome"] == "done"
    assert calls == ["github"]
    assert CredentialHealthStore(db_path).has_any_for_source("github") is False


def test_scheduling_package_reexports_runner_and_request_api() -> None:
    from ai_news_agent.scheduling import (
        CheckOutcome,
        build_scheduled_request,
        run_scheduled_check,
    )
    from ai_news_agent.scheduling.request import (
        build_scheduled_request as request_builder,
    )
    from ai_news_agent.scheduling.runner import (
        CheckOutcome as RunnerOutcome,
    )
    from ai_news_agent.scheduling.runner import (
        run_scheduled_check as runner_check,
    )

    assert CheckOutcome is RunnerOutcome
    assert build_scheduled_request is request_builder
    assert run_scheduled_check is runner_check


# ---------------------------------------------------------------------------
# T9 scheduled delivery rules
# ---------------------------------------------------------------------------


class _DeliveryChannelStub:
    """In-process channel whose readiness matches the seeded fingerprint."""

    def __init__(
        self,
        fingerprint: str = "fp-email",
        *,
        credential_version: str = "cred-v1",
        results: list | None = None,
    ) -> None:
        self.fingerprint = fingerprint
        self.credential_version = credential_version
        self.results = list(results or [])
        self.sent: list[tuple[object, object]] = []

    def readiness(self, config):  # noqa: ANN001, ARG002
        from ai_news_agent.delivery.channel import Destination, Ready

        return Ready(
            Destination(
                fingerprint=self.fingerprint,
                credential_version=self.credential_version,
                routing={},
            )
        )

    def send(self, message, destination):  # noqa: ANN001, ARG002
        from ai_news_agent.delivery.channel import SendResult

        self.sent.append((message, destination))
        if self.results:
            result = self.results.pop(0)
        else:
            result = SendResult.accepted("msg-default")
        if isinstance(result, BaseException):
            raise result
        return result


class _HangingChannel(_DeliveryChannelStub):
    def send(self, message, destination):  # noqa: ANN001, ARG002
        import time as _time

        self.sent.append((message, destination))
        while True:
            _time.sleep(0.1)


def _seed_delivery_channel(
    db_path: Path,
    channel: str,
    *,
    enabled: bool = True,
    confirmed: bool = True,
    fingerprint: str | None = None,
    settings=None,  # noqa: ANN001
):
    from ai_news_agent.scheduling import ChannelConfig, ScheduleStore
    from ai_news_agent.scheduling.models import (
        EmailSettings,
        WeComSettings,
        WhatsAppSettings,
    )

    at = datetime(2026, 12, 26, 0, 0, tzinfo=UTC)
    if settings is None:
        if channel == "email":
            settings = EmailSettings(
                host="smtp.example.com",
                port=587,
                tls_mode="starttls",
                username="news",
                sender="news@example.com",
                recipient="owner@example.com",
            )
        elif channel == "wecom":
            settings = WeComSettings()
        else:
            settings = WhatsAppSettings(
                sender="+14155550100",
                template_id="HX" + "a" * 32,
                destination="+15551234567",
            )
    fp = fingerprint or f"fp-{channel}"
    config = ChannelConfig(
        channel=channel,  # type: ignore[arg-type]
        enabled=enabled,
        settings=settings,
        destination_fingerprint=fp if confirmed else None,
        confirmed_at=at if confirmed else None,
    )
    ScheduleStore(db_path).save_channel(config, at=at)
    return config


def _delivery_registry(**overrides):
    from ai_news_agent.delivery.channel import ChannelRegistry

    channels = {}
    for name in ("email", "wecom", "whatsapp"):
        channel = overrides.get(name)
        if channel is None:
            channel = _DeliveryChannelStub(f"fp-{name}")
        channels[name] = channel
    return ChannelRegistry(channels), channels


def _seed_generated_digest(db_path: Path, *, day: date) -> int:
    from ai_news_agent.scheduling import ScheduledRun, ScheduleStore

    run_id, _generated_at = _persist_committed_bundle(db_path, day=day)
    ScheduleStore(db_path).save_run(
        ScheduledRun(
            scheduled_date=day,
            status="generated",
            generation_attempts=1,
            run_id=run_id,
            scheduled_for=datetime(day.year, day.month, day.day, 8, 0, tzinfo=UTC),
            collected_at=datetime(day.year, day.month, day.day, 8, 0, tzinfo=UTC),
        )
    )
    return run_id


def test_scheduled_check_delivers_once_per_confirmed_channel_across_checks(
    tmp_path: Path, monkeypatch
) -> None:
    from ai_news_agent.scheduling import ScheduleStore
    from ai_news_agent.scheduling.runner import run_scheduled_check

    _set_llm_env(monkeypatch)
    db_path = _db_with_schema(tmp_path)
    _seed_due_schedule(db_path, time_of_day=time(8, 0), timezone="UTC")
    day = date(2026, 12, 26)
    for name in ("email", "wecom", "whatsapp"):
        _seed_delivery_channel(db_path, name)
    registry, channels = _delivery_registry()
    current = datetime(2026, 12, 26, 8, 5, tzinfo=UTC)

    first = run_scheduled_check(
        db_path,
        now=current,
        invocation_started=_monotonic(),
        composition=github_digest_composition,
        registry=registry,
        now_fn=lambda: current,
    )

    assert first.status == "generated"
    assert first.delivery_error is None
    attempted = {
        outcome.channel: outcome.status
        for outcome in first.deliveries
        if outcome.status != "skipped"
    }
    assert attempted == {
        "email": "accepted",
        "wecom": "accepted",
        "whatsapp": "accepted",
    }
    store = ScheduleStore(db_path)
    for name in ("email", "wecom", "whatsapp"):
        assert len(channels[name].sent) == 1
        record = store.get_scheduled_delivery(day, name)
        assert record is not None
        assert record.status == "accepted"
        assert record.attempt_count == 1
        assert record.digest_id is not None

    current = datetime(2026, 12, 26, 8, 20, tzinfo=UTC)
    second = run_scheduled_check(
        db_path,
        now=current,
        invocation_started=_monotonic(),
        composition=github_digest_composition,
        registry=registry,
        now_fn=lambda: current,
    )
    assert second.status == "not_due"
    assert second.delivery_error is None
    for name in ("email", "wecom", "whatsapp"):
        assert len(channels[name].sent) == 1
        record = store.get_scheduled_delivery(day, name)
        assert record is not None
        assert record.status == "accepted"
        assert record.attempt_count == 1
    assert _read_counter(db_path, "collect") == 1


def test_temporary_email_rejection_retried_without_regenerating_or_resending_wecom(
    tmp_path: Path, monkeypatch
) -> None:
    from ai_news_agent.delivery.channel import ChannelRegistry, SendResult
    from ai_news_agent.scheduling import ScheduleStore
    from ai_news_agent.scheduling.runner import run_scheduled_check

    _set_llm_env(monkeypatch)
    db_path = _db_with_schema(tmp_path)
    _seed_due_schedule(db_path, time_of_day=time(8, 0), timezone="UTC")
    day = date(2026, 12, 26)
    _seed_delivery_channel(db_path, "email")
    _seed_delivery_channel(db_path, "wecom")
    email = _DeliveryChannelStub(
        "fp-email",
        results=[
            SendResult.retryable(
                error_code="temporary_failure",
                error_summary="SMTP server returned a temporary failure",
            ),
            SendResult.accepted("m2"),
        ],
    )
    wecom = _DeliveryChannelStub("fp-wecom")
    registry = ChannelRegistry(
        {"email": email, "wecom": wecom, "whatsapp": _DeliveryChannelStub()}
    )
    current = datetime(2026, 12, 26, 8, 0, tzinfo=UTC)

    def check(at: datetime):
        nonlocal current
        current = at
        return run_scheduled_check(
            db_path,
            now=at,
            invocation_started=_monotonic(),
            composition=github_digest_composition,
            registry=registry,
            now_fn=lambda: current,
        )

    store = ScheduleStore(db_path)
    first = check(datetime(2026, 12, 26, 8, 0, tzinfo=UTC))
    assert first.status == "generated"
    by_channel = {o.channel: o for o in first.deliveries if o.kind == "scheduled"}
    assert by_channel["email"].status == "retryable"
    assert by_channel["wecom"].status == "accepted"
    assert len(email.sent) == 1
    assert len(wecom.sent) == 1
    email_record = store.get_scheduled_delivery(day, "email")
    assert email_record is not None
    assert email_record.status == "retryable"
    assert email_record.attempt_count == 1
    assert email_record.next_attempt_at == datetime(
        2026, 12, 26, 8, 15, tzinfo=UTC
    )

    waiting = check(datetime(2026, 12, 26, 8, 14, tzinfo=UTC))
    assert waiting.status == "not_due"
    wait_email = [
        o
        for o in waiting.deliveries
        if o.kind == "scheduled" and o.channel == "email"
    ]
    assert wait_email and wait_email[0].status == "skipped"
    assert wait_email[0].reason == "retry_wait"
    assert len(email.sent) == 1
    assert len(wecom.sent) == 1
    assert _read_counter(db_path, "collect") == 1

    done = check(datetime(2026, 12, 26, 8, 15, tzinfo=UTC))
    assert done.status == "not_due"
    done_email = [
        o
        for o in done.deliveries
        if o.kind == "scheduled" and o.channel == "email"
    ]
    assert done_email and done_email[0].status == "accepted"
    assert len(email.sent) == 2
    assert len(wecom.sent) == 1
    assert _read_counter(db_path, "collect") == 1
    rows = __import__("sqlite3").connect(db_path)
    try:
        run_count = rows.execute("SELECT COUNT(*) FROM runs").fetchone()[0]
    finally:
        rows.close()
    assert run_count == 1
    email_record = store.get_scheduled_delivery(day, "email")
    assert email_record is not None
    assert email_record.status == "accepted"
    assert email_record.attempt_count == 2


def test_provider_requested_longer_retry_wait_is_honored(
    tmp_path: Path, monkeypatch
) -> None:
    from datetime import timedelta

    from ai_news_agent.delivery.channel import ChannelRegistry, SendResult
    from ai_news_agent.scheduling import ScheduleStore
    from ai_news_agent.scheduling.runner import run_scheduled_check

    _set_llm_env(monkeypatch)
    db_path = _db_with_schema(tmp_path)
    _seed_due_schedule(db_path, time_of_day=time(8, 0), timezone="UTC")
    day = date(2026, 12, 26)
    _seed_delivery_channel(db_path, "email")
    email = _DeliveryChannelStub(
        "fp-email",
        results=[
            SendResult.retryable(
                retry_after=timedelta(minutes=45),
                error_code="rate_limited",
                error_summary="slow down",
            ),
            SendResult.accepted(None),
        ],
    )
    registry = ChannelRegistry(
        {"email": email, "wecom": _DeliveryChannelStub("fp-wecom"), "whatsapp": _DeliveryChannelStub("fp-whatsapp")}
    )
    current = datetime(2026, 12, 26, 8, 0, tzinfo=UTC)

    def check(at: datetime):
        nonlocal current
        current = at
        return run_scheduled_check(
            db_path,
            now=at,
            invocation_started=_monotonic(),
            composition=github_digest_composition,
            registry=registry,
            now_fn=lambda: current,
        )

    first = check(datetime(2026, 12, 26, 8, 0, tzinfo=UTC))
    assert first.status == "generated"
    record = ScheduleStore(db_path).get_scheduled_delivery(day, "email")
    assert record is not None
    assert record.status == "retryable"
    assert record.next_attempt_at == datetime(2026, 12, 26, 8, 45, tzinfo=UTC)

    too_early = check(datetime(2026, 12, 26, 8, 30, tzinfo=UTC))
    early_email = [
        o for o in too_early.deliveries if o.channel == "email"
    ]
    assert early_email and early_email[0].reason == "retry_wait"
    assert len(email.sent) == 1

    due = check(datetime(2026, 12, 26, 8, 45, tzinfo=UTC))
    due_email = [o for o in due.deliveries if o.channel == "email"]
    assert due_email and due_email[0].status == "accepted"
    assert len(email.sent) == 2


@pytest.mark.parametrize("row_status", ["generating", "generated"])
def test_digest_saved_before_crash_is_delivered_without_regenerating(
    tmp_path: Path, monkeypatch, row_status: str
) -> None:
    from ai_news_agent.scheduling import ScheduledRun, ScheduleStore
    from ai_news_agent.scheduling.runner import run_scheduled_check

    _clear_llm_env(monkeypatch)
    db_path = _db_with_schema(tmp_path)
    _seed_due_schedule(
        db_path,
        time_of_day=time(8, 0),
        timezone="UTC",
        sources=(SourceKind.GITHUB, SourceKind.JUYA),
    )
    day = date(2026, 12, 26)
    marker_run_id, _generated_at = _persist_committed_bundle(db_path, day=day)
    ScheduleStore(db_path).save_run(
        ScheduledRun(
            scheduled_date=day,
            status=row_status,  # type: ignore[arg-type]
            generation_attempts=1,
            run_id=marker_run_id if row_status == "generated" else None,
            scheduled_for=datetime(2026, 12, 26, 8, 0, tzinfo=UTC),
            collected_at=datetime(2026, 12, 26, 8, 0, tzinfo=UTC),
        )
    )
    _seed_delivery_channel(db_path, "email")
    registry, channels = _delivery_registry()
    current = datetime(2026, 12, 26, 8, 30, tzinfo=UTC)

    outcome = run_scheduled_check(
        db_path,
        now=current,
        invocation_started=_monotonic(),
        composition=github_digest_composition,
        registry=registry,
        now_fn=lambda: current,
    )

    if row_status == "generating":
        assert outcome.status == "generated"
        assert outcome.run_id == marker_run_id
    else:
        assert outcome.status == "not_due"
    assert outcome.delivery_error is None
    assert _read_counter(db_path, "collect") == 0
    assert len(channels["email"].sent) == 1
    record = ScheduleStore(db_path).get_scheduled_delivery(day, "email")
    assert record is not None
    assert record.status == "accepted"
    assert record.attempt_count == 1


@pytest.mark.parametrize(
    ("enabled", "time_of_day"),
    [(False, time(8, 0)), (True, time(23, 0))],
)
def test_orphan_submitting_is_reconciled_to_unknown_on_every_locked_check(
    tmp_path: Path, monkeypatch, enabled: bool, time_of_day: time
) -> None:
    from ai_news_agent.scheduling import (
        DeliveryRecord,
        ScheduledRun,
        ScheduleStore,
    )
    from ai_news_agent.scheduling.runner import run_scheduled_check

    _clear_llm_env(monkeypatch)
    db_path = _db_with_schema(tmp_path)
    from ai_news_agent.scheduling import DigestSchedule

    day = date(2026, 12, 26)
    ScheduleStore(db_path).save_schedule(
        DigestSchedule(
            enabled=enabled,
            time_of_day=time_of_day,
            timezone="UTC",
            sources=(SourceKind.GITHUB,),
        )
    )
    marker_run_id, _generated_at = _persist_committed_bundle(db_path, day=day)
    digest_id = DigestStore(db_path).get_digest_id_for_run(marker_run_id)
    assert digest_id is not None
    store = ScheduleStore(db_path)
    _seed_delivery_channel(db_path, "email")
    store.save_run(
        ScheduledRun(
            scheduled_date=day,
            status="generated",
            generation_attempts=1,
            run_id=marker_run_id,
            scheduled_for=datetime(2026, 12, 26, 8, 0, tzinfo=UTC),
            collected_at=datetime(2026, 12, 26, 7, 50, tzinfo=UTC),
        )
    )
    created = datetime(2026, 12, 26, 7, 50, tzinfo=UTC)
    record_id = store.insert_delivery(
        DeliveryRecord(
            kind="scheduled",
            scheduled_date=day,
            channel="email",
            digest_id=digest_id,
            destination_fingerprint="fp-email",
            status="submitting",
            attempt_count=1,
            created_at=created,
            updated_at=created,
            last_attempt_at=created,
        )
    )
    registry, channels = _delivery_registry()
    current = datetime(2026, 12, 26, 8, 0, tzinfo=UTC)

    outcome = run_scheduled_check(
        db_path,
        now=current,
        invocation_started=_monotonic(),
        composition=github_digest_composition,
        registry=registry,
        now_fn=lambda: current,
    )

    assert outcome.status == "not_due"
    recovered = [o for o in outcome.deliveries if o.recovered]
    assert len(recovered) == 1
    assert recovered[0].channel == "email"
    assert recovered[0].status == "unknown"
    assert recovered[0].reason == "interrupted_submission"
    assert channels["email"].sent == []
    record = store.get_delivery(record_id)
    assert record is not None
    assert record.status == "unknown"

    # Once the digest exists for the date, the unknown channel is never retried.
    ScheduleStore(db_path).save_schedule(
        DigestSchedule(
            enabled=True,
            time_of_day=time(8, 0),
            timezone="UTC",
            sources=(SourceKind.GITHUB,),
        )
    )
    store.save_run(
        ScheduledRun(
            scheduled_date=day,
            status="generated",
            generation_attempts=1,
            run_id=marker_run_id,
            scheduled_for=datetime(2026, 12, 26, 8, 0, tzinfo=UTC),
            collected_at=created,
        )
    )
    later = datetime(2026, 12, 26, 8, 5, tzinfo=UTC)
    second = run_scheduled_check(
        db_path,
        now=later,
        invocation_started=_monotonic(),
        composition=github_digest_composition,
        registry=registry,
        now_fn=lambda: later,
    )
    assert second.status == "not_due"
    assert channels["email"].sent == []
    record = store.get_delivery(record_id)
    assert record is not None
    assert record.status == "unknown"
    email_skip = [
        o for o in second.deliveries if o.channel == "email" and o.status == "skipped"
    ]
    assert email_skip and email_skip[0].reason == "terminal"


def test_expired_retryable_window_is_closed_by_reconciliation(tmp_path: Path) -> None:
    from ai_news_agent.scheduling import (
        DeliveryRecord,
        DigestSchedule,
        ScheduledRun,
        ScheduleStore,
    )
    from ai_news_agent.scheduling.runner import run_scheduled_check

    db_path = _db_with_schema(tmp_path)
    day = date(2026, 12, 25)
    store = ScheduleStore(db_path)
    store.save_schedule(
        DigestSchedule(
            enabled=True,
            time_of_day=time(8, 0),
            timezone="UTC",
            sources=(SourceKind.GITHUB,),
        )
    )
    marker_run_id, _generated_at = _persist_committed_bundle(db_path, day=day)
    digest_id = DigestStore(db_path).get_digest_id_for_run(marker_run_id)
    assert digest_id is not None
    _seed_delivery_channel(db_path, "email")
    store.save_run(
        ScheduledRun(
            scheduled_date=day,
            status="generated",
            generation_attempts=1,
            run_id=marker_run_id,
            scheduled_for=datetime(2026, 12, 25, 8, 0, tzinfo=UTC),
            collected_at=datetime(2026, 12, 25, 8, 0, tzinfo=UTC),
        )
    )
    created = datetime(2026, 12, 25, 8, 0, tzinfo=UTC)
    record_id = store.insert_delivery(
        DeliveryRecord(
            kind="scheduled",
            scheduled_date=day,
            channel="email",
            digest_id=digest_id,
            destination_fingerprint="fp-email",
            status="retryable",
            attempt_count=1,
            created_at=created,
            updated_at=created,
            last_attempt_at=created,
            next_attempt_at=datetime(2026, 12, 25, 8, 15, tzinfo=UTC),
            error_summary="temporary_failure: try later",
        )
    )
    registry, channels = _delivery_registry()
    current = datetime(2026, 12, 26, 7, 0, tzinfo=UTC)

    outcome = run_scheduled_check(
        db_path,
        now=current,
        invocation_started=_monotonic(),
        composition=github_digest_composition,
        registry=registry,
        now_fn=lambda: current,
    )

    assert outcome.status == "not_due"
    recovered = [o for o in outcome.deliveries if o.recovered]
    assert len(recovered) == 1
    assert recovered[0].status == "failed"
    assert recovered[0].reason == "retry_window_closed"
    record = store.get_delivery(record_id)
    assert record is not None
    assert record.status == "failed"
    assert channels["email"].sent == []


def test_deadline_expired_prevents_send_start(tmp_path: Path) -> None:
    from ai_news_agent.scheduling.runner import run_scheduled_check

    db_path = _db_with_schema(tmp_path)
    day = date(2026, 12, 26)
    from ai_news_agent.scheduling import DigestSchedule, ScheduleStore

    ScheduleStore(db_path).save_schedule(
        DigestSchedule(
            enabled=True,
            time_of_day=time(8, 0),
            timezone="UTC",
            sources=(SourceKind.GITHUB,),
        )
    )
    _seed_generated_digest(db_path, day=day)
    _seed_delivery_channel(db_path, "email")
    registry, channels = _delivery_registry()
    current = datetime(2026, 12, 26, 8, 0, tzinfo=UTC)

    outcome = run_scheduled_check(
        db_path,
        now=current,
        invocation_started=1000.0,
        timeout_seconds=60.0,
        composition=github_digest_composition,
        registry=registry,
        now_fn=lambda: current,
        monotonic_fn=lambda: 1061.0,
    )

    assert outcome.status == "not_due"
    assert outcome.delivery_error == "deadline"
    assert channels["email"].sent == []
    assert (
        ScheduleStore(db_path).get_scheduled_delivery(day, "email") is None
    )


class _HangingDeliveryChannel:
    def __init__(self, fingerprint: str) -> None:
        self.fingerprint = fingerprint

    def readiness(self, config):  # noqa: ANN001, ARG002
        from ai_news_agent.delivery.channel import Destination, Ready

        return Ready(
            Destination(
                fingerprint=self.fingerprint,
                credential_version="cred-v1",
                routing={},
            )
        )

    def send(self, message, destination):  # noqa: ANN001, ARG002
        import time as _time

        while True:
            _time.sleep(0.1)


def hanging_delivery_factory(db_path):  # noqa: ANN001, ARG001
    from ai_news_agent.delivery.channel import ChannelRegistry
    from ai_news_agent.scheduling.runner import DeliveryRuntime

    registry = ChannelRegistry(
        {
            "email": _HangingDeliveryChannel("fp-email"),
            "wecom": _HangingDeliveryChannel("fp-wecom"),
            "whatsapp": _HangingDeliveryChannel("fp-whatsapp"),
        }
    )
    return DeliveryRuntime(registry=registry)


def test_hung_delivery_is_supervised_and_left_for_next_check(
    tmp_path: Path, monkeypatch
) -> None:
    import time as _time

    from ai_news_agent.scheduling import DigestSchedule, ScheduleStore
    from ai_news_agent.scheduling.runner import run_scheduled_check

    db_path = _db_with_schema(tmp_path)
    day = date(2026, 12, 26)
    ScheduleStore(db_path).save_schedule(
        DigestSchedule(
            enabled=True,
            time_of_day=time(8, 0),
            timezone="UTC",
            sources=(SourceKind.GITHUB,),
        )
    )
    _seed_generated_digest(db_path, day=day)
    _seed_delivery_channel(db_path, "email")
    current = datetime(2026, 12, 26, 8, 0, tzinfo=UTC)

    started = _time.monotonic()
    outcome = run_scheduled_check(
        db_path,
        now=current,
        invocation_started=started,
        timeout_seconds=8.0,
        composition=github_digest_composition,
        delivery_factory=hanging_delivery_factory,
        now_fn=lambda: current,
    )
    elapsed = _time.monotonic() - started

    assert elapsed < 20.0
    assert outcome.delivery_error == "timeout"
    record = ScheduleStore(db_path).get_scheduled_delivery(day, "email")
    assert record is not None
    assert record.status == "submitting"

    registry, channels = _delivery_registry()
    later = datetime(2026, 12, 26, 8, 15, tzinfo=UTC)
    recovery = run_scheduled_check(
        db_path,
        now=later,
        invocation_started=_time.monotonic(),
        composition=github_digest_composition,
        registry=registry,
        now_fn=lambda: later,
    )
    assert recovery.status == "not_due"
    recovered = [o for o in recovery.deliveries if o.recovered]
    assert len(recovered) == 1
    assert recovered[0].status == "unknown"
    assert channels["email"].sent == []
    record = ScheduleStore(db_path).get_scheduled_delivery(day, "email")
    assert record is not None
    assert record.status == "unknown"


@pytest.mark.parametrize("mode", ["none", "disabled", "unconfirmed"])
def test_no_active_channel_still_saves_digest(
    tmp_path: Path, monkeypatch, mode: str
) -> None:
    from ai_news_agent.scheduling import ScheduleStore
    from ai_news_agent.scheduling.runner import run_scheduled_check

    _set_llm_env(monkeypatch)
    db_path = _db_with_schema(tmp_path)
    _seed_due_schedule(db_path, time_of_day=time(8, 0), timezone="UTC")
    if mode == "disabled":
        _seed_delivery_channel(db_path, "email", enabled=False)
    elif mode == "unconfirmed":
        _seed_delivery_channel(db_path, "email", enabled=True, confirmed=False)
    registry, channels = _delivery_registry()
    current = datetime(2026, 12, 26, 8, 5, tzinfo=UTC)

    outcome = run_scheduled_check(
        db_path,
        now=current,
        invocation_started=_monotonic(),
        composition=github_digest_composition,
        registry=registry,
        now_fn=lambda: current,
    )

    assert outcome.status == "generated"
    assert outcome.delivery_error is None
    for channel in channels.values():
        assert channel.sent == []
    assert _read_counter(db_path, "collect") == 1
    store = ScheduleStore(db_path)
    row = store.get_run(date(2026, 12, 26))
    assert row is not None
    assert row.status == "generated"
    assert store.find_usable_run_id(date(2026, 12, 26)) == outcome.run_id


def test_later_check_does_not_replay_or_erase_earlier_delivery_failure(
    tmp_path: Path, monkeypatch
) -> None:
    from ai_news_agent.delivery.channel import ChannelRegistry, SendResult
    from ai_news_agent.scheduling import ScheduleStore
    from ai_news_agent.scheduling.runner import run_scheduled_check

    _set_llm_env(monkeypatch)
    db_path = _db_with_schema(tmp_path)
    _seed_due_schedule(db_path, time_of_day=time(8, 0), timezone="UTC")
    day = date(2026, 12, 26)
    _seed_delivery_channel(db_path, "email")
    email = _DeliveryChannelStub(
        "fp-email",
        results=[
            SendResult.permanent(
                error_code="provider_rejected",
                error_summary="SMTP server rejected the message",
            ),
            SendResult.accepted("should-not-be-used"),
        ],
    )
    registry = ChannelRegistry(
        {
            "email": email,
            "wecom": _DeliveryChannelStub("fp-wecom"),
            "whatsapp": _DeliveryChannelStub("fp-whatsapp"),
        }
    )
    current = datetime(2026, 12, 26, 8, 0, tzinfo=UTC)

    def check(at: datetime, composition=github_digest_composition):
        nonlocal current
        current = at
        return run_scheduled_check(
            db_path,
            now=at,
            invocation_started=_monotonic(),
            composition=composition,
            registry=registry,
            now_fn=lambda: current,
        )

    first = check(datetime(2026, 12, 26, 8, 0, tzinfo=UTC))
    assert first.status == "generated"
    email_out = [o for o in first.deliveries if o.channel == "email"]
    assert email_out and email_out[0].status == "failed"
    store = ScheduleStore(db_path)
    record = store.get_scheduled_delivery(day, "email")
    assert record is not None
    assert record.status == "failed"
    assert record.attempt_count == 1

    second = check(datetime(2026, 12, 26, 8, 15, tzinfo=UTC))
    assert second.status == "not_due"
    assert not any(o.status in ("failed", "unknown") for o in second.deliveries)
    assert len(email.sent) == 1
    record = store.get_scheduled_delivery(day, "email")
    assert record is not None
    assert record.status == "failed"
    assert record.attempt_count == 1

    quiet = check(
        datetime(2026, 12, 27, 8, 5, tzinfo=UTC),
        composition=empty_composition,
    )
    assert quiet.status == "quiet"
    record = store.get_scheduled_delivery(day, "email")
    assert record is not None
    assert record.status == "failed"
    assert record.attempt_count == 1
    assert len(email.sent) == 1


def test_partial_digest_delivery_names_failed_sources(
    tmp_path: Path, monkeypatch
) -> None:
    from ai_news_agent.scheduling.runner import run_scheduled_check

    _set_llm_env(monkeypatch)
    db_path = _db_with_schema(tmp_path)
    _seed_due_schedule(
        db_path,
        time_of_day=time(8, 0),
        timezone="UTC",
        sources=(SourceKind.JUYA, SourceKind.GITHUB),
    )
    _seed_delivery_channel(db_path, "email")
    _seed_delivery_channel(db_path, "wecom")
    registry, channels = _delivery_registry()
    current = datetime(2026, 12, 26, 8, 5, tzinfo=UTC)

    outcome = run_scheduled_check(
        db_path,
        now=current,
        invocation_started=_monotonic(),
        composition=partial_and_raising_composition,
        registry=registry,
        now_fn=lambda: current,
    )

    assert outcome.status == "generated"
    assert len(channels["email"].sent) == 1
    assert len(channels["wecom"].sent) == 1
    email_message = channels["email"].sent[0][0]
    assert "Failed sources: GitHub, Juya" in email_message.text
    assert "Failed sources: GitHub, Juya" in email_message.html
    wecom_message = channels["wecom"].sent[0][0]
    assert "Failed sources: GitHub, Juya" in wecom_message.markdown


def _long_juya_items(count: int) -> list:
    from ai_news_agent.models import NewsItem

    now = datetime(2026, 6, 16, 12, 0, tzinfo=UTC)
    return [
        NewsItem(
            source=SourceKind.JUYA,
            source_id=f"juya-long-story-{i}",
            url=f"https://daily.juya.uk/2026/06/16/#story-{i}",
            title="Long headline " + ("x" * 180) + f" {i}",
            collected_at=now,
            raw_snippet=f"Evidence for story {i}",
            source_evidence={
                "juya_item_type": "story",
                "story_number": i,
                "issue_id": "juya-rss-issue-1",
                "issue_lead_title": "2026-06-16",
            },
        )
        for i in range(1, count + 1)
    ]


def long_juya_all_composition(db_path, request):  # noqa: ANN001
    db = Path(db_path)
    name = (request.connector_names or ["juya"])[0]
    connector = _StubConnector(
        name,
        items=_long_juya_items(34),
        counter_label="collect",
        db_path=str(db),
    )
    return [connector], _StubDigestModel()


def test_juya_cap_and_size_omissions_reach_wecom_delivery(
    tmp_path: Path, monkeypatch
) -> None:
    import re

    from ai_news_agent.scheduling import ScheduleStore
    from ai_news_agent.scheduling.runner import run_scheduled_check

    _set_llm_env(monkeypatch)
    db_path = _db_with_schema(tmp_path)
    _seed_due_schedule(
        db_path,
        time_of_day=time(8, 0),
        timezone="UTC",
        sources=(SourceKind.JUYA,),
    )
    SourceSettingsService(db_path).save_profile("juya", {"item_count": "all"})
    _seed_delivery_channel(db_path, "wecom")
    registry, channels = _delivery_registry()
    current = datetime(2026, 12, 26, 8, 5, tzinfo=UTC)

    outcome = run_scheduled_check(
        db_path,
        now=current,
        invocation_started=_monotonic(),
        composition=long_juya_all_composition,
        registry=registry,
        now_fn=lambda: current,
    )

    assert outcome.status == "generated"
    run = ScheduleStore(db_path).get_run(date(2026, 12, 26))
    assert run is not None
    assert run.juya_omitted_count == 14
    assert len(channels["wecom"].sent) == 1
    markdown = channels["wecom"].sent[0][0].markdown
    assert "14 Juya stories omitted by cap" in markdown
    match = re.search(r"(\d+) saved entries remain in app", markdown)
    assert match is not None
    size_omitted = int(match.group(1))
    assert size_omitted > 0
    headings = re.findall(r"\*\*#\d+ ", markdown)
    assert len(headings) + size_omitted == 20


@pytest.mark.parametrize(
    ("channel", "source"),
    [("email", "smtp"), ("wecom", "wecom"), ("whatsapp", "twilio")],
)
def test_auth_rejection_records_delivery_health_for_channel_source(
    tmp_path: Path, monkeypatch, channel: str, source: str
) -> None:
    from ai_news_agent.credential_health import CredentialHealthStore
    from ai_news_agent.delivery.channel import ChannelRegistry, SendResult
    from ai_news_agent.scheduling.runner import run_scheduled_check

    _set_llm_env(monkeypatch)
    db_path = _db_with_schema(tmp_path)
    _seed_due_schedule(db_path, time_of_day=time(8, 0), timezone="UTC")
    _seed_delivery_channel(db_path, channel)
    rejecting = _DeliveryChannelStub(
        f"fp-{channel}",
        credential_version="cred-v1",
        results=[
            SendResult.permanent(
                error_code="auth_rejected",
                error_summary="provider rejected credentials",
                auth_rejected=True,
            )
        ],
    )
    registry = ChannelRegistry(
        {
            "email": rejecting if channel == "email" else _DeliveryChannelStub("fp-email"),
            "wecom": rejecting if channel == "wecom" else _DeliveryChannelStub("fp-wecom"),
            "whatsapp": rejecting
            if channel == "whatsapp"
            else _DeliveryChannelStub("fp-whatsapp"),
        }
    )
    current = datetime(2026, 12, 26, 8, 5, tzinfo=UTC)

    outcome = run_scheduled_check(
        db_path,
        now=current,
        invocation_started=_monotonic(),
        composition=github_digest_composition,
        registry=registry,
        now_fn=lambda: current,
    )

    assert outcome.status == "generated"
    assert any(
        o.channel == channel and o.status == "failed" for o in outcome.deliveries
    )
    observation = CredentialHealthStore(db_path).latest_for_version(
        source, "cred-v1"
    )
    assert observation is not None
    assert observation.result == "auth_error"
    assert observation.kind == "connector"


def test_accepted_delivery_records_ok_health_and_observer_failure_is_suppressed(
    tmp_path: Path, monkeypatch
) -> None:
    from ai_news_agent.credential_health import CredentialHealthStore
    from ai_news_agent.delivery.channel import ChannelRegistry, SendResult
    from ai_news_agent.scheduling.runner import run_scheduled_check

    _set_llm_env(monkeypatch)
    db_path = _db_with_schema(tmp_path)
    _seed_due_schedule(db_path, time_of_day=time(8, 0), timezone="UTC")
    _seed_delivery_channel(db_path, "email")
    accepted = _DeliveryChannelStub(
        "fp-email", credential_version="cred-ok", results=[SendResult.accepted(None)]
    )
    registry = ChannelRegistry(
        {
            "email": accepted,
            "wecom": _DeliveryChannelStub("fp-wecom"),
            "whatsapp": _DeliveryChannelStub("fp-whatsapp"),
        }
    )
    current = datetime(2026, 12, 26, 8, 5, tzinfo=UTC)

    outcome = run_scheduled_check(
        db_path,
        now=current,
        invocation_started=_monotonic(),
        composition=github_digest_composition,
        registry=registry,
        now_fn=lambda: current,
    )
    assert outcome.status == "generated"
    observation = CredentialHealthStore(db_path).latest_for_version(
        "smtp", "cred-ok"
    )
    assert observation is not None
    assert observation.result == "ok"

    def broken_record(*args, **kwargs):  # noqa: ANN002, ANN003
        raise RuntimeError("health storage unavailable")

    monkeypatch.setattr(CredentialHealthStore, "record", broken_record)
    # A later check in the same digest would normally observe again; exercise
    # a fresh date whose delivery must still be accepted when health fails.
    accepted.results = [SendResult.accepted(None)]
    tomorrow = datetime(2026, 12, 27, 8, 5, tzinfo=UTC)
    current = tomorrow
    second = run_scheduled_check(
        db_path,
        now=tomorrow,
        invocation_started=_monotonic(),
        composition=github_digest_composition,
        registry=registry,
        now_fn=lambda: current,
    )
    assert second.status == "generated"
    email_out = [o for o in second.deliveries if o.channel == "email"]
    assert email_out and email_out[0].status == "accepted"


@pytest.mark.parametrize("variant", ["sandbox", "missing_template"])
def test_whatsapp_not_ready_is_skipped_without_network(
    tmp_path: Path, monkeypatch, variant: str
) -> None:
    import httpx

    from ai_news_agent.credentials import CredentialsProvider, key_file_path_for
    from ai_news_agent.delivery.channel import ChannelRegistry
    from ai_news_agent.delivery.whatsapp import WhatsAppChannel
    from ai_news_agent.scheduling import ScheduleStore
    from ai_news_agent.scheduling.models import WhatsAppSettings
    from ai_news_agent.scheduling.runner import run_scheduled_check

    _set_llm_env(monkeypatch)
    monkeypatch.setenv("TWILIO_ACCOUNT_SID", "AC" + "a" * 32)
    monkeypatch.setenv("TWILIO_AUTH_TOKEN", "twilio-secret-token")
    db_path = _db_with_schema(tmp_path)
    _seed_due_schedule(db_path, time_of_day=time(8, 0), timezone="UTC")
    template_id = "HX" + "b" * 32
    sender = "+14155238886" if variant == "sandbox" else "+14155550100"
    destination = "+15551234567"
    settings = WhatsAppSettings(
        sender=sender,
        template_id=None if variant == "missing_template" else template_id,
        destination=destination,
    )
    _seed_delivery_channel(
        db_path, "whatsapp", settings=settings, fingerprint="fp-whatsapp"
    )

    def forbidden_handler(request):  # noqa: ANN001
        raise AssertionError("WhatsApp must not make network calls when not ready")

    provider = CredentialsProvider(db_path, key_file=key_file_path_for(db_path))
    channel = WhatsAppChannel(
        provider, transport=httpx.MockTransport(forbidden_handler)
    )
    registry = ChannelRegistry({"whatsapp": channel})
    current = datetime(2026, 12, 26, 8, 5, tzinfo=UTC)

    outcome = run_scheduled_check(
        db_path,
        now=current,
        invocation_started=_monotonic(),
        composition=github_digest_composition,
        registry=registry,
        now_fn=lambda: current,
    )

    assert outcome.status == "generated"
    whatsapp = [o for o in outcome.deliveries if o.channel == "whatsapp"]
    assert len(whatsapp) == 1
    assert whatsapp[0].status == "skipped"
    assert whatsapp[0].reason == "not_ready"
    if variant == "sandbox":
        assert "sandbox" in (whatsapp[0].detail or "")
    assert (
        ScheduleStore(db_path).get_scheduled_delivery(
            date(2026, 12, 26), "whatsapp"
        )
        is None
    )


def test_midnight_first_attempt_after_midnight_keeps_original_date(
    tmp_path: Path, monkeypatch
) -> None:
    from ai_news_agent.scheduling import ScheduleStore
    from ai_news_agent.scheduling.runner import run_scheduled_check

    _set_llm_env(monkeypatch)
    db_path = _db_with_schema(tmp_path)
    _seed_due_schedule(
        db_path, time_of_day=time(23, 0), timezone="UTC"
    )
    day = date(2026, 12, 26)
    _seed_delivery_channel(db_path, "email")
    registry, channels = _delivery_registry()
    sequence = iter(
        [
            datetime(2026, 12, 26, 23, 50, tzinfo=UTC),
            datetime(2026, 12, 26, 23, 50, tzinfo=UTC),
            datetime(2026, 12, 26, 23, 50, tzinfo=UTC),
        ]
    )
    after_midnight = datetime(2026, 12, 27, 0, 5, tzinfo=UTC)

    def clock() -> datetime:
        return next(sequence, after_midnight)

    outcome = run_scheduled_check(
        db_path,
        now=datetime(2026, 12, 26, 23, 50, tzinfo=UTC),
        invocation_started=_monotonic(),
        composition=after_midnight_composition,
        registry=registry,
        now_fn=clock,
    )

    assert outcome.status == "generated"
    assert outcome.scheduled_date == day
    assert outcome.delivery_error is None
    assert len(channels["email"].sent) == 1
    record = ScheduleStore(db_path).get_scheduled_delivery(day, "email")
    assert record is not None
    assert record.status == "accepted"
    assert record.scheduled_date == day


def test_midnight_blocks_delivery_retry_that_was_due_before_midnight(
    tmp_path: Path, monkeypatch
) -> None:
    from ai_news_agent.scheduling import (
        DeliveryRecord,
        DigestSchedule,
        ScheduleStore,
    )
    from ai_news_agent.scheduling.runner import run_scheduled_check

    db_path = _db_with_schema(tmp_path)
    day = date(2026, 12, 26)
    store = ScheduleStore(db_path)
    store.save_schedule(
        DigestSchedule(
            enabled=True,
            time_of_day=time(23, 0),
            timezone="UTC",
            sources=(SourceKind.GITHUB,),
        )
    )
    marker_run_id, generated_at = _persist_committed_bundle(db_path, day=day)
    digest_id = DigestStore(db_path).get_digest_id_for_run(marker_run_id)
    assert digest_id is not None
    from ai_news_agent.scheduling import ScheduledRun

    store.save_run(
        ScheduledRun(
            scheduled_date=day,
            status="generated",
            generation_attempts=1,
            run_id=marker_run_id,
            scheduled_for=datetime(2026, 12, 26, 23, 0, tzinfo=UTC),
            collected_at=datetime(2026, 12, 26, 23, 0, tzinfo=UTC),
        )
    )
    _seed_delivery_channel(db_path, "email")
    created = datetime(2026, 12, 26, 23, 10, tzinfo=UTC)
    record_id = store.insert_delivery(
        DeliveryRecord(
            kind="scheduled",
            scheduled_date=day,
            channel="email",
            digest_id=digest_id,
            destination_fingerprint="fp-email",
            status="retryable",
            attempt_count=1,
            created_at=created,
            updated_at=created,
            last_attempt_at=created,
            next_attempt_at=datetime(2026, 12, 26, 23, 55, tzinfo=UTC),
            error_summary="temporary_failure: try later",
        )
    )
    registry, channels = _delivery_registry()
    sequence = iter([datetime(2026, 12, 26, 23, 59, tzinfo=UTC)])
    after_midnight = datetime(2026, 12, 27, 0, 1, tzinfo=UTC)

    def clock() -> datetime:
        return next(sequence, after_midnight)

    outcome = run_scheduled_check(
        db_path,
        now=datetime(2026, 12, 26, 23, 59, tzinfo=UTC),
        invocation_started=_monotonic(),
        composition=github_digest_composition,
        registry=registry,
        now_fn=clock,
    )

    assert outcome.status == "not_due"
    assert channels["email"].sent == []
    record = store.get_delivery(record_id)
    assert record is not None
    assert record.status == "failed"
    assert record.attempt_count == 1
    recovered = [o for o in outcome.deliveries if o.recovered]
    assert recovered and recovered[0].reason == "retry_window_closed"


def test_no_secret_leaks_into_delivery_outcomes_or_stdout(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    from ai_news_agent.delivery.channel import ChannelRegistry, SendResult
    from ai_news_agent.scheduling import ScheduleStore
    from ai_news_agent.scheduling.runner import run_scheduled_check

    _set_llm_env(monkeypatch)
    db_path = _db_with_schema(tmp_path)
    _seed_due_schedule(db_path, time_of_day=time(8, 0), timezone="UTC")
    _seed_delivery_channel(db_path, "email")
    secret = "SECRET-SMTP-PASSWORD-777"
    failing = _DeliveryChannelStub(
        "fp-email",
        results=[
            SendResult.permanent(
                error_code="auth_rejected",
                error_summary="SMTP authentication was rejected",
                auth_rejected=True,
            )
        ],
    )
    registry = ChannelRegistry(
        {
            "email": failing,
            "wecom": _DeliveryChannelStub("fp-wecom"),
            "whatsapp": _DeliveryChannelStub("fp-whatsapp"),
        }
    )
    current = datetime(2026, 12, 26, 8, 5, tzinfo=UTC)

    outcome = run_scheduled_check(
        db_path,
        now=current,
        invocation_started=_monotonic(),
        composition=github_digest_composition,
        registry=registry,
        now_fn=lambda: current,
    )
    captured = capsys.readouterr()

    assert secret not in repr(outcome)
    assert secret not in captured.out
    assert secret not in captured.err
    record = ScheduleStore(db_path).get_scheduled_delivery(
        date(2026, 12, 26), "email"
    )
    assert record is not None
    assert secret not in (record.error_summary or "")


def test_corrupt_channel_config_does_not_suppress_valid_sibling_delivery(
    tmp_path: Path, monkeypatch
) -> None:
    import sqlite3 as _sqlite3

    from ai_news_agent.scheduling import ScheduleStore
    from ai_news_agent.scheduling.runner import run_scheduled_check

    _set_llm_env(monkeypatch)
    db_path = _db_with_schema(tmp_path)
    _seed_due_schedule(db_path, time_of_day=time(8, 0), timezone="UTC")
    day = date(2026, 12, 26)
    _seed_delivery_channel(db_path, "wecom")
    con = _sqlite3.connect(db_path)
    try:
        con.execute(
            "UPDATE delivery_channels SET enabled = 1, settings_json = ?, "
            "destination_fingerprint = 'fp-corrupt', confirmed_at = ? "
            "WHERE channel = 'email'",
            (
                '{"tls_mode": "plaintext"}',
                "2026-12-26T00:00:00+00:00",
            ),
        )
        con.commit()
    finally:
        con.close()
    registry, channels = _delivery_registry()
    current = datetime(2026, 12, 26, 8, 5, tzinfo=UTC)

    outcome = run_scheduled_check(
        db_path,
        now=current,
        invocation_started=_monotonic(),
        composition=github_digest_composition,
        registry=registry,
        now_fn=lambda: current,
    )

    assert outcome.status == "generated"
    assert outcome.delivery_error is None
    assert len(channels["wecom"].sent) == 1
    assert channels["email"].sent == []
    store = ScheduleStore(db_path)
    wecom_record = store.get_scheduled_delivery(day, "wecom")
    assert wecom_record is not None
    assert wecom_record.status == "accepted"
    email_outcomes = [
        row
        for row in outcome.deliveries
        if row.kind == "scheduled" and row.channel == "email"
    ]
    assert len(email_outcomes) == 1
    assert email_outcomes[0].status == "failed"
    assert email_outcomes[0].reason == "invalid_config"
    assert email_outcomes[0].detail == "invalid_config"
    assert "plaintext" not in (email_outcomes[0].detail or "")


def test_corrupt_channel_without_usable_digest_reports_invalid_config_error(
    tmp_path: Path, monkeypatch
) -> None:
    import sqlite3 as _sqlite3

    from ai_news_agent.scheduling import ScheduleStore
    from ai_news_agent.scheduling.runner import run_scheduled_check

    _clear_llm_env(monkeypatch)
    db_path = _db_with_schema(tmp_path)
    _seed_due_schedule(
        db_path, time_of_day=time(23, 0), timezone="UTC"
    )
    con = _sqlite3.connect(db_path)
    try:
        con.execute(
            "UPDATE delivery_channels SET enabled = 1, settings_json = ?, "
            "destination_fingerprint = 'fp-corrupt', confirmed_at = ? "
            "WHERE channel = 'email'",
            (
                '{"tls_mode": "plaintext"}',
                "2026-12-26T00:00:00+00:00",
            ),
        )
        con.commit()
    finally:
        con.close()
    registry, _channels = _delivery_registry()
    current = datetime(2026, 12, 26, 8, 5, tzinfo=UTC)

    outcome = run_scheduled_check(
        db_path,
        now=current,
        invocation_started=_monotonic(),
        composition=github_digest_composition,
        registry=registry,
        now_fn=lambda: current,
    )

    assert outcome.delivery_error == "invalid_config"


def slow_start_delivery_factory(db_path):  # noqa: ANN001, ARG001
    import time as _time

    _time.sleep(30.0)
    return None


def test_supervised_delivery_expired_deadline_returns_without_spawning(
    tmp_path: Path, monkeypatch
) -> None:
    import time as _time

    from ai_news_agent.scheduling import runner as runner_module

    db_path = _db_with_schema(tmp_path)

    def forbid_get_context(*args, **kwargs):  # noqa: ANN002, ANN003
        raise AssertionError("must not spawn when deadline has expired")

    monkeypatch.setattr(
        runner_module.multiprocessing, "get_context", forbid_get_context
    )
    outcomes, error = runner_module._run_supervised_delivery(
        db_path,
        date(2026, 12, 26),
        admitted_at=datetime(2026, 12, 26, 8, 0, tzinfo=UTC),
        deadline=_time.monotonic() - 1.0,
        factory=lambda path: None,
    )

    assert outcomes == []
    assert error == "deadline"


def test_supervised_delivery_passes_bounded_deadline_to_stop_worker(
    tmp_path: Path, monkeypatch
) -> None:
    import time as _time

    from ai_news_agent.scheduling import runner as runner_module

    db_path = _db_with_schema(tmp_path)
    observed: list[float | None] = []
    original = runner_module._stop_worker

    def spy_stop(proc, *args, **kwargs):  # noqa: ANN002, ANN003
        observed.append(kwargs.get("deadline"))
        return original(proc, *args, **kwargs)

    monkeypatch.setattr(runner_module, "_stop_worker", spy_stop)
    started = _time.monotonic()
    outer = started + 3.0
    outcomes, error = runner_module._run_supervised_delivery(
        db_path,
        date(2026, 12, 26),
        admitted_at=datetime(2026, 12, 26, 8, 0, tzinfo=UTC),
        deadline=outer,
        factory=slow_start_delivery_factory,
    )

    assert outcomes == []
    assert error == "timeout"
    assert observed
    for deadline in observed:
        assert deadline is not None
        assert deadline <= outer + 0.001
    assert _time.monotonic() - started < 8.0


def test_scheduled_check_skips_parent_delivery_reads_after_deadline(
    tmp_path: Path, monkeypatch
) -> None:
    import time as _time

    from ai_news_agent.scheduling import runner as runner_module
    from ai_news_agent.scheduling.runner import run_scheduled_check

    _set_llm_env(monkeypatch)
    db_path = _db_with_schema(tmp_path)
    _seed_due_schedule(db_path, time_of_day=time(8, 0), timezone="UTC")
    _seed_delivery_channel(db_path, "email")
    current = datetime(2026, 12, 26, 8, 5, tzinfo=UTC)
    starts = _time.monotonic()
    timeout = 60.0
    deadline = starts + timeout
    get_schedule_calls: list[int] = []
    real_store = runner_module.ScheduleStore

    class SpyStore(real_store):  # type: ignore[misc, valid-type]
        def get_schedule(self):  # noqa: ANN201
            get_schedule_calls.append(1)
            return super().get_schedule()

    monkeypatch.setattr(runner_module, "ScheduleStore", SpyStore)
    inspect_calls: list[int] = []
    original_inspect = runner_module._inspect_delivery_work

    def spy_inspect(*args, **kwargs):  # noqa: ANN002, ANN003
        inspect_calls.append(1)
        return original_inspect(*args, **kwargs)

    monkeypatch.setattr(runner_module, "_inspect_delivery_work", spy_inspect)
    outcome = run_scheduled_check(
        db_path,
        now=current,
        invocation_started=starts,
        timeout_seconds=timeout,
        composition=github_digest_composition,
        now_fn=lambda: current,
        monotonic_fn=lambda: deadline + 1.0,
    )

    assert outcome.status == "generated"
    assert outcome.delivery_error == "deadline"
    # Generation reads the schedule once initially and once under BEGIN IMMEDIATE
    # after credential preflight; the expired delivery phase must not read again.
    assert len(get_schedule_calls) == 2
    assert inspect_calls == []


def test_r2_inspect_delivery_work_stops_when_deadline_expires_mid_inspection(
    tmp_path: Path, monkeypatch
) -> None:
    from ai_news_agent.scheduling import runner as runner_module
    from ai_news_agent.scheduling.store import ScheduleStore

    db_path = _db_with_schema(tmp_path)
    _seed_due_schedule(db_path, time_of_day=time(8, 0), timezone="UTC")
    _seed_delivery_channel(db_path, "email")
    now_mono = [100.0]
    deadline = 100.1
    channel_reads: list[str] = []
    real_get_channel = ScheduleStore.get_channel

    def slow_get_channel(self: ScheduleStore, name: str):  # noqa: ANN202
        channel_reads.append(name)
        result = real_get_channel(self, name)  # type: ignore[arg-type]
        now_mono[0] += 0.2
        return result

    monkeypatch.setattr(ScheduleStore, "get_channel", slow_get_channel)
    with pytest.raises(TimeoutError):
        runner_module._inspect_delivery_work(
            db_path,
            date(2026, 12, 26),
            deadline=deadline,
            monotonic_fn=lambda: now_mono[0],
        )

    assert channel_reads == ["email"]


def _edit_schedule_time(db_path: Path, *, at: datetime, new_time: str) -> None:
    """Save a new schedule time through the real PUT /schedule route."""
    from dataclasses import replace

    from fastapi.testclient import TestClient

    from ai_news_agent.api.app import create_app
    from ai_news_agent.services.composition import build_application

    application = build_application(fake=True, db_path=db_path)
    application = replace(
        application,
        delivery_runtime=replace(application.delivery_runtime, now_fn=lambda: at),
    )
    client = TestClient(
        create_app(application),
        client=("127.0.0.1", 50000),
        base_url="http://127.0.0.1:8765",
    )
    response = client.put(
        "/api/v1/schedule",
        json={
            "enabled": True,
            "time": new_time,
            "timezone": "UTC",
            "sources": ["github"],
            "topic": None,
        },
    )
    assert response.status_code == 200, response.text


@pytest.mark.parametrize(
    ("edit_at", "new_time", "check_at", "outcome_status", "row_status", "attempts"),
    [
        (
            datetime(2026, 12, 26, 8, 5, tzinfo=UTC),
            "07:00",
            datetime(2026, 12, 26, 8, 15, tzinfo=UTC),
            "generated",
            "generated",
            2,
        ),
        (
            datetime(2026, 12, 27, 0, 5, tzinfo=UTC),
            "09:00",
            datetime(2026, 12, 27, 0, 15, tzinfo=UTC),
            "not_due",
            "missed",
            1,
        ),
    ],
    ids=["same-day-retries", "past-day-is-missed"],
)
def test_schedule_edit_during_a_crashed_generation_keeps_its_obligation(
    tmp_path: Path,
    monkeypatch,
    edit_at: datetime,
    new_time: str,
    check_at: datetime,
    outcome_status: str,
    row_status: str,
    attempts: int,
) -> None:
    from ai_news_agent.scheduling import ScheduledRun, ScheduleStore
    from ai_news_agent.scheduling.runner import run_scheduled_check

    _set_llm_env(monkeypatch)
    db_path = _db_with_schema(tmp_path)
    _seed_due_schedule(db_path, active_from=datetime(2026, 12, 24, tzinfo=UTC))
    store = ScheduleStore(db_path)
    day = date(2026, 12, 26)
    due_at = datetime(2026, 12, 26, 8, 0, tzinfo=UTC)
    # Days before the crashed one already ran.
    store.save_run(
        ScheduledRun(scheduled_date=date(2026, 12, 24), status="quiet")
    )
    store.save_run(
        ScheduledRun(scheduled_date=date(2026, 12, 25), status="quiet")
    )
    generating = ScheduledRun(
        scheduled_date=day,
        status="generating",
        generation_attempts=1,
        scheduled_for=due_at,
    )
    store.save_run(generating)

    _edit_schedule_time(db_path, at=edit_at, new_time=new_time)
    assert store.get_run(day) == generating

    outcome = run_scheduled_check(
        db_path,
        now=check_at,
        invocation_started=_monotonic(),
        composition=github_digest_composition,
    )

    assert outcome.status == outcome_status
    row = store.get_run(day)
    assert row is not None
    assert (row.status, row.generation_attempts) == (row_status, attempts)
    assert row.scheduled_for == due_at


def test_t2_stale_runner_preflight_disable_reenable_does_not_start_generation(
    tmp_path: Path, monkeypatch
) -> None:
    from ai_news_agent.scheduling import DigestSchedule, ScheduleStore
    from ai_news_agent.scheduling import runner as runner_module
    from ai_news_agent.scheduling.runner import run_scheduled_check

    _set_llm_env(monkeypatch)
    db_path = _db_with_schema(tmp_path)
    day = date(2026, 12, 26)
    now = datetime(2026, 12, 26, 8, 5, tzinfo=UTC)
    _seed_due_schedule(db_path, active_from=datetime(2026, 12, 26, 7, 0, tzinfo=UTC))

    real_preflight = runner_module._llm_unavailable_reason

    def racing_preflight(path: Path) -> str | None:
        racer = ScheduleStore(path)
        racer.save_schedule(
            DigestSchedule(enabled=False, time_of_day=time(8, 0), timezone="UTC"),
            at=now,
        )
        racer.save_schedule(
            DigestSchedule(
                enabled=True,
                time_of_day=time(8, 0),
                timezone="UTC",
                active_from=datetime(2026, 12, 27, 8, 0, tzinfo=UTC),
            ),
            at=now + timedelta(seconds=1),
        )
        return real_preflight(path)

    monkeypatch.setattr(runner_module, "_llm_unavailable_reason", racing_preflight)

    outcome = run_scheduled_check(
        db_path,
        now=now,
        invocation_started=_monotonic(),
        composition=github_digest_composition,
    )

    assert outcome.status == "not_due"
    assert outcome.reason in ("disabled", "not_due")
    row = ScheduleStore(db_path).get_run(day)
    assert row is None or row.status != "generating"


def test_t2_disable_before_worker_admission_restores_without_marking_missed(
    tmp_path: Path, monkeypatch
) -> None:
    from ai_news_agent.scheduling import DigestSchedule, ScheduleStore
    from ai_news_agent.scheduling import runner as runner_module
    from ai_news_agent.scheduling.runner import run_scheduled_check

    _set_llm_env(monkeypatch)
    db_path = _db_with_schema(tmp_path)
    day = date(2026, 12, 26)
    now = datetime(2026, 12, 26, 8, 5, tzinfo=UTC)
    _seed_due_schedule(db_path, active_from=datetime(2026, 12, 26, 7, 0, tzinfo=UTC))

    real_spawn = runner_module._spawn_worker

    def racing_spawn(*args, **kwargs):  # type: ignore[no-untyped-def]
        res = real_spawn(*args, **kwargs)
        ScheduleStore(db_path).save_schedule(
            DigestSchedule(enabled=False, time_of_day=time(8, 0), timezone="UTC"),
            at=now,
        )
        return res

    monkeypatch.setattr(runner_module, "_spawn_worker", racing_spawn)

    outcome = run_scheduled_check(
        db_path,
        now=now,
        invocation_started=_monotonic(),
        composition=github_digest_composition,
    )

    assert outcome.status == "not_due"
    row = ScheduleStore(db_path).get_run(day)
    assert row is None or row.status != "missed"
    assert row is None or row.generation_attempts == 0


def test_t2_inspect_delivery_work_suppresses_closed_date_and_orphan_metadata_kept(
    tmp_path: Path, monkeypatch
) -> None:
    from ai_news_agent.scheduling import DigestSchedule, ScheduleStore
    from ai_news_agent.scheduling.models import ChannelConfig, EmailSettings
    from ai_news_agent.scheduling.runner import _inspect_delivery_work, run_scheduled_check

    _set_llm_env(monkeypatch)
    db_path = _db_with_schema(tmp_path)
    day = date(2026, 12, 26)
    now = datetime(2026, 12, 26, 8, 30, tzinfo=UTC)
    store = ScheduleStore(db_path)
    store.save_schedule(
        DigestSchedule(
            enabled=True,
            time_of_day=time(8, 0),
            timezone="UTC",
            sources=(SourceKind.GITHUB, SourceKind.JUYA),
        ),
        at=now - timedelta(minutes=30),
    )
    store.save_channel(
        ChannelConfig(
            channel="email",
            enabled=True,
            settings=EmailSettings(
                host="smtp.example.com",
                port=587,
                tls_mode="starttls",
                username="u",
                sender="a@example.com",
                recipient="b@example.com",
            ),
            destination_fingerprint="fp-email",
            confirmed_at=now - timedelta(minutes=20),
        )
    )
    _persist_committed_bundle(db_path, day=day)
    # Disable before runner reconciles orphan; re-enable same day.
    store.save_schedule(
        DigestSchedule(
            enabled=False,
            time_of_day=time(8, 0),
            timezone="UTC",
            sources=(SourceKind.GITHUB, SourceKind.JUYA),
        ),
        at=now - timedelta(minutes=10),
    )
    store.save_schedule(
        DigestSchedule(
            enabled=True,
            time_of_day=time(8, 0),
            timezone="UTC",
            sources=(SourceKind.GITHUB, SourceKind.JUYA),
            active_from=datetime(2026, 12, 27, 8, 0, tzinfo=UTC),
        ),
        at=now - timedelta(minutes=5),
    )

    inspection = _inspect_delivery_work(db_path, day)
    assert inspection.has_usable_digest is False

    # Runner still fills orphan metadata without erasing delivery_closed_at.
    outcome = run_scheduled_check(
        db_path,
        now=now,
        invocation_started=_monotonic(),
        composition=github_digest_composition,
    )
    assert outcome.status == "generated"
    row = store.get_run(day)
    assert row is not None
    assert row.delivery_closed_at == now - timedelta(minutes=10)
    assert row.collected_at is not None


# --- T2 review fix 2: midnight crossing during admission DB reads ---


@pytest.mark.parametrize("slow_read", ["get_run", "get_schedule"])
def test_t2_fix2_midnight_crossing_during_admission_db_reads_blocks_worker(
    tmp_path: Path, monkeypatch, slow_read: str
) -> None:
    from ai_news_agent.scheduling import ScheduleStore
    from ai_news_agent.scheduling import runner as runner_module
    from ai_news_agent.scheduling.runner import run_scheduled_check

    _set_llm_env(monkeypatch)
    db_path = _db_with_schema(tmp_path)
    _seed_due_schedule(db_path, time_of_day=time(23, 0))
    day = date(2026, 12, 26)
    clock = [datetime(2026, 12, 26, 23, 59, 59, 950000, tzinfo=UTC)]
    start = clock[0]
    admission_armed = [False]

    real_spawn = runner_module._spawn_worker

    def arming_spawn(*args, **kwargs):  # type: ignore[no-untyped-def]
        res = real_spawn(*args, **kwargs)
        admission_armed[0] = True
        return res

    real_read = getattr(ScheduleStore, slow_read)

    def slow(self, *args):  # type: ignore[no-untyped-def]
        result = real_read(self, *args)
        if admission_armed[0]:
            admission_armed[0] = False
            clock[0] = datetime(2026, 12, 27, 0, 0, 0, 50000, tzinfo=UTC)
        return result

    monkeypatch.setattr(runner_module, "_spawn_worker", arming_spawn)
    monkeypatch.setattr(ScheduleStore, slow_read, slow)

    outcome = run_scheduled_check(
        db_path,
        now=start,
        now_fn=lambda: clock[0],
        invocation_started=_monotonic(),
        composition=github_digest_composition,
    )

    assert _read_counter(db_path, "collect") == 0
    assert outcome.status == "not_due"
    row = ScheduleStore(db_path).get_run(day)
    assert row is not None
    assert row.status == "missed"
    assert row.generation_attempts == 0


# --- T2 review fix 3: deadline-bounded DB waits around worker admission ---


def _lock_exclusively(db_path: Path):  # noqa: ANN202
    import sqlite3

    locker = sqlite3.connect(db_path, check_same_thread=False)
    locker.execute("BEGIN EXCLUSIVE")
    return locker


@pytest.mark.parametrize(
    ("seconds_left", "limit"),
    # Windows stretches each nominal 0.25s busy wait to ~0.65s (two happen here).
    [(1.0, 2.0), (-1.0, 0.5)],
    ids=["past-worker-deadline", "past-deadline"],
)
def test_t2_fix3_pre_worker_and_restore_never_use_30s_timeout_near_or_past_deadline(
    tmp_path: Path, monkeypatch, seconds_left: float, limit: float
) -> None:
    import sqlite3

    from ai_news_agent.scheduling import runner as runner_module
    from ai_news_agent.scheduling.runner import run_scheduled_check

    _set_llm_env(monkeypatch)
    db_path = _db_with_schema(tmp_path)
    _seed_due_schedule(db_path)
    day = date(2026, 12, 26)
    lockers = []
    locked_at = []
    timeouts_under_lock: list[float | None] = []
    real_connect = sqlite3.connect
    real_preflight = runner_module._llm_unavailable_reason

    def spying_connect(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
        if lockers:
            timeouts_under_lock.append(kwargs.get("timeout"))
        return real_connect(*args, **kwargs)

    def locking_preflight(path: Path) -> str | None:
        result = real_preflight(path)
        lockers.append(_lock_exclusively(path))
        locked_at.append(_monotonic())
        return result

    monkeypatch.setattr(runner_module, "_llm_unavailable_reason", locking_preflight)
    monkeypatch.setattr(sqlite3, "connect", spying_connect)
    try:
        outcome = run_scheduled_check(
            db_path,
            now=datetime(2026, 12, 26, 8, 5, tzinfo=UTC),
            invocation_started=_monotonic() - (1800.0 - seconds_left),
            timeout_seconds=1800.0,
            composition=github_digest_composition,
        )
        elapsed = _monotonic() - locked_at[0]
    finally:
        for locker in lockers:
            locker.rollback()
            locker.close()

    assert timeouts_under_lock
    assert all(t is not None and t <= 0.25 for t in timeouts_under_lock)
    assert elapsed < limit
    assert outcome.status == "failed"
    assert outcome.reason == "timeout"
    assert outcome.scheduled_date == day


def test_t2_fix3_restore_unstarted_attempt_is_bounded_by_deadline(
    tmp_path: Path, monkeypatch
) -> None:
    import sqlite3

    from ai_news_agent.scheduling import ScheduledRun, ScheduleStore
    from ai_news_agent.scheduling import runner as runner_module

    db_path = _db_with_schema(tmp_path)
    day = date(2026, 12, 26)
    ScheduleStore(db_path).save_run(
        ScheduledRun(scheduled_date=day, status="generating", generation_attempts=1)
    )
    connects = []
    real_connect = sqlite3.connect

    def counting_connect(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
        connects.append(kwargs.get("timeout"))
        return real_connect(*args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", counting_connect)
    runner_module._restore_unstarted_attempt(
        db_path, day, None, deadline=_monotonic() - 1.0
    )
    assert connects == []

    locker = _lock_exclusively(db_path)
    try:
        started = _monotonic()
        runner_module._restore_unstarted_attempt(
            db_path, day, None, deadline=started + 0.3
        )
        elapsed = _monotonic() - started
    finally:
        locker.rollback()
        locker.close()
    assert elapsed < 1.0


@pytest.mark.parametrize("window", ["pre_worker", "admission"])
def test_t2_fix3_brief_write_contention_succeeds_during_pre_worker_and_admission(
    tmp_path: Path, monkeypatch, window: str
) -> None:
    import threading
    import time as _time

    from ai_news_agent.scheduling import ScheduleStore
    from ai_news_agent.scheduling import runner as runner_module
    from ai_news_agent.scheduling.runner import run_scheduled_check

    _set_llm_env(monkeypatch)
    db_path = _db_with_schema(tmp_path)
    _seed_due_schedule(db_path)
    day = date(2026, 12, 26)
    threads: list[threading.Thread] = []

    def hold_briefly() -> None:
        locker = _lock_exclusively(db_path)

        def release() -> None:
            # Windows stretches a nominal 0.25s SQLite busy wait to ~0.65s.
            _time.sleep(1.5)
            locker.rollback()
            locker.close()

        thread = threading.Thread(target=release)
        thread.start()
        threads.append(thread)

    name = "_llm_unavailable_reason" if window == "pre_worker" else "_spawn_worker"
    real = getattr(runner_module, name)

    def contended(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
        result = real(*args, **kwargs)
        hold_briefly()
        return result

    monkeypatch.setattr(runner_module, name, contended)
    try:
        outcome = run_scheduled_check(
            db_path,
            now=datetime(2026, 12, 26, 8, 5, tzinfo=UTC),
            invocation_started=_monotonic(),
            composition=github_digest_composition,
        )
    finally:
        for thread in threads:
            thread.join()

    assert threads
    assert outcome.status == "generated"
    row = ScheduleStore(db_path).get_run(day)
    assert row is not None
    assert row.status == "generated"


# --- T2 review fix 5: a closed non-generated row must not suppress later work ---


def disabling_failing_composition(db_path, request):  # noqa: ANN001, ARG001
    """Disable the schedule while the worker runs, then fail without a digest."""
    from ai_news_agent.scheduling import ScheduleStore

    ScheduleStore(db_path).save_schedule(
        DigestSchedule(enabled=False, time_of_day=time(8, 0), timezone="UTC"),
        at=datetime(2026, 12, 26, 8, 5, tzinfo=UTC),
    )
    raise RuntimeError("generation blew up")


def disabling_digest_composition(db_path, request):  # noqa: ANN001
    """Disable the schedule while the worker runs, then persist a usable digest."""
    from ai_news_agent.scheduling import ScheduleStore

    ScheduleStore(db_path).save_schedule(
        DigestSchedule(enabled=False, time_of_day=time(8, 0), timezone="UTC"),
        at=datetime(2026, 12, 26, 8, 5, tzinfo=UTC),
    )
    return github_digest_composition(db_path, request)


def _assert_generates_and_delivers_at(
    db_path: Path, at: datetime, *, attempts: int
) -> None:
    from ai_news_agent.scheduling import ScheduleStore
    from ai_news_agent.scheduling.preview import dry_run
    from ai_news_agent.scheduling.runner import run_scheduled_check
    from ai_news_agent.scheduling.timing import next_due

    store = ScheduleStore(db_path)
    day = date(2026, 12, 26)
    before = at - timedelta(minutes=30)
    assert next_due(store.get_schedule(), store.list_runs(), before) == (
        at - timedelta(minutes=1)
    )
    assert dry_run(db_path, now=at).due is True

    registry, channels = _delivery_registry()
    outcome = run_scheduled_check(
        db_path,
        now=at,
        now_fn=lambda: at,
        invocation_started=_monotonic(),
        composition=github_digest_composition,
        registry=registry,
    )

    assert outcome.status == "generated"
    row = store.get_run(day)
    assert row is not None
    assert (row.status, row.generation_attempts) == ("generated", attempts)
    assert row.delivery_closed_at is None
    assert len(channels["email"].sent) == 1


@pytest.mark.parametrize("new_time", ["10:00", "08:00"], ids=["future", "past"])
def test_t2_fix5_disable_before_admission_then_reenable_for_future_time_generates_and_delivers(
    tmp_path: Path, monkeypatch, new_time: str
) -> None:
    from ai_news_agent.scheduling import ScheduleStore
    from ai_news_agent.scheduling import runner as runner_module
    from ai_news_agent.scheduling.runner import run_scheduled_check
    from ai_news_agent.scheduling.timing import next_due

    _set_llm_env(monkeypatch)
    db_path = _db_with_schema(tmp_path)
    day = date(2026, 12, 26)
    now = datetime(2026, 12, 26, 8, 5, tzinfo=UTC)
    _seed_due_schedule(db_path, active_from=datetime(2026, 12, 26, 7, 0, tzinfo=UTC))
    _seed_delivery_channel(db_path, "email")
    store = ScheduleStore(db_path)
    real_spawn = runner_module._spawn_worker

    def racing_spawn(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
        res = real_spawn(*args, **kwargs)
        ScheduleStore(db_path).save_schedule(
            DigestSchedule(enabled=False, time_of_day=time(8, 0), timezone="UTC"),
            at=now,
        )
        return res

    monkeypatch.setattr(runner_module, "_spawn_worker", racing_spawn)
    assert (
        run_scheduled_check(
            db_path,
            now=now,
            invocation_started=_monotonic(),
            composition=github_digest_composition,
        ).status
        == "not_due"
    )
    monkeypatch.setattr(runner_module, "_spawn_worker", real_spawn)
    assert store.get_run(day) is None

    _edit_schedule_time(db_path, at=now, new_time=new_time)

    if new_time == "08:00":
        assert next_due(store.get_schedule(), store.list_runs(), now) == datetime(
            2026, 12, 27, 8, 0, tzinfo=UTC
        )
        return
    _assert_generates_and_delivers_at(
        db_path, datetime(2026, 12, 26, 10, 1, tzinfo=UTC), attempts=1
    )


@pytest.mark.parametrize("persisted_digest", [False, True])
def test_t2_fix5_disable_during_failed_worker_then_reenable_for_future_time_generates_and_delivers(
    tmp_path: Path, monkeypatch, persisted_digest: bool
) -> None:
    from ai_news_agent.scheduling import ScheduleStore
    from ai_news_agent.scheduling.runner import run_scheduled_check

    _set_llm_env(monkeypatch)
    db_path = _db_with_schema(tmp_path)
    day = date(2026, 12, 26)
    now = datetime(2026, 12, 26, 8, 5, tzinfo=UTC)
    _seed_due_schedule(db_path, active_from=datetime(2026, 12, 26, 7, 0, tzinfo=UTC))
    _seed_delivery_channel(db_path, "email")
    store = ScheduleStore(db_path)

    first = run_scheduled_check(
        db_path,
        now=now,
        invocation_started=_monotonic(),
        composition=(
            disabling_digest_composition
            if persisted_digest
            else disabling_failing_composition
        ),
    )
    assert first.status == ("generated" if persisted_digest else "failed")
    _edit_schedule_time(
        db_path, at=datetime(2026, 12, 26, 9, 0, tzinfo=UTC), new_time="18:00"
    )

    if not persisted_digest:
        _assert_generates_and_delivers_at(
            db_path, datetime(2026, 12, 26, 18, 1, tzinfo=UTC), attempts=2
        )
        return
    row = store.get_run(day)
    assert row is not None
    assert row.delivery_closed_at == now
    registry, channels = _delivery_registry()
    later = datetime(2026, 12, 26, 18, 1, tzinfo=UTC)
    run_scheduled_check(
        db_path,
        now=later,
        now_fn=lambda: later,
        invocation_started=_monotonic(),
        composition=github_digest_composition,
        registry=registry,
    )
    assert channels["email"].sent == []
    assert store.get_run(day).delivery_closed_at == now


# --- T2 round 2: reconciliation stays within the invocation deadline ---


@pytest.mark.parametrize("has_digest", [False, True])
@pytest.mark.parametrize("expired", [False, True])
def test_t2_r2_reconcile_generating_rows_respects_invocation_deadline(
    tmp_path: Path, monkeypatch, has_digest: bool, expired: bool
) -> None:
    import sqlite3
    import time as _time

    from ai_news_agent.scheduling import ScheduledRun, ScheduleStore
    from ai_news_agent.scheduling.runner import run_scheduled_check

    _set_llm_env(monkeypatch)
    db_path = _db_with_schema(tmp_path)
    _seed_due_schedule(db_path)
    day = date(2026, 12, 26)
    store = ScheduleStore(db_path)
    if has_digest:
        _persist_committed_bundle(db_path, day=day)
    store.save_run(
        ScheduledRun(
            scheduled_date=day,
            status="generating",
            generation_attempts=1,
            scheduled_for=datetime(2026, 12, 26, 8, 0, tzinfo=UTC),
        )
    )

    # A reserved lock lets reconciliation read but not write.
    locker = sqlite3.connect(db_path)
    locker.execute("BEGIN IMMEDIATE")
    real_connect = sqlite3.connect
    requested: list[float] = []

    def spy_connect(*args, **kwargs):  # noqa: ANN002, ANN003
        if "timeout" in kwargs:
            requested.append(kwargs["timeout"])
        return real_connect(*args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", spy_connect)
    timeout_seconds = 1.0
    started = _time.monotonic()
    try:
        outcome = run_scheduled_check(
            db_path,
            now=datetime(2026, 12, 26, 8, 30, tzinfo=UTC),
            invocation_started=started - (5.0 if expired else 0.0),
            timeout_seconds=timeout_seconds,
            composition=github_digest_composition,
        )
        elapsed = _time.monotonic() - started
    finally:
        monkeypatch.setattr(sqlite3, "connect", real_connect)
        locker.rollback()
        locker.close()

    assert requested
    assert max(requested) <= (0.25 if expired else timeout_seconds)
    assert elapsed < 3.0
    assert outcome.status == "failed"
    assert outcome.reason == "timeout"
    assert _read_counter(db_path, "collect") == 0
    row = store.get_run(day)
    assert row is not None
    assert row.status == "generating"
