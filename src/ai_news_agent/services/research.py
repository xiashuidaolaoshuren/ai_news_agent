"""Session-facing research turn results (plan R7).

A research handoff returns the rendered answer together with the record the
completion transaction must save. The record reference is only rendered after
that transaction succeeds, so a provisional answer never claims it was saved.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable, Literal

from ai_news_agent.juya_followup import (
    is_juya_news_item,
    is_juya_story_item,
    parse_juya_sub_news,
)
from ai_news_agent.models import SourceKind
from ai_news_agent.repositories.digest_store import ResearchRecord
from ai_news_agent.research_fetch import fetch_research_source
from ai_news_agent.research_loop import ResearchLimits, build_research_runner
from ai_news_agent.research_tokenizer import TokenizerUnavailable
from ai_news_agent.research_evidence import ResearchObservation, ResearchPassage
from ai_news_agent.research_scope import (
    ApprovedResearchScope,
    ResearchScopeEntry,
    authorize_research_url,
    canonical_research_url,
)
from ai_news_agent.services.research_view import (
    SavedReply,
    apply_saved_reply,
    fallback_saved_reply,
    replace_saved_evidence_ids,
)
from ai_news_agent.tools.schemas import ToolObservationStatus


@dataclass(frozen=True)
class ResearchTurn:
    """One research reply: display text plus the record to save atomically."""

    text: str
    record: ResearchRecord | None = None
    continuation_available: bool = False
    saved_reply: SavedReply | None = None
    #: Why research did not start, when the reply reports it.
    unavailable: Literal["no_model", "tokenizer", "no_handoff"] | None = None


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
    "final_output_limit": (
        "the answer was too long for one complete reply; "
        "ask about a smaller part using the saved evidence"
    ),
}

_FOLLOWUP_OUTPUT_LIMIT_GUIDANCE = (
    "The follow-up answer was too long for one complete reply. "
    "Ask about a smaller part using the saved evidence."
)


def format_saved_evidence_answer(
    record: ResearchRecord, question: str, *, followup_stop_reason: str | None = None
) -> str:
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
            snapshot = (
                f", saved digest snapshot {observation.snapshot_at.isoformat()}"
                if observation.snapshot_at is not None else ""
            )
            lines.append(
                f"- {observation.requested_url} "
                f"({observation.retrieval_outcome}), retrieved {retrieved}{snapshot}"
            )
    if record.unresolved_gap:
        lines.extend(["", f"Unresolved: {record.unresolved_gap}"])
    if record.limitations:
        lines.extend(["", "Limitations:"])
        lines.extend(f"- {item}" for item in record.limitations)
    if followup_stop_reason == "final_output_limit":
        lines.extend(["", _FOLLOWUP_OUTPUT_LIMIT_GUIDANCE])
    return replace_saved_evidence_ids("\n".join(lines))


def _read_outcome_lines(record: ResearchRecord) -> list[str]:
    """One line per distinct read of this run: what was read, when, or why not."""
    observed = {item.evidence_id: item for item in record.evidence}
    lines: list[str] = []
    seen: set[tuple[str, str, str]] = set()
    for outcome in record.outcomes:
        key = (outcome.requested_url, outcome.retrieval_outcome, outcome.extraction_completeness)
        if key in seen:
            continue
        seen.add(key)
        if outcome.retrieval_outcome == "retrieved":
            item = observed.get(outcome.evidence_id)
            when = (
                item.retrieved_at.isoformat()
                if item is not None and item.retrieved_at is not None
                else "time not recorded"
            )
            where = outcome.final_url or outcome.requested_url
            lines.append(
                f"- {where} ({outcome.retrieval_outcome}/"
                f"{outcome.extraction_completeness}), retrieved {when}"
            )
        else:
            lines.append(
                f"- {outcome.requested_url} ({outcome.retrieval_outcome}): not read, "
                "so this is not evidence that the information is absent."
            )
    return lines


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
    if answer is not None and record.outcomes:
        lines.extend(["", "Sources read in this run:", *_read_outcome_lines(record)])
    saved_excerpts = [
        item for item in record.evidence
        if item.evidence_id.startswith("saved-")
        or item.snapshot_at is not None
        or (not item.fresh and item.retrieval_outcome == "retrieved")
    ]
    if saved_excerpts:
        lines.extend(["", "Saved evidence (not freshly checked):"])
        for item in saved_excerpts:
            if item.snapshot_at is None and not item.evidence_id.startswith("saved-"):
                when = (
                    item.retrieved_at.isoformat()
                    if item.retrieved_at is not None else "time not recorded"
                )
                lines.append(
                    f"- {item.requested_url} (retrieved {when}; "
                    "reused from the earlier record, not freshly checked)"
                )
                continue
            date = (
                item.snapshot_at.isoformat()
                if item.snapshot_at is not None else "snapshot time not recorded"
            )
            lines.append(
                f"- {item.requested_url} (digest snapshot: {date}; "
                "original retrieval time unknown)"
            )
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
    return replace_saved_evidence_ids("\n".join(lines))


RESEARCH_SCOPES_ENV = "AI_NEWS_AGENT_RESEARCH_SCOPES_FILE"

_RESEARCH_UNAVAILABLE = (
    "Research is unavailable: no accountable LLM is configured for research. "
    "No investigation was started."
)

_RESEARCH_TOKENIZER_UNAVAILABLE = (
    "Research could not start: the model's tokenizer could not be loaded. "
    "No investigation was started and no record was saved; try again later."
)

_MODEL_SUPPLY_SECONDS = 30.0


async def _bounded_model(supplier: Callable[[], Any | None]) -> Any | None:
    """Build the model off the event loop, so a tokenizer download cannot stall it."""
    try:
        return await asyncio.wait_for(
            asyncio.to_thread(supplier), timeout=_MODEL_SUPPLY_SECONDS
        )
    except TimeoutError as exc:
        raise TokenizerUnavailable("the model could not be prepared in time") from exc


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
        try:
            model = await _bounded_model(model_supplier)
        except TokenizerUnavailable:
            return ResearchTurn(
                text=_RESEARCH_TOKENIZER_UNAVAILABLE, unavailable="tokenizer"
            )
        if model is None:
            return ResearchTurn(text=_RESEARCH_UNAVAILABLE, unavailable="no_model")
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


def _saved_entry_evidence(
    context: Any, entry: Any, subject: str | None
) -> list[ResearchObservation]:
    """Admit only the selected item's bounded saved source excerpt."""
    items = getattr(context, "news_items", ()) or ()
    item = next(
        (item for item in items
         if item.source == entry.source_kind and item.source_id == entry.source_id),
        None,
    )
    if item is None:
        return []
    text = (item.raw_snippet or "").strip()
    facts = _saved_source_facts(item)
    if not text and not facts:
        return []
    if is_juya_news_item(item) and not is_juya_story_item(item):
        stories = parse_juya_sub_news(text)
        matches = [story for story in stories if subject and story.title.casefold() == subject.casefold()]
        if subject is None and len(stories) == 1:
            matches = stories
        if len(matches) != 1:
            return []
        text = matches[0].detail.strip()
        if not text:
            return []
    if item.source == SourceKind.HUGGINGFACE and subject and subject not in (item.source_id, item.title):
        return []
    limit = ResearchLimits().max_passage_chars
    clipped = len(text) > limit
    texts = [text[:limit]] if text else []
    if facts:
        texts.append(facts[:limit])
    identity = hashlib.sha256(
        "\0".join([item.url, *texts]).encode("utf-8")
    ).hexdigest()[:16]
    evidence_id = f"saved-{identity}"
    snapshot = getattr(getattr(context, "digest", None), "generated_at", None)
    caveats = ["Saved partial collection excerpt; not a fresh source read."]
    if clipped:
        caveats.append("Saved excerpt was truncated to the research passage limit.")
    return [ResearchObservation(
        status=ToolObservationStatus.OK, summary="Saved collection excerpt.",
        requested_url=item.url, evidence_id=evidence_id, retrieval_outcome="retrieved",
        extraction_completeness="truncated", fresh=False, snapshot_at=snapshot,
        passages=[
            ResearchPassage(passage_id=f"{evidence_id}:p{index}", text=passage)
            for index, passage in enumerate(texts, start=1)
        ],
        caveats=caveats,
    )]


