"""Build a digest request from a saved schedule and live source settings (T4)."""

from __future__ import annotations

from dataclasses import replace

from ai_news_agent.request import (
    DigestRequest,
    huggingface_fields_from_structured_sources,
    primary_source_from_names,
)
from ai_news_agent.scheduling.models import DigestSchedule
from ai_news_agent.source_settings import (
    JUYA_ALL_CONFIRMATION_THRESHOLD,
    SourceSettingsService,
)


def build_scheduled_request(
    schedule: DigestSchedule, settings: SourceSettingsService
) -> DigestRequest:
    """Build the request for ``schedule`` using profiles and language read fresh."""
    names = [source.value for source in schedule.sources]
    stripped_topic = schedule.topic.strip() if isinstance(schedule.topic, str) else ""
    topic = stripped_topic or None
    topics = [topic] if topic else None

    kw: dict[str, object] = {
        "connector_names": names,
        "primary_source": primary_source_from_names(names),
        "topics_are_filters": topic is not None,
    }
    if topics is not None:
        kw["topics"] = topics
    if "juya" in names:
        kw["juya_item_mode"] = "stories"
    kw.update(
        huggingface_fields_from_structured_sources(
            connector_names=names,
            topics=topics,
            topics_explicit=topics is not None,
        )
    )

    applied = settings.apply(DigestRequest(**kw))  # type: ignore[arg-type]
    if applied.juya_item_count_all and applied.juya_all_selection_limit is None:
        applied = replace(
            applied,
            juya_all_selection_limit=JUYA_ALL_CONFIRMATION_THRESHOLD,
        )
    return applied


__all__ = ["build_scheduled_request"]
