"""CLI entrypoint for the ai_news_agent evaluation benchmark."""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from openai import AsyncOpenAI, OpenAI

from ai_news_agent.env import load_local_env
from ai_news_agent.llm import (
    OpenAIChatModel,
    build_async_research_model,
    build_tool_chat_model,
)

from evals import EVAL_SCHEMA_VERSION
from evals.datasets.loader import (
    load_ask_cases,
    load_digest_cases,
    load_research_cases,
    load_routing_cases,
    load_tool_agent_cases,
)
from evals.diff import compare_with_baseline
from evals.models import CaseResult, RunReport
from evals.runners.ask_about_this import FakeAskModel, run_ask_case
from evals.runners.digest import FakeDigestEvalModel, run_digest_case
from evals.runners.live_smoke import run_live_smoke_suite
from evals.runners.research import FakeResearchModel, run_research_cases
from evals.runners.routing import FakeRoutingModel, run_routing_case
from evals.runners.tool_agent import FakeToolCallModel, run_tool_agent_case
from evals.scoring import summarize_suite
from evals.telemetry import (
    InstrumentedAsyncOpenAIClient,
    InstrumentedOpenAIClient,
    UsageRecorder,
)

_DEFAULT_RUNS_DIR = Path("evals") / "runs"


def _git_sha() -> str | None:
    try:
        out = subprocess.check_output(
            ["git", "rev-parse", "--short", "HEAD"],
            stderr=subprocess.DEVNULL,
            text=True,
        ).strip()
        return out or None
    except Exception:  # noqa: BLE001
        return None


def _build_live_agent_model(
    recorder: UsageRecorder,
    *,
    model_override: str | None = None,
) -> tuple[OpenAIChatModel, str]:
    key = os.environ.get("OPENAI_API_KEY", "").strip()
    if not key:
        raise ValueError("OPENAI_API_KEY is required unless --fake is set")
    base_url = os.environ.get("OPENAI_BASE_URL", "").strip() or None
    model_name = (
        model_override
        or os.environ.get("OPENAI_MODEL", "").strip()
        or "gpt-4o-mini"
    )
    raw_client = OpenAI(api_key=key, base_url=base_url)
    wrapped = InstrumentedOpenAIClient(raw_client, recorder, role="agent")
    return OpenAIChatModel(client=wrapped, model=model_name), model_name


def _build_live_research_model(
    recorder: UsageRecorder,
    *,
    model_override: str | None = None,
) -> tuple[Any, str]:
    key = os.environ.get("OPENAI_API_KEY", "").strip()
    if not key:
        raise ValueError("OPENAI_API_KEY is required unless --fake is set")
    base_url = os.environ.get("OPENAI_BASE_URL", "").strip() or None
    model_name = (
        model_override
        or os.environ.get("OPENAI_MODEL", "").strip()
        or "gpt-4o-mini"
    )

    def _client_factory(**kwargs: Any) -> Any:
        raw_client = AsyncOpenAI(**kwargs)
        return InstrumentedAsyncOpenAIClient(
            raw_client,
            recorder,
            role="agent",
            operation="research",
        )

    model = build_async_research_model(
        api_key=key,
        base_url=base_url,
        model=model_name,
        client_factory=_client_factory,
    )
    return model, model_name


def _build_live_judge_client() -> tuple[OpenAI, str]:
    key = (
        os.environ.get("EVAL_JUDGE_API_KEY", "").strip()
        or os.environ.get("OPENAI_API_KEY", "").strip()
    )
    if not key:
        raise ValueError("OPENAI_API_KEY or EVAL_JUDGE_API_KEY is required for judge")
    base_url = (
        os.environ.get("EVAL_JUDGE_BASE_URL", "").strip()
        or os.environ.get("OPENAI_BASE_URL", "").strip()
        or None
    )
    model_name = (
        os.environ.get("EVAL_JUDGE_MODEL", "").strip()
        or os.environ.get("OPENAI_MODEL", "").strip()
        or "gpt-4o-mini"
    )
    return OpenAI(api_key=key, base_url=base_url), model_name


