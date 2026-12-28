"""Session and message API DTOs (Milestone 8A.1 T14)."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from ai_news_agent.api.schemas.digests import DigestView
from ai_news_agent.collection_outcomes import CollectionOutcome
from ai_news_agent.models import ConnectorWarning
from ai_news_agent.research_evidence import ExtractionCompleteness, RetrievalOutcome
from ai_news_agent.research_scope import Relationship


class SessionOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    title: str | None
    connector_names: list[str] | None
    items_per_source: int | None
    created_at: datetime
    updated_at: datetime
    digest_count: int = 0
    active_request_id: str | None = None
    # The scheduled digest this chat was started from; null for ordinary chats.
    scheduled_digest_id: int | None = None


class SessionListPage(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sessions: list[SessionOut]
    next_cursor: str | None


class SessionPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str | None = None
    connector_names: list[str] | None = None
    items_per_source: int | None = None


FollowupAction = Literal["deep_dive", "ask"]


class FollowupTarget(BaseModel):
    model_config = ConfigDict(extra="forbid")

    digest_id: int
    display_rank: int


class ResearchTarget(BaseModel):
    model_config = ConfigDict(extra="forbid")

    digest_id: int
    display_rank: int


class JuyaConfirmationOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    story_count: int
    issue: str
    issue_number: str
    issues: list[dict[str, str]] | None = None


class ResolvedRequestOut(BaseModel):
    """Public, user-relevant options of one resolved digest request."""

    model_config = ConfigDict(extra="forbid")

    sources: list[str] = Field(default_factory=list)
    per_source: int | None = None
    counts: dict[str, str] = Field(default_factory=dict)
    timeframe: str | None = None
    windows: dict[str, str] = Field(default_factory=dict)
    topics: list[str] = Field(default_factory=list)
    language: str | None = None
    audience: str | None = None


class ResearchSummaryOut(BaseModel):
    """The three fields a saved research reply needs to offer its controls."""

    model_config = ConfigDict(extra="forbid")

    record_request_id: str
    stop_reason: str
    continuation_available: bool


class ResearchRequestOut(BaseModel):
    """What one research message asked for, so its chip and link survive reload."""

    model_config = ConfigDict(extra="forbid")

    kind: Literal["research", "read_more", "reanswer", "continuation", "saved_question"]
    target: ResearchTarget
    question: str
    retrieves: bool
    language: str | None = None
    continues_message_id: int | None = None
    record_request_id: str | None = None
    continuation_of: str | None = None


class ResearchClarificationOut(BaseModel):
    """One pending research question and the subjects it offers."""

    model_config = ConfigDict(extra="forbid")

    kind: Literal["entry", "variant", "story"]
    choices: list[str] = Field(default_factory=list)
    active: bool
    #: The target entry's language, so the chrome around the choices follows it.
    language: str | None = None


class ResearchOfferOut(BaseModel):
    """An Ask reply's offer to research the same question for its entry."""

    model_config = ConfigDict(extra="forbid")

    target: ResearchTarget
    question: str
    active: bool
    #: The target entry's language, so the offer's copy follows it.
    language: str | None = None


ResearchUnavailableOut = Literal["no_model", "tokenizer", "no_handoff"]


class ResearchPassageOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    passage_id: str
    text: str


class ResearchSourceOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    number: int
    url: str
    read: bool
    outcome: RetrievalOutcome
    completeness: ExtractionCompleteness
    relationship: Relationship | None = None
    publisher: str | None = None
    retrieved_at: datetime | None = None
    snapshot_at: datetime | None = None
    reused: bool
    passages: list[ResearchPassageOut] = Field(default_factory=list)


class ResearchCitationOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_number: int
    passage_id: str


class ResearchFindingOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    claim: str
    assumptions: list[str] = Field(default_factory=list)
    citations: list[ResearchCitationOut] = Field(default_factory=list)


