"""Tier 2 live end-to-end smoke suite (also runnable offline via ``fake=True``)."""

from __future__ import annotations

import asyncio
import os
import tempfile
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from ai_news_agent.connectors.base import ConnectorRequest, ConnectorResult
from ai_news_agent.graph.workflow import run_digest_instrumented, run_digest_streaming
from ai_news_agent.models import SourceKind
from ai_news_agent.repositories.session_store import SessionStore
from ai_news_agent.request import DigestRequest
from ai_news_agent.services.chat import (
    ChatService,
    DeltaEvent,
    DigestEvent,
    DoneEvent,
    StartedEvent,
)
from ai_news_agent.services.session_service import SessionService
from ai_news_agent.sources import build_connectors, resolve_connector_names
from ai_news_agent.storage import DigestStore
from ai_news_agent.telemetry import DigestStageTimer, new_correlation_id

from evals.models import CaseResult
from evals.runners.ask_about_this import FakeAskModel
from evals.runners.digest import FakeDigestEvalModel
from evals.telemetry import UsageRecorder

DEFAULT_LIVE_SCENARIOS: tuple[str, ...] = (
    "juya_issue",
    "juya_stories",
    "mixed_digest",
    "degraded_partial",
    "empty_filter",
    "chat_sse_followup",
)
_OPTIONAL_SCENARIOS: tuple[str, ...] = ("zhihu_optional", "bilibili_optional")
_CANONICAL_SECTION_ORDER: tuple[str, ...] = (
    "juya",
    "huggingface",
    "openrouter",
    "github",
    "zhihu",
    "bilibili",
)


class _FailingSmokeConnector:
    """Connector that always raises, to exercise degraded-source handling."""

    def __init__(self, name: str) -> None:
        self._name = name

    def name(self) -> str:
        return self._name

    async def collect(self, request: ConnectorRequest) -> ConnectorResult:
        del request
        raise RuntimeError("simulated connector timeout")


class _EmptySmokeConnector:
    """Connector returning no items, used for offline ``empty_filter`` checks."""

    def __init__(self, name: str) -> None:
        self._name = name

    def name(self) -> str:
        return self._name

    async def collect(self, request: ConnectorRequest) -> ConnectorResult:
        del request
        return ConnectorResult(items=[], warnings=[], raw_count=0)


def _new_store(db_path: Path) -> DigestStore:
    store = DigestStore(db_path)
    store.init_schema()
    return store


def _reset_calls(model: Any) -> None:
    if hasattr(model, "call_count"):
        model.call_count = 0


def _llm_calls(model: Any, agent_usage: list[Any]) -> int:
    if hasattr(model, "call_count"):
        return int(model.call_count)
    return len(agent_usage)


def _optional_sources_available() -> list[str]:
    available: list[str] = []
    if os.environ.get("ZHIHU_ACCESS_SECRET", "").strip():
        available.append("zhihu_optional")
    if os.environ.get("BILIBILI_SESSDATA", "").strip():
        available.append("bilibili_optional")
    return available


def _resolve_scenarios(
    scenarios: Sequence[str] | None,
    *,
    include_optional_sources: bool,
) -> list[str]:
    available_optional = _optional_sources_available()
    if scenarios is not None:
        selected = [str(name).strip() for name in scenarios if str(name).strip()]
        allowed = set(DEFAULT_LIVE_SCENARIOS) | set(available_optional)
        unknown = [name for name in selected if name not in allowed]
        if unknown:
            raise ValueError(f"Unknown or unavailable live scenarios: {unknown!r}")
        return selected
    selected = list(DEFAULT_LIVE_SCENARIOS)
    if include_optional_sources:
        for name in _OPTIONAL_SCENARIOS:
            if name in available_optional:
                selected.append(name)
    return selected


