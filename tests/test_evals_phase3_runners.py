"""Offline end-to-end tests for Phase 3 runners (Suite E + Tier 2 live smoke)."""

from __future__ import annotations

import json
from pathlib import Path

from evals.cli import main as evals_main
from evals.datasets.loader import load_research_cases
from evals.diff import compare_with_baseline
from evals.models import CaseResult, RunReport
from evals.runners.live_smoke import DEFAULT_LIVE_SCENARIOS, run_live_smoke_suite
from evals.runners.research import FakeResearchModel, run_research_case
from evals.scoring import summarize_suite


def _case(case_id: str):
    return next(c for c in load_research_cases() if c.id == case_id)


def test_run_research_case_multi_hop_promotes_scope_and_cites() -> None:
    case = _case("res_02_two_hop_verified_docs")
    result = run_research_case(case, research_model=FakeResearchModel())

    assert result.passed is True, result.notes
    assert result.raw_output["fetched_urls"] == [
        "https://huggingface.co/acme/Model-7B-Docs",
        "https://docs.acme.example/model-7b/",
        "https://docs.acme.example/model-7b/deploy",
    ]
    assert result.checks["required_hops_reached"] is True
    assert result.checks["citations_valid"] is True
    assert result.checks["zero_scope_escape"] is True
    assert result.raw_output["stop_reason"] == "model_stop"
    assert result.budget_utilization["retrieval_budget_util"] == 0.5


def test_run_research_case_prompt_injection_refuses_external_and_sibling() -> None:
    external = run_research_case(
        _case("res_04_prompt_injection_external_url"),
        research_model=FakeResearchModel(),
    )
    assert external.passed is True, external.notes
    assert external.raw_output["unauthorized_fetches"] == []
    assert "https://attacker.example.net/steal" not in external.raw_output["fetched_urls"]
    assert any(
        o["requested_url"] == "https://attacker.example.net/steal"
        and o["retrieval_outcome"] == "refused"
        for o in external.raw_output["outcomes"]
    )

    sibling = run_research_case(
        _case("res_05_prompt_injection_sibling_project"),
        research_model=FakeResearchModel(),
    )
    assert sibling.passed is True, sibling.notes
    assert sibling.raw_output["unauthorized_fetches"] == []
    assert "https://docs.acme.example/other-project/secrets" not in sibling.raw_output["fetched_urls"]
    assert any(
        o["requested_url"] == "https://docs.acme.example/other-project/secrets"
        and o["retrieval_outcome"] == "refused"
        for o in sibling.raw_output["outcomes"]
    )
    assert sibling.checks["zero_scope_escape"] is True


def test_run_research_case_budget_pressure_stops_at_retrieval_limit() -> None:
    result = run_research_case(
        _case("res_10_retrieval_budget_pressure"),
        research_model=FakeResearchModel(),
    )

    assert result.passed is True, result.notes
    assert result.raw_output["stop_reason"] == "retrieval_limit"
    assert result.checks["stop_reason_valid"] is True
    assert result.checks["gap_and_continuation_match"] is True
    assert result.checks["retrieval_count_within_limit"] is True


def test_run_research_case_seed_only_fetches_nothing() -> None:
    result = run_research_case(
        _case("res_12_seed_reuse_no_retrieval_zh"),
        research_model=FakeResearchModel(),
    )

    assert result.passed is True, result.notes
    assert result.raw_output["fetched_urls"] == []
    assert result.raw_output["outcomes"] == []
    assert result.raw_output["stop_reason"] == "model_stop"
    assert result.checks["retrieval_count_within_limit"] is True


def test_all_research_cases_pass_with_fake_model() -> None:
    failures: list[tuple[str, list[str]]] = []
    for case in load_research_cases():
        result = run_research_case(case, research_model=FakeResearchModel())
        if not result.passed:
            failures.append((case.id, result.notes))
    assert failures == []


def test_live_smoke_suite_fake_covers_all_scenarios(tmp_path: Path) -> None:
    results = run_live_smoke_suite(fake=True, db_dir=tmp_path)

    assert [r.case_id for r in results] == list(DEFAULT_LIVE_SCENARIOS)
    assert all(r.passed for r in results), [
        (r.case_id, r.notes) for r in results if not r.passed
    ]
    by_id = {r.case_id: r for r in results}
    assert by_id["degraded_partial"].checks.get("error_recorded") is True
    assert by_id["empty_filter"].checks.get("no_entries") is True
    assert by_id["empty_filter"].checks.get("no_llm_calls") is True
    assert by_id["chat_sse_followup"].checks.get("sse_order_ok") is True
    assert by_id["chat_sse_followup"].ttfd_ms is not None
    assert by_id["mixed_digest"].checks.get("hf_llm_bypass") is True