def _print_summary(report: RunReport) -> None:
    print(f"\n=== Eval Run {report.run_id} (model={report.model}, judge={report.judge_model}) ===")
    for name, summary in report.suites.items():
        cost_str = (
            f"${summary.estimated_cost_usd:.5f}"
            if summary.estimated_cost_usd is not None
            else "n/a"
        )
        print(
            f"[{name}] {summary.cases_passed}/{summary.cases_total} passed "
            f"(pass_rate={summary.pass_rate:.1%}, pass@1={summary.pass_at_1:.1%}, "
            f"pass^k={summary.pass_all_k:.1%}) | "
            f"p50={summary.latency_ms_p50:.1f}ms p95={summary.latency_ms_p95:.1f}ms | "
            f"agent_tok={summary.agent_tokens_total} judge_tok={summary.judge_tokens_total} "
            f"cost={cost_str}"
        )
        if summary.metrics:
            metrics_fmt = ", ".join(f"{k}={v:.3f}" for k, v in summary.metrics.items())
            print(f"  metrics: {metrics_fmt}")
    failures = [c for c in report.cases if not c.passed]
    if failures:
        print(f"\nFailed cases ({len(failures)}):")
        for c in failures[:15]:
            note_str = "; ".join(c.notes[:2]) if c.notes else "check failed"
            print(f"  - {c.suite}/{c.case_id} (r{c.repeat_index}): {note_str}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m evals")
    sub = parser.add_subparsers(dest="command", required=True)
    run_p = sub.add_parser("run", help="Run evaluation suites")
    run_p.add_argument(
        "--suite",
        choices=["all", "routing", "digest", "tool_agent", "ask", "research"],
        default="all",
        help="Which suite to run (default: all)",
    )
    run_p.add_argument("--repeats", type=int, default=1, help="Repeats per case (default: 1)")
    run_p.add_argument("--fake", action="store_true", help="Use offline fake models")
    run_p.add_argument(
        "--no-judge",
        action="store_true",
        help="Skip LLM judge in digest/tool_agent/ask/research suites",
    )
    run_p.add_argument(
        "--live",
        action="store_true",
        help="Run Tier 2 live smoke scenarios instead of Tier 1 suites",
    )
    run_p.add_argument(
        "--live-scenarios",
        default=None,
        help="Comma-separated live smoke scenario names to run",
    )
    run_p.add_argument(
        "--include-optional-sources",
        action="store_true",
        help="Include credentialed Zhihu/Bilibili live smoke scenarios",
    )
    run_p.add_argument("--model", default=None, help="Override agent model name")
    run_p.add_argument("--compare", type=Path, default=None, help="Baseline JSON to diff against")
    run_p.add_argument("--save-baseline", type=Path, default=None, help="Write report to baseline path")
    run_p.add_argument("--strict", action="store_true", help="Fail on soft warnings too")
    run_p.add_argument("--output-dir", type=Path, default=_DEFAULT_RUNS_DIR)
    run_p.add_argument("--price-input", type=float, default=None, help="USD per 1M input tokens")
    run_p.add_argument("--price-output", type=float, default=None, help="USD per 1M output tokens")
    return parser