class ResearchViewOut(BaseModel):
    """Structured public view of one research or saved-evidence reply."""

    model_config = ConfigDict(extra="forbid")

    kind: Literal["research", "saved"]
    record_request_id: str
    stop_reason: str
    continuation_available: bool
    summary: str | None = None
    documented: list[ResearchFindingOut] = Field(default_factory=list)
    estimates: list[ResearchFindingOut] = Field(default_factory=list)
    qualifications: list[str] = Field(default_factory=list)
    unresolved_gap: str | None = None
    limitations: list[str] = Field(default_factory=list)
    sources: list[ResearchSourceOut] = Field(default_factory=list)
    evidence_at: datetime | None = None


class MessageOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: int
    session_id: str
    sequence: int
    role: str
    content: str
    run_id: int | None
    created_at: datetime
    digest_id: int | None = None
    warnings: list[ConnectorWarning] = Field(default_factory=list)
    digest: DigestView | None = None
    #: What a user message's digest run actually used, when it started one.
    request: ResolvedRequestOut | None = None
    followup_target: FollowupTarget | None = None
    followup_action: FollowupAction | None = None
    #: Related ranks of a deep-dive reply's target entry, so the card keeps its chip
    #: even when the target digest is on an older page.
    followup_related_display_ranks: list[int] = Field(default_factory=list)
    juya_confirmation: JuyaConfirmationOut | None = None
    #: How the assistant message's digest run ended, when it saved one.
    collection_outcome: CollectionOutcome | None = None
    #: The saved investigation behind this reply, so its controls survive reload.
    research: ResearchSummaryOut | None = None
    #: The structured answer of a research reply, built from its saved record.
    research_view: ResearchViewOut | None = None
    #: What this message asked research to do, on the user and assistant message.
    research_request: ResearchRequestOut | None = None
    #: A pending research question the assistant asked, with its choices.
    research_clarification: ResearchClarificationOut | None = None
    #: An Ask reply's offer to research the same question.
    research_offer: ResearchOfferOut | None = None
    #: Why research did not start, when a reply reports it.
    research_unavailable: ResearchUnavailableOut | None = None


class MessageListPage(BaseModel):
    model_config = ConfigDict(extra="forbid")

    messages: list[MessageOut]
    next_cursor: str | None


class JuyaConfirmationBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["continue", "cancel"]


class PostMessageBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    content: str
    client_request_id: str | None = Field(default=None)
    juya_item_mode: Literal["issue", "stories"] = "issue"
    followup_target: FollowupTarget | None = None
    followup_action: FollowupAction | None = None
    #: Investigate one saved entry; never combined with follow-up or repeat fields.
    research_target: ResearchTarget | None = None
    #: Link a new research request to an earlier research request in this session.
    research_continuation_of: str | None = None
    #: Start a fresh run from the resolution stored for this earlier user message.
    repeat_of_user_message_id: int | None = None
    #: With a repeat id: use this catalog source instead of the stored sources.
    replace_source: str | None = None

    @model_validator(mode="after")
    def _followup_target_and_action_paired(self) -> PostMessageBody:
        has_target = self.followup_target is not None
        has_action = self.followup_action is not None
        if (self.research_target is not None or self.research_continuation_of is not None) and (
            has_target or has_action or self.repeat_of_user_message_id is not None
        ):
            raise ValueError("research and follow-up or repeat fields are mutually exclusive")
        if has_target != has_action:
            raise ValueError(
                "followup_target and followup_action must both be present or both absent"
            )
        if self.replace_source is not None and self.repeat_of_user_message_id is None:
            raise ValueError(
                "replace_source requires repeat_of_user_message_id"
            )
        if self.repeat_of_user_message_id is not None and (has_target or has_action):
            raise ValueError(
                "repeat_of_user_message_id and followup fields are mutually exclusive"
            )
        return self


MatchKind = Literal["title", "user", "assistant"]


class SessionSearchHitOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    session_id: str
    title: str | None
    updated_at: datetime
    match_kind: MatchKind
    message_id: int | None
    excerpt: str


class SessionSearchPageOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    hits: list[SessionSearchHitOut]
    next_cursor: str | None


class RequestOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    session_id: str
    status: str
    user_message_id: int
    assistant_message_id: int | None
    run_id: int | None
    error_code: str | None
    error_message: str | None
    started_at: datetime
    completed_at: datetime | None