async def _digest_scenario(
    *,
    scenario: str,
    req: DigestRequest,
    connectors: list[Any],
    model: Any,
    recorder: UsageRecorder | None,
    db_path: Path,
    check_builder: Any,
    extra_raw: dict[str, Any] | None = None,
) -> CaseResult:
    if recorder is not None:
        recorder.drain()
    _reset_calls(model)
    store = _new_store(db_path)
    timer = DigestStageTimer(new_correlation_id())
    started = time.perf_counter()
    with timer:
        result = await run_digest_instrumented(
            req,
            connectors=connectors,
            model=model,
            store=store,
            on_stage=timer.mark,
        )
    latency_ms = round((time.perf_counter() - started) * 1000, 2)
    agent_usage = recorder.drain() if recorder is not None else []
    llm_calls = _llm_calls(model, agent_usage)
    entries = list(result.digest.entries) if result.digest is not None else []
    checks, notes = check_builder(
        result=result,
        entries=entries,
        llm_calls=llm_calls,
        stages=dict(timer.stages),
    )
    raw_output: dict[str, Any] = {
        "scenario": scenario,
        "entry_count": len(entries),
        "sources": [entry.source_kind.value for entry in entries],
        "error_count": len(result.errors),
        "errors": [error.message for error in result.errors],
        "llm_calls": llm_calls,
    }
    if extra_raw:
        raw_output.update(extra_raw)
    return CaseResult(
        case_id=scenario,
        suite="live_smoke",
        passed=all(checks.values()),
        checks=checks,
        latency_ms=latency_ms,
        stage_timings=dict(timer.stages),
        agent_usage=agent_usage,
        raw_output=raw_output,
        notes=notes,
    )


async def _scenario_juya_issue(
    *, fake: bool, model: Any, recorder: UsageRecorder | None, db_path: Path
) -> CaseResult:
    req = DigestRequest(connector_names=["juya"], items_per_source=2)
    connectors = build_connectors(fake=fake, names=["juya"])

    def checks(*, result: Any, entries: list[Any], llm_calls: int, stages: dict[str, float]):
        del llm_calls
        out = {
            "workflow_ok": result.digest is not None and len(result.errors) == 0,
            "entries_present": len(entries) >= 1,
            "stage_timings_present": bool(stages),
        }
        notes = [] if all(out.values()) else ["juya issue scenario checks failed"]
        return out, notes

    return await _digest_scenario(
        scenario="juya_issue",
        req=req,
        connectors=connectors,
        model=model,
        recorder=recorder,
        db_path=db_path,
        check_builder=checks,
    )


async def _scenario_juya_stories(
    *, fake: bool, model: Any, recorder: UsageRecorder | None, db_path: Path
) -> CaseResult:
    req = DigestRequest(
        connector_names=["juya"], juya_item_mode="stories", items_per_source=3
    )
    connectors = build_connectors(fake=fake, names=["juya"])

    def checks(*, result: Any, entries: list[Any], llm_calls: int, stages: dict[str, float]):
        del llm_calls, stages
        out = {
            "workflow_ok": result.digest is not None and len(result.errors) == 0,
            "entries_present": len(entries) >= 1,
            "stories_present": bool(entries)
            and all(entry.source_kind is SourceKind.JUYA for entry in entries),
        }
        notes = [] if all(out.values()) else ["juya stories scenario checks failed"]
        return out, notes

    return await _digest_scenario(
        scenario="juya_stories",
        req=req,
        connectors=connectors,
        model=model,
        recorder=recorder,
        db_path=db_path,
        check_builder=checks,
    )


async def _scenario_mixed_digest(
    *, fake: bool, model: Any, recorder: UsageRecorder | None, db_path: Path
) -> CaseResult:
    names = ["juya", "huggingface", "openrouter", "github"]
    req = DigestRequest(
        connector_names=names,
        primary_source="juya",
        items_per_source=2,
    )
    connectors = build_connectors(fake=fake, names=names)

    def checks(*, result: Any, entries: list[Any], llm_calls: int, stages: dict[str, float]):
        del stages
        seen_order: list[str] = []
        for entry in entries:
            kind = entry.source_kind.value
            if kind not in seen_order:
                seen_order.append(kind)
        expected_order = ["juya"] + [
            kind
            for kind in _CANONICAL_SECTION_ORDER
            if kind != "juya" and kind in seen_order
        ]
        hf_entries = [
            entry for entry in entries if entry.source_kind is SourceKind.HUGGINGFACE
        ]
        hf_table_ok = True
        if hf_entries:
            hf_table_ok = "Model" in result.markdown and "|" in result.markdown
        non_hf_count = len(entries) - len(hf_entries)
        out = {
            "workflow_ok": result.digest is not None and len(result.errors) == 0,
            "entries_present": len(entries) >= 1,
            "multi_source_ok": len(seen_order) >= 2,
            "section_order_ok": seen_order == expected_order,
            "hf_table_ok": hf_table_ok,
            "hf_llm_bypass": llm_calls == non_hf_count,
        }
        notes: list[str] = []
        if not out["section_order_ok"]:
            notes.append(f"section order {seen_order!r} != {expected_order!r}")
        if not out["hf_llm_bypass"]:
            notes.append(
                f"llm_calls={llm_calls} != non_hf_entries={non_hf_count}"
            )
        return out, notes

    return await _digest_scenario(
        scenario="mixed_digest",
        req=req,
        connectors=connectors,
        model=model,
        recorder=recorder,
        db_path=db_path,
        check_builder=checks,
    )


