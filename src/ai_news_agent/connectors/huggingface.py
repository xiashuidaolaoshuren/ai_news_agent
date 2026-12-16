"""Hugging Face Hub connector: trending model listing (Milestone 6 T2)."""

from __future__ import annotations

import asyncio
import os
from collections.abc import Callable
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import httpx

from ai_news_agent.connectors.base import ConnectorRequest, ConnectorResult
from ai_news_agent.connectors.topic_match import catalog_text_matches_topic
from ai_news_agent.huggingface_families import group_huggingface_families, huggingface_collect_limit
from ai_news_agent.request import huggingface_fields_from_structured_sources
from ai_news_agent.huggingface_model_card import normalize_model_card_snippet
from ai_news_agent.huggingface_profiles import (
    HF_PROFILE_BASE,
    OWNER_PROFILE_TIMEOUT,
    enrich_hf_owner_profiles,
)
from ai_news_agent.models import ConfidenceLevel, ConnectorWarning, NewsItem, SourceKind

if TYPE_CHECKING:
    from huggingface_hub import HfApi

MODEL_CARD_LIVE_SNIPPET_MAX = 4000


def _native_trending(model: Any) -> float:
    value = getattr(model, "trending_score", None)
    if isinstance(value, (int, float)):
        return float(value)
    return float("-inf")


def _hf_list_calls(
    request: ConnectorRequest,
    *,
    mode: str,
    collect_limit: int,
    filter_topics: list[str],
) -> list[dict[str, Any]]:
    base: dict[str, Any] = {
        "sort": "trending_score",
        "limit": collect_limit,
        "cardData": True,
    }
    if not filter_topics:
        if mode == "filtered":
            if request.huggingface_search:
                base["search"] = request.huggingface_search
            if request.huggingface_pipeline_tag:
                base["pipeline_tag"] = request.huggingface_pipeline_tag
        return [base]

    constrained = dict(base)
    if mode == "filtered" and request.huggingface_pipeline_tag:
        constrained["pipeline_tag"] = request.huggingface_pipeline_tag
    if len(filter_topics) > 1:
        if mode == "filtered" and request.huggingface_search:
            constrained["search"] = request.huggingface_search
        return [constrained]

    topic = filter_topics[0]
    search = request.huggingface_search if mode == "filtered" else None
    hint = huggingface_fields_from_structured_sources(
        connector_names=["huggingface"],
        topics=[topic],
        topics_explicit=True,
    ).get("huggingface_search")
    if search and (not hint or search.casefold() != hint.casefold()):
        constrained["search"] = search
        return [constrained]
    search_term = search or hint
    if not search_term:
        return [constrained]
    search_call = dict(constrained)
    search_call["search"] = search_term
    return [search_call, constrained]


