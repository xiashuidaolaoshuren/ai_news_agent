"""Session-facing research turn results (plan R7).

A research handoff returns the rendered answer together with the record the
completion transaction must save. The record reference is only rendered after
that transaction succeeds, so a provisional answer never claims it was saved.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable

from ai_news_agent.repositories.digest_store import ResearchRecord
from ai_news_agent.research_fetch import fetch_research_source
from ai_news_agent.research_loop import build_research_runner
from ai_news_agent.research_evidence import ResearchObservation
from ai_news_agent.research_scope import (
    ApprovedResearchScope,
    ResearchScopeEntry,
    authorize_research_url,
    canonical_research_url,
)
from ai_news_agent.tools.schemas import ToolObservationStatus


@dataclass(frozen=True)
class ResearchTurn:
    """One research reply: display text plus the record to save atomically."""

    text: str
    record: ResearchRecord | None = None
    continuation_available: bool = False


def research_record_footer(record: ResearchRecord) -> str:
    """Footer naming a saved record; rendered only after a successful commit."""
    reference = f'Research record "{record.request_id}"'
    lines = [
        "",
        "",
        f"{reference}: saved evidence, not freshly checked",
        f'To ask about this saved evidence: {reference}: <question>',
    ]
    if record.continuation_of is not None:
        lines.append(f'Continues research record "{record.continuation_of}".')
    if record.continuation_available:
        lines.append(
            "A separately authorized continuation can investigate the remaining gap."
        )
    return "\n".join(lines)


Fetcher = Callable[
    [ResearchScopeEntry, str, list[ApprovedResearchScope]],
    Awaitable[ResearchObservation],
]


class ResearchReader:
    """One entry-bound read capability.

    Only the saved original page starts out readable. A documentation grant is
    promoted only when its canonical entry point was linked from a successfully
    read original page, and promotion never widens another grant.
    """

    def __init__(
        self,
        entry: ResearchScopeEntry,
        approved_scopes: list[ApprovedResearchScope],
        *,
        fetch: Fetcher,
    ) -> None:
        self._entry = entry
        self._pending_grants = list(approved_scopes)
        self._active_grants: list[ApprovedResearchScope] = []
        self._fetch = fetch

    async def __call__(self, url: str) -> ResearchObservation:
        authorization = authorize_research_url(
            self._entry, url, self._active_scopes()
        )
        if authorization.decision != "allow" or authorization.url is None:
            return _refused(url)
        observation = await self._fetch(
            self._entry, authorization.url, self._active_scopes()
        )
        if (
            authorization.reason == "original_source"
            and _retrieved(observation)
        ):
            self._promote(observation)
        return observation

    def _active_scopes(self) -> list[ApprovedResearchScope]:
        return list(self._active_grants)

    def _promote(self, observation: ResearchObservation) -> None:
        linked = {
            canonical
            for canonical in (
                canonical_research_url(link)
                for link in observation.candidate_links
            )
            if canonical is not None
        }
        remaining: list[ApprovedResearchScope] = []
        for grant in self._pending_grants:
            entry_point = canonical_research_url(grant.entry_point)
            if (
                entry_point is not None
                and entry_point in linked
                and authorize_research_url(self._entry, entry_point, [grant]).decision
                == "allow"
            ):
                self._active_grants.append(grant)
            else:
                remaining.append(grant)
        self._pending_grants = remaining


def build_research_reader(
    entry: ResearchScopeEntry,
    approved_scopes: list[ApprovedResearchScope],
    *,
    fetch: Fetcher,
) -> ResearchReader:
    """Bind one read capability to one entry and its exact-subject grants."""
    return ResearchReader(entry, approved_scopes, fetch=fetch)


def _retrieved(observation: ResearchObservation) -> bool:
    return (
        observation.status == ToolObservationStatus.OK
        and observation.retrieval_outcome == "retrieved"
    )


def _refused(url: str) -> ResearchObservation:
    return ResearchObservation(
        status=ToolObservationStatus.ERROR,
        summary="The source was refused before any request.",
        requested_url=url,
        evidence_id=f"refused:{url}",
        retrieval_outcome="refused",
        extraction_completeness="unsuccessful",
        fresh=False,
    )


_STOP_REASONS = {
    "model_stop": "the model judged the available evidence sufficient",
    "no_progress": "repeated reads added no new evidence",
    "retrieval_limit": "the retrieval limit was reached",
    "model_call_limit": "the model-call limit was reached",
    "deadline": "the time budget was reached",
    "payload_limit": "the evidence did not fit the prompt budget",
    "token_limit": "the token budget was reached",
    "invalid_decision": "a model decision was not usable",
    "final_failure": "the final answer could not be produced",
}


def format_saved_evidence_answer(record: ResearchRecord, question: str) -> str:
    """Explain a saved record honestly; this path never retrieves anything."""
    lines = [
        f'Research record "{record.request_id}" for the saved question: '
        f"{record.question}",
        f"Follow-up question: {question}",
        "",
        "This answer uses only the stored evidence; it was not freshly checked.",
    ]
    if record.answer is not None:
        lines.extend(["", f"Saved answer: {record.answer.summary}"])
    if record.evidence:
        lines.extend(["", "Retained sources:"])
        for observation in record.evidence:
            retrieved = (
                observation.retrieved_at.isoformat()
                if observation.retrieved_at is not None
                else "retrieval time not recorded"
            )
            lines.append(
                f"- {observation.requested_url} "
                f"({observation.retrieval_outcome}), retrieved {retrieved}"
            )
    if record.unresolved_gap:
        lines.extend(["", f"Unresolved: {record.unresolved_gap}"])
    if record.limitations:
        lines.extend(["", "Limitations:"])
        lines.extend(f"- {item}" for item in record.limitations)
    return "\n".join(lines)


def format_research_text(record: ResearchRecord) -> str:
    """Render one record honestly: cited facts, estimates, gaps, and the stop."""
    lines: list[str] = []
    answer = record.answer
    if answer is None:
        lines.append("Research did not produce a usable conclusion.")
        if record.outcomes:
            lines.extend(["", "Sources and read outcomes:"])
            for outcome in record.outcomes:
                lines.append(
                    f"- {outcome.requested_url} "
                    f"({outcome.retrieval_outcome}/"
                    f"{outcome.extraction_completeness})"
                )
    else:
        lines.append(answer.summary)
        documented = [f for f in answer.findings if f.kind == "documented"]
        estimates = [f for f in answer.findings if f.kind == "estimate"]
        if documented:
            lines.extend(["", "Documented:"])
            for finding in documented:
                citation = (
                    f" [{', '.join(finding.passage_ids)}]"
                    if finding.passage_ids
                    else ""
                )
                lines.append(f"- {finding.claim}{citation}")
        if estimates:
            lines.extend(["", "Estimates (not documented or tested requirements):"])
            for finding in estimates:
                assumptions = (
                    "; ".join(finding.assumptions)
                    if finding.assumptions
                    else "the assumptions were not stated"
                )
                citation = (
                    f" [{', '.join(finding.passage_ids)}]"
                    if finding.passage_ids
                    else ""
                )
                lines.append(f"- {finding.claim}{citation} (assuming: {assumptions})")
        if answer.qualifications:
            lines.extend(["", "Qualifications:"])
            lines.extend(f"- {item}" for item in answer.qualifications)
        gap = record.unresolved_gap or answer.unresolved_gap
        if gap:
            lines.extend(["", f"Unresolved: {gap}"])
    if record.limitations:
        lines.extend(["", "Limitations:"])
        lines.extend(f"- {item}" for item in record.limitations)
    lines.extend(
        [
            "",
            f"Stopped because "
            f"{_STOP_REASONS.get(record.stop_reason, record.stop_reason.replace('_', ' '))}.",
        ]
    )
    if record.continuation_available:
        lines.append(
            "A separately authorized continuation can investigate the remaining gap "
            "without extending this run."
        )
    return "\n".join(lines)


RESEARCH_SCOPES_ENV = "AI_NEWS_AGENT_RESEARCH_SCOPES_FILE"

_RESEARCH_UNAVAILABLE = (
    "Research is unavailable: no accountable LLM is configured for research. "
    "No investigation was started."
)

_log = logging.getLogger(__name__)


def load_approved_scopes(path: str | Path | None) -> list[ApprovedResearchScope]:
    """Load operator-owned grants; malformed configuration grants nothing."""
    if path is None or not str(path).strip():
        return []
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        if not isinstance(data, list):
            raise ValueError("scope file must contain a list")
        return [ApprovedResearchScope(**item) for item in data]
    except (OSError, TypeError, ValueError) as exc:
        _log.warning("research scope configuration ignored: %s", exc)
        return []


def build_research_handoff(
    *,
    model_supplier: Callable[[], Any | None],
    approved_scopes: list[ApprovedResearchScope],
    fetch: Fetcher | None = None,
) -> Callable[..., Awaitable[ResearchTurn]]:
    """One session research turn bound to its entry, subject, and scopes."""
    fetch_fn = fetch if fetch is not None else fetch_research_source

    async def handoff(**kwargs: Any) -> ResearchTurn:
        model = model_supplier()
        if model is None:
            return ResearchTurn(text=_RESEARCH_UNAVAILABLE)
        try:
            return await _run_research_turn(
                model=model,
                fetch=fetch_fn,
                approved_scopes=approved_scopes,
                **kwargs,
            )
        finally:
            close = getattr(model, "aclose", None)
            if close is not None:
                await close()

    return handoff


async def _run_research_turn(
    *,
    model: Any,
    fetch: Fetcher,
    approved_scopes: list[ApprovedResearchScope],
    session_id: str,
    request_id: str,
    target: dict[str, Any],
    question: str,
    subject: str | None,
    context: Any,
    entry: Any,
    continuation_of: str | None,
    seed_record: ResearchRecord | None,
    refresh: bool,
) -> ResearchTurn:
    scope_entry = ResearchScopeEntry(
        source_kind=getattr(entry, "source_kind"),
        source_id=getattr(entry, "source_id"),
        source_url=getattr(entry, "source_url"),
        subject_id=subject,
    )
    reader = build_research_reader(scope_entry, approved_scopes, fetch=fetch)
    runner = build_research_runner(model=model, retrieve=reader)
    seed = seed_record.evidence if seed_record is not None else None
    allow_retrieval = True if seed_record is None else bool(refresh)
    result = await runner.run(
        question,
        subject=subject or getattr(entry, "title", ""),
        seed_evidence=seed,
        allow_retrieval=allow_retrieval,
    )
    record = ResearchRecord(
        session_id=session_id,
        request_id=request_id,
        question=question,
        digest_id=int(target["digest_id"]),
        display_rank=int(target["display_rank"]),
        subject=subject,
        continuation_of=continuation_of,
        evidence=result.admitted_evidence,
        answer=result.answer,
        outcomes=result.outcomes,
        limitations=result.limitations,
        unresolved_gap=result.unresolved_gap,
        stop_reason=result.stop_reason,
        continuation_available=result.continuation_available,
    )
    return ResearchTurn(
        text=format_research_text(record),
        record=record,
        continuation_available=record.continuation_available,
    )


def build_evidence_answer(
    *, model_supplier: Callable[[], Any | None]
) -> Callable[..., Awaitable[str]]:
    """Answer a saved-record follow-up from stored text with no retrieval."""

    async def _forbidden_read(url: str) -> ResearchObservation:
        raise AssertionError("a saved-record follow-up must not retrieve")

    async def answer(**kwargs: Any) -> str:
        record: ResearchRecord = kwargs["record"]
        question: str = kwargs["question"]
        model = model_supplier()
        if model is None:
            return format_saved_evidence_answer(record, question)
        try:
            runner = build_research_runner(model=model, retrieve=_forbidden_read)
            result = await runner.run(
                question,
                subject=record.subject or record.question,
                seed_evidence=record.evidence,
                allow_retrieval=False,
            )
        finally:
            close = getattr(model, "aclose", None)
            if close is not None:
                await close()
        view = record.model_copy(
            update={
                "answer": result.answer,
                "limitations": result.limitations,
                "unresolved_gap": result.unresolved_gap,
                "stop_reason": result.stop_reason,
                "continuation_available": False,
            }
        )
        if result.answer is None:
            return format_saved_evidence_answer(record, question)
        return format_research_text(view)

    return answer


__all__ = [
    "RESEARCH_SCOPES_ENV",
    "ResearchReader",
    "ResearchTurn",
    "build_evidence_answer",
    "build_research_handoff",
    "build_research_reader",
    "format_research_text",
    "format_saved_evidence_answer",
    "load_approved_scopes",
    "research_record_footer",
]