def _saved_source_facts(item: Any) -> str | None:
    """Structured data saved at collection, as one citable sentence.

    These are the stored fields a plain follow-up already sees but the
    description text omits; sources without such fields contribute nothing.
    """
    builder = _FACT_BUILDERS.get(item.source)
    return builder(item) if builder is not None else None


def _count(value: Any) -> int | None:
    """A stored count; booleans are never counts, and zero is a real value."""
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def _text(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    return value.strip() or None


def _facts_sentence(label: str, facts: list[str]) -> str | None:
    if not facts:
        return None
    return f"{label}, as saved at collection: " + "; ".join(facts) + "."


def _huggingface_facts(item: Any) -> str | None:
    evidence = item.source_evidence or {}
    facts: list[str] = []
    for key, label in (
        ("pipeline_tag", "task"),
        ("library_name", "library"),
        ("base_model", "base model"),
    ):
        value = _text(evidence.get(key))
        if value:
            facts.append(f"{label} {value}")
    for key, label in (
        ("downloads_30d", "downloads in the last 30 days"),
        ("downloads_all_time", "downloads in total"),
        ("likes", "likes"),
    ):
        value = _count(evidence.get(key))
        if value is not None:
            facts.append(f"{value:,} {label}")
    if evidence.get("gated"):
        facts.append("gated access")
    if item.published_at is not None:
        facts.append(f"last modified {item.published_at.date().isoformat()}")
    return _facts_sentence(f"Hugging Face listing for {item.source_id}", facts)


_GITHUB_GENERIC_TAGS = frozenset({"github", "repository"})


def _github_facts(item: Any) -> str | None:
    evidence = item.source_evidence or {}
    facts: list[str] = []
    stars = _count(item.stars_or_views)
    if stars is not None:
        facts.append(f"{stars:,} stars")
    stars_today = _count(evidence.get("stars_today"))
    if stars_today is not None:
        facts.append(f"{stars_today:,} stars today")
    language = _text(item.language)
    if language:
        facts.append(f"primary language {language}")
    owner = _text(evidence.get("owner_name"))
    if owner:
        owner_type = _text(evidence.get("owner_type"))
        facts.append(f"owner {owner} ({owner_type})" if owner_type else f"owner {owner}")
    topics = [tag for tag in item.tags or [] if tag not in _GITHUB_GENERIC_TAGS]
    if topics:
        facts.append("topics " + ", ".join(topics))
    if item.published_at is not None:
        facts.append(f"last pushed {item.published_at.date().isoformat()}")
    return _facts_sentence(f"GitHub repository {item.title}", facts)


def _openrouter_facts(item: Any) -> str | None:
    evidence = item.source_evidence or {}
    facts: list[str] = []
    prompt = evidence.get("prompt_price_per_million")
    completion = evidence.get("completion_price_per_million")
    if isinstance(prompt, str) and prompt:
        facts.append(f"${prompt} per 1M input tokens")
    if isinstance(completion, str) and completion:
        facts.append(f"${completion} per 1M output tokens")
    context_length = evidence.get("context_length")
    if isinstance(context_length, int) and not isinstance(context_length, bool):
        facts.append(f"context length {context_length:,} tokens")
    created = evidence.get("created")
    if isinstance(created, str) and created:
        facts.append(f"listed on {created}")
    return _facts_sentence(f"OpenRouter listing for {item.source_id}", facts)


_FACT_BUILDERS: dict[SourceKind, Callable[[Any], str | None]] = {
    SourceKind.GITHUB: _github_facts,
    SourceKind.HUGGINGFACE: _huggingface_facts,
    SourceKind.OPENROUTER: _openrouter_facts,
}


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
    seed = seed_record.evidence if seed_record is not None else _saved_entry_evidence(context, entry, subject)
    allow_retrieval = True if seed_record is None else bool(refresh)
    result = await runner.run(
        question,
        subject=subject or getattr(entry, "title", ""),
        seed_evidence=seed,
        allow_retrieval=allow_retrieval,
        original_source=getattr(entry, "source_url"),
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
) -> Callable[..., Awaitable[ResearchTurn]]:
    """Answer a saved-record follow-up from stored text with no retrieval."""

    async def _forbidden_read(url: str) -> ResearchObservation:
        raise AssertionError("a saved-record follow-up must not retrieve")

    async def answer(**kwargs: Any) -> ResearchTurn:
        record: ResearchRecord = kwargs["record"]
        question: str = kwargs["question"]
        try:
            model = model_supplier()
        except TokenizerUnavailable:
            model = None
        if model is None:
            return ResearchTurn(
                text=format_saved_evidence_answer(record, question),
                saved_reply=fallback_saved_reply(record, stop_reason="final_failure"),
            )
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
        if result.answer is None:
            fallback = fallback_saved_reply(
                record,
                stop_reason=result.stop_reason,
                limitations=result.limitations,
            )
            return ResearchTurn(
                text=format_saved_evidence_answer(
                    record, question, followup_stop_reason=result.stop_reason
                ),
                saved_reply=fallback,
            )
        reply = SavedReply(
            record_request_id=record.request_id,
            answer=result.answer,
            limitations=result.limitations,
            unresolved_gap=result.unresolved_gap,
            stop_reason=result.stop_reason,
        )
        return ResearchTurn(
            text=format_research_text(apply_saved_reply(record, reply)),
            saved_reply=reply,
        )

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
