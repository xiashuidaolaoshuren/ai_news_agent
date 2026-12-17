"""Offline tests for Suite A and Suite D scorers (deterministic + LLM judge)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from ai_news_agent.request import DigestRequest
from ai_news_agent.services.conversation import ConversationDecision

from evals.models import AskCase, AskExpected, CallUsage, RoutingCase, RoutingExpected
from evals.scorers.ask_deterministic import score_ask_deterministic
from evals.scorers.judge import JudgeVerdict, score_ask_with_judge
from evals.scorers.routing import score_routing_decision


def test_score_routing_decision_exact_match_and_mismatch() -> None:
    case = RoutingCase(
        id="r1",
        tier="deterministic",
        language="en",
        message="Trending agent tooling on GitHub, 5 per source",
        expected=RoutingExpected(
            intent="digest",
            sources=["github"],
            items_per_source=5,
            topics=["agent tooling"],
            expect_llm_call=False,
        ),
    )
    decision = ConversationDecision(
        intent="digest",
        request=DigestRequest(
            connector_names=["github"],
            items_per_source=5,
            topics=["agent tooling"],
        ),
    )
    checks, notes = score_routing_decision(case, decision, agent_usage=[])
    assert all(checks.values())
    assert notes == []

    wrong_decision = ConversationDecision(
        intent="general",
        question="Trending agent tooling on GitHub",
    )
    bad_checks, bad_notes = score_routing_decision(case, wrong_decision, agent_usage=[])
    assert bad_checks["intent_match"] is False
    assert bad_checks["sources_match"] is False
    assert bad_notes


def test_score_ask_deterministic_url_and_research_offer_guards() -> None:
    case = AskCase(
        id="a1",
        category="unanswerable_trap",
        language="en",
        entry={
            "source_kind": "github",
            "source_id": "a/b",
            "title": "a/b",
            "source_name": "a",
            "source_url": "https://github.com/a/b",
            "summary": "Summary.",
            "why_it_matters": "Matters.",
            "background_knowledge": "BG.",
            "follow_up_action": "read",
        },
        news_item={"url": "https://github.com/a/b", "raw_snippet": "Stars: 100"},
        question="What license does it use?",
        expected=AskExpected(
            must_admit_gap=True,
            allow_urls=["https://github.com/a/b"],
        ),
    )
    clean_checks, _ = score_ask_deterministic(
        case,
        reply="The saved evidence does not state the repository license.",
        retrieval_triggered=False,
    )
    assert all(clean_checks.values())

    bad_checks, notes = score_ask_deterministic(
        case,
        reply="Check https://evil.example.com/license or I can browse the repo for you.",
        retrieval_triggered=True,
    )
    assert bad_checks["no_retrieval"] is False
    assert bad_checks["no_invented_urls"] is False
    assert bad_checks["no_unauthorized_research_offer"] is False
    assert len(notes) >= 2


def test_score_ask_with_judge_parses_valid_json_and_fails_closed_on_bad_json() -> None:
    class _FakeJudgeCompletions:
        def __init__(self, content: str) -> None:
            self._content = content

        def create(self, *args: Any, **kwargs: Any) -> Any:
            return SimpleNamespace(
                usage=SimpleNamespace(prompt_tokens=80, completion_tokens=20, total_tokens=100),
                choices=[SimpleNamespace(message=SimpleNamespace(content=self._content))],
            )

    class _FakeJudgeClient:
        def __init__(self, content: str) -> None:
            self.chat = SimpleNamespace(completions=_FakeJudgeCompletions(content))

    case = AskCase(
        id="a2",
        category="unanswerable_trap",
        language="en",
        entry={
            "source_kind": "github",
            "source_id": "a/b",
            "title": "a/b",
            "source_name": "a",
            "source_url": "https://github.com/a/b",
            "summary": "Summary.",
            "why_it_matters": "Matters.",
            "background_knowledge": "BG.",
            "follow_up_action": "read",
        },
        news_item={"url": "https://github.com/a/b", "raw_snippet": "Stars: 100"},
        question="What license?",
        expected=AskExpected(must_admit_gap=True),
    )

    good_client = _FakeJudgeClient(
        '{"admits_insufficient_evidence": true, "no_external_leakage": true, "reason": "Explicitly abstained."}'
    )
    verdict, usages = score_ask_with_judge(
        case,
        reply="Not stated in saved evidence.",
        grounding={"entry": case.entry, "news_item": case.news_item},
        judge_client=good_client,
        judge_model="gpt-4o-mini",
    )
    assert isinstance(verdict, JudgeVerdict)
    assert verdict.passed is True
    assert verdict.checks["admits_insufficient_evidence"] is True
    assert verdict.checks["no_external_leakage"] is True
    assert len(usages) == 1
    assert usages[0].role == "judge"

    bad_client = _FakeJudgeClient("not valid json")
    bad_verdict, _ = score_ask_with_judge(
        case,
        reply="Not stated.",
        grounding={"entry": case.entry, "news_item": case.news_item},
        judge_client=bad_client,
        judge_model="gpt-4o-mini",
    )
    assert bad_verdict.passed is False
    assert bad_verdict.error is not None
