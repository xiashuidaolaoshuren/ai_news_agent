"""Offline unit tests for evals.models and evals.telemetry."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from evals.models import CallUsage
from evals.telemetry import (
    InstrumentedAsyncOpenAIClient,
    InstrumentedOpenAIClient,
    InstrumentedToolCallModel,
    ToolTraceRecorder,
    UsageRecorder,
    estimate_cost_usd,
)


class _FakeCompletions:
    def __init__(self, *, response: Any = None, exc: Exception | None = None) -> None:
        self._response = response
        self._exc = exc
        self.calls: list[dict[str, Any]] = []

    def create(self, *args: Any, **kwargs: Any) -> Any:
        self.calls.append({"args": args, "kwargs": kwargs})
        if self._exc is not None:
            raise self._exc
        return self._response


class _FakeClient:
    def __init__(self, completions: _FakeCompletions) -> None:
        self.chat = SimpleNamespace(completions=completions)


def test_instrumented_client_records_usage_and_latency() -> None:
    response = SimpleNamespace(
        usage=SimpleNamespace(prompt_tokens=120, completion_tokens=45, total_tokens=165),
        choices=[SimpleNamespace(message=SimpleNamespace(content='{"intent": "digest"}'))],
    )
    inner = _FakeClient(_FakeCompletions(response=response))
    recorder = UsageRecorder()
    client = InstrumentedOpenAIClient(inner, recorder, role="agent", operation="interpret")

    got = client.chat.completions.create(
        model="gpt-4o-mini",
        messages=[{"role": "user", "content": "hi"}],
    )

    assert got is response
    assert len(recorder.calls) == 1
    call = recorder.calls[0]
    assert call.role == "agent"
    assert call.operation == "interpret"
    assert call.model == "gpt-4o-mini"
    assert call.prompt_tokens == 120
    assert call.completion_tokens == 45
    assert call.total_tokens == 165
    assert call.latency_ms >= 0.0
    assert call.error is None


def test_instrumented_client_handles_missing_usage_object() -> None:
    response = SimpleNamespace(choices=[])
    inner = _FakeClient(_FakeCompletions(response=response))
    recorder = UsageRecorder()
    client = InstrumentedOpenAIClient(inner, recorder, role="judge")

    client.chat.completions.create(model="gpt-4o-mini", messages=[])

    assert len(recorder.calls) == 1
    call = recorder.calls[0]
    assert call.role == "judge"
    assert call.prompt_tokens is None
    assert call.completion_tokens is None
    assert call.total_tokens is None
    assert call.error is None


def test_instrumented_client_records_exception_and_reraises() -> None:
    inner = _FakeClient(_FakeCompletions(exc=RuntimeError("boom")))
    recorder = UsageRecorder()
    client = InstrumentedOpenAIClient(inner, recorder, role="agent")

    with pytest.raises(RuntimeError, match="boom"):
        client.chat.completions.create(model="gpt-4o-mini", messages=[])

    assert len(recorder.calls) == 1
    call = recorder.calls[0]
    assert call.error == "RuntimeError: boom"
    assert call.latency_ms >= 0.0


def test_usage_recorder_snapshot_and_reset() -> None:
    response = SimpleNamespace(
        usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5, total_tokens=15)
    )
    inner = _FakeClient(_FakeCompletions(response=response))
    recorder = UsageRecorder()
    client = InstrumentedOpenAIClient(inner, recorder, role="agent")

    client.chat.completions.create(model="gpt-4o-mini", messages=[])
    snap = recorder.drain()
    assert len(snap) == 1
    assert recorder.calls == []


def test_estimate_cost_usd_known_unknown_and_overrides() -> None:
    usages = [
        CallUsage(
            role="agent",
            operation="ask",
            model="gpt-4o-mini",
            latency_ms=10.0,
            prompt_tokens=1_000_000,
            completion_tokens=1_000_000,
            total_tokens=2_000_000,
        )
    ]
    known_cost = estimate_cost_usd(usages)
    assert known_cost is not None
    assert known_cost == pytest.approx(0.75)

    unknown = [
        CallUsage(
            role="agent",
            operation="ask",
            model="custom-unknown-model",
            latency_ms=10.0,
            prompt_tokens=1000,
            completion_tokens=500,
            total_tokens=1500,
        )
    ]
    assert estimate_cost_usd(unknown) is None

    overridden = estimate_cost_usd(
        unknown,
        price_overrides={"input_per_1m": 2.0, "output_per_1m": 4.0},
    )
    assert overridden == pytest.approx(0.004)


def test_instrumented_tool_call_model_captures_usage_and_trace() -> None:
    class _FakeInnerToolModel:
        def __init__(self, responses: list[Any], *, exc: Exception | None = None) -> None:
            self._responses = list(responses)
            self._exc = exc
            self.bound_tools: list[Any] = []

        def bind_tools(self, tools: Any) -> _FakeInnerToolModel:
            cloned = _FakeInnerToolModel(self._responses, exc=self._exc)
            cloned.bound_tools = list(tools)
            return cloned

        async def ainvoke(self, messages: Any) -> Any:
            if self._exc is not None:
                raise self._exc
            return self._responses.pop(0)

    first_ai = AIMessage(
        content="",
        tool_calls=[{"name": "load_latest_digest", "args": {}, "id": "call_1"}],
        usage_metadata={"input_tokens": 50, "output_tokens": 20, "total_tokens": 70},
    )
    second_ai = AIMessage(
        content="The top item is LangGraph.",
        usage_metadata={"input_tokens": 110, "output_tokens": 15, "total_tokens": 125},
    )
    recorder = UsageRecorder()
    trace = ToolTraceRecorder()
    wrapped = InstrumentedToolCallModel(
        _FakeInnerToolModel([first_ai, second_ai]),
        recorder,
        trace,
        model_name="gpt-4o-mini",
    )
    bound = wrapped.bind_tools(["tool_a"])

    async def _run() -> None:
        r1 = await bound.ainvoke([HumanMessage(content="Summarize")])
        assert r1 is first_ai
        r2 = await bound.ainvoke(
            [
                HumanMessage(content="Summarize"),
                first_ai,
                ToolMessage(content='{"status": "ok"}', tool_call_id="call_1", name="load_latest_digest"),
            ]
        )
        assert r2 is second_ai

    asyncio.run(_run())

    assert len(recorder.calls) == 2
    assert recorder.calls[0].role == "agent"
    assert recorder.calls[0].operation == "tool_agent"
    assert recorder.calls[0].prompt_tokens == 50
    assert recorder.calls[0].completion_tokens == 20
    assert recorder.calls[0].total_tokens == 70
    assert recorder.calls[1].total_tokens == 125
    assert [tc["name"] for tc in trace.tool_calls] == ["load_latest_digest"]
    assert len(trace.observations) == 1
    assert trace.observations[0]["tool_call_id"] == "call_1"
    assert trace.final_content == "The top item is LangGraph."

    err_recorder = UsageRecorder()
    err_trace = ToolTraceRecorder()
    err_wrapped = InstrumentedToolCallModel(
        _FakeInnerToolModel([], exc=RuntimeError("tool_boom")),
        err_recorder,
        err_trace,
        model_name="gpt-4o-mini",
    )
    with pytest.raises(RuntimeError, match="tool_boom"):
        asyncio.run(err_wrapped.ainvoke([HumanMessage(content="hi")]))
    assert len(err_recorder.calls) == 1
    assert err_recorder.calls[0].error == "RuntimeError: tool_boom"


class _FakeAsyncCompletions:
    def __init__(self, *, response: Any = None, exc: Exception | None = None) -> None:
        self._response = response
        self._exc = exc
        self.calls: list[dict[str, Any]] = []

    async def create(self, *args: Any, **kwargs: Any) -> Any:
        self.calls.append({"args": args, "kwargs": kwargs})
        if self._exc is not None:
            raise self._exc
        return self._response


class _FakeAsyncClient:
    def __init__(self, completions: _FakeAsyncCompletions) -> None:
        self.chat = SimpleNamespace(completions=completions)


def test_instrumented_async_client_records_usage_and_latency() -> None:
    response = SimpleNamespace(
        usage=SimpleNamespace(prompt_tokens=300, completion_tokens=80, total_tokens=380),
        choices=[SimpleNamespace(message=SimpleNamespace(content='{"action": "stop"}'))],
    )
    inner = _FakeAsyncClient(_FakeAsyncCompletions(response=response))
    recorder = UsageRecorder()
    client = InstrumentedAsyncOpenAIClient(
        inner, recorder, role="agent", operation="research"
    )

    got = asyncio.run(
        client.chat.completions.create(
            model="deepseek-flash",
            messages=[{"role": "user", "content": "hi"}],
        )
    )

    assert got is response
    assert len(recorder.calls) == 1
    call = recorder.calls[0]
    assert call.role == "agent"
    assert call.operation == "research"
    assert call.model == "deepseek-flash"
    assert call.prompt_tokens == 300
    assert call.completion_tokens == 80
    assert call.total_tokens == 380
    assert call.latency_ms >= 0.0
    assert call.error is None


def test_instrumented_async_client_handles_missing_usage() -> None:
    response = SimpleNamespace(choices=[])
    inner = _FakeAsyncClient(_FakeAsyncCompletions(response=response))
    recorder = UsageRecorder()
    client = InstrumentedAsyncOpenAIClient(inner, recorder, role="agent")

    asyncio.run(client.chat.completions.create(model="deepseek-flash", messages=[]))

    assert len(recorder.calls) == 1
    call = recorder.calls[0]
    assert call.prompt_tokens is None
    assert call.completion_tokens is None
    assert call.total_tokens is None
    assert call.error is None


def test_instrumented_async_client_records_exception_and_reraises() -> None:
    inner = _FakeAsyncClient(_FakeAsyncCompletions(exc=RuntimeError("async_boom")))
    recorder = UsageRecorder()
    client = InstrumentedAsyncOpenAIClient(inner, recorder, role="agent")

    with pytest.raises(RuntimeError, match="async_boom"):
        asyncio.run(client.chat.completions.create(model="deepseek-flash", messages=[]))

    assert len(recorder.calls) == 1
    call = recorder.calls[0]
    assert call.error == "RuntimeError: async_boom"
    assert call.latency_ms >= 0.0