class HuggingFaceConnector:
    """Collects trending Hugging Face models via ``HfApi.list_models``."""

    def __init__(
        self,
        *,
        api: HfApi | None = None,
        token: str | None = None,
        load_model_card: Callable[[str], Any] | None = None,
        profile_client: httpx.AsyncClient | None = None,
        owner_enrichment: bool = False,
    ) -> None:
        self._token = token if token is not None else os.environ.get("HUGGINGFACE_TOKEN") or None
        self._api = api
        self._load_model_card = load_model_card
        self._profile_client = profile_client
        self._owns_profile_client = profile_client is None
        self._owner_enrichment = owner_enrichment or profile_client is not None

    def name(self) -> str:
        return "huggingface"

    def _get_api(self) -> HfApi:
        if self._api is None:
            from huggingface_hub import HfApi

            self._api = HfApi(token=self._token)
        return self._api

    def _get_profile_client(self) -> httpx.AsyncClient:
        if self._profile_client is None:
            self._profile_client = httpx.AsyncClient(
                base_url=HF_PROFILE_BASE,
                timeout=OWNER_PROFILE_TIMEOUT,
                headers={"User-Agent": "ai-news-agent/0.1"},
            )
        return self._profile_client

    async def aclose(self) -> None:
        if self._owns_profile_client and self._profile_client is not None:
            await self._profile_client.aclose()
            self._profile_client = None

    async def collect(self, request: ConnectorRequest) -> ConnectorResult:
        mode = request.huggingface_discovery_mode or "global"
        display_limit = request.max_items
        collect_limit = huggingface_collect_limit(display_limit)
        filter_topics = [
            str(topic).strip()
            for topic in (request.topics or [])
            if str(topic).strip()
        ] if request.topics_are_filters else []
        calls = _hf_list_calls(
            request,
            mode=mode,
            collect_limit=collect_limit,
            filter_topics=filter_topics,
        )

        api = self._get_api()

        def _fetch_models(list_kwargs: dict[str, Any]) -> list[Any]:
            return list(api.list_models(**list_kwargs))

        warnings: list[ConnectorWarning] = []
        fetched_models: list[Any] = []
        failed_calls = 0
        for list_kwargs in calls:
            try:
                fetched_models.extend(await asyncio.to_thread(_fetch_models, list_kwargs))
            except Exception as exc:
                failed_calls += 1
                warnings.append(_warning_for_request_exception(exc))
        if failed_calls == len(calls):
            return ConnectorResult(items=[], warnings=warnings, raw_count=0)

        models: list[Any] = []
        seen_ids: set[str] = set()
        for model in fetched_models:
            model_id = getattr(model, "id", None)
            if model_id is not None:
                key = str(model_id)
                if key in seen_ids:
                    continue
                seen_ids.add(key)
            models.append(model)
        models.sort(key=_native_trending, reverse=True)

        collected_at = datetime.now(UTC)
        discovery_mode = "filtered" if mode == "filtered" else "global"
        items: list[NewsItem] = []
        for model in models:
            if _missing_required_model_fields(model):
                warnings.append(
                    ConnectorWarning(
                        connector=self.name(),
                        code="skipped_malformed_model",
                        message="Skipped Hugging Face model row missing id",
                        detail=str(getattr(model, "id", None)),
                    )
                )
                continue
            if model.trending_score is None:
                warnings.append(
                    ConnectorWarning(
                        connector=self.name(),
                        code="missing_trend_evidence",
                        message=(
                            "Hugging Face model missing native trending_score; "
                            "ranking confidence lowered"
                        ),
                        detail=str(model.id),
                    )
                )
            item = _model_to_news_item(model, discovery_mode, collected_at, request.topics)
            if filter_topics and not item.topic_matches:
                continue
            items.append(item)

        grouped_items = group_huggingface_families(items, limit=display_limit)
        if self._owner_enrichment:
            profile_client = self._get_profile_client()
            grouped_items, profile_warnings = await enrich_hf_owner_profiles(
                grouped_items,
                client=profile_client,
            )
            warnings.extend(profile_warnings)
        return ConnectorResult(items=grouped_items, warnings=warnings, raw_count=len(models))

    async def enrich_news_item(
        self,
        item: NewsItem,
        request_topics: list[str] | None = None,
    ) -> tuple[NewsItem, list[ConnectorWarning]]:
        """Load the family representative model-card README for rank follow-up."""
        _ = request_topics
        if item.source is not SourceKind.HUGGINGFACE:
            return item, []
        evidence = dict(item.source_evidence or {})
        if evidence.get("model_card_live_fetched"):
            return item, []

        repo_id = item.source_id

        def _load() -> Any:
            loader = self._load_model_card
            if loader is None:
                from huggingface_hub import ModelCard

                return ModelCard.load(repo_id, token=self._token)
            return loader(repo_id)

        try:
            card = await asyncio.to_thread(_load)
            text = _extract_model_card_text(card)
            cleaned = normalize_model_card_snippet(
                text or "",
                source_url=item.url,
                max_chars=MODEL_CARD_LIVE_SNIPPET_MAX,
            )
            if not cleaned:
                return item, [_model_card_unavailable_warning(repo_id, "empty model card")]
            new_evidence = {**evidence, "model_card_live_fetched": True}
            enriched = item.model_copy(
                update={
                    "raw_snippet": cleaned,
                    "source_evidence": new_evidence,
                    "content_confidence": ConfidenceLevel.MEDIUM,
                }
            )
            return enriched, []
        except Exception as exc:
            return item, [_model_card_unavailable_warning(repo_id, str(exc))]


def _extract_model_card_text(card: Any) -> str | None:
    for attr in ("content", "text"):
        value = getattr(card, attr, None)
        if value is not None:
            text = str(value).strip()
            if text:
                return text
    return None


