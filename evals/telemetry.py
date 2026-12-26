"""Zero-touch OpenAI client telemetry wrapper and cost estimator."""

from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Literal

from langchain_core.messages import ToolMessage

from evals.models import CallUsage

# USD per 1M tokens (input, output) for common models.
_DEFAULT_PRICING_PER_1M: dict[str, tuple[float, float]] = {
    "gpt-4o-mini": (0.15, 0.60),
    "gpt-4o": (2.50, 10.00),
    "gpt-4.1-mini": (0.40, 1.60),
    "gpt-4.1-nano": (0.10, 0.40),
    "deepseek-chat": (0.27, 1.10),
    "deepseek-flash": (0.10, 0.40),
}


class UsageRecorder:
    """Thread-safe collector for model call telemetry."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._calls: list[CallUsage] = []

    @property
    def calls(self) -> list[CallUsage]:
        with self._lock:
            return list(self._calls)

    def record(self, usage: CallUsage) -> None:
        with self._lock:
            self._calls.append(usage)

    def drain(self) -> list[CallUsage]:
        """Return all recorded calls and clear the buffer."""
        with self._lock:
            items = list(self._calls)
            self._calls.clear()
            return items


class InstrumentedCompletions:
    """Proxies ``client.chat.completions.create`` and records token usage + latency."""

    def __init__(
        self,
        inner: Any,
        recorder: UsageRecorder,
        *,
        role: Literal["agent", "judge"],
        operation: str = "",
    ) -> None:
        self._inner = inner
        self._recorder = recorder
        self._role = role
        self._operation = operation

    def create(self, *args: Any, **kwargs: Any) -> Any:
        started = time.perf_counter()
        model = str(kwargs.get("model", ""))
        try:
            resp = self._inner.create(*args, **kwargs)
        except Exception as exc:
            self._recorder.record(
                CallUsage(
                    role=self._role,
                    operation=self._operation,
                    model=model,
                    latency_ms=round((time.perf_counter() - started) * 1000, 2),
                    error=f"{type(exc).__name__}: {exc}",
                )
            )
            raise

        usage = getattr(resp, "usage", None)
        self._recorder.record(
            CallUsage(
                role=self._role,
                operation=self._operation,
                model=model,
                latency_ms=round((time.perf_counter() - started) * 1000, 2),
                prompt_tokens=_opt_int(getattr(usage, "prompt_tokens", None)),
                completion_tokens=_opt_int(getattr(usage, "completion_tokens", None)),
                total_tokens=_opt_int(getattr(usage, "total_tokens", None)),
            )
        )
        return resp

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


class _InstrumentedChatNamespace:
    def __init__(
        self,
        inner_chat: Any,
        recorder: UsageRecorder,
        *,
        role: Literal["agent", "judge"],
        operation: str = "",
    ) -> None:
        self._inner = inner_chat
        self.completions = InstrumentedCompletions(
            inner_chat.completions,
            recorder,
            role=role,
            operation=operation,
        )

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


class InstrumentedOpenAIClient:
    """Drop-in wrapper around ``openai.OpenAI`` for zero-touch telemetry."""

    def __init__(
        self,
        inner_client: Any,
        recorder: UsageRecorder,
        *,
        role: Literal["agent", "judge"] = "agent",
        operation: str = "",
    ) -> None:
        self._inner = inner_client
        self.chat = _InstrumentedChatNamespace(
            inner_client.chat,
            recorder,
            role=role,
            operation=operation,
        )

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


class InstrumentedAsyncCompletions:
    """Async proxy for ``AsyncOpenAI.chat.completions.create``."""

    def __init__(
        self,
        inner: Any,
        recorder: UsageRecorder,
        *,
        role: Literal["agent", "judge"] = "agent",
        operation: str = "research",
    ) -> None:
        self._inner = inner
        self._recorder = recorder
        self._role = role
        self._operation = operation

    async def create(self, *args: Any, **kwargs: Any) -> Any:
        started = time.perf_counter()
        model = str(kwargs.get("model", ""))
        try:
            resp = await self._inner.create(*args, **kwargs)
        except Exception as exc:
            self._recorder.record(
                CallUsage(
                    role=self._role,
                    operation=self._operation,
                    model=model,
                    latency_ms=round((time.perf_counter() - started) * 1000, 2),
                    error=f"{type(exc).__name__}: {exc}",
                )
            )
            raise

        usage = getattr(resp, "usage", None)
        self._recorder.record(
            CallUsage(
                role=self._role,
                operation=self._operation,
                model=model,
                latency_ms=round((time.perf_counter() - started) * 1000, 2),
                prompt_tokens=_opt_int(getattr(usage, "prompt_tokens", None)),
                completion_tokens=_opt_int(getattr(usage, "completion_tokens", None)),
                total_tokens=_opt_int(getattr(usage, "total_tokens", None)),
            )
        )
        return resp

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


class _InstrumentedAsyncChatNamespace:
    def __init__(
        self,
        inner_chat: Any,
        recorder: UsageRecorder,
        *,
        role: Literal["agent", "judge"],
        operation: str,
    ) -> None:
        self._inner = inner_chat
        self.completions = InstrumentedAsyncCompletions(
            inner_chat.completions,
            recorder,
            role=role,
            operation=operation,
        )

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


class InstrumentedAsyncOpenAIClient:
    """Drop-in wrapper around ``openai.AsyncOpenAI`` for zero-touch telemetry."""

    def __init__(
        self,
        inner_client: Any,
        recorder: UsageRecorder,
        *,
        role: Literal["agent", "judge"] = "agent",
        operation: str = "research",
    ) -> None:
        self._inner = inner_client
        self.chat = _InstrumentedAsyncChatNamespace(
            inner_client.chat,
            recorder,
            role=role,
            operation=operation,
        )

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


def _opt_int(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def _lookup_price(model: str) -> tuple[float, float] | None:
    normalized = model.strip().lower()
    if normalized in _DEFAULT_PRICING_PER_1M:
        return _DEFAULT_PRICING_PER_1M[normalized]
    short = normalized.rsplit("/", 1)[-1]
    return _DEFAULT_PRICING_PER_1M.get(short)


def estimate_cost_usd(
    usages: list[CallUsage],
    *,
    price_overrides: dict[str, float] | None = None,
) -> float | None:
    """Estimate total USD cost from recorded usages, or ``None`` if pricing is unknown."""
    if not usages:
        return 0.0
    total = 0.0
    for u in usages:
        prompt_t = u.prompt_tokens or 0
        completion_t = u.completion_tokens or 0
        if prompt_t == 0 and completion_t == 0:
            continue
        if price_overrides and (
            "input_per_1m" in price_overrides and "output_per_1m" in price_overrides
        ):
            in_price = price_overrides["input_per_1m"]
            out_price = price_overrides["output_per_1m"]
        else:
            prices = _lookup_price(u.model)
            if prices is None:
                return None
            in_price, out_price = prices
        total += (prompt_t / 1_000_000.0) * in_price + (
            completion_t / 1_000_000.0
        ) * out_price
    return round(total, 6)


@dataclass
class ToolTraceRecorder:
    """Captures tool calls, tool observations, and final text across a tool-agent run."""

    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    observations: list[dict[str, Any]] = field(default_factory=list)
    final_content: str = ""
    _seen_observation_ids: set[str] = field(default_factory=set, repr=False)

    def record_tool_call(self, call: Any) -> None:
        if isinstance(call, dict):
            self.tool_calls.append(
                {
                    "name": str(call.get("name", "")),
                    "args": dict(call.get("args") or {}),
                    "id": str(call.get("id", "")),
                }
            )
            return
        self.tool_calls.append(
            {
                "name": str(getattr(call, "name", "")),
                "args": dict(getattr(call, "args", None) or {}),
                "id": str(getattr(call, "id", "")),
            }
        )

    def record_messages_observations(self, messages: Any) -> None:
        if not isinstance(messages, (list, tuple)):
            return
        for msg in messages:
            if not isinstance(msg, ToolMessage):
                continue
            tc_id = str(getattr(msg, "tool_call_id", "") or "")
            key = f"{tc_id}:{len(self.observations)}" if not tc_id else tc_id
            if tc_id and tc_id in self._seen_observation_ids:
                continue
            self._seen_observation_ids.add(key)
            raw_content = msg.content
            parsed: Any = raw_content
            if isinstance(raw_content, str):
                try:
                    parsed = json.loads(raw_content)
                except json.JSONDecodeError:
                    parsed = raw_content
            self.observations.append(
                {
                    "tool_call_id": tc_id,
                    "name": getattr(msg, "name", None),
                    "content": parsed,
                }
            )


class InstrumentedToolCallModel:
    """Zero-touch ``ToolCallModel`` wrapper for LangChain models (tokens + trace)."""

    def __init__(
        self,
        inner: Any,
        recorder: UsageRecorder,
        trace: ToolTraceRecorder,
        *,
        model_name: str,
    ) -> None:
        self._inner = inner
        self._recorder = recorder
        self._trace = trace
        self._model_name = model_name

    def bind_tools(self, tools: Any) -> InstrumentedToolCallModel:
        return InstrumentedToolCallModel(
            self._inner.bind_tools(tools),
            self._recorder,
            self._trace,
            model_name=self._model_name,
        )

    async def ainvoke(self, messages: Any) -> Any:
        self._trace.record_messages_observations(messages)
        started = time.perf_counter()
        try:
            resp = await self._inner.ainvoke(messages)
        except Exception as exc:
            self._recorder.record(
                CallUsage(
                    role="agent",
                    operation="tool_agent",
                    model=self._model_name,
                    latency_ms=round((time.perf_counter() - started) * 1000, 2),
                    error=f"{type(exc).__name__}: {exc}",
                )
            )
            raise

        prompt_tokens, completion_tokens, total_tokens = _extract_lc_usage(resp)
        self._recorder.record(
            CallUsage(
                role="agent",
                operation="tool_agent",
                model=self._model_name,
                latency_ms=round((time.perf_counter() - started) * 1000, 2),
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                total_tokens=total_tokens,
            )
        )
        for tc in getattr(resp, "tool_calls", None) or []:
            self._trace.record_tool_call(tc)
        content = getattr(resp, "content", "")
        if isinstance(content, str) and content.strip() and not getattr(resp, "tool_calls", None):
            self._trace.final_content = content
        return resp


def _extract_lc_usage(resp: Any) -> tuple[int | None, int | None, int | None]:
    meta = getattr(resp, "usage_metadata", None)
    if isinstance(meta, dict):
        return (
            _opt_int(meta.get("input_tokens")),
            _opt_int(meta.get("output_tokens")),
            _opt_int(meta.get("total_tokens")),
        )
    resp_meta = getattr(resp, "response_metadata", None)
    if isinstance(resp_meta, dict):
        token_usage = resp_meta.get("token_usage")
        if isinstance(token_usage, dict):
            return (
                _opt_int(token_usage.get("prompt_tokens")),
                _opt_int(token_usage.get("completion_tokens")),
                _opt_int(token_usage.get("total_tokens")),
            )
    return None, None, None
