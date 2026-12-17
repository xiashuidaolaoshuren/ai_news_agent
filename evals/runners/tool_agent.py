"""Suite C runner: Bounded tool-calling follow-up agent via InterfaceToolRouter."""

from __future__ import annotations

import asyncio
import json
import tempfile
import time
from pathlib import Path
from typing import Any

from langchain_core.messages import AIMessage, ToolMessage

from ai_news_agent.models import (
    ConnectorWarning,
    Digest,
    DigestEntry,
    NewsItem,
    RankedItem,
    utcnow,
)
from ai_news_agent.repositories.session_store import SessionStore
from ai_news_agent.services.session_service import SessionService
from ai_news_agent.storage import DigestStore
from ai_news_agent.tools.interface_router import InterfaceToolRouter

from evals.models import CaseResult, ToolAgentCase
from evals.runners.digest import StubSourceConnector
from evals.scorers.judge import score_tool_agent_with_judge
from evals.scorers.tool_agent_deterministic import score_tool_agent_deterministic
from evals.telemetry import InstrumentedToolCallModel, ToolTraceRecorder, UsageRecorder


class FakeToolCallModel:
    """Offline deterministic stub for ``ToolCallModel`` in ``--fake`` mode."""

    def __init__(self, trace: ToolTraceRecorder | None = None) -> None:
        self._trace = trace
        self.call_count = 0

    def bind_tools(self, tools: Any) -> FakeToolCallModel:
        del tools
        return self

    async def ainvoke(self, messages: Any) -> AIMessage:
        self.call_count += 1
        if self._trace is not None:
            self._trace.record_messages_observations(messages)
        has_tool_msg = any(isinstance(m, ToolMessage) for m in messages)
        if not has_tool_msg:
            user_text = str(getattr(messages[0], "content", "") or "")
            low = user_text.lower()
            if "hugging face" in low:
                tc = {
                    "name": "search_huggingface_trending_models",
                    "args": {"discovery_mode": "global", "max_results": 5},
                    "id": "fake_call_1",
                }
            elif "openrouter" in low:
                tc = {
                    "name": "search_openrouter_models",
                    "args": {"free_only": "free" in low, "max_results": 5},
                    "id": "fake_call_1",
                }
            elif "zhihu" in low:
                tc = {
                    "name": "search_zhihu_practitioner_insights",
                    "args": {"topics": ["RAG"], "max_results": 5},
                    "id": "fake_call_1",
                }
            elif "juya" in low:
                tc = {
                    "name": "search_juya_ai_news",
                    "args": {"query": "agent SDK", "max_results": 5},
                    "id": "fake_call_1",
                }
            elif "bilibili" in low:
                tc = {
                    "name": "search_bilibili_ai_news",
                    "args": {"query": "RAG tutorial", "max_results": 5},
                    "id": "fake_call_1",
                }
            elif "github" in low:
                query = "nonexistent-quantum-unicorn-999" if "nonexistent" in low else "langgraph agent"
                tc = {
                    "name": "search_github_ai_news",
                    "args": {"query": query, "max_results": 5},
                    "id": "fake_call_1",
                }
            elif "ranked" in low or "排在最前面" in user_text:
                tc = {
                    "name": "get_ranking_explanation",
                    "args": {"rank": 1},
                    "id": "fake_call_1",
                }
            elif "warnings" in low or "source metadata" in low:
                tc = {
                    "name": "get_source_trace",
                    "args": {"rank": 1},
                    "id": "fake_call_1",
                }
            elif "second saved entry" in low:
                tc = {
                    "name": "get_digest_item",
                    "args": {"rank": 2},
                    "id": "fake_call_1",
                }
            else:
                tc = {
                    "name": "load_latest_digest",
                    "args": {},
                    "id": "fake_call_1",
                }
            if self._trace is not None:
                self._trace.record_tool_call(tc)
            return AIMessage(content="", tool_calls=[tc])

        last_obs = next(
            (m.content for m in reversed(messages) if isinstance(m, ToolMessage)),
            "{}",
        )
        reply = f"Based on the retrieved tool observation: {str(last_obs)[:400]}"
        if self._trace is not None:
            self._trace.final_content = reply
        return AIMessage(content=reply)