def _model_card_unavailable_warning(repo_id: str, detail: str) -> ConnectorWarning:
    return ConnectorWarning(
        connector="huggingface",
        code="model_card_unavailable",
        message="Hugging Face model card README unavailable for follow-up enrichment",
        detail=f"{repo_id}: {detail}"[:300],
    )


def _missing_required_model_fields(model: Any) -> bool:
    model_id = getattr(model, "id", None)
    return model_id is None or not str(model_id).strip()


def _warning_for_request_exception(exc: Exception) -> ConnectorWarning:
    message = str(exc).lower()
    status_code = getattr(exc, "response", None)
    if status_code is not None:
        status_code = getattr(status_code, "status_code", None)
    if status_code == 429 or "429" in message or "rate limit" in message:
        return ConnectorWarning(
            connector="huggingface",
            code="rate_limited",
            message="Hugging Face Hub rate limit reached",
            detail=str(exc)[:300],
        )
    return ConnectorWarning(
        connector="huggingface",
        code="request_failed",
        message="Hugging Face list_models request failed",
        detail=str(exc)[:300],
    )


def _model_to_news_item(
    model: Any,
    discovery_mode: str,
    collected_at: datetime,
    request_topics: list[str],
) -> NewsItem:
    model_id = str(model.id)
    title = model_id.rsplit("/", 1)[-1] if "/" in model_id else model_id
    raw_snippet = _card_summary(model)
    tags = ["huggingface", "model"]
    if model.tags:
        tags.extend(str(t) for t in model.tags if t is not None)

    topic_matches = _topic_matches(request_topics, model)
    completeness = _metadata_completeness(model, has_snippet=bool(raw_snippet))
    content_confidence = ConfidenceLevel.MEDIUM if raw_snippet else ConfidenceLevel.LOW
    base_model = _card_base_model(model)

    return NewsItem(
        source=SourceKind.HUGGINGFACE,
        source_id=model_id,
        url=f"https://huggingface.co/{model_id}",
        title=title,
        published_at=model.last_modified,
        collected_at=collected_at,
        author=model.author,
        stars_or_views=None,
        language=None,
        metadata_completeness=completeness,
        raw_snippet=raw_snippet,
        tags=tags,
        topic_matches=topic_matches,
        content_confidence=content_confidence,
        source_evidence={
            "trending_score": model.trending_score,
            "downloads_30d": model.downloads,
            "downloads_all_time": model.downloads_all_time,
            "likes": model.likes,
            "pipeline_tag": model.pipeline_tag,
            "library_name": model.library_name,
            "gated": model.gated,
            "discovery_mode": discovery_mode,
            **({"base_model": base_model} if base_model else {}),
        },
    )


def _card_base_model(model: Any) -> str | None:
    """The declared base model; a card list yields its first model ID."""
    card_data = model.card_data
    if card_data is None:
        return None
    value = getattr(card_data, "base_model", None)
    if isinstance(value, list | tuple):
        for candidate in value:
            text = str(candidate).strip()
            if text:
                return text
        return None
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _card_summary(model: Any) -> str | None:
    card_data = model.card_data
    if card_data is None:
        return None
    for attr in ("summary", "description"):
        value = getattr(card_data, attr, None)
        if value is not None:
            text = str(value).strip()
            if text:
                return text[:650]
    return None


def _topic_matches(request_topics: list[str], model: Any) -> list[str]:
    parts = [str(model.id or "")]
    if model.pipeline_tag:
        parts.append(str(model.pipeline_tag))
    if model.tags:
        parts.extend(str(t) for t in model.tags if t is not None)
    summary = _card_summary(model)
    if summary:
        parts.append(summary)
    haystack = " ".join(parts)
    matched: list[str] = []
    for topic in request_topics:
        if topic.strip() and catalog_text_matches_topic(haystack, topic):
            matched.append(topic)
    return matched


def _metadata_completeness(model: Any, *, has_snippet: bool) -> float:
    score = 0.35
    if model.pipeline_tag:
        score += 0.2
    if model.library_name:
        score += 0.15
    if model.trending_score is not None:
        score += 0.15
    if model.downloads is not None:
        score += 0.1
    if has_snippet:
        score += 0.05
    return min(score, 1.0)
