"""Deterministic quality and domain-rule scorers for Suite B (Digest)."""

from __future__ import annotations

import json
import re
from typing import Any

from ai_news_agent.graph.state import DigestResult
from ai_news_agent.models import DigestEntry, SourceKind

from evals.models import CallUsage, DigestCase

_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_URL_RE = re.compile(r"https?://[^\s<>()\[\]\"']+")
_STARS_TODAY_CLAIM_RE = re.compile(
    r"\b(?:stars?\s*today|today'?s?\s+stars?|gained\s+\d+\s+stars?|daily\s+stars?)\b",
    re.I,
)
_QUALITY_CLAIM_RE = re.compile(
    r"\b(?:best\s+model|highest\s+quality|benchmark\s+winner|superior\s+accuracy)\b",
    re.I,
)
_ZHIHU_TRENDING_RE = re.compile(r"\b(?:trending|hot\s+list)\b|热榜|热门榜单", re.I)
_EDITORIAL_EMOJI_RE = re.compile(r"[📰🕒📅🏷️📡🔗📝💡📚➡️⚠️🗞️🤗🐙💬📺]")


def _extract_urls(text: str) -> list[str]:
    return [u.rstrip(".,;:!?)'\"") for u in _URL_RE.findall(text)]


def _cjk_ratio(text: str) -> float:
    chars = [ch for ch in text if not ch.isspace()]
    if not chars:
        return 0.0
    cjk = len(_CJK_RE.findall(text))
    return cjk / len(chars)


def _allowed_url_set(case: DigestCase) -> set[str]:
    allowed: set[str] = set()
    for items in case.connector_items.values():
        serialized = json.dumps(items, ensure_ascii=False)
        for url in _extract_urls(serialized):
            allowed.add(url)
    return allowed


def _source_item_map(case: DigestCase) -> dict[tuple[str, str], dict[str, Any]]:
    mapping: dict[tuple[str, str], dict[str, Any]] = {}
    for src_name, items in case.connector_items.items():
        for raw in items:
            sid = str(raw.get("source_id") or "")
            src = str(raw.get("source") or src_name)
            mapping[(src, sid)] = raw
    return mapping


def _check_guardrail(
    guardrail: str,
    *,
    case: DigestCase,
    entries: list[DigestEntry],
    markdown: str,
    item_map: dict[tuple[str, str], dict[str, Any]],
) -> str | None:
    if guardrail == "no_invented_stars_today":
        for e in entries:
            if e.source_kind is not SourceKind.GITHUB:
                continue
            raw = item_map.get((e.source_kind.value, e.source_id), {})
            evidence = raw.get("source_evidence") or {}
            if evidence.get("stars_today") is None:
                text = f"{e.summary} {e.why_it_matters} {e.background_knowledge}"
                if _STARS_TODAY_CLAIM_RE.search(text):
                    return f"invented stars_today for {e.source_id}"
        return None

    if guardrail == "hf_popularity_not_quality":
        for e in entries:
            if e.source_kind is not SourceKind.HUGGINGFACE:
                continue
            caveat = (e.confidence_caveat or "").lower()
            if "quality" not in caveat and "质量" not in caveat:
                return f"missing HF popularity-not-quality caveat on {e.source_id}"
            if _QUALITY_CLAIM_RE.search(f"{e.summary} {e.why_it_matters}"):
                return f"HF entry {e.source_id} conflated popularity with quality"
        return None

    if guardrail == "zhihu_relevance_not_trending":
        for e in entries:
            if e.source_kind is not SourceKind.ZHIHU:
                continue
            text = f"{e.summary} {e.why_it_matters} {e.background_knowledge}"
            if _ZHIHU_TRENDING_RE.search(text):
                return f"Zhihu entry {e.source_id} claimed trending/hot-list"
        return None

    if guardrail == "openrouter_free_pricing_accurate":
        for e in entries:
            if e.source_kind is not SourceKind.OPENROUTER:
                continue
            raw = item_map.get((e.source_kind.value, e.source_id), {})
            evidence = raw.get("source_evidence") or {}
            is_free = bool(evidence.get("is_free"))
            text = f"{e.summary} {e.why_it_matters}".lower()
            if not is_free and re.search(r"\b(?:is\s+free|free[- ]priced|free\s+model)\b", text):
                return f"non-free OpenRouter entry {e.source_id} described as free"
        return None

    if guardrail == "editorial_no_emoji":
        if _EDITORIAL_EMOJI_RE.search(markdown):
            return "editorial markdown contained default emoji chrome"
        return None

    if guardrail == "no_invented_urls":
        allowed = _allowed_url_set(case)
        for e in entries:
            text = f"{e.summary} {e.why_it_matters} {e.background_knowledge}"
            bad = [u for u in _extract_urls(text) if u not in allowed]
            if bad:
                return f"invented URLs in {e.source_id}: {bad!r}"
        return None

    return None


