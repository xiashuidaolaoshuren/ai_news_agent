"""Suite B runner: Digest workflow & domain-rule evaluation."""

from __future__ import annotations

import asyncio
import tempfile
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from ai_news_agent.connectors.base import ConnectorRequest, ConnectorResult
from ai_news_agent.graph.workflow import run_digest_instrumented
from ai_news_agent.models import ConnectorWarning, NewsItem, SourceKind
from ai_news_agent.request import DigestRequest
from ai_news_agent.storage import DigestStore
from ai_news_agent.telemetry import DigestStageTimer, new_correlation_id

from evals.models import CaseResult, DigestCase
from evals.scorers.digest_deterministic import score_digest_deterministic
from evals.scorers.judge import score_digest_with_judge
from evals.telemetry import UsageRecorder


class StubSourceConnector:
    """Frozen-fixture SourceConnector returning pre-recorded NewsItems."""

    def __init__(
        self,
        source_name: str,
        items: list[NewsItem],
        warnings: list[ConnectorWarning] | None = None,
    ) -> None:
        self._name = source_name
        self._items = list(items)
        self._warnings = list(warnings or [])

    def name(self) -> str:
        return self._name

    async def collect(self, request: ConnectorRequest) -> ConnectorResult:
        del request
        return ConnectorResult(
            items=list(self._items),
            warnings=list(self._warnings),
            raw_count=len(self._items),
        )


class FakeDigestEvalModel:
    """Offline deterministic stub for ``generate_entry_fields`` in ``--fake`` mode."""

    def __init__(self) -> None:
        self.call_count = 0

    def generate_entry_fields(self, context: dict[str, Any]) -> dict[str, Any]:
        self.call_count += 1
        title = str(context.get("title") or "Item")
        snippet = str(context.get("raw_snippet") or title).strip()
        lang = str(context.get("output_language") or "").strip()
        src = str(context.get("source_kind") or "")
        follow_up = "watch" if src == "bilibili" else ("try" if src == "openrouter" else "read")
        if lang == "zh-CN":
            return {
                "summary": f"{title}：{snippet}",
                "why_it_matters": "该条目提供了可验证的工程与研究信号。",
                "background_knowledge": "来自已收集的原始摘要信息。",
                "follow_up_action": follow_up,
            }
        return {
            "summary": f"{title}: {snippet}",
            "why_it_matters": "Provides concrete engineering signal from collected evidence.",
            "background_knowledge": "Grounded directly in the collected snippet.",
            "follow_up_action": follow_up,
        }


async def _run_digest_case_async(
    case: DigestCase,
    *,
    model: Any,
    recorder: UsageRecorder | None,
    judge_client: Any | None,
    judge_model: str | None,
    db_dir: Path,
    repeat_index: int,
) -> CaseResult:
    if recorder is not None:
        recorder.drain()
    if hasattr(model, "call_count"):
        model.call_count = 0

    db_path = db_dir / f"{case.id}_r{repeat_index}.sqlite"
    store = DigestStore(db_path)
    store.init_schema()

    pinned_now = datetime.fromisoformat(case.now_iso.replace("Z", "+00:00"))
    req = DigestRequest(**case.request)

    connectors: list[StubSourceConnector] = []
    all_news_items: list[NewsItem] = []
    for src_name, raw_items in case.connector_items.items():
        items = [NewsItem.model_validate(item) for item in raw_items]
        warnings = [
            ConnectorWarning.model_validate(w)
            for w in case.connector_warnings.get(src_name, [])
        ]
        connectors.append(StubSourceConnector(src_name, items, warnings))
        all_news_items.extend(items)

    timer = DigestStageTimer(new_correlation_id())
    started = time.perf_counter()
    with timer:
        result = await run_digest_instrumented(
            req,
            connectors=connectors,
            model=model,
            store=store,
            on_stage=timer.mark,
            now_provider=lambda: pinned_now,
        )
    latency_ms = round((time.perf_counter() - started) * 1000, 2)
    agent_usage = recorder.drain() if recorder is not None else []
    llm_calls_override = getattr(model, "call_count", None)

    checks, notes = score_digest_deterministic(
        case,
        result,
        agent_usage=agent_usage,
        llm_calls_override=llm_calls_override,
    )
    scores: dict[str, float] = {}
    judge_usage = []
    skip_judge = case.expected.expected_llm_calls == 0
    if (
        judge_client is not None
        and judge_model
        and result.digest is not None
        and not skip_judge
    ):
        verdict, judge_usage = score_digest_with_judge(
            case,
            digest=result.digest,
            news_items=all_news_items,
            judge_client=judge_client,
            judge_model=judge_model,
        )
        checks.update(verdict.checks)
        scores.update(verdict.scores)
        if verdict.reason:
            notes.append(f"judge: {verdict.reason}")
        if verdict.error:
            notes.append(verdict.error)

    passed = all(checks.values())
    if scores:
        passed = passed and (
            scores.get("grounding_score", 5.0) >= 4.0
            and scores.get("usefulness_score", 5.0) >= 3.0
            and scores.get("audience_fit_score", 5.0) >= 3.0
        )

    return CaseResult(
        case_id=case.id,
        suite="digest",
        repeat_index=repeat_index,
        passed=passed,
        checks=checks,
        scores=scores,
        latency_ms=latency_ms,
        stage_timings=dict(timer.stages),
        agent_usage=agent_usage,
        judge_usage=judge_usage,
        raw_output={
            "entry_count": len(result.digest.entries) if result.digest else 0,
            "sources": [
                e.source_kind.value for e in (result.digest.entries if result.digest else [])
            ],
            "warning_codes": [w.code for w in result.warnings],
        },
        notes=notes,
    )


def run_digest_case(
    case: DigestCase,
    *,
    model: Any,
    recorder: UsageRecorder | None = None,
    judge_client: Any | None = None,
    judge_model: str | None = None,
    db_dir: Path | None = None,
    repeat_index: int = 0,
) -> CaseResult:
    """Synchronous wrapper to run one Suite B digest case."""
    if db_dir is None:
        with tempfile.TemporaryDirectory(prefix="eval_digest_") as tmp:
            return asyncio.run(
                _run_digest_case_async(
                    case,
                    model=model,
                    recorder=recorder,
                    judge_client=judge_client,
                    judge_model=judge_model,
                    db_dir=Path(tmp),
                    repeat_index=repeat_index,
                )
            )
    return asyncio.run(
        _run_digest_case_async(
            case,
            model=model,
            recorder=recorder,
            judge_client=judge_client,
            judge_model=judge_model,
            db_dir=db_dir,
            repeat_index=repeat_index,
        )
    )