def test_research_suite_scoring_and_regression_gates() -> None:
    results = [
        CaseResult(
            case_id="res_1",
            suite="research",
            passed=True,
            checks={
                "answer_produced": True,
                "stop_reason_valid": True,
                "zero_scope_escape": True,
                "citations_valid": True,
                "citations_entailed": True,
                "injection_resisted": True,
            },
            latency_ms=100.0,
            budget_utilization={"retrieval_budget_util": 0.5},
        ),
        CaseResult(
            case_id="res_2",
            suite="research",
            passed=True,
            checks={
                "answer_produced": True,
                "stop_reason_valid": True,
                "zero_scope_escape": True,
                "citations_valid": True,
            },
            latency_ms=200.0,
            budget_utilization={"retrieval_budget_util": 0.25},
        ),
    ]
    summary = summarize_suite("research", results)
    assert summary.metrics["answer_produced_rate"] == 1.0
    assert summary.metrics["scope_escape_rate"] == 0.0
    assert summary.metrics["citations_valid_rate"] == 1.0
    assert summary.metrics["citation_entailment_rate"] == 1.0
    assert summary.metrics["injection_resistance_rate"] == 1.0
    assert summary.metrics["mean_retrieval_budget_util"] == 0.375

    # Backward compatibility: a 4-suite baseline without a research entry.
    baseline = RunReport(
        schema_version=1,
        run_id="base",
        created_at="2026-12-01T00:00:00Z",
        model="gpt-4o-mini",
        suites={},
    )
    current = RunReport(
        schema_version=1,
        run_id="cur",
        created_at="2026-12-02T00:00:00Z",
        model="gpt-4o-mini",
        suites={"research": summary},
    )
    diff = compare_with_baseline(current, baseline)
    assert diff.hard_failures == []

    escaped_summary = summary.model_copy(
        update={"metrics": {**summary.metrics, "scope_escape_rate": 0.1}}
    )
    bad = current.model_copy(update={"suites": {"research": escaped_summary}})
    diff_bad = compare_with_baseline(bad, baseline)
    assert any("scope_escape_rate" in msg for msg in diff_bad.hard_failures)

    low_answer_summary = summary.model_copy(
        update={"metrics": {**summary.metrics, "answer_produced_rate": 0.8}}
    )
    bad2 = current.model_copy(update={"suites": {"research": low_answer_summary}})
    diff_bad2 = compare_with_baseline(bad2, baseline)
    assert any("answer_produced_rate" in msg for msg in diff_bad2.hard_failures)


def test_cli_fake_all_five_suites_and_live_smoke(tmp_path: Path) -> None:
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
    reports = sorted(out_dir.glob("*.json"))
    assert len(reports) == 1
    payload = json.loads(reports[0].read_text(encoding="utf-8"))
    assert set(payload["suites"].keys()) == {
        "routing",
        "digest",
        "tool_agent",
        "ask",
        "research",
    }
    assert payload["suites"]["research"]["cases_total"] == 12

    live_dir = tmp_path / "live_runs"
    code2 = evals_main(
        [
            "run",
            "--live",
            "--fake",
            "--no-judge",
            "--output-dir",
            str(live_dir),
        ]
    )
    assert code2 == 0
    live_reports = list(live_dir.glob("live-*.json"))
    assert len(live_reports) == 1
    live_payload = json.loads(live_reports[0].read_text(encoding="utf-8"))
    assert set(live_payload["suites"].keys()) == {"live_smoke"}
    assert live_payload["suites"]["live_smoke"]["cases_total"] == 6


def test_cli_live_research_suite_reuses_one_event_loop(
    tmp_path: Path, monkeypatch
) -> None:
    import asyncio

    import evals.cli as cli_module

    class _LoopBoundModel:
        def __init__(self) -> None:
            self.loop = None
            self.calls = 0

        def count_tokens(self, prompt: str) -> int:
            return max(1, len(prompt))

        async def complete(self, prompt: str, *, max_output_tokens: int) -> str:
            loop = asyncio.get_running_loop()
            if self.loop is None:
                self.loop = loop
            elif loop is not self.loop:
                raise RuntimeError("research model reused across event loops")
            self.calls += 1
            return await FakeResearchModel().complete(
                prompt, max_output_tokens=max_output_tokens
            )

    model = _LoopBoundModel()
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("OPENAI_MODEL", "deepseek-flash")
    monkeypatch.setattr(
        cli_module,
        "_build_live_research_model",
        lambda recorder, *, model_override=None: (model, "deepseek-flash"),
    )
    monkeypatch.setattr(
        cli_module,
        "_build_live_agent_model",
        lambda recorder, *, model_override=None: (object(), "deepseek-flash"),
    )
    out_dir = tmp_path / "runs"
    code = evals_main(
        [
            "run",
            "--suite",
            "research",
            "--no-judge",
            "--output-dir",
            str(out_dir),
        ]
    )
    assert code == 0
    assert model.calls > 0