async def _run_tool_agent_case_async(
    case: ToolAgentCase,
    *,
    tool_model: Any,
    recorder: UsageRecorder | None,
    judge_client: Any | None,
    judge_model: str | None,
    db_dir: Path,
    repeat_index: int,
) -> CaseResult:
    if recorder is not None:
        recorder.drain()

    db_path = db_dir / f"{case.id}_r{repeat_index}.sqlite"
    store = DigestStore(db_path)
    store.init_schema()
    session_store = SessionStore(db_path)
    session_service = SessionService(session_store)
    session = session_service.create_session()

    entries = [DigestEntry.model_validate(e) for e in case.seed_entries]
    news_items = [NewsItem.model_validate(n) for n in case.seed_news_items]
    warnings = [ConnectorWarning.model_validate(w) for w in case.seed_warnings]

    if entries or news_items:
        run_id = store.save_run(
            requested_at=None,
            timeframe="today",
            topics=[],
            connector_names=list({e.source_kind.value for e in entries}) or ["juya"],
            session_id=session.id,
        )
        if warnings:
            store.save_connector_warnings(run_id, warnings)
        for ni in news_items:
            store.upsert_news_item(run_id, ni)
        if news_items:
            ranked = [
                RankedItem(
                    item=ni,
                    score_total=round(10.0 - idx, 2),
                    score_breakdown={"freshness": 2.0, "relevance": 1.5},
                    selected=True,
                    selection_reason=f"rank #{idx + 1} of {len(news_items)}",
                )
                for idx, ni in enumerate(news_items)
            ]
            store.save_ranked_items(run_id, ranked)
        if entries:
            store.save_digest(
                run_id,
                Digest(generated_at=utcnow(), entries=entries, topics=[], timeframe="today"),
            )
            seeded = session_service.begin_request(
                session.id,
                content="Seeded digest fixture",
            )
            session_service.complete_request(
                session.id,
                seeded.id,
                status="succeeded",
                content="Seeded digest ready.",
                run_id=run_id,
            )

    def _factory_for(name: str):
        items = [NewsItem.model_validate(i) for i in case.connector_items.get(name, [])]
        return lambda: StubSourceConnector(name, items)

    trace = ToolTraceRecorder()
    if isinstance(tool_model, FakeToolCallModel):
        wrapped_model: Any = FakeToolCallModel(trace=trace)
        is_fake = True
    else:
        assert recorder is not None
        model_name = getattr(tool_model, "model_name", None) or getattr(
            tool_model, "model", "unknown"
        )
        wrapped_model = InstrumentedToolCallModel(
            tool_model,
            recorder,
            trace,
            model_name=str(model_name),
        )
        is_fake = False

    router = InterfaceToolRouter(
        store=store,
        tool_model=wrapped_model,
        github_factory=_factory_for("github"),
        bilibili_factory=_factory_for("bilibili"),
        juya_factory=_factory_for("juya"),
        huggingface_factory=_factory_for("huggingface"),
        zhihu_factory=_factory_for("zhihu"),
        openrouter_factory=_factory_for("openrouter"),
        interface_name="eval",
    )

    started = time.perf_counter()
    result = await router.run_session_followup(
        session_id=session.id,
        message=case.message,
    )
    latency_ms = round((time.perf_counter() - started) * 1000, 2)
    agent_usage = recorder.drain() if recorder is not None else []
    llm_call_count = wrapped_model.call_count if is_fake else len(agent_usage)

    checks, notes = score_tool_agent_deterministic(
        case,
        result,
        trace=trace,
        llm_call_count=llm_call_count,
    )

    judge_usage = []
    if (
        judge_client is not None
        and judge_model
        and case.expected.judge_answer
        and not case.expected.expect_terminal_short_circuit
    ):
        verdict, judge_usage = score_tool_agent_with_judge(
            case,
            reply=result.text,
            observations=trace.observations,
            judge_client=judge_client,
            judge_model=judge_model,
        )
        checks.update(verdict.checks)
        if verdict.reason:
            notes.append(f"judge: {verdict.reason}")
        if verdict.error:
            notes.append(verdict.error)

    passed = all(checks.values())
    return CaseResult(
        case_id=case.id,
        suite="tool_agent",
        repeat_index=repeat_index,
        passed=passed,
        checks=checks,
        latency_ms=latency_ms,
        agent_usage=agent_usage,
        judge_usage=judge_usage,
        raw_output={
            "kind": result.kind.value,
            "fallback_reason": result.fallback_reason,
            "tool_calls": [tc.get("name") for tc in trace.tool_calls],
            "reply": result.text[:500],
        },
        notes=notes,
    )


def run_tool_agent_case(
    case: ToolAgentCase,
    *,
    tool_model: Any,
    recorder: UsageRecorder | None = None,
    judge_client: Any | None = None,
    judge_model: str | None = None,
    db_dir: Path | None = None,
    repeat_index: int = 0,
) -> CaseResult:
    """Synchronous wrapper to run one Suite C tool-agent case."""
    if db_dir is None:
        with tempfile.TemporaryDirectory(prefix="eval_tool_") as tmp:
            return asyncio.run(
                _run_tool_agent_case_async(
                    case,
                    tool_model=tool_model,
                    recorder=recorder,
                    judge_client=judge_client,
                    judge_model=judge_model,
                    db_dir=Path(tmp),
                    repeat_index=repeat_index,
                )
            )
    return asyncio.run(
        _run_tool_agent_case_async(
            case,
            tool_model=tool_model,
            recorder=recorder,
            judge_client=judge_client,
            judge_model=judge_model,
            db_dir=db_dir,
            repeat_index=repeat_index,
        )
    )