async def _scenario_degraded_partial(
    *, fake: bool, model: Any, recorder: UsageRecorder | None, db_path: Path
) -> CaseResult:
    healthy = build_connectors(fake=fake, names=["juya"])[0]
    connectors = [healthy, _FailingSmokeConnector("github")]
    req = DigestRequest(connector_names=["juya", "github"], items_per_source=2)

    def checks(*, result: Any, entries: list[Any], llm_calls: int, stages: dict[str, float]):
        del llm_calls, stages
        healthy_entries = [
            entry for entry in entries if entry.source_kind is SourceKind.JUYA
        ]
        error_recorded = any(
            error.stage == "collect" and "github" in error.message
            for error in result.errors
        )
        out = {
            "workflow_ok": result.digest is not None,
            "healthy_entries_present": len(healthy_entries) >= 1,
            "error_recorded": error_recorded,
        }
        notes = [] if all(out.values()) else ["degraded partial scenario checks failed"]
        return out, notes

    return await _digest_scenario(
        scenario="degraded_partial",
        req=req,
        connectors=connectors,
        model=model,
        recorder=recorder,
        db_path=db_path,
        check_builder=checks,
    )


async def _scenario_empty_filter(
    *, fake: bool, model: Any, recorder: UsageRecorder | None, db_path: Path
) -> CaseResult:
    connectors = (
        [_EmptySmokeConnector("openrouter")]
        if fake
        else build_connectors(fake=False, names=["openrouter"])
    )
    req = DigestRequest(
        connector_names=["openrouter"],
        topics=["zzz_impossible_eval_topic_99999"],
        topics_are_filters=True,
        items_per_source=2,
    )

    def checks(*, result: Any, entries: list[Any], llm_calls: int, stages: dict[str, float]):
        del stages
        out = {
            "workflow_ok": result.digest is not None,
            "no_entries": len(entries) == 0,
            "no_errors": len(result.errors) == 0,
            "no_llm_calls": llm_calls == 0,
        }
        notes: list[str] = []
        if not out["no_errors"]:
            notes.append(f"errors: {[error.message for error in result.errors]!r}")
        if not out["no_llm_calls"]:
            notes.append(f"expected 0 LLM calls, got {llm_calls}")
        return out, notes

    return await _digest_scenario(
        scenario="empty_filter",
        req=req,
        connectors=connectors,
        model=model,
        recorder=recorder,
        db_path=db_path,
        check_builder=checks,
    )