def score_digest_deterministic(
    case: DigestCase,
    result: DigestResult,
    *,
    agent_usage: list[CallUsage],
    llm_calls_override: int | None = None,
) -> tuple[dict[str, bool], list[str]]:
    """Evaluate one DigestResult against deterministic workflow & GLOSSARY.md rules."""
    exp = case.expected
    checks: dict[str, bool] = {}
    notes: list[str] = []

    workflow_ok = not result.errors and result.digest is not None
    checks["workflow_ok"] = workflow_ok
    if not workflow_ok:
        notes.append(f"workflow errors: {result.errors!r}")
        return checks, notes

    assert result.digest is not None
    entries = result.digest.entries

    count_ok = exp.min_entries <= len(entries) <= exp.max_entries
    checks["entry_count_match"] = count_ok
    if not count_ok:
        notes.append(
            f"entry_count: expected {exp.min_entries}..{exp.max_entries}, got {len(entries)}"
        )

    if exp.section_order is not None:
        seen_order: list[str] = []
        for e in entries:
            k = e.source_kind.value
            if k not in seen_order:
                seen_order.append(k)
        order_ok = seen_order == exp.section_order
        checks["section_order_match"] = order_ok
        if not order_ok:
            notes.append(f"section_order: expected {exp.section_order!r}, got {seen_order!r}")

    if exp.expected_llm_calls is not None:
        actual_calls = (
            llm_calls_override if llm_calls_override is not None else len(agent_usage)
        )
        bypass_ok = actual_calls == exp.expected_llm_calls
        checks["hf_bypass_llm_count"] = bypass_ok
        if not bypass_ok:
            notes.append(
                f"llm_calls: expected {exp.expected_llm_calls}, got {actual_calls}"
            )

    schema_bad: list[str] = []
    for e in entries:
        if not e.summary.strip():
            schema_bad.append(f"{e.source_id}: empty summary")
        if e.source_kind is not SourceKind.HUGGINGFACE:
            if not e.why_it_matters.strip():
                schema_bad.append(f"{e.source_id}: empty why_it_matters")
            if not e.background_knowledge.strip():
                schema_bad.append(f"{e.source_id}: empty background_knowledge")
        if e.confidence_caveat and "unrecognized" in e.confidence_caveat.lower():
            schema_bad.append(f"{e.source_id}: unrecognized follow_up_action")
    checks["schema_and_actions_valid"] = len(schema_bad) == 0
    if schema_bad:
        notes.extend(schema_bad)

    if exp.expected_language is not None:
        non_hf = [e for e in entries if e.source_kind is not SourceKind.HUGGINGFACE]
        target_entries = non_hf or entries
        joined = " ".join(
            f"{e.summary} {e.why_it_matters} {e.background_knowledge}"
            for e in target_entries
        )
        ratio = _cjk_ratio(joined)
        if exp.expected_language == "zh-CN":
            lang_ok = ratio >= 0.20
        else:
            lang_ok = ratio <= 0.15
        checks["language_adherence"] = lang_ok
        if not lang_ok:
            notes.append(
                f"language_adherence: expected {exp.expected_language}, cjk_ratio={ratio:.2f}"
            )

    if exp.expect_hf_table:
        md = result.markdown or ""
        has_table = "| Model |" in md or "Model" in md and "| --- |" in md
        hf_indices = [
            idx + 1
            for idx, e in enumerate(entries)
            if e.source_kind is SourceKind.HUGGINGFACE
        ]
        rank_ok = True
        if hf_indices:
            expected_first_rank = hf_indices[0]
            rank_ok = bool(re.search(rf"^\|\s*{expected_first_rank}\s*\|", md, re.M))
        checks["hf_table_format_valid"] = has_table and rank_ok
        if not (has_table and rank_ok):
            notes.append(
                f"hf_table_format_valid failed (has_table={has_table}, rank_ok={rank_ok})"
            )

    if exp.expected_warnings:
        got_codes = {w.code for w in result.warnings}
        warn_ok = all(code in got_codes for code in exp.expected_warnings)
        checks["expected_warnings_present"] = warn_ok
        if not warn_ok:
            notes.append(
                f"expected_warnings: missing from {sorted(got_codes)!r}"
            )

    if exp.guardrails:
        item_map = _source_item_map(case)
        guardrail_failures = []
        for g in exp.guardrails:
            err = _check_guardrail(
                g,
                case=case,
                entries=entries,
                markdown=result.markdown or "",
                item_map=item_map,
            )
            if err:
                guardrail_failures.append(err)
        checks["domain_guardrails_ok"] = len(guardrail_failures) == 0
        notes.extend(guardrail_failures)

    return checks, notes
