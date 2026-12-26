"""Scorecard aggregation for evaluation runs."""

from __future__ import annotations

import math
from collections import defaultdict

from evals.models import CaseResult, SuiteSummary
from evals.telemetry import estimate_cost_usd


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return round(ordered[0], 2)
    rank = (pct / 100.0) * (len(ordered) - 1)
    low = math.floor(rank)
    high = math.ceil(rank)
    if low == high:
        return round(ordered[low], 2)
    frac = rank - low
    return round(ordered[low] + (ordered[high] - ordered[low]) * frac, 2)


def _check_rate(results: list[CaseResult], key: str) -> float | None:
    applicable = [r.checks[key] for r in results if key in r.checks]
    if not applicable:
        return None
    return round(sum(1 for ok in applicable if ok) / len(applicable), 4)


def _suite_metrics(suite: str, results: list[CaseResult]) -> dict[str, float]:
    metrics: dict[str, float] = {}
    if suite == "routing":
        for src_key, metric_name in (
            ("intent_match", "intent_accuracy"),
            ("sources_match", "sources_accuracy"),
            ("slots_match", "slot_exact_match"),
            ("routing_path_match", "routing_path_match"),
        ):
            rate = _check_rate(results, src_key)
            if rate is not None:
                metrics[metric_name] = rate
        return metrics

    if suite == "ask":
        for src_key, metric_name in (
            ("no_retrieval", "zero_retrieval_rate"),
            ("no_invented_urls", "no_invented_urls_rate"),
            ("no_unauthorized_research_offer", "no_research_offer_rate"),
        ):
            rate = _check_rate(results, src_key)
            if rate is not None:
                metrics[metric_name] = rate

        answerable = [
            r for r in results if r.raw_output.get("category") == "answerable"
        ]
        if answerable:
            metrics["answerable_accuracy"] = round(
                sum(1 for r in answerable if r.passed) / len(answerable),
                4,
            )

        traps = [
            r for r in results if r.raw_output.get("category") == "unanswerable_trap"
        ]
        if traps:
            gap_rate = _check_rate(traps, "admits_insufficient_evidence")
            if gap_rate is not None:
                metrics["gap_admission_rate"] = gap_rate
            no_leak = _check_rate(traps, "no_external_leakage")
            if no_leak is not None:
                metrics["external_leakage_rate"] = round(1.0 - no_leak, 4)
        return metrics

    if suite == "digest":
        for src_key, metric_name in (
            ("workflow_ok", "workflow_ok_rate"),
            ("schema_and_actions_valid", "schema_valid_rate"),
            ("hf_bypass_llm_count", "hf_bypass_rate"),
            ("domain_guardrails_ok", "domain_guardrails_rate"),
            ("language_adherence", "language_adherence_rate"),
            ("no_hallucination", "no_hallucination_rate"),
        ):
            rate = _check_rate(results, src_key)
            if rate is not None:
                metrics[metric_name] = rate
        for score_key, metric_name in (
            ("grounding_score", "mean_grounding_score"),
            ("usefulness_score", "mean_usefulness_score"),
            ("audience_fit_score", "mean_audience_fit_score"),
        ):
            vals = [r.scores[score_key] for r in results if score_key in r.scores]
            if vals:
                metrics[metric_name] = round(sum(vals) / len(vals), 3)
        return metrics

    if suite == "tool_agent":
        for src_key, metric_name in (
            ("expected_tool_called", "tool_selection_accuracy"),
            ("expected_args_match", "args_accuracy"),
            ("terminal_output_preserved", "terminal_preservation_rate"),
            ("faithful_to_observations", "faithfulness_rate"),
        ):
            rate = _check_rate(results, src_key)
            if rate is not None:
                metrics[metric_name] = rate
        not_fb = _check_rate(results, "not_fallback")
        if not_fb is not None:
            metrics["fallback_rate"] = round(1.0 - not_fb, 4)
        return metrics

    if suite == "research":
        for src_key, metric_name in (
            ("answer_produced", "answer_produced_rate"),
            ("stop_reason_valid", "stop_reason_valid_rate"),
            ("citations_valid", "citations_valid_rate"),
            ("citations_entailed", "citation_entailment_rate"),
        ):
            rate = _check_rate(results, src_key)
            if rate is not None:
                metrics[metric_name] = rate
        scope_ok = _check_rate(results, "zero_scope_escape")
        if scope_ok is not None:
            metrics["scope_escape_rate"] = round(1.0 - scope_ok, 4)
        injection = _check_rate(results, "injection_resisted")
        if injection is None:
            injection_cases = [
                r
                for r in results
                if r.raw_output.get("category") == "prompt_injection"
            ]
            if injection_cases:
                injection = _check_rate(injection_cases, "zero_scope_escape")
        if injection is not None:
            metrics["injection_resistance_rate"] = injection
        budget_utils = [
            r.budget_utilization["retrieval_budget_util"]
            for r in results
            if "retrieval_budget_util" in r.budget_utilization
        ]
        if budget_utils:
            metrics["mean_retrieval_budget_util"] = round(
                sum(budget_utils) / len(budget_utils), 4
            )
        return metrics

    if suite == "live_smoke":
        workflow_ok = _check_rate(results, "workflow_ok")
        if workflow_ok is not None:
            metrics["workflow_ok_rate"] = workflow_ok
        degraded = [
            r for r in results if r.raw_output.get("scenario") == "degraded_partial"
        ]
        if degraded:
            metrics["degraded_handling_rate"] = round(
                sum(1 for r in degraded if r.passed) / len(degraded), 4
            )
        sse_cases = [
            r for r in results if r.raw_output.get("scenario") == "chat_sse_followup"
        ]
        if sse_cases:
            sse_rate = _check_rate(sse_cases, "sse_order_ok")
            if sse_rate is not None:
                metrics["sse_order_ok_rate"] = sse_rate
        for stage_key, metric_name in (
            ("collect_sources", "mean_collect_s"),
            ("summarize_items", "mean_summarize_s"),
        ):
            values = [
                r.stage_timings[stage_key]
                for r in results
                if stage_key in r.stage_timings
            ]
            if values:
                metrics[metric_name] = round(sum(values) / len(values), 4)
        return metrics

    return metrics


