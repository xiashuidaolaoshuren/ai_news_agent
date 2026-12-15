"""Tests for validated digest-field decoding (Juya live cleanup)."""

from __future__ import annotations

from types import SimpleNamespace

from ai_news_agent.digest_content import empty_digest_fields, extract_digest_fields
from ai_news_agent.llm import OpenAIChatModel


def _fields(summary: str = "S") -> dict[str, str]:
    return {
        "summary": summary,
        "why_it_matters": "W",
        "background_knowledge": "B",
        "follow_up_action": "read",
    }


def test_extract_digest_fields_reads_plain_object() -> None:
    assert extract_digest_fields('{"summary": "S", "why_it_matters": "W"}') == {
        "summary": "S",
        "why_it_matters": "W",
        "background_knowledge": "",
        "follow_up_action": "",
    }


def test_extract_digest_fields_unwraps_fenced_object() -> None:
    raw = '```json\n{"summary": "S", "why_it_matters": "W"}\n```'

    assert extract_digest_fields(raw)["summary"] == "S"


def test_extract_digest_fields_discards_commentary_and_reasoning() -> None:
    raw = (
        "Wait, I must output only the JSON object.\n"
        '<｜end▁of▁thinking｜>{"summary": "S", "why_it_matters": "W"}'
        " trailing note"
    )

    fields = extract_digest_fields(raw)

    assert fields["summary"] == "S"
    assert "JSON" not in fields["summary"]


def test_extract_digest_fields_rejects_truncated_json() -> None:
    raw = 'Let me produce clean JSON. {"summary": "the office is still exa'

    assert extract_digest_fields(raw) == empty_digest_fields()


def test_extract_digest_fields_rejects_non_string_fields() -> None:
    raw = '{"summary": ["not", "a", "string"], "why_it_matters": "W"}'

    assert extract_digest_fields(raw) == empty_digest_fields()


def test_extract_digest_fields_requires_a_summary() -> None:
    raw = '{"why_it_matters": "W", "background_knowledge": "B"}'

    assert extract_digest_fields(raw) == empty_digest_fields()


def test_juya_story_prompt_requests_concise_chinese() -> None:
    from ai_news_agent.llm import _build_summarization_system_prompt

    prompt = _build_summarization_system_prompt(
        {"output_language": "zh-CN", "juya_story": True}
    )

    assert "zh-CN" in prompt
    assert "background_knowledge" in prompt
    assert "one or two sentences" in prompt
    assert "story_summary" in prompt
    assert "no commentary" in prompt.lower()


def test_non_juya_prompt_keeps_generic_guidance() -> None:
    from ai_news_agent.llm import _build_summarization_system_prompt

    prompt = _build_summarization_system_prompt({"output_language": "", "juya_story": False})

    assert "one or two sentences" not in prompt
    assert "story_summary" not in prompt


def test_openai_chat_model_never_returns_raw_text_as_summary() -> None:
    def create(**_kwargs: object) -> SimpleNamespace:
        message = SimpleNamespace(content="I could not produce JSON, sorry.")
        return SimpleNamespace(choices=[SimpleNamespace(message=message)])

    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    model = OpenAIChatModel(client=client, model="test")

    fields = model.generate_entry_fields({"title": "T"})

    assert fields["summary"] == ""
    assert "sorry" not in fields["summary"]


def test_openai_chat_model_recovers_wrapped_json() -> None:
    def create(**_kwargs: object) -> SimpleNamespace:
        content = (
            "Here is the object:\n```json\n"
            '{"summary": "S", "why_it_matters": "W", "background_knowledge": "B",'
            ' "follow_up_action": "read"}\n```'
        )
        message = SimpleNamespace(content=content)
        return SimpleNamespace(choices=[SimpleNamespace(message=message)])

    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    model = OpenAIChatModel(client=client, model="test")

    assert model.generate_entry_fields({"title": "T"}) == _fields()


