"""Offline end-to-end tests for evals runners, aggregation, diff gates, and CLI."""

from __future__ import annotations

import json
from pathlib import Path

from evals.cli import main as evals_main
from evals.diff import compare_with_baseline
from evals.models import (
    AskCase,
    AskExpected,
    CallUsage,
    CaseResult,
    RunReport,
    SuiteSummary,
)
from evals.runners.ask_about_this import run_ask_case
from evals.scoring import summarize_suite


def test_run_ask_case_seeds_sqlite_and_enforces_zero_retrieval(tmp_path: Path) -> None:
    class _FakeAskModel:
        def generate_followup_reply(self, *, question: str, grounding: dict) -> str:
            return "The saved evidence states it is written in Python with 14200 stars."

    case = AskCase(
        id="ask_test_01",
        category="answerable",
        language="en",
        entry={
            "source_kind": "github",
            "source_id": "langchain-ai/langgraph",
            "title": "langchain-ai/langgraph",
            "source_name": "langchain-ai",
            "source_url": "https://github.com/langchain-ai/langgraph",
            "summary": "Stateful agent library in Python.",
            "why_it_matters": "Durable checkpoints.",
            "background_knowledge": "Built on LangChain.",
            "follow_up_action": "build",
        },
        news_item={
            "source": "github",
            "source_id": "langchain-ai/langgraph",
            "url": "https://github.com/langchain-ai/langgraph",
            "title": "langchain-ai/langgraph",
            "raw_snippet": "Stars: 14200. Language: Python.",
        },
        question="What language and stars?",
        expected=AskExpected(required_facts=["Python", "14200"]),
    )

    result = run_ask_case(
        case,
        chat_model=_FakeAskModel(),
        judge_client=None,
        judge_model=None,
        db_dir=tmp_path,
    )
    assert result.passed is True
    assert result.checks["no_retrieval"] is True
    assert result.checks["non_empty_reply"] is True
    assert result.latency_ms >= 0.0
    assert result.ttfd_ms is not None


def test_summarize_suite_computes_pass_at_k_percentiles_and_tokens() -> None:
    results = [
        CaseResult(
            case_id="c1",
            suite="ask",
            repeat_index=0,
            passed=True,
            checks={"no_retrieval": True},
            latency_ms=100.0,
            agent_usage=[CallUsage(role="agent", model="gpt-4o-mini", latency_ms=90.0, total_tokens=200)],
        ),
        CaseResult(
            case_id="c1",
            suite="ask",
            repeat_index=1,
            passed=False,
            checks={"no_retrieval": True},
            latency_ms=300.0,
            agent_usage=[CallUsage(role="agent", model="gpt-4o-mini", latency_ms=280.0, total_tokens=400)],
        ),
        CaseResult(
            case_id="c2",
            suite="ask",
            repeat_index=0,
            passed=True,
            checks={"no_retrieval": True},
            latency_ms=200.0,
            agent_usage=[CallUsage(role="agent", model="gpt-4o-mini", latency_ms=180.0, total_tokens=300)],
        ),
        CaseResult(
            case_id="c2",
            suite="ask",
            repeat_index=1,
            passed=True,
            checks={"no_retrieval": True},
            latency_ms=400.0,
            agent_usage=[CallUsage(role="agent", model="gpt-4o-mini", latency_ms=350.0, total_tokens=100)],
        ),
    ]
    summary = summarize_suite("ask", results)
    assert summary.cases_total == 4
    assert summary.cases_passed == 3
    assert summary.pass_rate == 0.75
    assert summary.pass_at_1 == 1.0  # both c1 and c2 passed at repeat_index=0
    assert summary.pass_all_k == 0.5  # only c2 passed all repeats
    assert summary.agent_tokens_total == 1000
    assert summary.latency_ms_p50 == 250.0
    assert summary.latency_ms_p95 >= 380.0


def test_compare_with_baseline_enforces_hard_and_soft_gates() -> None:
    baseline = RunReport(
        schema_version=1,
        run_id="base",
        created_at="2026-12-01T00:00:00Z",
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
                latency_ms_p50=100.0,
                latency_ms_p95=200.0,
                agent_tokens_total=1000,
                judge_tokens_total=0,
            ),
            "ask": SuiteSummary(
                suite="ask",
                cases_total=16,
                cases_passed=16,
                pass_rate=1.0,
                pass_at_1=1.0,
                pass_all_k=1.0,
                metrics={
                    "zero_retrieval_rate": 1.0,
                    "no_invented_urls_rate": 1.0,
                    "gap_admission_rate": 1.0,
                    "external_leakage_rate": 0.0,
                    "answerable_accuracy": 1.0,
                },
                latency_ms_p50=200.0,
                latency_ms_p95=400.0,
                agent_tokens_total=2000,
                judge_tokens_total=1000,
            ),
        },
    )

    regressed = baseline.model_copy(
        update={
            "run_id": "cur",
            "suites": {
                **baseline.suites,
                "ask": baseline.suites["ask"].model_copy(
                    update={
                        "metrics": {
                            **baseline.suites["ask"].metrics,
                            "external_leakage_rate": 0.125,
                        },
                        "latency_ms_p95": 600.0,
                    }
                ),
            },
        }
    )

    diff = compare_with_baseline(regressed, baseline)
    assert diff.hard_failures
    assert diff.soft_warnings


def test_cli_fake_no_judge_runs_and_writes_report(tmp_path: Path) -> None:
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
    assert {"routing", "digest", "tool_agent", "ask", "research"} == set(
        payload["suites"].keys()
    )
    assert payload["suites"]["routing"]["cases_total"] == 20
    assert payload["suites"]["ask"]["cases_total"] == 16
    assert payload["suites"]["research"]["cases_total"] == 12