async def _scenario_chat_sse_followup(
    *,
    fake: bool,
    model: Any,
    chat_model: Any,
    recorder: UsageRecorder | None,
    db_path: Path,
) -> CaseResult:
    if recorder is not None:
        recorder.drain()
    _reset_calls(model)
    store = _new_store(db_path)
    session_store = SessionStore(db_path)
    session_service = SessionService(session_store)
    session = session_service.create_session()

    workflow_calls = 0
    streaming_calls = 0

    async def streaming_runner(
        req: DigestRequest,
        *,
        session_id: str | None = None,
        request_id: str | None = None,
    ):
        nonlocal streaming_calls
        streaming_calls += 1
        names = resolve_connector_names(req.connector_names)
        connectors = build_connectors(fake=fake, names=names)
        async for event in run_digest_streaming(
            req,
            connectors=connectors,
            model=model,
            store=store,
            session_id=session_id,
            request_id=request_id,
        ):
            yield event

    async def fallback_runner(
        req: DigestRequest,
        *,
        session_id: str | None = None,
        request_id: str | None = None,
    ):
        nonlocal workflow_calls
        workflow_calls += 1
        raise AssertionError("non-streaming workflow runner must not be used")

    service = ChatService(
        store=store,
        workflow_runner=fallback_runner,
        streaming_workflow_runner=streaming_runner,
        chat_model=chat_model,
        session_service=session_service,
    )

    started = time.perf_counter()
    ttfd_ms: float | None = None
    events1: list[Any] = []
    async for event in service.stream_events(
        "Give me today's AI digest",
        session_id=session.id,
        chunk_delay_s=0.0,
    ):
        if isinstance(event, DeltaEvent) and ttfd_ms is None:
            ttfd_ms = round((time.perf_counter() - started) * 1000, 2)
        events1.append(event)

    started = time.perf_counter()
    events2: list[Any] = []
    async for event in service.stream_events(
        "show sources",
        session_id=session.id,
        chunk_delay_s=0.0,
    ):
        events2.append(event)
    sources_reply = "".join(
        event.text for event in events2 if isinstance(event, DeltaEvent)
    )

    digest_event = next(
        (event for event in events1 if isinstance(event, DigestEvent)), None
    )
    done1 = next((event for event in events1 if isinstance(event, DoneEvent)), None)
    digest_id = (
        store.get_digest_id_for_run(digest_event.run_id)
        if digest_event is not None
        else None
    )

    calls_before_ask = streaming_calls + workflow_calls
    started = time.perf_counter()
    events3: list[Any] = []
    if digest_id is not None:
        async for event in service.stream_events(
            "What is this entry about?",
            session_id=session.id,
            followup_target={"digest_id": digest_id, "display_rank": 1},
            followup_action="ask",
            chunk_delay_s=0.0,
        ):
            events3.append(event)
    ask_reply = "".join(
        event.text for event in events3 if isinstance(event, DeltaEvent)
    )
    done3 = next((event for event in events3 if isinstance(event, DoneEvent)), None)
    calls_during_ask = (streaming_calls + workflow_calls) - calls_before_ask
    latency_ms = round((time.perf_counter() - started) * 1000, 2)
    agent_usage = recorder.drain() if recorder is not None else []

    types1 = [type(event) for event in events1]
    sse_order_ok = False
    if events1 and isinstance(events1[0], StartedEvent) and isinstance(events1[-1], DoneEvent):
        try:
            first_delta = types1.index(DeltaEvent)
            digest_idx = types1.index(DigestEvent)
            sse_order_ok = first_delta < digest_idx < len(types1) - 1
        except ValueError:
            sse_order_ok = False

    checks = {
        "sse_order_ok": sse_order_ok,
        "digest_turn_ok": (
            digest_event is not None
            and done1 is not None
            and done1.path == "digest"
            and digest_id is not None
        ),
        "ttfd_recorded": ttfd_ms is not None,
        "sources_followup_ok": (
            "Sources from the latest digest" in sources_reply
            and any(isinstance(event, DoneEvent) for event in events2)
        ),
        "ask_turn_ok": (
            done3 is not None
            and done3.path == "followup"
            and bool(ask_reply.strip())
            and not any(type(event).__name__ == "ErrorEvent" for event in events3)
        ),
        "zero_retrieval_on_ask": calls_during_ask == 0,
    }
    notes: list[str] = []
    if not checks["ask_turn_ok"]:
        notes.append(f"ask reply={ask_reply[:120]!r}")
    if not checks["sources_followup_ok"]:
        notes.append(f"show sources reply={sources_reply[:120]!r}")
    return CaseResult(
        case_id="chat_sse_followup",
        suite="live_smoke",
        passed=all(checks.values()),
        checks=checks,
        latency_ms=latency_ms,
        ttfd_ms=ttfd_ms,
        agent_usage=agent_usage,
        raw_output={
            "scenario": "chat_sse_followup",
            "digest_id": digest_id,
            "event_count": len(events1),
            "sources_reply": sources_reply[:300],
            "ask_reply": ask_reply[:300],
            "workflow_calls_during_ask": calls_during_ask,
        },
        notes=notes,
    )


