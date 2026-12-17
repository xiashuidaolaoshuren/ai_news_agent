"""Tests for HuggingFaceConnector (Milestone 6 T2)."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from ai_news_agent.connectors.base import ConnectorRequest
from ai_news_agent.connectors.huggingface import HuggingFaceConnector
from ai_news_agent.models import ConfidenceLevel, SourceKind

FIXTURES = Path(__file__).resolve().parent / "fixtures"


def _load_fixture(name: str) -> Any:
    path = FIXTURES / name
    assert path.is_file(), f"missing fixture {path}"
    with path.open(encoding="utf-8") as f:
        return json.load(f)


@dataclass
class FakeHfApi:
    """Test double for huggingface_hub.HfApi."""

    models: list[Any] = field(default_factory=list)
    error: Exception | None = None
    list_models_calls: list[dict[str, Any]] = field(default_factory=list)
    list_datasets_called: bool = False
    list_spaces_called: bool = False

    def list_models(self, **kwargs: Any) -> list[Any]:
        self.list_models_calls.append(dict(kwargs))
        if self.error is not None:
            raise self.error
        return list(self.models)

    def list_datasets(self, **kwargs: Any) -> list[Any]:
        self.list_datasets_called = True
        return []

    def list_spaces(self, **kwargs: Any) -> list[Any]:
        self.list_spaces_called = True
        return []


def _model_info_from_dict(data: dict[str, Any]) -> Any:
    from huggingface_hub.hf_api import ModelInfo

    return ModelInfo(
        id=data.get("id"),
        author=data.get("author"),
        downloads=data.get("downloads"),
        downloads_all_time=data.get("downloads_all_time"),
        likes=data.get("likes"),
        last_modified=data.get("last_modified"),
        pipeline_tag=data.get("pipeline_tag"),
        library_name=data.get("library_name"),
        gated=data.get("gated"),
        tags=data.get("tags"),
        trending_score=data.get("trending_score"),
        card_data=data.get("card_data"),
    )


def test_huggingface_connector_stub_name() -> None:
    conn = HuggingFaceConnector(api=FakeHfApi())
    assert conn.name() == "huggingface"


def test_connector_request_has_huggingface_fields() -> None:
    req = ConnectorRequest(
        topics=["RAG"],
        huggingface_discovery_mode="filtered",
        huggingface_search="RAG",
        huggingface_pipeline_tag="text-generation",
    )
    assert req.huggingface_discovery_mode == "filtered"
    assert req.huggingface_search == "RAG"
    assert req.huggingface_pipeline_tag == "text-generation"


def test_collect_global_trending_maps_models_to_news_items() -> None:
    raw = _load_fixture("huggingface_models_sample.json")
    models = [_model_info_from_dict(row) for row in raw]
    api = FakeHfApi(models=models)

    async def main() -> None:
        conn = HuggingFaceConnector(api=api)
        out = await conn.collect(
            ConnectorRequest(
                topics=["model releases"],
                max_items=10,
                huggingface_discovery_mode="global",
            )
        )
        assert out.raw_count == 2
        assert len(out.items) == 2
        assert all(i.source is SourceKind.HUGGINGFACE for i in out.items)
        assert api.list_models_calls == [
            {"sort": "trending_score", "limit": 40, "cardData": True}
        ]
        assert api.list_datasets_called is False
        assert api.list_spaces_called is False

        first = out.items[0]
        assert first.source_id == "meta-llama/Llama-3.1-8B"
        assert first.url == "https://huggingface.co/meta-llama/Llama-3.1-8B"
        assert first.author == "meta-llama"
        assert first.stars_or_views is None
        assert first.published_at == datetime(2026, 5, 10, 8, 0, tzinfo=UTC)
        assert first.source_evidence == {
            "trending_score": 88,
            "downloads_30d": 150000,
            "downloads_all_time": 2500000,
            "likes": 420,
            "pipeline_tag": "text-generation",
            "library_name": "transformers",
            "gated": False,
            "discovery_mode": "global",
        }

        second = out.items[1]
        assert second.source_id == "mistralai/Mistral-7B-v0.1"
        assert second.source_evidence["discovery_mode"] == "global"
        assert second.source_evidence["trending_score"] == 72

    asyncio.run(main())


class _TopicHfApi(FakeHfApi):
    def __init__(self, *, search_models: list[Any], trending_models: list[Any]) -> None:
        super().__init__()
        self.search_models = search_models
        self.trending_models = trending_models

    def list_models(self, **kwargs: Any) -> list[Any]:
        self.list_models_calls.append(dict(kwargs))
        if kwargs.get("search"):
            return list(self.search_models)
        return list(self.trending_models)


def _catalog_model(
    model_id: str,
    score: int,
    *,
    tags: list[str] | None = None,
    summary: str | None = None,
) -> Any:
    return SimpleNamespace(
        id=model_id,
        author=model_id.split("/", 1)[0],
        downloads=100,
        downloads_all_time=500,
        likes=10,
        last_modified=datetime(2026, 5, 10, 8, 0, tzinfo=UTC),
        pipeline_tag="text-generation",
        library_name="transformers",
        gated=False,
        tags=tags or [],
        trending_score=score,
        card_data=SimpleNamespace(summary=summary) if summary else None,
    )


def test_agent_topic_filters_hf_before_grouping_and_caps_display_count() -> None:
    agentic = _catalog_model("lab/agentic-coder", 100, tags=["agents"])
    svg_noise = _catalog_model(
        "lab/prettifier", 99, tags=["svg"], summary="Draws decorative vector art"
    )
    tag_only = _catalog_model("lab/tag-only-builder", 80, tags=["agent"])
    medical = _catalog_model(
        "med/clinical-model", 90, tags=["medical"], summary="Clinical diagnosis summaries"
    )
    matching_sibling = _catalog_model("org/AgentKit-7B", 60, tags=["agentic"])
    hotter_unrelated_sibling = _catalog_model("org/AgentKit-7B-GGUF", 95, tags=["quantized"])
    api = _TopicHfApi(
        search_models=[agentic, svg_noise],
        trending_models=[
            medical,
            hotter_unrelated_sibling,
            agentic,
            tag_only,
            matching_sibling,
        ],
    )

    async def main() -> None:
        connector = HuggingFaceConnector(api=api)
        result = await connector.collect(
            ConnectorRequest(
                topics=["agents"],
                topics_are_filters=True,
                max_items=5,
                huggingface_discovery_mode="filtered",
                huggingface_search="agent",
            )
        )
        assert [item.source_id for item in result.items] == [
            "lab/agentic-coder",
            "lab/tag-only-builder",
            "org/AgentKit-7B",
        ]
        assert all(item.topic_matches for item in result.items)
        assert [call.get("search") for call in api.list_models_calls] == ["agent", None]
        assert all(call["limit"] == 20 and call["sort"] == "trending_score" for call in api.list_models_calls)
        assert api.list_models_calls[1] == {
            "sort": "trending_score",
            "limit": 20,
            "cardData": True,
        }

    asyncio.run(main())


def test_multi_topic_hf_filter_uses_one_trending_pool_for_every_topic() -> None:
    agent = _catalog_model("lab/agentic-coder", 90, tags=["agents"])
    rag = _catalog_model("lab/rag-retriever", 80, summary="Retrieval augmented generation")
    medical = _catalog_model("med/clinical-model", 99, summary="Diagnosis summaries")
    api = _TopicHfApi(
        search_models=[],
        trending_models=[medical, agent, rag],
    )

    async def main() -> None:
        result = await HuggingFaceConnector(api=api).collect(
            ConnectorRequest(
                topics=["agents", "RAG"],
                topics_are_filters=True,
                huggingface_discovery_mode="filtered",
            )
        )
        assert [item.source_id for item in result.items] == [
            "lab/agentic-coder",
            "lab/rag-retriever",
        ]
        assert api.list_models_calls == [
            {"sort": "trending_score", "limit": 40, "cardData": True}
        ]

        empty = await HuggingFaceConnector(api=api).collect(
            ConnectorRequest(
                topics=["quantum"],
                topics_are_filters=True,
                huggingface_discovery_mode="filtered",
            )
        )
        assert empty.items == []

    asyncio.run(main())


def test_single_topic_without_explicit_search_derives_search_and_trending_candidates() -> None:
    agent = _catalog_model("lab/agentic-coder", 90, tags=["agents"])
    tag_only = _catalog_model("lab/tag-only-builder", 80, tags=["agent"])
    medical = _catalog_model("med/clinical-model", 99, summary="Diagnosis summaries")
    api = _TopicHfApi(search_models=[agent], trending_models=[medical, tag_only])

    async def main() -> None:
        result = await HuggingFaceConnector(api=api).collect(
            ConnectorRequest(topics=["agents"], topics_are_filters=True)
        )
        assert [item.source_id for item in result.items] == [
            "lab/agentic-coder",
            "lab/tag-only-builder",
        ]
        assert [call.get("search") for call in api.list_models_calls] == ["agent", None]

    asyncio.run(main())


def test_filtered_topic_keeps_failure_warning_from_one_candidate_call() -> None:
    tag_only = _catalog_model("lab/tag-only-builder", 80, tags=["agent"])

    class _SearchFailsApi(FakeHfApi):
        def list_models(self, **kwargs: Any) -> list[Any]:
            self.list_models_calls.append(dict(kwargs))
            if kwargs.get("search"):
                raise RuntimeError("search unavailable")
            return [tag_only]

    async def main() -> None:
        result = await HuggingFaceConnector(api=_SearchFailsApi()).collect(
            ConnectorRequest(topics=["agents"], topics_are_filters=True)
        )
        assert [item.source_id for item in result.items] == ["lab/tag-only-builder"]
        assert [warning.code for warning in result.warnings] == ["request_failed"]

    asyncio.run(main())


def test_collect_filtered_search_passes_search_and_records_discovery_mode() -> None:
    raw = _load_fixture("huggingface_models_sample.json")
    models = [_model_info_from_dict(row) for row in raw[:1]]
    api = FakeHfApi(models=models)

    async def main() -> None:
        conn = HuggingFaceConnector(api=api)
        out = await conn.collect(
            ConnectorRequest(
                topics=["RAG"],
                max_items=5,
                huggingface_discovery_mode="filtered",
                huggingface_search="RAG",
            )
        )
        assert len(out.items) == 1
        assert out.items[0].source_evidence["discovery_mode"] == "filtered"
        assert api.list_models_calls == [
            {"sort": "trending_score", "limit": 20, "search": "RAG", "cardData": True}
        ]

    asyncio.run(main())


def test_collect_filtered_pipeline_tag_passes_pipeline_tag() -> None:
    raw = _load_fixture("huggingface_models_sample.json")
    models = [_model_info_from_dict(row) for row in raw[:1]]
    api = FakeHfApi(models=models)

    async def main() -> None:
        conn = HuggingFaceConnector(api=api)
        out = await conn.collect(
            ConnectorRequest(
                topics=["model releases"],
                max_items=5,
                huggingface_discovery_mode="filtered",
                huggingface_pipeline_tag="text-generation",
            )
        )
        assert len(out.items) == 1
        assert out.items[0].source_evidence["discovery_mode"] == "filtered"
        assert api.list_models_calls == [
            {
                "sort": "trending_score",
                "limit": 20,
                "pipeline_tag": "text-generation",
                "cardData": True,
            }
        ]

    asyncio.run(main())


def test_collect_maps_card_summary_to_raw_snippet() -> None:
    model = _model_info_from_dict(
        {
            "id": "org/demo-model",
            "author": "org",
            "downloads": 1000,
            "likes": 10,
            "trending_score": 50,
            "pipeline_tag": "text-generation",
            "card_data": SimpleNamespace(
                summary="  A compact instruction-tuned model for demos.  "
            ),
        }
    )
    api = FakeHfApi(models=[model])

    async def main() -> None:
        conn = HuggingFaceConnector(api=api)
        out = await conn.collect(
            ConnectorRequest(
                topics=["model releases"],
                max_items=5,
                huggingface_discovery_mode="global",
            )
        )
        assert len(out.items) == 1
        assert out.items[0].raw_snippet == "A compact instruction-tuned model for demos."

    asyncio.run(main())


def test_collect_reads_first_base_model_from_a_card_list() -> None:
    model = _model_info_from_dict(
        {
            "id": "org/variant-model",
            "author": "org",
            "downloads": 10,
            "likes": 1,
            "trending_score": 5,
            "pipeline_tag": "text-generation",
            "card_data": SimpleNamespace(base_model=["BaseOrg/base-one", "BaseOrg/base-two"]),
        }
    )

    async def main() -> None:
        conn = HuggingFaceConnector(api=FakeHfApi(models=[model]))
        out = await conn.collect(
            ConnectorRequest(
                topics=["models"],
                max_items=5,
                huggingface_discovery_mode="global",
            )
        )
        assert out.items[0].source_evidence["base_model"] == "BaseOrg/base-one"

    asyncio.run(main())


def test_collect_skips_malformed_model_missing_id() -> None:
    valid = _model_info_from_dict(_load_fixture("huggingface_models_sample.json")[0])
    malformed = _model_info_from_dict(
        {
            "id": None,
            "author": "broken",
            "downloads": 1,
            "likes": 0,
            "trending_score": 1,
        }
    )
    api = FakeHfApi(models=[valid, malformed])

    async def main() -> None:
        conn = HuggingFaceConnector(api=api)
        out = await conn.collect(
            ConnectorRequest(
                topics=["model releases"],
                max_items=10,
                huggingface_discovery_mode="global",
            )
        )
        assert out.raw_count == 2
        assert len(out.items) == 1
        assert out.items[0].source_id == "meta-llama/Llama-3.1-8B"
        assert any(w.code == "skipped_malformed_model" for w in out.warnings)

    asyncio.run(main())


def test_collect_missing_trend_evidence_keeps_item_with_warning() -> None:
    model = _model_info_from_dict(
        {
            "id": "org/no-trend",
            "author": "org",
            "downloads": 10,
            "likes": 1,
            "trending_score": None,
            "pipeline_tag": "text-generation",
        }
    )
    api = FakeHfApi(models=[model])

    async def main() -> None:
        conn = HuggingFaceConnector(api=api)
        out = await conn.collect(
            ConnectorRequest(
                topics=["model releases"],
                max_items=5,
                huggingface_discovery_mode="global",
            )
        )
        assert len(out.items) == 1
        assert out.items[0].source_id == "org/no-trend"
        assert out.items[0].source_evidence["trending_score"] is None
        assert any(w.code == "missing_trend_evidence" for w in out.warnings)

    asyncio.run(main())


def test_collect_request_failure_emits_warning_and_empty_items() -> None:
    api = FakeHfApi(error=RuntimeError("hub unavailable"))

    async def main() -> None:
        conn = HuggingFaceConnector(api=api)
        out = await conn.collect(
            ConnectorRequest(
                topics=["model releases"],
                max_items=5,
                huggingface_discovery_mode="global",
            )
        )
        assert out.items == []
        assert out.raw_count == 0
        assert any(w.code == "request_failed" for w in out.warnings)

    asyncio.run(main())


def test_collect_rate_limited_emits_warning() -> None:
    api = FakeHfApi(error=Exception("429 rate limit exceeded"))

    async def main() -> None:
        conn = HuggingFaceConnector(api=api)
        out = await conn.collect(
            ConnectorRequest(
                topics=["model releases"],
                max_items=5,
                huggingface_discovery_mode="global",
            )
        )
        assert out.items == []
        assert any(w.code == "rate_limited" for w in out.warnings)

    asyncio.run(main())


def _hf_enrich_item(
    *,
    raw_snippet: str | None = None,
    source_evidence: dict[str, object] | None = None,
) -> NewsItem:
    from ai_news_agent.models import NewsItem

    return NewsItem(
        source=SourceKind.HUGGINGFACE,
        source_id="org/demo-model",
        url="https://huggingface.co/org/demo-model",
        title="demo-model",
        collected_at=datetime(2026, 5, 10, 8, 0, tzinfo=UTC),
        raw_snippet=raw_snippet,
        content_confidence=ConfidenceLevel.LOW,
        source_evidence=source_evidence or {},
    )


def test_enrich_skips_hub_when_model_card_already_fetched() -> None:
    load_calls: list[str] = []

    def fake_load(repo_id: str) -> SimpleNamespace:
        load_calls.append(repo_id)
        return SimpleNamespace(content="README body")

    item = _hf_enrich_item(
        raw_snippet="saved readme",
        source_evidence={"model_card_live_fetched": True},
    )
    conn = HuggingFaceConnector(api=FakeHfApi(), load_model_card=fake_load)

    async def main() -> None:
        enriched, warnings = await conn.enrich_news_item(item)
        assert load_calls == []
        assert enriched.raw_snippet == "saved readme"
        assert warnings == []

    asyncio.run(main())


def test_enrich_loads_model_card_with_connector_token(monkeypatch: Any) -> None:
    calls: list[dict[str, Any]] = []

    def fake_load(repo_id: str, **kwargs: Any) -> SimpleNamespace:
        calls.append({"repo_id": repo_id, **kwargs})
        return SimpleNamespace(content="README body")

    from huggingface_hub import ModelCard

    monkeypatch.setattr(ModelCard, "load", fake_load)

    item = _hf_enrich_item(raw_snippet=None, source_evidence={})
    conn = HuggingFaceConnector(api=FakeHfApi(), token="hf_test_token")

    async def main() -> None:
        enriched, warnings = await conn.enrich_news_item(item)
        assert warnings == []
        assert enriched.raw_snippet is not None
        assert calls == [{"repo_id": "org/demo-model", "token": "hf_test_token"}]

    asyncio.run(main())


def test_enrich_maps_readme_to_raw_snippet_and_marks_fetched() -> None:
    long_text = "x" * 5000

    def fake_load(repo_id: str) -> SimpleNamespace:
        assert repo_id == "org/demo-model"
        return SimpleNamespace(content=f"  {long_text}  ")

    item = _hf_enrich_item(raw_snippet=None, source_evidence={"trending_score": 1})
    conn = HuggingFaceConnector(api=FakeHfApi(), load_model_card=fake_load)

    async def main() -> None:
        enriched, warnings = await conn.enrich_news_item(item)
        assert warnings == []
        assert enriched.raw_snippet is not None
        assert len(enriched.raw_snippet) <= 4000
        assert enriched.raw_snippet.startswith("x")
        assert "Excerpt shortened" in enriched.raw_snippet
        assert enriched.source_evidence.get("model_card_live_fetched") is True

    asyncio.run(main())


def test_enrich_normalizes_readme_before_bounding_snippet() -> None:
    preamble = "<div>" + ("<img src=\"badge.svg\" alt=\"badge\">" * 300) + "</div>"
    specs = """\