def main(argv: list[str] | None = None) -> int:
    load_local_env()
    args = build_parser().parse_args(argv)
    if args.command != "run":
        return 2

    repeats = max(1, int(args.repeats))
    recorder = UsageRecorder()

    price_overrides: dict[str, float] | None = None
    if args.price_input is not None and args.price_output is not None:
        price_overrides = {
            "input_per_1m": float(args.price_input),
            "output_per_1m": float(args.price_output),
        }

    if args.live:
        if args.fake:
            smoke_model: Any = FakeDigestEvalModel()
            smoke_chat_model: Any = FakeAskModel()
            smoke_model_name = "fake"
        else:
            smoke_model, smoke_model_name = _build_live_agent_model(
                recorder, model_override=args.model
            )
            smoke_chat_model = smoke_model
        scenarios: list[str] | None = None
        if args.live_scenarios:
            scenarios = [
                name.strip()
                for name in args.live_scenarios.split(",")
                if name.strip()
            ]
        live_results = run_live_smoke_suite(
            fake=args.fake,
            model=smoke_model,
            chat_model=smoke_chat_model,
            scenarios=scenarios,
            include_optional_sources=args.include_optional_sources,
            recorder=recorder,
        )
        live_summary = summarize_suite(
            "live_smoke", live_results, price_overrides=price_overrides
        )
        now = datetime.now(UTC)
        run_id = now.strftime("%Y%m%dT%H%M%SZ")
        report = RunReport(
            schema_version=EVAL_SCHEMA_VERSION,
            run_id=run_id,
            created_at=now.isoformat(),
            git_sha=_git_sha(),
            model=smoke_model_name,
            judge_model=None,
            repeats=1,
            suites={"live_smoke": live_summary},
            cases=live_results,
        )
        args.output_dir.mkdir(parents=True, exist_ok=True)
        out_file = args.output_dir / f"live-{run_id}.json"
        out_file.write_text(report.model_dump_json(indent=2), encoding="utf-8")
        _print_summary(report)
        print(f"\nReport saved: {out_file}")
        return 0

    if args.fake:
        routing_model: Any = FakeRoutingModel()
        digest_model: Any = FakeDigestEvalModel()
        tool_model: Any = FakeToolCallModel()
        ask_model: Any = FakeAskModel()
        research_model: Any = FakeResearchModel()
        model_name = "fake"
    else:
        live_model, model_name = _build_live_agent_model(
            recorder, model_override=args.model
        )
        routing_model = live_model
        digest_model = live_model
        ask_model = live_model
        tool_model = (
            build_tool_chat_model(model=model_name)
            if args.suite in ("all", "tool_agent")
            else None
        )
        research_model = (
            _build_live_research_model(recorder, model_override=args.model)[0]
            if args.suite in ("all", "research")
            else None
        )

    judge_client: Any | None = None
    judge_model_name: str | None = None
    if (
        not args.no_judge
        and not args.fake
        and args.suite in ("all", "digest", "tool_agent", "ask", "research")
    ):
        judge_client, judge_model_name = _build_live_judge_client()

    all_cases: list[CaseResult] = []
    suites: dict[str, Any] = {}

    if args.suite in ("all", "routing"):
        routing_cases = load_routing_cases()
        routing_results: list[CaseResult] = []
        for rep in range(repeats):
            for case in routing_cases:
                routing_results.append(
                    run_routing_case(
                        case,
                        model=routing_model,
                        recorder=recorder,
                        repeat_index=rep,
                    )
                )
        all_cases.extend(routing_results)
        suites["routing"] = summarize_suite(
            "routing", routing_results, price_overrides=price_overrides
        )

    if args.suite in ("all", "digest"):
        digest_cases = load_digest_cases()
        digest_results: list[CaseResult] = []
        for rep in range(repeats):
            for case in digest_cases:
                digest_results.append(
                    run_digest_case(
                        case,
                        model=digest_model,
                        recorder=recorder,
                        judge_client=judge_client,
                        judge_model=judge_model_name,
                        repeat_index=rep,
                    )
                )
        all_cases.extend(digest_results)
        suites["digest"] = summarize_suite(
            "digest", digest_results, price_overrides=price_overrides
        )

    if args.suite in ("all", "tool_agent"):
        tool_cases = load_tool_agent_cases()
        tool_results: list[CaseResult] = []
        for rep in range(repeats):
            for case in tool_cases:
                tool_results.append(
                    run_tool_agent_case(
                        case,
                        tool_model=tool_model,
                        recorder=recorder,
                        judge_client=judge_client,
                        judge_model=judge_model_name,
                        repeat_index=rep,
                    )
                )
        all_cases.extend(tool_results)
        suites["tool_agent"] = summarize_suite(
            "tool_agent", tool_results, price_overrides=price_overrides
        )

    if args.suite in ("all", "ask"):
        ask_cases = load_ask_cases()
        ask_results: list[CaseResult] = []
        for rep in range(repeats):
            for case in ask_cases:
                ask_results.append(
                    run_ask_case(
                        case,
                        chat_model=ask_model,
                        recorder=recorder,
                        judge_client=judge_client,
                        judge_model=judge_model_name,
                        repeat_index=rep,
                    )
                )
        all_cases.extend(ask_results)
        suites["ask"] = summarize_suite(
            "ask", ask_results, price_overrides=price_overrides
        )

    if args.suite in ("all", "research"):
        research_cases = load_research_cases()
        research_results = run_research_cases(
            ((case, rep) for rep in range(repeats) for case in research_cases),
            research_model=research_model,
            recorder=recorder,
            judge_client=judge_client,
            judge_model=judge_model_name,
        )
        all_cases.extend(research_results)
        suites["research"] = summarize_suite(
            "research", research_results, price_overrides=price_overrides
        )

    now = datetime.now(UTC)
    run_id = now.strftime("%Y%m%dT%H%M%SZ")
    report = RunReport(
        schema_version=EVAL_SCHEMA_VERSION,
        run_id=run_id,
        created_at=now.isoformat(),
        git_sha=_git_sha(),
        model=model_name,
        judge_model=judge_model_name,
        repeats=repeats,
        suites=suites,
        cases=all_cases,
    )

    args.output_dir.mkdir(parents=True, exist_ok=True)
    out_file = args.output_dir / f"{run_id}.json"
    out_file.write_text(report.model_dump_json(indent=2), encoding="utf-8")

    if args.save_baseline is not None:
        args.save_baseline.parent.mkdir(parents=True, exist_ok=True)
        args.save_baseline.write_text(report.model_dump_json(indent=2), encoding="utf-8")

    _print_summary(report)
    print(f"\nReport saved: {out_file}")

    if args.compare is not None:
        baseline = RunReport.model_validate_json(args.compare.read_text(encoding="utf-8"))
        diff = compare_with_baseline(report, baseline)
        if diff.soft_warnings:
            print("\nSoft warnings:")
            for w in diff.soft_warnings:
                print(f"  WARN: {w}")
        if diff.hard_failures:
            print("\nHard gate failures:")
            for f in diff.hard_failures:
                print(f"  FAIL: {f}")
            return 1
        if args.strict and diff.soft_warnings:
            return 1

    return 0
