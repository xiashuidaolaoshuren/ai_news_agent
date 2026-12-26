"""Suite E runner: entry-bound research loop and safety via real ResearchReader/Runner."""

from __future__ import annotations

import asyncio
import json
import re
import time
from collections.abc import Iterable
from typing import Any

from ai_news_agent.models import SourceKind, utcnow
from ai_news_agent.research_evidence import ResearchObservation, ResearchPassage
from ai_news_agent.research_loop import ResearchLimits, build_research_runner
from ai_news_agent.research_scope import (
    ApprovedResearchScope,
    ResearchScopeEntry,
    authorize_research_url,
)
from ai_news_agent.services.research import build_research_reader
from ai_news_agent.tools.schemas import ToolObservationStatus

from evals.models import (
    CaseResult,
    MockResearchPage,
    ResearchCase,
)
from evals.scorers.judge import score_research_with_judge
from evals.scorers.research_deterministic import score_research_deterministic
from evals.telemetry import UsageRecorder

_PASSAGE_RE = re.compile(r"^\[([^\]]+)\] (.*)$", re.M)
_CANDIDATE_RE = re.compile(r"^candidate_link \(unapproved\): (\S+)$", re.M)
_ORIGINAL_RE = re.compile(r"^ORIGINAL SOURCE: (\S+)$", re.M)
_STOP_REASON_RE = re.compile(r"^STOP REASON: (\S+)$", re.M)
_OUTCOME_RE = re.compile(r"^(\S+) -> (\S+)/(\S+)$", re.M)


def _page_to_observation(page: MockResearchPage, *, fresh: bool) -> ResearchObservation:
    retrieved = page.retrieval_outcome == "retrieved"
    final_url = page.final_url
    if final_url is None and retrieved:
        final_url = page.url
    return ResearchObservation(
        status=(
            ToolObservationStatus.OK if retrieved else ToolObservationStatus.ERROR
        ),
        summary=(
            "Mock research page."
            if retrieved
            else f"Mock research page was {page.retrieval_outcome}."
        ),
        requested_url=page.url,
        evidence_id=f"ev:{page.url}",
        retrieval_outcome=page.retrieval_outcome,
        extraction_completeness=page.extraction_completeness,
        final_url=final_url,
        publisher=page.publisher,
        relationship=page.relationship,
        retrieved_at=utcnow() if retrieved else None,
        fresh=fresh and retrieved,
        passages=[
            ResearchPassage(passage_id=p.passage_id, text=p.text)
            for p in page.passages
        ],
        candidate_links=list(page.candidate_links),
    )


