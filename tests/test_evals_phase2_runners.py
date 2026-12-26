"""Offline end-to-end tests for Phase 2 runners, scoring, diff gates, and CLI."""

from __future__ import annotations

import json
from pathlib import Path

from evals.cli import main as evals_main
from evals.datasets.loader import load_tool_agent_cases
from evals.diff import compare_with_baseline
from evals.models import (
    CallUsage,
    CaseResult,
    DigestCase,
    DigestExpected,
    RunReport,
    SuiteSummary,
    ToolAgentCase,
    ToolAgentExpected,
)
from evals.runners.digest import FakeDigestEvalModel, run_digest_case
from evals.runners.tool_agent import FakeToolCallModel, run_tool_agent_case
from evals.scoring import summarize_suite


def test_run_digest_case_records_stage_timings_and_hf_bypass(tmp_path: Path) -> None:
    case = DigestCase(
        id="d_hf_bypass",
        now_iso="2026-10-15T12:00:00Z",
        request={"connector_names": ["huggingface"], "items_per_source": 5},
        connector_items={
            "huggingface": [
                {
                    "source": "huggingface",
                    "source_id": "Qwen/Qwen3-32B-Instruct",
                    "url": "https://huggingface.co/Qwen/Qwen3-32B-Instruct",
                    "title": "Qwen/Qwen3-32B-Instruct",
                    "author": "Qwen",
                    "stars_or_views": 420000,
                    "raw_snippet": "Trending: 88 | Downloads (30d): 420000",
                    "source_evidence": {
                        "model_id": "Qwen/Qwen3-32B-Instruct",
                        "trending_score": 88,
                        "downloads": 420000,
                        "likes": 1950,
                        "pipeline_tag": "text-generation",
                    },
                }
            ]
        },
        expected=DigestExpected(
            min_entries=1,
            max_entries=1,
            section_order=["huggingface"],
            expected_llm_calls=0,
            expect_hf_table=True,
            guardrails=["hf_popularity_not_quality"],
        ),
    )
    fake_model = FakeDigestEvalModel()
    result = run_digest_case(
        case,
        model=fake_model,
        recorder=None,
        judge_client=None,
        judge_model=None,
        db_dir=tmp_path,
    )
    assert result.passed is True
    assert fake_model.call_count == 0
    assert "collect_sources" in result.stage_timings
    assert "rank_items" in result.stage_timings


def test_run_tool_agent_case_seeds_sqlite_and_preserves_short_circuit(tmp_path: Path) -> None:
    case = ToolAgentCase(
        id="t_hf",
        language="en",
        message="Search Hugging Face for trending models",
        connector_items={
            "huggingface": [
                {
                    "source": "huggingface",
                    "source_id": "Qwen/Qwen3-32B-Instruct",
                    "url": "https://huggingface.co/Qwen/Qwen3-32B-Instruct",
                    "title": "Qwen/Qwen3-32B-Instruct",
                    "author": "Qwen",
                    "stars_or_views": 420000,
                    "raw_snippet": "Trending: 88 | Downloads (30d): 420000",
                    "source_evidence": {
                        "model_id": "Qwen/Qwen3-32B-Instruct",
                        "trending_score": 88,
                        "downloads": 420000,
                        "likes": 1950,
                        "pipeline_tag": "text-generation",
                    },
                }
            ]
        },
        expected=ToolAgentExpected(
            allowed_tools=["search_huggingface_trending_models"],
            expect_terminal_short_circuit=True,
            required_output_substrings=["Qwen/Qwen3-32B-Instruct", "|"],
            max_llm_calls=1,
            judge_answer=False,
        ),
    )
    result = run_tool_agent_case(
        case,
        tool_model=FakeToolCallModel(),
        recorder=None,
        judge_client=None,
        judge_model=None,
        db_dir=tmp_path,
    )
    assert result.passed is True
    assert result.checks["terminal_output_preserved"] is True