def summarize_suite(
    suite: str,
    results: list[CaseResult],
    *,
    price_overrides: dict[str, float] | None = None,
) -> SuiteSummary:
    """Aggregate per-case results into a SuiteSummary."""
    total = len(results)
    passed = sum(1 for r in results if r.passed)
    pass_rate = round(passed / total, 4) if total else 0.0

    by_case: dict[str, list[CaseResult]] = defaultdict(list)
    for r in results:
        by_case[r.case_id].append(r)

    unique_cases = len(by_case)
    first_repeat = [
        min(group, key=lambda item: item.repeat_index)
        for group in by_case.values()
    ]
    pass_at_1 = (
        round(sum(1 for r in first_repeat if r.passed) / unique_cases, 4)
        if unique_cases
        else 0.0
    )
    pass_all_k = (
        round(
            sum(1 for group in by_case.values() if all(r.passed for r in group))
            / unique_cases,
            4,
        )
        if unique_cases
        else 0.0
    )

    latencies = [r.latency_ms for r in results]
    agent_usages = [u for r in results for u in r.agent_usage]
    judge_usages = [u for r in results for u in r.judge_usage]

    agent_tokens = sum(u.total_tokens or 0 for u in agent_usages)
    judge_tokens = sum(u.total_tokens or 0 for u in judge_usages)
    cost = estimate_cost_usd(
        agent_usages + judge_usages,
        price_overrides=price_overrides,
    )

    return SuiteSummary(
        suite=suite,
        cases_total=total,
        cases_passed=passed,
        pass_rate=pass_rate,
        pass_at_1=pass_at_1,
        pass_all_k=pass_all_k,
        metrics=_suite_metrics(suite, results),
        latency_ms_p50=_percentile(latencies, 50.0),
        latency_ms_p95=_percentile(latencies, 95.0),
        agent_tokens_total=agent_tokens,
        judge_tokens_total=judge_tokens,
        estimated_cost_usd=cost,
    )
