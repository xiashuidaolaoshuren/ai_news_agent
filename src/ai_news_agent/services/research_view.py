"""Public, id-safe view of one research reply (plan R10).

The view is built only from a saved record. Citation ids are resolved to
numbered sources here, so the client never sees evidence ids or passage ids
that do not belong to a listed source.
"""

from __future__ import annotations

import re
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from ai_news_agent.repositories.digest_store import ResearchRecord
from ai_news_agent.research_evidence import ResearchObservation
from ai_news_agent.research_loop import ResearchAnswer, SourceOutcome

ViewKind = Literal["research", "saved"]
SAVED_EXCERPT_LABEL = "saved digest excerpt"
_SAVED_ID_PATTERN = re.compile(
    r"(https?://[^\s<>()]+)"
    r"|(?<![0-9A-Za-z_-])saved-[0-9a-fA-F]{16}(?::p\d+)?(?![0-9A-Za-z_:])"
)


def replace_saved_evidence_ids(
    text: str, *, label: str = SAVED_EXCERPT_LABEL
) -> str:
    """Replace internal saved-excerpt ids in visible prose, preserving URLs."""
    if "saved-" not in text:
        return text
    return _SAVED_ID_PATTERN.sub(
        lambda match: match.group(0) if match.group(1) is not None else label,
        text,
    )


def build_research_view(record: ResearchRecord, *, kind: ViewKind) -> dict[str, Any]:
    """Structured view of one record; numbers come only from the record itself."""
    sources: list[dict[str, Any]] = []
    by_evidence: dict[str, dict[str, Any]] = {}
    saved = kind == "saved"
    for observation in record.evidence:
        if observation.retrieval_outcome != "retrieved":
            continue
        if saved and not observation.passages:
            continue
        current = by_evidence.get(observation.evidence_id)
        if current is None:
            current = _source(0, observation)
            by_evidence[observation.evidence_id] = current
            sources.append(current)
            continue
        current["reused"] = current["reused"] and not observation.fresh
        if observation.retrieved_at is not None and (
            current["retrieved_at"] is None or observation.retrieved_at > current["retrieved_at"]
        ):
            current["retrieved_at"] = observation.retrieved_at
        known = {passage["passage_id"] for passage in current["passages"]}
        current["passages"].extend(
            {"passage_id": passage.passage_id, "text": passage.text}
            for passage in observation.passages
            if passage.passage_id not in known
        )
    listed: set[tuple[str, str, str]] = set()
    for outcome in [] if saved else record.outcomes:
        key = (outcome.requested_url, outcome.retrieval_outcome, outcome.extraction_completeness)
        if outcome.evidence_id in by_evidence or key in listed:
            continue
        listed.add(key)
        sources.append(_unread_source(0, outcome))
    passage_source: dict[str, int] = {}
    for number, source in enumerate(sources, start=1):
        source["number"] = number
        if saved:
            source["reused"] = True
        for passage in source["passages"]:
            passage_source.setdefault(passage["passage_id"], number)

    answer = record.answer
    view: dict[str, Any] = {
        "kind": kind,
        "record_request_id": record.request_id,
        "stop_reason": record.stop_reason,
        "continuation_available": record.continuation_available and not saved,
        "summary": None,
        "documented": [],
        "estimates": [],
        "qualifications": [],
        "unresolved_gap": None,
        "limitations": [replace_saved_evidence_ids(item) for item in record.limitations],
        "sources": sources,
        "evidence_at": None,
    }
    if answer is not None:
        view["summary"] = replace_saved_evidence_ids(answer.summary)
        view["qualifications"] = [
            replace_saved_evidence_ids(item) for item in answer.qualifications
        ]
        gap = record.unresolved_gap or answer.unresolved_gap
        view["unresolved_gap"] = replace_saved_evidence_ids(gap) if gap else gap
        for finding in answer.findings:
            item = {
                "claim": replace_saved_evidence_ids(finding.claim),
                "assumptions": [
                    replace_saved_evidence_ids(assumption)
                    for assumption in finding.assumptions
                ],
                "citations": [
                    {"source_number": passage_source[pid], "passage_id": pid}
                    for pid in finding.passage_ids
                    if pid in passage_source
                ],
            }
            key = "documented" if finding.kind == "documented" else "estimates"
            view[key].append(item)

    cited = {
        citation["passage_id"]
        for key in ("documented", "estimates")
        for item in view[key]
        for citation in item["citations"]
    }
    for source in sources:
        source["passages"] = [
            passage for passage in source["passages"] if passage["passage_id"] in cited
        ]
    times = [
        moment
        for source in sources
        if source["reused"]
        for moment in (source["retrieved_at"], source["snapshot_at"])
        if moment is not None
    ]
    view["evidence_at"] = max(times) if times else None
    return view


def _source(number: int, observation: ResearchObservation) -> dict[str, Any]:
    return {
        "number": number,
        "url": observation.final_url or observation.requested_url,
        "read": observation.extraction_completeness in ("complete", "truncated"),
        "outcome": observation.retrieval_outcome,
        "completeness": observation.extraction_completeness,
        "relationship": observation.relationship,
        "publisher": observation.publisher,
        "retrieved_at": observation.retrieved_at,
        "snapshot_at": observation.snapshot_at,
        "reused": not observation.fresh,
        "passages": [
            {"passage_id": passage.passage_id, "text": passage.text}
            for passage in observation.passages
        ],
    }


def _unread_source(number: int, outcome: SourceOutcome) -> dict[str, Any]:
    return {
        "number": number,
        "url": outcome.final_url or outcome.requested_url,
        "read": False,
        "outcome": outcome.retrieval_outcome,
        "completeness": outcome.extraction_completeness,
        "relationship": None,
        "publisher": None,
        "retrieved_at": None,
        "snapshot_at": None,
        "reused": False,
        "passages": [],
    }


class SavedReply(BaseModel):
    """The new answer a saved-evidence follow-up produced; sources come from the record."""

    model_config = ConfigDict(extra="forbid")

    record_request_id: str
    answer: ResearchAnswer | None = None
    limitations: list[str] = Field(default_factory=list)
    unresolved_gap: str | None = None
    stop_reason: str


_SAVED_FALLBACK_NOTE = (
    "The follow-up question could not be answered from the saved evidence."
)


def fallback_saved_reply(
    record: ResearchRecord,
    *,
    stop_reason: str,
    limitations: list[str] | None = None,
) -> SavedReply:
    """The saved answer stands in when the follow-up gets no usable new answer."""
    return SavedReply(
        record_request_id=record.request_id,
        answer=record.answer,
        limitations=[*(limitations or []), *record.limitations, _SAVED_FALLBACK_NOTE],
        unresolved_gap=record.unresolved_gap,
        stop_reason=stop_reason,
    )


def apply_saved_reply(record: ResearchRecord, reply: SavedReply) -> ResearchRecord:
    """The saved record as this follow-up answers it: reused evidence, no read in this run."""
    evidence = [
        observation.model_copy(update={"fresh": False}) for observation in record.evidence
    ]
    return record.model_copy(
        update={
            "evidence": evidence,
            "outcomes": [],
            "answer": reply.answer,
            "limitations": list(reply.limitations),
            "unresolved_gap": reply.unresolved_gap,
            "stop_reason": reply.stop_reason,
            "continuation_available": False,
        }
    )


__all__ = [
    "SavedReply",
    "ViewKind",
    "apply_saved_reply",
    "build_research_view",
    "replace_saved_evidence_ids",
]
