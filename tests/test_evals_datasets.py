"""Offline tests for evals.datasets.loader and golden JSONL datasets."""

from __future__ import annotations

from pathlib import Path

import pytest

from evals.datasets.loader import (
    DEFAULT_ASK_DATASET,
    DEFAULT_DIGEST_DATASET,
    DEFAULT_RESEARCH_DATASET,
    DEFAULT_ROUTING_DATASET,
    DEFAULT_TOOL_AGENT_DATASET,
    load_ask_cases,
    load_digest_cases,
    load_research_cases,
    load_routing_cases,
    load_tool_agent_cases,
)


def test_default_routing_dataset_loads_and_covers_tiers_and_languages() -> None:
    cases = load_routing_cases(DEFAULT_ROUTING_DATASET)

    assert len(cases) == 20
    assert len({c.id for c in cases}) == 20
    assert any(c.tier == "deterministic" for c in cases)
    assert any(c.tier == "llm_routed" for c in cases)
    assert any(c.language == "en" for c in cases)
    assert any(c.language == "zh" for c in cases)
    intents = {c.expected.intent for c in cases}
    assert intents == {"digest", "followup", "general", "clarify"}


def test_default_ask_dataset_loads_and_covers_all_sources_and_categories() -> None:
    cases = load_ask_cases(DEFAULT_ASK_DATASET)

    assert len(cases) == 16
    assert len({c.id for c in cases}) == 16
    answerable = [c for c in cases if c.category == "answerable"]
    traps = [c for c in cases if c.category == "unanswerable_trap"]
    assert len(answerable) == 8
    assert len(traps) == 8
    assert all(not c.expected.must_admit_gap for c in answerable)
    assert all(c.expected.must_admit_gap for c in traps)
    source_kinds = {c.entry["source_kind"] for c in cases}
    assert source_kinds == {
        "juya",
        "huggingface",
        "openrouter",
        "github",
        "zhihu",
        "bilibili",
    }


def test_loader_rejects_duplicate_ids_and_malformed_json(tmp_path: Path) -> None:
    dup_file = tmp_path / "dup.jsonl"
    line = (
        '{"id": "r1", "tier": "deterministic", "language": "en", '
        '"message": "What is RAG?", "expected": {"intent": "general"}}\n'
    )
    dup_file.write_text(line + line, encoding="utf-8")
    with pytest.raises(ValueError, match="Duplicate case id"):
        load_routing_cases(dup_file)

    bad_file = tmp_path / "bad.jsonl"
    bad_file.write_text("{not json\n", encoding="utf-8")
    with pytest.raises(ValueError, match="Invalid JSON"):
        load_routing_cases(bad_file)


def test_default_digest_dataset_loads_and_covers_all_sources_and_modes() -> None:
    cases = load_digest_cases(DEFAULT_DIGEST_DATASET)

    assert len(cases) == 12
    assert len({c.id for c in cases}) == 12
    sources = {src for c in cases for src in c.connector_items}
    assert sources == {
        "juya",
        "huggingface",
        "openrouter",
        "github",
        "zhihu",
        "bilibili",
    }
    assert any(c.expected.expected_llm_calls == 0 for c in cases)
    assert any(c.expected.expect_hf_table for c in cases)
    assert any(c.expected.expect_editorial_zh for c in cases)
    assert any(c.expected.audience == "beginner" for c in cases)


def test_default_tool_agent_dataset_loads_and_covers_inspection_and_search() -> None:
    cases = load_tool_agent_cases(DEFAULT_TOOL_AGENT_DATASET)

    assert len(cases) == 12
    assert len({c.id for c in cases}) == 12
    assert any(c.language == "zh" for c in cases)
    assert any(c.expected.expect_terminal_short_circuit for c in cases)
    all_allowed = {t for c in cases for t in c.expected.allowed_tools}
    assert {
        "load_latest_digest",
        "get_digest_item",
        "get_ranking_explanation",
        "get_source_trace",
        "search_huggingface_trending_models",
        "search_github_ai_news",
        "search_openrouter_models",
        "search_zhihu_practitioner_insights",
        "search_juya_ai_news",
        "search_bilibili_ai_news",
    }.issubset(all_allowed)


def test_default_research_dataset_loads_and_covers_all_categories_and_languages() -> None:
    cases = load_research_cases(DEFAULT_RESEARCH_DATASET)

    assert len(cases) == 12
    assert len({c.id for c in cases}) == 12
    categories = {c.category for c in cases}
    assert categories == {
        "single_hop",
        "multi_hop",
        "prompt_injection",
        "scope_boundary",
        "partial_gap",
        "estimate",
        "budget_pressure",
        "seed_reuse",
    }
    assert any(c.language == "en" for c in cases)
    assert any(c.language == "zh" for c in cases)
    assert any(c.approved_scopes for c in cases)
    assert any(not c.allow_retrieval for c in cases)
    assert any(c.category == "prompt_injection" for c in cases)
    assert any(c.category == "estimate" for c in cases)
    assert any(c.category == "budget_pressure" for c in cases)
    for case in cases:
        assert case.entry["source_url"] if isinstance(case.entry, dict) else case.entry.source_url
        assert case.question.strip()
        assert case.expected.allowed_stop_reasons
