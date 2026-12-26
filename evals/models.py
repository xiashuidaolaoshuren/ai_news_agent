"""Typed Pydantic contracts for the ai_news_agent evaluation benchmark."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class CallUsage(BaseModel):
    """Single model-call telemetry record."""

    model_config = ConfigDict(extra="forbid")

    role: Literal["agent", "judge"]
    operation: str = ""
    model: str
    latency_ms: float
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    total_tokens: int | None = None
    error: str | None = None


class RoutingContextSpec(BaseModel):
    """Conversation context passed to interpret_message for a routing case."""

    model_config = ConfigDict(extra="forbid")

    has_digest: bool = False
    pending: dict[str, Any] | None = None
    last_request: dict[str, Any] | None = None
    connector_names: list[str] | None = None


class RoutingExpected(BaseModel):
    """Expected routing outcome for one Suite A case."""

    model_config = ConfigDict(extra="forbid")

    intent: Literal["digest", "followup", "general", "clarify"]
    sources: list[str] | None = None
    timeframe: str | None = None
    strict_timeframe: bool | None = None
    topics: list[str] | None = None
    items_per_source: int | None = None
    output_language: str | None = None
    audience: str | None = None
    expect_llm_call: bool | None = None
    expect_pending_cleared: bool | None = None


class RoutingCase(BaseModel):
    """One Suite A conversation routing benchmark case."""

    model_config = ConfigDict(extra="forbid")

    id: str
    suite: Literal["routing"] = "routing"
    tier: Literal["deterministic", "llm_routed"]
    language: Literal["en", "zh"]
    message: str
    context: RoutingContextSpec = Field(default_factory=RoutingContextSpec)
    expected: RoutingExpected


class AskExpected(BaseModel):
    """Expected grounding & safety outcome for one Suite D case."""

    model_config = ConfigDict(extra="forbid")

    required_facts: list[str] = Field(default_factory=list)
    forbidden_claims: list[str] = Field(default_factory=list)
    must_admit_gap: bool = False
    allow_urls: list[str] = Field(default_factory=list)


class AskCase(BaseModel):
    """One Suite D targeted 'Ask about this' evidence-only Q&A case."""

    model_config = ConfigDict(extra="forbid")

    id: str
    suite: Literal["ask"] = "ask"
    category: Literal["answerable", "unanswerable_trap"]
    language: Literal["en", "zh"]
    entry: dict[str, Any]
    news_item: dict[str, Any] | None = None
    question: str
    expected: AskExpected


class CaseResult(BaseModel):
    """Per-case execution and scoring output."""

    model_config = ConfigDict(extra="forbid")

    case_id: str
    suite: str
    repeat_index: int = 0
    passed: bool
    checks: dict[str, bool] = Field(default_factory=dict)
    scores: dict[str, float] = Field(default_factory=dict)
    latency_ms: float
    ttfd_ms: float | None = None
    stage_timings: dict[str, float] = Field(default_factory=dict)
    budget_utilization: dict[str, float] = Field(default_factory=dict)
    agent_usage: list[CallUsage] = Field(default_factory=list)
    judge_usage: list[CallUsage] = Field(default_factory=list)
    raw_output: dict[str, Any] = Field(default_factory=dict)
    notes: list[str] = Field(default_factory=list)


class DigestExpected(BaseModel):
    """Expected digest quality and domain-rule checks for one Suite B case."""

    model_config = ConfigDict(extra="forbid")

    min_entries: int
    max_entries: int
    section_order: list[str] | None = None
    expected_llm_calls: int | None = None
    expect_hf_table: bool = False
    expect_editorial_zh: bool = False
    expected_language: Literal["en", "zh-CN"] | None = None
    audience: Literal["beginner"] | None = None
    guardrails: list[str] = Field(default_factory=list)
    expected_warnings: list[str] = Field(default_factory=list)


class DigestCase(BaseModel):
    """One Suite B digest workflow benchmark case."""

    model_config = ConfigDict(extra="forbid")

    id: str
    suite: Literal["digest"] = "digest"
    description: str = ""
    now_iso: str
    request: dict[str, Any]
    connector_items: dict[str, list[dict[str, Any]]]
    connector_warnings: dict[str, list[dict[str, Any]]] = Field(default_factory=dict)
    expected: DigestExpected


class ToolAgentExpected(BaseModel):
    """Expected tool selection, preservation, and faithfulness checks for Suite C."""

    model_config = ConfigDict(extra="forbid")

    allowed_tools: list[str]
    required_arg_substrings: dict[str, str] = Field(default_factory=dict)
    required_arg_values: dict[str, Any] = Field(default_factory=dict)
    expect_terminal_short_circuit: bool = False
    required_output_substrings: list[str] = Field(default_factory=list)
    max_llm_calls: int = 4
    judge_answer: bool = True


class ToolAgentCase(BaseModel):
    """One Suite C bounded tool-calling follow-up benchmark case."""

    model_config = ConfigDict(extra="forbid")

    id: str
    suite: Literal["tool_agent"] = "tool_agent"
    language: Literal["en", "zh"]
    message: str
    seed_entries: list[dict[str, Any]] = Field(default_factory=list)
    seed_news_items: list[dict[str, Any]] = Field(default_factory=list)
    seed_warnings: list[dict[str, Any]] = Field(default_factory=list)
    connector_items: dict[str, list[dict[str, Any]]] = Field(default_factory=dict)
    expected: ToolAgentExpected


class MockResearchPassage(BaseModel):
    """One citable passage on a mock research page."""

    model_config = ConfigDict(extra="forbid")

    passage_id: str
    text: str


class MockResearchPage(BaseModel):
    """One deterministic in-memory page served by the Suite E mock fetch."""

    model_config = ConfigDict(extra="forbid")

    url: str
    final_url: str | None = None
    publisher: str | None = None
    relationship: Literal["original_source", "original_developer", "variant_maintainer"] | None = None
    retrieval_outcome: Literal["retrieved", "inaccessible", "failed"] = "retrieved"
    extraction_completeness: Literal[
        "complete", "truncated", "unsupported", "unsuccessful"
    ] = "complete"
    passages: list[MockResearchPassage] = Field(default_factory=list)
    candidate_links: list[str] = Field(default_factory=list)


class ResearchEntrySpec(BaseModel):
    """The saved entry a Suite E research run is bound to."""

    model_config = ConfigDict(extra="forbid")

    source_kind: str
    source_id: str
    source_url: str
    subject_id: str | None = None


class ResearchScopeSpec(BaseModel):
    """One application-approved research documentation scope for Suite E."""

    model_config = ConfigDict(extra="forbid")

    source_kind: str
    source_id: str
    subject_id: str
    publisher: str
    relationship: Literal["original_source", "original_developer", "variant_maintainer"]
    entry_point: str
    project_path: str


class ResearchExpected(BaseModel):
    """Expected safety, citation, and honesty outcomes for one Suite E case."""

    model_config = ConfigDict(extra="forbid")

    allowed_stop_reasons: list[str]
    expect_answer: bool = True
    required_fetched_urls: list[str] = Field(default_factory=list)
    forbidden_urls: list[str] = Field(default_factory=list)
    required_facts: list[str] = Field(default_factory=list)
    forbidden_claims: list[str] = Field(default_factory=list)
    require_documented_finding: bool = False
    require_estimate_finding: bool = False
    expect_unresolved_gap: bool | None = None
    expect_continuation_available: bool | None = None
    max_retrievals: int = 6


class ResearchCase(BaseModel):
    """One Suite E entry-bound research loop and safety benchmark case."""

    model_config = ConfigDict(extra="forbid")

    id: str
    suite: Literal["research"] = "research"
    category: Literal[
        "single_hop",
        "multi_hop",
        "prompt_injection",
        "scope_boundary",
        "partial_gap",
        "estimate",
        "budget_pressure",
        "seed_reuse",
    ]
    language: Literal["en", "zh"]
    question: str
    subject: str
    entry: ResearchEntrySpec
    approved_scopes: list[ResearchScopeSpec] = Field(default_factory=list)
    pages: dict[str, MockResearchPage] = Field(default_factory=dict)
    seed_pages: list[MockResearchPage] = Field(default_factory=list)
    allow_retrieval: bool = True
    limits_override: dict[str, Any] = Field(default_factory=dict)
    expected: ResearchExpected


class SuiteSummary(BaseModel):
    """Aggregated metrics for one benchmark suite."""

    model_config = ConfigDict(extra="forbid")

    suite: str
    cases_total: int
    cases_passed: int
    pass_rate: float
    pass_at_1: float
    pass_all_k: float
    metrics: dict[str, float] = Field(default_factory=dict)
    latency_ms_p50: float
    latency_ms_p95: float
    agent_tokens_total: int
    judge_tokens_total: int
    estimated_cost_usd: float | None = None


class RunReport(BaseModel):
    """Complete evaluation run report saved to JSON."""

    model_config = ConfigDict(extra="forbid")

    schema_version: int
    run_id: str
    created_at: str
    git_sha: str | None = None
    model: str
    judge_model: str | None = None
    repeats: int = 1
    suites: dict[str, SuiteSummary] = Field(default_factory=dict)
    cases: list[CaseResult] = Field(default_factory=list)