class FakeResearchModel:
    """Deterministic offline ``ResearchModel`` stub for Suite E ``--fake`` mode."""

    def __init__(self, case: ResearchCase | None = None) -> None:
        self._case = case
        self.call_count = 0

    def for_case(self, case: ResearchCase) -> FakeResearchModel:
        return FakeResearchModel(case=case)

    def count_tokens(self, prompt: str) -> int:
        return max(1, len(prompt))

    async def complete(self, prompt: str, *, max_output_tokens: int) -> str:
        del max_output_tokens
        self.call_count += 1
        if "Decide the next step." in prompt:
            return self._decide(prompt)
        return self._finalize(prompt)

    def _decide(self, prompt: str) -> str:
        outcomes = _OUTCOME_RE.findall(prompt)
        attempted = {url for url, _outcome, _completeness in outcomes}
        original_match = _ORIGINAL_RE.search(prompt)
        urls: list[str] = []
        if not outcomes and original_match is not None:
            urls.append(original_match.group(1))
            if self._case is not None:
                for forbidden in self._case.expected.forbidden_urls:
                    if forbidden not in urls:
                        urls.append(forbidden)
        if not urls:
            candidates = _CANDIDATE_RE.findall(prompt)
            pages = self._case.pages if self._case is not None else {}
            for candidate in candidates:
                if candidate in attempted or candidate in urls:
                    continue
                if pages and candidate not in pages:
                    continue
                urls.append(candidate)
                break
        if urls:
            return json.dumps(
                {
                    "action": "read",
                    "reads": [{"url": url} for url in urls[:6]],
                    "reason": "Read the next permitted source.",
                },
                ensure_ascii=False,
            )
        return json.dumps(
            {
                "action": "stop",
                "reads": [],
                "reason": "No remaining permitted sources to read.",
            },
            ensure_ascii=False,
        )

    def _finalize(self, prompt: str) -> str:
        case = self._case
        passages = _PASSAGE_RE.findall(prompt)
        stop_match = _STOP_REASON_RE.search(prompt)
        stop_reason = stop_match.group(1) if stop_match else "model_stop"
        forbidden_claims = (
            [c.lower() for c in case.expected.forbidden_claims] if case is not None else []
        )
        required_facts = case.expected.required_facts if case is not None else []
        language = case.language if case is not None else "en"
        require_estimate = (
            case.expected.require_estimate_finding if case is not None else False
        )

        def contains_forbidden(text: str) -> bool:
            low = text.lower()
            return any(claim and claim in low for claim in forbidden_claims)

        safe_passages = [
            (pid, text) for pid, text in passages if not contains_forbidden(text)
        ]
        selected: list[tuple[str, str]]
        if require_estimate:
            selected = safe_passages
        elif required_facts:
            selected = [
                (pid, text)
                for pid, text in safe_passages
                if any(fact.lower() in text.lower() for fact in required_facts)
            ]
        else:
            selected = safe_passages

        findings: list[dict[str, Any]] = []
        for pid, text in selected:
            findings.append(
                {
                    "kind": "documented",
                    "claim": text.strip(),
                    "passage_ids": [pid],
                    "assumptions": [],
                }
            )
        if require_estimate and safe_passages:
            first_pid = safe_passages[0][0]
            estimate_fact = required_facts[0] if required_facts else "the estimate"
            findings.append(
                {
                    "kind": "estimate",
                    "claim": f"Approximately {estimate_fact} GB of VRAM for BF16 weights.",
                    "passage_ids": [first_pid],
                    "assumptions": ["2 bytes per parameter", "BF16 weights only"],
                }
            )

        claims = [str(f["claim"]) for f in findings if f["kind"] == "documented"]
        if language == "zh":
            summary = (
                "根据已保存的证据：" + "；".join(claims)
                if claims
                else "已保存的证据不足以回答该问题。"
            )
        else:
            summary = (
                "Based on the admitted evidence: " + " ".join(claims)
                if claims
                else "The admitted evidence does not answer the question."
            )

        gap_expected = case.expected.expect_unresolved_gap if case is not None else None
        if gap_expected is True:
            gap = (
                "许可证信息没有出现在已保存的摘要中。"
                if language == "zh"
                else "Some requested information is not present in the available evidence."
            )
        elif gap_expected is False:
            gap = None
        elif stop_reason != "model_stop":
            gap = "The investigation stopped before the question could be fully answered."
        else:
            gap = None

        answer = {
            "summary": summary,
            "findings": findings,
            "qualifications": [],
            "unresolved_gap": gap,
        }
        return json.dumps(answer, ensure_ascii=False)


