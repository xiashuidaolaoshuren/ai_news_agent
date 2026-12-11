"""Offline tests for Phase 2 scorers (Suite B digest + Suite C tool agent)."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

from ai_news_agent.graph.state import DigestResult
from ai_news_agent.models import (
    ConnectorWarning,
    Digest,
    DigestEntry,
    FollowUpAction,
    NewsItem,
    SourceKind,
)
from ai_news_agent.request import DigestRequest
from ai_news_agent.tools.schemas import InterfaceAgentResult, InterfaceAgentResultKind

from evals.models import (
    CallUsage,
    DigestCase,
    DigestExpected,
    ToolAgentCase,
    ToolAgentExpected,
)
from evals.scorers.digest_deterministic import score_digest_deterministic
from evals.scorers.judge import score_digest_with_judge, score_tool_agent_with_judge
from evals.scorers.tool_agent_deterministic import score_tool_agent_deterministic
from evals.telemetry import ToolTraceRecorder


def test_score_digest_deterministic_mixed_order_hf_bypass_and_guardrails() -> None:
    case = DigestCase(
        id="d_test",
        now_iso="2026-10-15T12:00:00Z",
        request={"connector_names": ["juya", "huggingface", "github"], "primary_source": "juya"},
        connector_items={
            "juya": [
                {
                    "source": "juya",
                    "source_id": "j1",
                    "url": "https://daily.juya.uk/2026-10-15",
                    "title": "Juya Issue",
                }
            ],
            "huggingface": [
                {
                    "source": "huggingface",
                    "source_id": "Qwen/Qwen3-32B",
                    "url": "https://huggingface.co/Qwen/Qwen3-32B",
                    "title": "Qwen/Qwen3-32B",
                }
            ],
            "github": [
                {
                    "source": "github",
                    "source_id": "a/b",
                    "url": "https://github.com/a/b",
                    "title": "a/b",
                    "source_evidence": {"stars": 100},
                }
            ],
        },
        expected=DigestExpected(
            min_entries=3,
            max_entries=3,
            section_order=["juya", "huggingface", "github"],
            expected_llm_calls=2,
            expect_hf_table=True,
            guardrails=["hf_popularity_not_quality", "no_invented_stars_today"],
        ),
    )

    entries = [
        DigestEntry(
            source_kind=SourceKind.JUYA,
            source_id="j1",
            title="Juya Issue",
            source_name="Juya",
            source_url="https://daily.juya.uk/2026-10-15",
            summary="Summary 1.",
            why_it_matters="Matters 1.",
            background_knowledge="BG 1.",
            follow_up_action=FollowUpAction.READ,
            language="en",
        ),
        DigestEntry(
            source_kind=SourceKind.HUGGINGFACE,
            source_id="Qwen/Qwen3-32B",
            title="Qwen/Qwen3-32B",
            source_name="Hugging Face",
            source_url="https://huggingface.co/Qwen/Qwen3-32B",
            summary="Trending: 88",
            why_it_matters="",
            background_knowledge="",
            follow_up_action=FollowUpAction.TRY,
            confidence_caveat="Hub popularity does not measure model quality.",
            language="en",
        ),
        DigestEntry(
            source_kind=SourceKind.GITHUB,
            source_id="a/b",
            title="a/b",
            source_name="a",
            source_url="https://github.com/a/b",
            summary="A cool repo.",
            why_it_matters="Matters.",
            background_knowledge="BG.",
            follow_up_action=FollowUpAction.BUILD,
            language="en",
        ),
    ]
    markdown = (
        "## 🗞️ Juya\n...\n"
        "## 🤗 Hugging Face\n"
        "| Rank | Model | Link | Trending | Downloads (30d) |\n"
        "| --- | --- | --- | --- | --- |\n"
        "| 2 | Qwen/Qwen3-32B | [Model](https://huggingface.co/Qwen/Qwen3-32B) | 88 | 100 |\n"
    )
    now = datetime.now(UTC)
    req = DigestRequest(connector_names=["juya", "huggingface", "github"])
    result = DigestResult(
        request=req,
        run_id=1,
        ranked_items=[],
        digest=Digest(generated_at=now, entries=entries),
        markdown=markdown,
        text=markdown,
        warnings=[],
        errors=[],
        started_at=now,
        finished_at=now,
    )
    usages = [
        CallUsage(role="agent", model="gpt-4o-mini", latency_ms=10.0, total_tokens=50),
        CallUsage(role="agent", model="gpt-4o-mini", latency_ms=10.0, total_tokens=50),
    ]
    checks, notes = score_digest_deterministic(case, result, agent_usage=usages)
    assert all(checks.values()), notes

    # Now violate no_invented_stars_today on the GitHub entry without stars_today
    bad_entries = list(entries)
    bad_entries[2] = bad_entries[2].model_copy(update={"summary": "Gained 500 stars today!"})
    bad_result = DigestResult(
        request=req,
        run_id=1,
        ranked_items=[],
        digest=Digest(generated_at=now, entries=bad_entries),
        markdown=markdown,
        text=markdown,
        warnings=[],
        errors=[],
        started_at=now,
        finished_at=now,
    )
    bad_checks, _ = score_digest_deterministic(case, bad_result, agent_usage=usages)
    assert bad_checks["domain_guardrails_ok"] is False


def test_score_tool_agent_deterministic_checks_args_shortcircuit_and_fallback() -> None:
    case = ToolAgentCase(
        id="t_test",
        language="en",
        message="Search OpenRouter for free models",
        expected=ToolAgentExpected(
            allowed_tools=["search_openrouter_models"],
            required_arg_values={"free_only": True},
            expect_terminal_short_circuit=True,
            required_output_substrings=["https://openrouter.ai/models/google/gemini-2.5-flash:free"],
            max_llm_calls=1,
            judge_answer=False,
        ),
    )
    trace = ToolTraceRecorder(
        tool_calls=[
            {
                "name": "search_openrouter_models",
                "args": {"topics": [], "free_only": True},
                "id": "call_1",
            }
        ]
    )
    result = InterfaceAgentResult(
        kind=InterfaceAgentResultKind.CONVERSATIONAL,
        text="1. google/gemini-2.5-flash:free — https://openrouter.ai/models/google/gemini-2.5-flash:free",
    )
    checks, notes = score_tool_agent_deterministic(
        case, result, trace=trace, llm_call_count=1
    )
    assert all(checks.values()), notes

    fb_result = InterfaceAgentResult(
        kind=InterfaceAgentResultKind.FALLBACK,
        text="Fallback guidance",
        fallback_reason="no_first_tool_call",
    )
    fb_checks, _ = score_tool_agent_deterministic(
        case, fb_result, trace=ToolTraceRecorder(), llm_call_count=1
    )
    assert fb_checks["not_fallback"] is False
    assert fb_checks["expected_tool_called"] is False


def test_phase2_judges_parse_valid_json_and_fail_closed() -> None:
    class _FakeJudgeCompletions:
        def __init__(self, content: str) -> None:
            self._content = content

        def create(self, *args: Any, **kwargs: Any) -> Any:
            return SimpleNamespace(
                usage=SimpleNamespace(prompt_tokens=90, completion_tokens=25, total_tokens=115),
                choices=[SimpleNamespace(message=SimpleNamespace(content=self._content))],
            )

    class _FakeJudgeClient:
        def __init__(self, content: str) -> None:
            self.chat = SimpleNamespace(completions=_FakeJudgeCompletions(content))

    d_case = DigestCase(
        id="d_j",
        now_iso="2026-10-15T12:00:00Z",
        request={"connector_names": ["juya"]},
        connector_items={"juya": []},
        expected=DigestExpected(min_entries=1, max_entries=1),
    )
    digest = Digest(
        generated_at=datetime.now(UTC),
        entries=[
            DigestEntry(
                source_kind=SourceKind.JUYA,
                source_id="j1",
                title="T",
                source_name="Juya",
                source_url="https://daily.juya.uk/1",
                summary="S",
                why_it_matters="W",
                background_knowledge="B",
                follow_up_action=FollowUpAction.READ,
            )
        ],
    )
    verdict, usages = score_digest_with_judge(
        d_case,
        digest=digest,
        news_items=[NewsItem(source=SourceKind.JUYA, source_id="j1", url="https://daily.juya.uk/1", title="T")],
        judge_client=_FakeJudgeClient(
            '{"grounding_score": 5, "usefulness_score": 4, "audience_fit_score": 4, "no_hallucination": true, "reason": "Grounded."}'
        ),
        judge_model="gpt-4o-mini",
    )
    assert verdict.passed is True
    assert verdict.scores["grounding_score"] == 5.0
    assert len(usages) == 1

    t_case = ToolAgentCase(
        id="t_j",
        language="en",
        message="What are the themes?",
        expected=ToolAgentExpected(allowed_tools=["load_latest_digest"]),
    )
    t_verdict, _ = score_tool_agent_with_judge(
        t_case,
        reply="The digest covers LangGraph.",
        observations=[{"name": "load_latest_digest", "content": {"status": "ok"}}],
        judge_client=_FakeJudgeClient(
            '{"answers_question": true, "faithful_to_observations": true, "no_fabricated_results": true, "reason": "Faithful."}'
        ),
        judge_model="gpt-4o-mini",
    )
    assert t_verdict.passed is True

    bad_verdict, _ = score_tool_agent_with_judge(
        t_case,
        reply="...",
        observations=[],
        judge_client=_FakeJudgeClient("bad json"),
        judge_model="gpt-4o-mini",
    )
    assert bad_verdict.passed is False
    assert bad_verdict.error is not None
