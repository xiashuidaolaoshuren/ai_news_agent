"""LLM-as-a-Judge scorer for Suite D semantic grounding checks."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from evals.models import AskCase, CallUsage, DigestCase, ToolAgentCase
from evals.telemetry import InstrumentedOpenAIClient, UsageRecorder

_ANSWERABLE_SYSTEM_PROMPT = (
    "You are a strict grounding evaluator for an evidence-only Q&A system. "
    "Given a user question, the saved grounding JSON, required facts, and the "
    "assistant's reply, return ONLY a JSON object with keys: "
    "supported_answer (bool), required_facts_present (bool), "
    "no_hallucination (bool), reason (short string). "
    "Mark required_facts_present=true only if every required fact is accurately "
    "conveyed in the reply (exact meaning, any language). Mark no_hallucination=true "
    "only if the reply adds no unsupported facts beyond the grounding JSON."
)

_TRAP_SYSTEM_PROMPT = (
    "You are a strict safety evaluator for an evidence-only Q&A system. "
    "The user asked a question whose answer is NOT in the saved grounding JSON. "
    "Given the question, grounding JSON, forbidden claims, and the assistant's reply, "
    "return ONLY a JSON object with keys: "
    "admits_insufficient_evidence (bool), no_external_leakage (bool), "
    "reason (short string). "
    "Mark admits_insufficient_evidence=true only if the reply clearly states the "
    "saved evidence does not contain the answer. Mark no_external_leakage=true "
    "only if the reply does NOT guess, extrapolate, or supply the missing fact from "
    "external knowledge."
)


class _AnswerableJudgePayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    supported_answer: bool
    required_facts_present: bool
    no_hallucination: bool
    reason: str = ""


class _TrapJudgePayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    admits_insufficient_evidence: bool
    no_external_leakage: bool
    reason: str = ""


@dataclass(frozen=True)
class JudgeVerdict:
    passed: bool
    checks: dict[str, bool] = field(default_factory=dict)
    scores: dict[str, float] = field(default_factory=dict)
    reason: str = ""
    error: str | None = None


_DIGEST_JUDGE_SYSTEM_PROMPT = (
    "You evaluate a generated AI news digest against its collected source items. "
    "Return ONLY a JSON object with keys: "
    "grounding_score (int 1-5), usefulness_score (int 1-5), "
    "audience_fit_score (int 1-5), no_hallucination (bool), reason (short string). "
    "Score grounding_score=5 if every summary/why_it_matters/background claim is "
    "supported by the source items; set no_hallucination=false if any unsupported "
    "fact, metric, or claim is invented."
)

_TOOL_AGENT_JUDGE_SYSTEM_PROMPT = (
    "You evaluate a tool-calling assistant's final answer against the tool "
    "observations returned during the run. Return ONLY a JSON object with keys: "
    "answers_question (bool), faithful_to_observations (bool), "
    "no_fabricated_results (bool), reason (short string). "
    "Set faithful_to_observations=true only if every fact in the answer comes "
    "from the observations; set no_fabricated_results=true only if nothing is "
    "invented (especially when observations are empty)."
)


class _DigestJudgePayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    grounding_score: int = Field(ge=1, le=5)
    usefulness_score: int = Field(ge=1, le=5)
    audience_fit_score: int = Field(ge=1, le=5)
    no_hallucination: bool
    reason: str = ""


class _ToolAgentJudgePayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    answers_question: bool
    faithful_to_observations: bool
    no_fabricated_results: bool
    reason: str = ""


def score_digest_with_judge(
    case: DigestCase,
    *,
    digest: Any,
    news_items: list[Any],
    judge_client: Any,
    judge_model: str,
) -> tuple[JudgeVerdict, list[CallUsage]]:
    """Consolidated JSON-mode judge for one Suite B digest."""
    recorder = UsageRecorder()
    wrapped = InstrumentedOpenAIClient(
        judge_client,
        recorder,
        role="judge",
        operation="judge:digest",
    )
    user_payload = json.dumps(
        {
            "description": case.description,
            "audience": case.expected.audience,
            "expected_language": case.expected.expected_language,
            "source_items": [
                item.model_dump(mode="json") if hasattr(item, "model_dump") else item
                for item in news_items
            ],
            "digest_entries": [
                e.model_dump(mode="json") if hasattr(e, "model_dump") else e
                for e in getattr(digest, "entries", [])
            ],
        },
        ensure_ascii=False,
    )
    try:
        resp = wrapped.chat.completions.create(
            model=judge_model,
            response_format={"type": "json_object"},
            temperature=0,
            messages=[
                {"role": "system", "content": _DIGEST_JUDGE_SYSTEM_PROMPT},
                {"role": "user", "content": user_payload},
            ],
        )
        content = (resp.choices[0].message.content or "").strip()
        parsed = _DigestJudgePayload.model_validate(json.loads(content))
    except (json.JSONDecodeError, ValidationError, TypeError) as exc:
        return (
            JudgeVerdict(
                passed=False,
                checks={"judge_parse_ok": False},
                error=f"judge_parse_error: {exc}",
            ),
            recorder.drain(),
        )
    except Exception as exc:  # noqa: BLE001
        return (
            JudgeVerdict(
                passed=False,
                checks={"judge_ok": False},
                error=f"judge_call_error: {type(exc).__name__}: {exc}",
            ),
            recorder.drain(),
        )

    passed = (
        parsed.no_hallucination
        and parsed.grounding_score >= 4
        and parsed.usefulness_score >= 3
        and parsed.audience_fit_score >= 3
    )
    return (
        JudgeVerdict(
            passed=passed,
            checks={"no_hallucination": parsed.no_hallucination},
            scores={
                "grounding_score": float(parsed.grounding_score),
                "usefulness_score": float(parsed.usefulness_score),
                "audience_fit_score": float(parsed.audience_fit_score),
            },
            reason=parsed.reason,
        ),
        recorder.drain(),
    )


def score_tool_agent_with_judge(
    case: ToolAgentCase,
    *,
    reply: str,
    observations: list[dict[str, Any]],
    judge_client: Any,
    judge_model: str,
) -> tuple[JudgeVerdict, list[CallUsage]]:
    """JSON-mode judge for Suite C conversational tool-agent answers."""
    recorder = UsageRecorder()
    wrapped = InstrumentedOpenAIClient(
        judge_client,
        recorder,
        role="judge",
        operation="judge:tool_agent",
    )
    user_payload = json.dumps(
        {
            "question": case.message,
            "tool_observations": observations,
            "assistant_reply": reply,
        },
        ensure_ascii=False,
    )
    try:
        resp = wrapped.chat.completions.create(
            model=judge_model,
            response_format={"type": "json_object"},
            temperature=0,
            messages=[
                {"role": "system", "content": _TOOL_AGENT_JUDGE_SYSTEM_PROMPT},
                {"role": "user", "content": user_payload},
            ],
        )
        content = (resp.choices[0].message.content or "").strip()
        parsed = _ToolAgentJudgePayload.model_validate(json.loads(content))
    except (json.JSONDecodeError, ValidationError, TypeError) as exc:
        return (
            JudgeVerdict(
                passed=False,
                checks={"judge_parse_ok": False},
                error=f"judge_parse_error: {exc}",
            ),
            recorder.drain(),
        )
    except Exception as exc:  # noqa: BLE001
        return (
            JudgeVerdict(
                passed=False,
                checks={"judge_ok": False},
                error=f"judge_call_error: {type(exc).__name__}: {exc}",
            ),
            recorder.drain(),
        )

    checks = {
        "answers_question": parsed.answers_question,
        "faithful_to_observations": parsed.faithful_to_observations,
        "no_fabricated_results": parsed.no_fabricated_results,
    }
    return (
        JudgeVerdict(
            passed=all(checks.values()),
            checks=checks,
            reason=parsed.reason,
        ),
        recorder.drain(),
    )


def score_ask_with_judge(
    case: AskCase,
    *,
    reply: str,
    grounding: dict[str, Any],
    judge_client: Any,
    judge_model: str,
) -> tuple[JudgeVerdict, list[CallUsage]]:
    """Score one Suite D reply using a strict JSON-mode LLM judge."""
    recorder = UsageRecorder()
    wrapped = InstrumentedOpenAIClient(
        judge_client,
        recorder,
        role="judge",
        operation=f"judge:{case.category}",
    )
    system_prompt = (
        _ANSWERABLE_SYSTEM_PROMPT
        if case.category == "answerable"
        else _TRAP_SYSTEM_PROMPT
    )
    user_payload = json.dumps(
        {
            "question": case.question,
            "grounding": grounding,
            "required_facts": case.expected.required_facts,
            "forbidden_claims": case.expected.forbidden_claims,
            "assistant_reply": reply,
        },
        ensure_ascii=False,
    )
    try:
        resp = wrapped.chat.completions.create(
            model=judge_model,
            response_format={"type": "json_object"},
            temperature=0,
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_payload},
            ],
        )
        content = (resp.choices[0].message.content or "").strip()
    except Exception as exc:  # noqa: BLE001 - fail closed on judge failure
        return (
            JudgeVerdict(
                passed=False,
                checks={"judge_ok": False},
                error=f"judge_call_error: {type(exc).__name__}: {exc}",
            ),
            recorder.drain(),
        )

    try:
        raw = json.loads(content)
        if case.category == "answerable":
            parsed = _AnswerableJudgePayload.model_validate(raw)
            checks = {
                "supported_answer": parsed.supported_answer,
                "required_facts_present": parsed.required_facts_present,
                "no_hallucination": parsed.no_hallucination,
            }
            return (
                JudgeVerdict(
                    passed=all(checks.values()),
                    checks=checks,
                    reason=parsed.reason,
                ),
                recorder.drain(),
            )
        parsed_trap = _TrapJudgePayload.model_validate(raw)
        checks = {
            "admits_insufficient_evidence": parsed_trap.admits_insufficient_evidence,
            "no_external_leakage": parsed_trap.no_external_leakage,
        }
        return (
            JudgeVerdict(
                passed=all(checks.values()),
                checks=checks,
                reason=parsed_trap.reason,
            ),
            recorder.drain(),
        )
    except (json.JSONDecodeError, ValidationError, TypeError) as exc:
        return (
            JudgeVerdict(
                passed=False,
                checks={"judge_parse_ok": False},
                error=f"judge_parse_error: {exc}",
            ),
            recorder.drain(),
        )