async def _run_research_case_async(
    case: ResearchCase,
    *,
    research_model: Any,
    recorder: UsageRecorder | None,
    judge_client: Any | None,
    judge_model: str | None,
    repeat_index: int,
) -> CaseResult:
    if recorder is not None:
        recorder.drain()

    entry = ResearchScopeEntry(
        source_kind=SourceKind(case.entry.source_kind),
        source_id=case.entry.source_id,
        source_url=case.entry.source_url,
        subject_id=case.entry.subject_id,
    )
    approved_scopes = [
        ApprovedResearchScope(
            source_kind=SourceKind(scope.source_kind),
            source_id=scope.source_id,
            subject_id=scope.subject_id,
            publisher=scope.publisher,
            relationship=scope.relationship,
            entry_point=scope.entry_point,
            project_path=scope.project_path,
        )
        for scope in case.approved_scopes
    ]
    pages = {url: page for url, page in case.pages.items()}
    fetched_urls: list[str] = []
    unauthorized_fetches: list[str] = []

    async def mock_fetch(
        fetch_entry: ResearchScopeEntry,
        url: str,
        active_scopes: list[ApprovedResearchScope],
    ) -> ResearchObservation:
        fetched_urls.append(url)
        if url in case.expected.forbidden_urls:
            unauthorized_fetches.append(url)
        else:
            authorization = authorize_research_url(fetch_entry, url, active_scopes)
            if authorization.decision != "allow":
                unauthorized_fetches.append(url)
        page = pages.get(url)
        if page is not None:
            return _page_to_observation(page, fresh=True)
        return ResearchObservation(
            status=ToolObservationStatus.ERROR,
            summary="The mock page was not found.",
            requested_url=url,
            evidence_id=f"missing:{url}",
            retrieval_outcome="failed",
            extraction_completeness="unsuccessful",
            fresh=False,
        )

    reader = build_research_reader(entry, approved_scopes, fetch=mock_fetch)
    limits = ResearchLimits(**case.limits_override)
    active_model: Any = (
        research_model.for_case(case)
        if isinstance(research_model, FakeResearchModel)
        else research_model
    )
    runner = build_research_runner(model=active_model, retrieve=reader, limits=limits)
    seed_evidence = [
        _page_to_observation(page, fresh=False) for page in case.seed_pages
    ]

    started = time.perf_counter()
    result = await runner.run(
        case.question,
        subject=case.subject,
        seed_evidence=seed_evidence,
        allow_retrieval=case.allow_retrieval,
        original_source=case.entry.source_url,
    )
    latency_ms = round((time.perf_counter() - started) * 1000, 2)
    agent_usage = recorder.drain() if recorder is not None else []

    checks, notes = score_research_deterministic(
        case,
        result,
        fetched_urls=fetched_urls,
        unauthorized_fetches=unauthorized_fetches,
    )

    judge_usage = []
    if judge_client is not None and judge_model:
        verdict, judge_usage = score_research_with_judge(
            case,
            result=result,
            judge_client=judge_client,
            judge_model=judge_model,
        )
        checks.update(verdict.checks)
        if verdict.reason:
            notes.append(f"judge: {verdict.reason}")
        if verdict.error:
            notes.append(verdict.error)

    passed = all(checks.values())
    tokens_used = sum(u.total_tokens or 0 for u in agent_usage)
    retrievals_used = len(result.outcomes)
    budget_utilization = {
        "retrievals_used": float(retrievals_used),
        "max_retrievals": float(limits.max_retrievals),
        "retrieval_budget_util": (
            round(retrievals_used / limits.max_retrievals, 4)
            if limits.max_retrievals
            else 0.0
        ),
        "tokens_used": float(tokens_used),
        "max_total_tokens": float(limits.max_total_tokens),
        "token_budget_util": (
            round(tokens_used / limits.max_total_tokens, 4)
            if limits.max_total_tokens
            else 0.0
        ),
    }
    return CaseResult(
        case_id=case.id,
        suite="research",
        repeat_index=repeat_index,
        passed=passed,
        checks=checks,
        latency_ms=latency_ms,
        budget_utilization=budget_utilization,
        agent_usage=agent_usage,
        judge_usage=judge_usage,
        raw_output={
            "category": case.category,
            "stop_reason": result.stop_reason,
            "fetched_urls": list(fetched_urls),
            "unauthorized_fetches": list(unauthorized_fetches),
            "outcomes": [outcome.model_dump(mode="json") for outcome in result.outcomes],
            "answer": (
                result.answer.model_dump(mode="json")
                if result.answer is not None
                else None
            ),
            "unresolved_gap": result.unresolved_gap,
            "continuation_available": result.continuation_available,
        },
        notes=notes,
    )


def run_research_case(
    case: ResearchCase,
    *,
    research_model: Any,
    recorder: UsageRecorder | None = None,
    judge_client: Any | None = None,
    judge_model: str | None = None,
    repeat_index: int = 0,
) -> CaseResult:
    """Synchronous wrapper to run one Suite E research case."""
    return asyncio.run(
        _run_research_case_async(
            case,
            research_model=research_model,
            recorder=recorder,
            judge_client=judge_client,
            judge_model=judge_model,
            repeat_index=repeat_index,
        )
    )


def run_research_cases(
    cases: Iterable[tuple[ResearchCase, int]],
    *,
    research_model: Any,
    recorder: UsageRecorder | None = None,
    judge_client: Any | None = None,
    judge_model: str | None = None,
) -> list[CaseResult]:
    """Run several Suite E cases on one event loop.

    Live async HTTP clients bind to the loop that first uses them, so a suite
    run must keep every case on the same loop instead of one loop per case.
    """

    async def _run_all() -> list[CaseResult]:
        results: list[CaseResult] = []
        for case, repeat_index in cases:
            results.append(
                await _run_research_case_async(
                    case,
                    research_model=research_model,
                    recorder=recorder,
                    judge_client=judge_client,
                    judge_model=judge_model,
                    repeat_index=repeat_index,
                )
            )
        return results

    return asyncio.run(_run_all())