<table><tr><td><strong>Architecture</strong></td><td>Mixture-of-Experts</td></tr></table>
"""
    readme = preamble + "\n\nUseful model overview.\n\n" + specs

    def fake_load(repo_id: str) -> SimpleNamespace:
        assert repo_id == "org/demo-model"
        return SimpleNamespace(content=readme)

    item = _hf_enrich_item(
        raw_snippet="collect snippet",
        source_evidence={"trending_score": 88.0, "downloads_30d": 1200},
    )
    conn = HuggingFaceConnector(api=FakeHfApi(), load_model_card=fake_load)

    async def main() -> None:
        enriched, warnings = await conn.enrich_news_item(item)
        assert warnings == []
        assert enriched.raw_snippet is not None
        assert "Useful model overview." in enriched.raw_snippet
        assert "**Architecture**" in enriched.raw_snippet
        assert "Mixture-of-Experts" in enriched.raw_snippet
        assert "<div" not in enriched.raw_snippet
        assert "badge.svg" not in enriched.raw_snippet
        assert len(enriched.raw_snippet) <= 4000
        assert enriched.source_evidence["trending_score"] == 88.0
        assert enriched.source_evidence["downloads_30d"] == 1200
        assert enriched.source_evidence["model_card_live_fetched"] is True

    asyncio.run(main())


def test_enrich_treats_decoration_only_readme_as_unavailable() -> None:
    def fake_load(_repo_id: str) -> SimpleNamespace:
        return SimpleNamespace(
            content='<div><img src="logo.png" alt="logo"><a href="https://img.shields.io/badge/x"></a></div>'
        )

    item = _hf_enrich_item(
        raw_snippet="collect snippet",
        source_evidence={"trending_score": 1},
    )
    conn = HuggingFaceConnector(api=FakeHfApi(), load_model_card=fake_load)

    async def main() -> None:
        enriched, warnings = await conn.enrich_news_item(item)
        assert enriched.raw_snippet == "collect snippet"
        assert enriched.source_evidence.get("model_card_live_fetched") is not True
        assert any(w.code == "model_card_unavailable" for w in warnings)

    asyncio.run(main())


def _make_hf_profile_transport(
    *,
    org_responses: dict[str, tuple[int, dict[str, Any] | None]] | None = None,
    user_responses: dict[str, tuple[int, dict[str, Any] | None]] | None = None,
    org_calls: list[str] | None = None,
    user_calls: list[str] | None = None,
) -> httpx.MockTransport:
    import httpx

    org_responses = org_responses or {}
    user_responses = user_responses or {}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.startswith("/api/organizations/") and path.endswith("/overview"):
            name = path.split("/")[3]
            if org_calls is not None:
                org_calls.append(name)
            status, body = org_responses.get(name, (404, {"error": "not found"}))
            return httpx.Response(status, json=body)
        if path.startswith("/api/users/") and path.endswith("/overview"):
            name = path.split("/")[3]
            if user_calls is not None:
                user_calls.append(name)
            status, body = user_responses.get(name, (404, {"error": "not found"}))
            return httpx.Response(status, json=body)
        return httpx.Response(404, json={"error": "unexpected path", "path": path})

    return httpx.MockTransport(handler)


def test_collect_enriches_representative_with_organisation_owner_evidence() -> None:
    import httpx

    raw = _load_fixture("huggingface_models_sample.json")
    models = [_model_info_from_dict(row) for row in raw[:1]]
    api = FakeHfApi(models=models)
    transport = _make_hf_profile_transport(
        org_responses={
            "meta-llama": (
                200,
                {
                    "name": "meta-llama",
                    "fullname": "Meta Llama",
                    "avatarUrl": "https://cdn.example/meta.png",
                },
            )
        },
    )

    async def main() -> None:
        async with httpx.AsyncClient(
            transport=transport,
            base_url="https://huggingface.co",
        ) as profile_client:
            conn = HuggingFaceConnector(api=api, profile_client=profile_client)
            out = await conn.collect(
                ConnectorRequest(
                    topics=["model releases"],
                    max_items=5,
                    huggingface_discovery_mode="global",
                )
            )
        assert len(out.items) == 1
        evidence = out.items[0].source_evidence
        assert evidence["owner_name"] == "meta-llama"
        assert evidence["owner_profile_url"] == "https://huggingface.co/meta-llama"
        assert evidence["owner_avatar_url"] == "https://cdn.example/meta.png"
        assert evidence["owner_type"] == "organisation"
        assert evidence["trending_score"] == 88

    asyncio.run(main())


def test_collect_enriches_person_owner_after_org_overview_404() -> None:
    import httpx

    model = _model_info_from_dict(
        {
            "id": "alice/demo-model",
            "author": "alice",
            "downloads": 100,
            "likes": 1,
            "trending_score": 40,
        }
    )
    api = FakeHfApi(models=[model])
    org_calls: list[str] = []
    user_calls: list[str] = []
    transport = _make_hf_profile_transport(
        org_responses={"alice": (404, None)},
        user_responses={
            "alice": (
                200,
                {
                    "user": "alice",
                    "fullname": "Alice Example",
                    "avatarUrl": "https://cdn.example/alice.png",
                },
            )
        },
        org_calls=org_calls,
        user_calls=user_calls,
    )

    async def main() -> None:
        async with httpx.AsyncClient(
            transport=transport,
            base_url="https://huggingface.co",
        ) as profile_client:
            conn = HuggingFaceConnector(api=api, profile_client=profile_client)
            out = await conn.collect(
                ConnectorRequest(
                    topics=["model releases"],
                    max_items=5,
                    huggingface_discovery_mode="global",
                )
            )
        assert len(out.items) == 1
        evidence = out.items[0].source_evidence
        assert evidence["owner_type"] == "person"
        assert evidence["owner_profile_url"] == "https://huggingface.co/alice"
        assert org_calls == ["alice"]
        assert user_calls == ["alice"]

    asyncio.run(main())


def test_collect_deduplicates_owner_profile_lookups_for_shared_author() -> None:
    import httpx

    models = [
        _model_info_from_dict(
            {
                "id": "meta-llama/Llama-3.1-8B",
                "author": "meta-llama",
                "downloads": 150000,
                "likes": 420,
                "trending_score": 88,
            }
        ),
        _model_info_from_dict(
            {
                "id": "meta-llama/Llama-3.1-8B-GGUF",
                "author": "meta-llama",
                "downloads": 50000,
                "likes": 100,
                "trending_score": 60,
            }
        ),
    ]
    api = FakeHfApi(models=models)
    org_calls: list[str] = []
    transport = _make_hf_profile_transport(
        org_responses={
            "meta-llama": (
                200,
                {
                    "name": "meta-llama",
                    "avatarUrl": "https://cdn.example/meta.png",
                },
            )
        },
        org_calls=org_calls,
    )

    async def main() -> None:
        async with httpx.AsyncClient(
            transport=transport,
            base_url="https://huggingface.co",
        ) as profile_client:
            conn = HuggingFaceConnector(api=api, profile_client=profile_client)
            out = await conn.collect(
                ConnectorRequest(
                    topics=["model releases"],
                    max_items=5,
                    huggingface_discovery_mode="global",
                )
            )
        assert len(out.items) == 1
        assert org_calls == ["meta-llama"]
        assert out.items[0].source_evidence["owner_name"] == "meta-llama"

    asyncio.run(main())


def test_collect_owner_lookup_timeout_degrades_without_user_fallback() -> None:
    import httpx

    model = _model_info_from_dict(
        {
            "id": "alice/demo-model",
            "author": "alice",
            "downloads": 100,
            "likes": 1,
            "trending_score": 40,
        }
    )
    api = FakeHfApi(models=[model])
    user_calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.startswith("/api/organizations/"):
            raise httpx.ReadTimeout("lookup timed out")
        if request.url.path.startswith("/api/users/"):
            user_calls.append("alice")
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)

    async def main() -> None:
        async with httpx.AsyncClient(
            transport=transport,
            base_url="https://huggingface.co",
            timeout=httpx.Timeout(1.0),
        ) as profile_client:
            conn = HuggingFaceConnector(api=api, profile_client=profile_client)
            out = await conn.collect(
                ConnectorRequest(
                    topics=["model releases"],
                    max_items=5,
                    huggingface_discovery_mode="global",
                )
            )
        assert len(out.items) == 1
        assert "owner_name" not in out.items[0].source_evidence
        assert user_calls == []
        assert any(w.code == "owner_profile_unavailable" for w in out.warnings)

    asyncio.run(main())


def test_collect_owner_lookup_rate_limit_degrades_without_user_fallback() -> None:
    import httpx

    model = _model_info_from_dict(
        {
            "id": "alice/demo-model",
            "author": "alice",
            "downloads": 100,
            "likes": 1,
            "trending_score": 40,
        }
    )
    api = FakeHfApi(models=[model])
    user_calls: list[str] = []
    transport = _make_hf_profile_transport(
        org_responses={"alice": (429, None)},
        user_calls=user_calls,
    )

    async def main() -> None:
        async with httpx.AsyncClient(
            transport=transport,
            base_url="https://huggingface.co",
        ) as profile_client:
            conn = HuggingFaceConnector(api=api, profile_client=profile_client)
            out = await conn.collect(
                ConnectorRequest(
                    topics=["model releases"],
                    max_items=5,
                    huggingface_discovery_mode="global",
                )
            )
        assert len(out.items) == 1
        assert "owner_name" not in out.items[0].source_evidence
        assert user_calls == []
        assert any(w.code == "owner_profile_unavailable" for w in out.warnings)

    asyncio.run(main())


def test_enrich_fail_closed_leaves_item_unchanged() -> None:
    def fake_load(_repo_id: str) -> SimpleNamespace:
        raise RuntimeError("hub unavailable")

    item = _hf_enrich_item(
        raw_snippet="collect snippet",
        source_evidence={"trending_score": 1},
    )
    conn = HuggingFaceConnector(api=FakeHfApi(), load_model_card=fake_load)

    async def main() -> None:
        enriched, warnings = await conn.enrich_news_item(item)
        assert enriched.raw_snippet == "collect snippet"
        assert enriched.source_evidence.get("model_card_live_fetched") is not True
        assert any(w.code == "model_card_unavailable" for w in warnings)

    asyncio.run(main())