def test_seeded_digest_is_visible_to_load_latest_digest(tmp_path: Path) -> None:
    case = next(
        item
        for item in load_tool_agent_cases()
        if item.id == "tool_01_inspect_latest_overview"
    )

    result = run_tool_agent_case(
        case,
        tool_model=FakeToolCallModel(),
        recorder=None,
        judge_client=None,
        judge_model=None,
        db_dir=tmp_path,
    )

    assert "load_latest_digest" in result.raw_output["tool_calls"]
    reply = result.raw_output["reply"]
    assert '"status": "ok"' in reply
    assert "langchain-ai/langgraph" in reply
    assert "No saved digest" not in reply


def test_summarize_suite_and_diff_phase2_and_phase1_baseline_compat() -> None:
    digest_results = [
        CaseResult(
            case_id="d1",
            suite="digest",
            passed=True,
            checks={
                "workflow_ok": True,
                "schema_and_actions_valid": True,
                "hf_bypass_llm_count": True,
                "domain_guardrails_ok": True,
                "no_hallucination": True,
            },
            scores={"grounding_score": 5.0, "usefulness_score": 4.0, "audience_fit_score": 4.0},
            latency_ms=120.0,
            agent_usage=[CallUsage(role="agent", model="gpt-4o-mini", latency_ms=100.0, total_tokens=300)],
        )
    ]
    tool_results = [
        CaseResult(
            case_id="t1",
            suite="tool_agent",
            passed=False,
            checks={
                "not_fallback": False,
                "expected_tool_called": False,
                "terminal_output_preserved": False,
            },
            latency_ms=80.0,
        )
    ]
    d_sum = summarize_suite("digest", digest_results)
    t_sum = summarize_suite("tool_agent", tool_results)
    assert d_sum.metrics["workflow_ok_rate"] == 1.0
    assert d_sum.metrics["mean_grounding_score"] == 5.0
    assert t_sum.metrics["fallback_rate"] == 1.0

    # Phase 1-only baseline should remain comparable with Phase 2 suites present
    phase1_baseline = RunReport(
        schema_version=1,
        run_id="p1",
        created_at="2026-12-10T00:00:00Z",
        model="gpt-4o-mini",
        suites={
            "routing": SuiteSummary(
                suite="routing",
                cases_total=20,
                cases_passed=20,
                pass_rate=1.0,
                pass_at_1=1.0,
                pass_all_k=1.0,
                metrics={"intent_accuracy": 1.0},
                latency_ms_p50=10.0,
                latency_ms_p95=20.0,
                agent_tokens_total=0,
                judge_tokens_total=0,
            )
        },
    )
    current = RunReport(
        schema_version=1,
        run_id="p2",
        created_at="2026-12-11T00:00:00Z",
        model="gpt-4o-mini",
        suites={"routing": phase1_baseline.suites["routing"], "digest": d_sum, "tool_agent": t_sum},
    )
    diff = compare_with_baseline(current, phase1_baseline)
    assert any("tool_agent" in msg for msg in diff.hard_failures)


def test_cli_fake_all_five_suites_pass(tmp_path: Path) -> None:
    out_dir = tmp_path / "runs"
    code = evals_main(
        [
            "run",
            "--suite",
            "all",
            "--fake",
            "--no-judge",
            "--output-dir",
            str(out_dir),
        ]
    )
    assert code == 0
    reports = list(out_dir.glob("*.json"))
    assert len(reports) == 1
    payload = json.loads(reports[0].read_text(encoding="utf-8"))
    assert set(payload["suites"].keys()) == {
        "routing",
        "digest",
        "tool_agent",
        "ask",
        "research",
    }
    assert payload["suites"]["digest"]["cases_total"] == 12
    assert payload["suites"]["tool_agent"]["cases_total"] == 12
    assert payload["suites"]["research"]["cases_total"] == 12
    assert payload["suites"]["research"]["cases_passed"] == 12