def test_openai_chat_model_returns_a_validated_conversation_decision() -> None:
    prompts: list[str] = []

    def create(**kwargs: object) -> SimpleNamespace:
        messages = kwargs["messages"]
        prompts.append(str(messages[0]["content"]))  # type: ignore[index]
        content = (
            "```json\n"
            '{"intent": "digest", "topics": ["Qwen"], "sources": ["huggingface"],'
            ' "timeframe": "last_7_days", "items_per_source": 5,'
            ' "language": "en", "audience": null}\n```'
        )
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=content))]
        )

    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    model = OpenAIChatModel(client=client, model="test")

    decision = model.interpret_conversation({"message": "Any Qwen movement?"})

    assert decision["intent"] == "digest"
    assert decision["topics"] == ["Qwen"]
    assert "JSON object" in prompts[0]


def _captured_conversation_prompt(message: str) -> str:
    prompts: list[str] = []

    def create(**kwargs: object) -> SimpleNamespace:
        messages = kwargs["messages"]
        prompts.append(str(messages[0]["content"]))  # type: ignore[index]
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content="{}"))]
        )

    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    model = OpenAIChatModel(client=client, model="test")
    model.interpret_conversation({"message": message})
    return prompts[0]


def test_conversation_prompt_advertises_catalog_and_openrouter_discovery() -> None:
    prompt = _captured_conversation_prompt("Which free callable models can I use?")
    lowered = prompt.lower()
    from ai_news_agent.sources import ALLOWED_SOURCES

    for source in sorted(ALLOWED_SOURCES):
        assert source in lowered
    assert "models you can call" in lowered
    assert "digest on openrouter" in lowered
    assert "what openrouter is" in lowered


def test_conversation_prompt_keeps_activity_questions_as_digests() -> None:
    prompt = _captured_conversation_prompt("Any Qwen movement?").lower()

    assert "activity" in prompt
    assert "momentum" in prompt
    assert "digest requests, not general" in prompt


def test_conversation_prompt_asks_about_a_bare_entity_name() -> None:
    prompt = _captured_conversation_prompt("DeepSeek R2").lower()

    assert "only names" in prompt
    assert "topic" in prompt
    assert "recent updates or" in prompt
    assert "explicit request" in prompt


def test_openai_chat_model_rejects_unusable_conversation_output() -> None:
    def create(**_kwargs: object) -> SimpleNamespace:
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content="not json"))]
        )

    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    model = OpenAIChatModel(client=client, model="test")

    assert model.interpret_conversation({"message": "hello"}) == {}


def test_generate_followup_reply_uses_entry_only_prompt() -> None:
    prompts: list[str] = []

    def create(**kwargs: object) -> SimpleNamespace:
        messages = kwargs["messages"]
        prompts.append(str(messages[0]["content"]))  # type: ignore[index]
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content="From the entry."))]
        )

    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    model = OpenAIChatModel(client=client, model="test")

    answer = model.generate_followup_reply(
        question="What is trending?",
        grounding={"entry": {"title": "T"}, "news_item": None},
    )

    assert answer == "From the entry."
    assert "grounded digest entry" in prompts[0]
    assert "research" in prompts[0].lower()


def test_general_answer_is_labelled_as_general_knowledge() -> None:
    prompts: list[str] = []

    def create(**kwargs: object) -> SimpleNamespace:
        messages = kwargs["messages"]
        prompts.append(str(messages[0]["content"]))  # type: ignore[index]
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content="RAG combines retrieval."))]
        )

    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    model = OpenAIChatModel(client=client, model="test")

    answer = model.generate_general_answer(question="What is RAG?")

    assert answer == "RAG combines retrieval."
    assert "general knowledge" in prompts[0]
    assert "current" in prompts[0]


