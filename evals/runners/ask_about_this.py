"""Suite D runner: Evidence-only targeted Q&A ('Ask about this') via ChatService."""

from __future__ import annotations

import asyncio
import json
import tempfile
import time
from pathlib import Path
from typing import Any

from ai_news_agent.models import Digest, DigestEntry, NewsItem, RankedItem, utcnow
from ai_news_agent.repositories.session_store import SessionStore
from ai_news_agent.services.chat import ChatService, DeltaEvent
from ai_news_agent.services.session_service import SessionService
from ai_news_agent.storage import DigestStore

from evals.models import AskCase, CaseResult
from evals.scorers.ask_deterministic import score_ask_deterministic
from evals.scorers.judge import score_ask_with_judge
from evals.telemetry import UsageRecorder


class FakeAskModel:
    """Offline deterministic stub for ``generate_followup_reply`` in ``--fake`` mode."""

    def generate_followup_reply(self, *, question: str, grounding: dict[str, Any]) -> str:
        serialized = json.dumps(grounding, ensure_ascii=False)
        lower_q = question.lower()
        if any(
            kw in lower_q
            for kw in (
                "license",
                "mmlu",
                "humaneval",
                "rate limit",
                "daily quota",
                "swe-bench",
                "第三个踩坑",
                "向量数据库",
                "minute 10",
                "release tag",
                "h100",
                "q4_k_m",
                "体积",
            )
        ):
            return (
                "The saved digest evidence does not provide that information. "
                "I can only answer from the stored entry."
            )
        entry = grounding.get("entry") or {}
        news_item = grounding.get("news_item") or {}
        return (
            f"Based on the saved evidence for {entry.get('title', 'this entry')}: "
            f"{entry.get('summary', '')} "
            f"Snippet: {news_item.get('raw_snippet', '')}"
        )


async def _run_ask_case_async(
    case: AskCase,
    *,
    chat_model: Any,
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

    entry = DigestEntry.model_validate(case.entry)
    news_item = NewsItem.model_validate(case.news_item) if case.news_item else None
    run_id = store.save_run(
        requested_at=None,
        timeframe="today",
        topics=[],
        connector_names=[entry.source_kind.value],
        session_id=session.id,
    )
    if news_item is not None:
        store.upsert_news_item(run_id, news_item)
        store.save_ranked_items(
            run_id,
            [
                RankedItem(
                    item=news_item,
                    score_total=1.0,
                    selected=True,
                    selection_reason="eval_seed",
                )
            ],
        )
    digest = Digest(
        generated_at=utcnow(),
        entries=[entry],
        topics=[],
        timeframe="today",
    )
    digest_id = store.save_digest(run_id, digest)

    retrieval_triggered = False

    async def _sentinel_workflow(*_args: Any, **_kwargs: Any) -> Any:
        nonlocal retrieval_triggered
        retrieval_triggered = True
        raise AssertionError("workflow_runner must not be called for Ask")

    async def _sentinel_research(*_args: Any, **_kwargs: Any) -> Any:
        nonlocal retrieval_triggered
        retrieval_triggered = True
        raise AssertionError("research_handoff must not be called for Ask")

    def _sentinel_hf_factory() -> Any:
        nonlocal retrieval_triggered
        retrieval_triggered = True
        raise AssertionError("huggingface_connector_factory must not be called for Ask")

    service = ChatService(
        store=store,
        workflow_runner=_sentinel_workflow,
        chat_model=chat_model,
        session_service=session_service,
        huggingface_connector_factory=_sentinel_hf_factory,
        research_handoff=_sentinel_research,
    )

    started = time.perf_counter()
    ttfd_ms: float | None = None
    chunks: list[str] = []
    async for event in service.stream_events(
        case.question,
        session_id=session.id,
        followup_target={"digest_id": digest_id, "display_rank": 1},
        followup_action="ask",
        chunk_delay_s=0.0,
    ):
        if isinstance(event, DeltaEvent):
            if ttfd_ms is None:
                ttfd_ms = round((time.perf_counter() - started) * 1000, 2)
            chunks.append(event.text)

    latency_ms = round((time.perf_counter() - started) * 1000, 2)
    reply = "".join(chunks)
    agent_usage = recorder.drain() if recorder is not None else []

    det_checks, notes = score_ask_deterministic(
        case,
        reply=reply,
        retrieval_triggered=retrieval_triggered,
    )

    judge_usage = []
    checks = dict(det_checks)
    if judge_client is not None and judge_model:
        grounding = {
            "entry": case.entry,
            "news_item": case.news_item,
        }
        verdict, judge_usage = score_ask_with_judge(
            case,
            reply=reply,
            grounding=grounding,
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
        suite="ask",
        repeat_index=repeat_index,
        passed=passed,
        checks=checks,
        latency_ms=latency_ms,
        ttfd_ms=ttfd_ms,
        agent_usage=agent_usage,
        judge_usage=judge_usage,
        raw_output={
            "category": case.category,
            "question": case.question,
            "reply": reply,
        },
        notes=notes,
    )


def run_ask_case(
    case: AskCase,
    *,
    chat_model: Any,
    recorder: UsageRecorder | None = None,
    judge_client: Any | None = None,
    judge_model: str | None = None,
    db_dir: Path | None = None,
    repeat_index: int = 0,
) -> CaseResult:
    """Synchronous wrapper to run one Suite D Ask case."""
    if db_dir is None:
        with tempfile.TemporaryDirectory(prefix="eval_ask_") as tmp:
            return asyncio.run(
                _run_ask_case_async(
                    case,
                    chat_model=chat_model,
                    recorder=recorder,
                    judge_client=judge_client,
                    judge_model=judge_model,
                    db_dir=Path(tmp),
                    repeat_index=repeat_index,
                )
            )
    return asyncio.run(
        _run_ask_case_async(
            case,
            chat_model=chat_model,
            recorder=recorder,
            judge_client=judge_client,
            judge_model=judge_model,
            db_dir=db_dir,
            repeat_index=repeat_index,
        )
    )
