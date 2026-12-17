"""Deterministic scorer for Suite A (Conversation & Intent Routing)."""

from __future__ import annotations

from ai_news_agent.services.conversation import ConversationDecision
from ai_news_agent.sources import ALLOWED_SOURCES

from evals.models import CallUsage, RoutingCase


def score_routing_decision(
    case: RoutingCase,
    decision: ConversationDecision,
    *,
    agent_usage: list[CallUsage],
) -> tuple[dict[str, bool], list[str]]:
    """Evaluate one ConversationDecision against expected routing slots."""
    exp = case.expected
    req = decision.request
    checks: dict[str, bool] = {}
    notes: list[str] = []

    intent_ok = decision.intent == exp.intent
    checks["intent_match"] = intent_ok
    if not intent_ok:
        notes.append(f"intent: expected {exp.intent!r}, got {decision.intent!r}")

    if exp.sources is not None:
        actual_sources = list(req.connector_names or []) if req is not None else []
        sources_ok = (
            actual_sources == exp.sources
            and all(s in ALLOWED_SOURCES for s in actual_sources)
        )
        checks["sources_match"] = sources_ok
        if not sources_ok:
            notes.append(f"sources: expected {exp.sources!r}, got {actual_sources!r}")

    slot_checks: list[bool] = []
    if exp.timeframe is not None:
        actual_tf = req.timeframe if req is not None else None
        ok = actual_tf == exp.timeframe
        slot_checks.append(ok)
        if not ok:
            notes.append(f"timeframe: expected {exp.timeframe!r}, got {actual_tf!r}")

    if exp.strict_timeframe is not None:
        actual_strict = req.strict_timeframe if req is not None else None
        ok = actual_strict == exp.strict_timeframe
        slot_checks.append(ok)
        if not ok:
            notes.append(
                f"strict_timeframe: expected {exp.strict_timeframe!r}, got {actual_strict!r}"
            )

    if exp.items_per_source is not None:
        actual_cnt = req.items_per_source if req is not None else None
        ok = actual_cnt == exp.items_per_source
        slot_checks.append(ok)
        if not ok:
            notes.append(
                f"items_per_source: expected {exp.items_per_source!r}, got {actual_cnt!r}"
            )

    if exp.output_language is not None:
        actual_lang = req.output_language if req is not None else None
        ok = actual_lang == exp.output_language
        slot_checks.append(ok)
        if not ok:
            notes.append(
                f"output_language: expected {exp.output_language!r}, got {actual_lang!r}"
            )

    if exp.audience is not None:
        actual_aud = req.audience if req is not None else None
        ok = actual_aud == exp.audience
        slot_checks.append(ok)
        if not ok:
            notes.append(f"audience: expected {exp.audience!r}, got {actual_aud!r}")

    if exp.topics is not None:
        actual_topics = [t.strip().lower() for t in (req.topics if req is not None else [])]
        expected_topics = [t.strip().lower() for t in exp.topics]
        ok = all(t in actual_topics for t in expected_topics)
        slot_checks.append(ok)
        if not ok:
            notes.append(f"topics: expected {exp.topics!r}, got {req.topics if req else []!r}")

    if slot_checks:
        checks["slots_match"] = all(slot_checks)

    if decision.intent == "clarify":
        clar = (decision.clarification or "").strip()
        clar_ok = bool(clar) and len(clar) <= 400
        checks["clarification_valid"] = clar_ok
        if not clar_ok:
            notes.append(f"clarification_valid failed (len={len(clar)})")

    if exp.expect_llm_call is not None:
        used_llm = len(agent_usage) > 0
        checks["routing_path_match"] = used_llm == exp.expect_llm_call
        if used_llm != exp.expect_llm_call:
            notes.append(
                f"routing_path: expected llm_call={exp.expect_llm_call}, got {used_llm}"
            )

    return checks, notes