async def _scenario_optional_source(
    *,
    scenario: str,
    source_name: str,
    fake: bool,
    model: Any,
    recorder: UsageRecorder | None,
    db_path: Path,
) -> CaseResult:
    req = DigestRequest(connector_names=[source_name], items_per_source=2)
    connectors = build_connectors(fake=fake, names=[source_name])

    def checks(*, result: Any, entries: list[Any], llm_calls: int, stages: dict[str, float]):
        del entries, llm_calls, stages
        out = {
            "workflow_ok": result.digest is not None and len(result.errors) == 0,
            "no_errors": len(result.errors) == 0,
        }
        notes = [] if all(out.values()) else [f"{scenario} checks failed"]
        return out, notes

    return await _digest_scenario(
        scenario=scenario,
        req=req,
        connectors=connectors,
        model=model,
        recorder=recorder,
        db_path=db_path,
        check_builder=checks,
    )


async def _run_live_smoke_suite_async(
    *,
    fake: bool,
    model: Any,
    chat_model: Any,
    selected: list[str],
    recorder: UsageRecorder | None,
    db_dir: Path,
) -> list[CaseResult]:
    results: list[CaseResult] = []
    for scenario in selected:
        db_path = db_dir / f"{scenario}.sqlite"
        try:
            if scenario == "juya_issue":
                result = await _scenario_juya_issue(
                    fake=fake, model=model, recorder=recorder, db_path=db_path
                )
            elif scenario == "juya_stories":
                result = await _scenario_juya_stories(
                    fake=fake, model=model, recorder=recorder, db_path=db_path
                )
            elif scenario == "mixed_digest":
                result = await _scenario_mixed_digest(
                    fake=fake, model=model, recorder=recorder, db_path=db_path
                )
            elif scenario == "degraded_partial":
                result = await _scenario_degraded_partial(
                    fake=fake, model=model, recorder=recorder, db_path=db_path
                )
            elif scenario == "empty_filter":
                result = await _scenario_empty_filter(
                    fake=fake, model=model, recorder=recorder, db_path=db_path
                )
            elif scenario == "chat_sse_followup":
                result = await _scenario_chat_sse_followup(
                    fake=fake,
                    model=model,
                    chat_model=chat_model,
                    recorder=recorder,
                    db_path=db_path,
                )
            elif scenario == "zhihu_optional":
                result = await _scenario_optional_source(
                    scenario=scenario,
                    source_name="zhihu",
                    fake=fake,
                    model=model,
                    recorder=recorder,
                    db_path=db_path,
                )
            elif scenario == "bilibili_optional":
                result = await _scenario_optional_source(
                    scenario=scenario,
                    source_name="bilibili",
                    fake=fake,
                    model=model,
                    recorder=recorder,
                    db_path=db_path,
                )
            else:
                raise ValueError(f"Unknown live scenario: {scenario!r}")
        except Exception as exc:  # noqa: BLE001 - a smoke scenario must not crash the suite
            result = CaseResult(
                case_id=scenario,
                suite="live_smoke",
                passed=False,
                checks={"scenario_completed": False},
                latency_ms=0.0,
                raw_output={"scenario": scenario},
                notes=[f"{type(exc).__name__}: {exc}"],
            )
        results.append(result)
    return results


def run_live_smoke_suite(
    *,
    fake: bool,
    model: Any | None = None,
    chat_model: Any | None = None,
    scenarios: Sequence[str] | None = None,
    include_optional_sources: bool = False,
    recorder: UsageRecorder | None = None,
    db_dir: Path | None = None,
) -> list[CaseResult]:
    """Run Tier 2 live smoke scenarios against real services or offline fakes."""
    if model is None:
        if not fake:
            raise ValueError("model is required for live smoke runs")
        model = FakeDigestEvalModel()
    if chat_model is None:
        chat_model = FakeAskModel() if fake else model
    selected = _resolve_scenarios(
        scenarios, include_optional_sources=include_optional_sources
    )
    if db_dir is None:
        with tempfile.TemporaryDirectory(prefix="eval_live_") as tmp:
            return asyncio.run(
                _run_live_smoke_suite_async(
                    fake=fake,
                    model=model,
                    chat_model=chat_model,
                    selected=selected,
                    recorder=recorder,
                    db_dir=Path(tmp),
                )
            )
    return asyncio.run(
        _run_live_smoke_suite_async(
            fake=fake,
            model=model,
            chat_model=chat_model,
            selected=selected,
            recorder=recorder,
            db_dir=db_dir,
        )
    )
