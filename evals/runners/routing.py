"""Suite A runner: Conversation & Intent Routing."""

from __future__ import annotations

import time
from typing import Any

from ai_news_agent.services.conversation import ConversationContext, interpret_message

from evals.models import CaseResult, RoutingCase
from evals.scorers.routing import score_routing_decision
from evals.telemetry import UsageRecorder


class FakeRoutingModel:
    """Offline deterministic stub for ``interpret_conversation`` in ``--fake`` mode."""

    def interpret_conversation(self, context: dict[str, Any]) -> dict[str, Any]:
        msg = str(context.get("message") or "").lower()
        if "openrouter" in msg:
            return {"intent": "digest", "sources": ["openrouter"]}
        if "知乎" in msg or "zhihu" in msg:
            return {"intent": "digest", "sources": ["zhihu"]}
        if "hugging face" in msg and "github" in msg:
            return {
                "intent": "digest",
                "sources": ["huggingface", "github"],
                "topics": ["agents"],
                "language": "zh-CN" if "chinese" in msg else None,
            }
        if "llama" in msg or "traction" in msg:
            return {"intent": "digest", "sources": ["huggingface"], "topics": ["Llama"]}
        if "open source" in msg or "frameworks" in msg:
            return {
                "intent": "digest",
                "sources": ["github"],
                "timeframe": "last_7_days",
                "topics": ["agent frameworks"],
            }
        if "qwen" in msg or "开源大模型" in msg:
            return {
                "intent": "digest",
                "sources": ["juya"],
                "topics": ["Qwen"] if "qwen" in msg else ["开源大模型"],
            }
        if "compare" in msg and context.get("has_digest"):
            return {"intent": "followup"}
        if "contrast" in msg:
            return {"intent": "general", "question": str(context.get("message") or "")}
        if len(msg.split()) <= 3:
            return {
                "intent": "clarify",
                "clarification": "Do you want recent updates on this topic or a general explanation?",
                "topic": str(context.get("message") or ""),
            }
        return {"intent": "general", "question": str(context.get("message") or "")}


def run_routing_case(
    case: RoutingCase,
    *,
    model: Any,
    recorder: UsageRecorder | None = None,
    repeat_index: int = 0,
) -> CaseResult:
    """Execute one Suite A routing case and score the resulting ConversationDecision."""
    if recorder is not None:
        recorder.drain()

    ctx = ConversationContext(
        has_digest=case.context.has_digest,
        pending=case.context.pending,
        last_request=case.context.last_request,
        connector_names=case.context.connector_names,
    )
    started = time.perf_counter()
    decision = interpret_message(case.message, context=ctx, model=model)
    latency_ms = round((time.perf_counter() - started) * 1000, 2)
    agent_usage = recorder.drain() if recorder is not None else []

    checks, notes = score_routing_decision(case, decision, agent_usage=agent_usage)
    # Core pass condition: intent, sources (if specified), slots (if specified),
    # and clarification validity (if clarify). routing_path_match is tracked as a metric.
    core_keys = [k for k in checks if k != "routing_path_match"]
    passed = all(checks[k] for k in core_keys)

    raw_output: dict[str, Any] = {
        "intent": decision.intent,
        "clarification": decision.clarification,
        "question": decision.question,
    }
    if decision.request is not None:
        raw_output["request"] = {
            "connector_names": decision.request.connector_names,
            "timeframe": decision.request.timeframe,
            "strict_timeframe": decision.request.strict_timeframe,
            "topics": decision.request.topics,
            "items_per_source": decision.request.items_per_source,
            "output_language": decision.request.output_language,
            "audience": decision.request.audience,
        }

    return CaseResult(
        case_id=case.id,
        suite="routing",
        repeat_index=repeat_index,
        passed=passed,
        checks=checks,
        latency_ms=latency_ms,
        agent_usage=agent_usage,
        raw_output=raw_output,
        notes=notes,
    )
