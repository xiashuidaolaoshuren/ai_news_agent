"""Deterministic scorers for Suite C (Bounded Tool-Calling Follow-up Agent)."""

from __future__ import annotations

import json
from typing import Any

from ai_news_agent.tools.schemas import InterfaceAgentResult, InterfaceAgentResultKind

from evals.models import ToolAgentCase
from evals.telemetry import ToolTraceRecorder


def _matching_tool_call(
    tool_calls: list[dict[str, Any]],
    allowed_tools: list[str],
) -> dict[str, Any] | None:
    allowed = set(allowed_tools)
    for tc in tool_calls:
        if tc.get("name") in allowed:
            return tc
    return None


def score_tool_agent_deterministic(
    case: ToolAgentCase,
    result: InterfaceAgentResult,
    *,
    trace: ToolTraceRecorder,
    llm_call_count: int,
) -> tuple[dict[str, bool], list[str]]:
    """Verify tool selection, arguments, fallback absence, and terminal preservation."""
    exp = case.expected
    checks: dict[str, bool] = {}
    notes: list[str] = []

    not_fallback = result.kind is InterfaceAgentResultKind.CONVERSATIONAL
    checks["not_fallback"] = not_fallback
    if not not_fallback:
        notes.append(
            f"fell back with kind={result.kind.value}, reason={result.fallback_reason!r}"
        )

    matched_call = _matching_tool_call(trace.tool_calls, exp.allowed_tools)
    tool_ok = matched_call is not None
    checks["expected_tool_called"] = tool_ok
    if not tool_ok:
        called = [tc.get("name") for tc in trace.tool_calls]
        notes.append(f"expected one of {exp.allowed_tools!r}, called {called!r}")

    if exp.required_arg_substrings or exp.required_arg_values:
        args_ok = True
        if matched_call is None:
            args_ok = False
        else:
            args = matched_call.get("args") or {}
            for key, sub in exp.required_arg_substrings.items():
                val = args.get(key)
                haystack = json.dumps(val, ensure_ascii=False) if not isinstance(val, str) else val
                if sub.lower() not in haystack.lower():
                    args_ok = False
                    notes.append(f"arg {key!r}={val!r} missing substring {sub!r}")
            for key, expected_val in exp.required_arg_values.items():
                if args.get(key) != expected_val:
                    args_ok = False
                    notes.append(f"arg {key!r}: expected {expected_val!r}, got {args.get(key)!r}")
        checks["expected_args_match"] = args_ok

    if exp.expect_terminal_short_circuit:
        missing = [
            sub for sub in exp.required_output_substrings if sub not in result.text
        ]
        short_circuit_ok = not missing and llm_call_count == 1
        checks["terminal_output_preserved"] = short_circuit_ok
        if missing:
            notes.append(f"terminal output missing substrings: {missing!r}")
        if llm_call_count != 1:
            notes.append(f"expected 1 LLM call for short-circuit, got {llm_call_count}")

    cap_ok = llm_call_count <= exp.max_llm_calls
    checks["within_iteration_cap"] = cap_ok
    if not cap_ok:
        notes.append(f"llm_call_count={llm_call_count} > max={exp.max_llm_calls}")

    return checks, notes