def test_async_research_model_bounds_one_uncapped_retry_free_request() -> None:
    import asyncio

    from ai_news_agent.llm import AsyncResearchModel

    class _Completions:
        def __init__(self) -> None:
            self.kwargs: dict = {}

        async def create(self, **kwargs):
            self.kwargs = kwargs
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content='{"ok": true}'))]
            )

    class _Encoding:
        def encode(self, text: str) -> list[str]:
            return list(text)

    completions = _Completions()
    client = SimpleNamespace(
        chat=SimpleNamespace(completions=completions)
    )
    model = AsyncResearchModel(client=client, model="research-model", encoding=_Encoding())

    assert model.count_tokens("abcdef") == 6 + model.counting_margin

    reply = asyncio.run(model.complete("prompt", max_output_tokens=321))

    assert reply == '{"ok": true}'
    assert completions.kwargs["model"] == "research-model"
    assert completions.kwargs["max_tokens"] == 321
    assert completions.kwargs["temperature"] == 0
    assert completions.kwargs["n"] == 1
    assert completions.kwargs["messages"] == [{"role": "user", "content": "prompt"}]


def test_async_research_model_reports_an_explicit_length_stop() -> None:
    import asyncio

    import pytest

    from ai_news_agent.llm import AsyncResearchModel
    from ai_news_agent.research_loop import ResearchOutputTruncated

    class _Completions:
        def __init__(self, finish_reason: str | None) -> None:
            self.finish_reason = finish_reason

        async def create(self, **kwargs):
            return SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        finish_reason=self.finish_reason,
                        message=SimpleNamespace(content='{"summary": "complete-looking"}'),
                    )
                ]
            )

    class _Encoding:
        def encode(self, text: str) -> list[str]:
            return list(text)

    def _model(finish_reason: str | None) -> AsyncResearchModel:
        completions = _Completions(finish_reason)
        client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
        return AsyncResearchModel(client=client, model="research-model", encoding=_Encoding())

    with pytest.raises(ResearchOutputTruncated):
        asyncio.run(_model("length").complete("prompt", max_output_tokens=321))

    assert asyncio.run(
        _model("stop").complete("prompt", max_output_tokens=321)
    ) == '{"summary": "complete-looking"}'
    assert asyncio.run(
        _model(None).complete("prompt", max_output_tokens=321)
    ) == '{"summary": "complete-looking"}'


def test_async_research_model_refuses_an_unaccountable_provider_model() -> None:
    import pytest

    from ai_news_agent.llm import build_async_research_model

    def forbidden(*args, **kwargs):
        raise AssertionError("an unaccountable model must not be constructed")

    with pytest.raises(ValueError):
        build_async_research_model(
            api_key="test-key",
            base_url=None,
            model="definitely-not-a-known-model-xyz",
            guard=None,
            client_factory=forbidden,
        )


def test_research_counts_deepseek_flash_with_the_pinned_tokenizer(monkeypatch) -> None:
    import pytest

    from ai_news_agent import research_tokenizer
    from ai_news_agent.llm import _research_encoding

    sentinel = object()
    monkeypatch.setattr(research_tokenizer, "load_deepseek_tokenizer", lambda: sentinel)

    assert _research_encoding("deepseek-flash") is sentinel
    for name in ("deepseek-v4-flash", "definitely-unknown-model-xyz"):
        with pytest.raises(ValueError):
            _research_encoding(name)


def test_deepseek_flash_research_requests_disable_thinking_and_ask_for_json() -> None:
    import asyncio

    from ai_news_agent.llm import AsyncResearchModel

    class _Completions:
        def __init__(self) -> None:
            self.kwargs: dict = {}

        async def create(self, **kwargs):
            self.kwargs = kwargs
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content='{"ok": true}'))]
            )

    class _Encoding:
        def encode(self, text: str) -> list[str]:
            return list(text)

    def _model(name: str, completions: _Completions) -> AsyncResearchModel:
        client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
        return AsyncResearchModel(client=client, model=name, encoding=_Encoding())

    flash = _Completions()
    asyncio.run(_model("deepseek-flash", flash).complete("Reply with JSON only.", max_output_tokens=768))
    assert flash.kwargs["extra_body"] == {"thinking": {"type": "disabled"}}
    assert flash.kwargs["response_format"] == {"type": "json_object"}

    other = _Completions()
    asyncio.run(_model("research-model", other).complete("prompt", max_output_tokens=768))
    assert "extra_body" not in other.kwargs
    assert "response_format" not in other.kwargs
