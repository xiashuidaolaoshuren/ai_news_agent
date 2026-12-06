"""Pinned DeepSeek tokenizer for research token accounting (plan r7-b2)."""

from __future__ import annotations

import hashlib

import pytest

from ai_news_agent import research_tokenizer as rt


def _small_tokenizer():
    from tokenizers import Tokenizer, models, pre_tokenizers

    tok = Tokenizer(models.WordLevel({"[UNK]": 0, "a": 1, "b": 2}, unk_token="[UNK]"))
    tok.pre_tokenizer = pre_tokenizers.WhitespaceSplit()
    tok.add_special_tokens(["<|x|>"])
    return tok


@pytest.fixture(autouse=True)
def _fresh_cache() -> None:
    rt.reset_tokenizer_cache()


def test_special_token_text_is_counted_as_plain_text_not_as_one_token() -> None:
    encoding = rt.build_encoding(_small_tokenizer())

    assert len(encoding.encode("a <|x|>")) == 1 + len("<|x|>")


def test_loader_refuses_bytes_that_do_not_match_the_pinned_checksum(tmp_path) -> None:
    wrong = tmp_path / "tokenizer.json"
    wrong.write_bytes(_small_tokenizer().to_str().encode())

    with pytest.raises(rt.TokenizerUnavailable):
        rt.load_deepseek_tokenizer(download=lambda **kwargs: str(wrong))


def test_loader_uses_the_pinned_revision_and_retries_after_a_failure() -> None:
    calls: list[dict] = []

    def offline(**kwargs):
        calls.append(kwargs)
        raise OSError("offline")

    for _ in range(2):
        with pytest.raises(rt.TokenizerUnavailable):
            rt.load_deepseek_tokenizer(download=offline)

    assert len(calls) == 2
    assert calls[0]["revision"] == rt.DEEPSEEK_TOKENIZER_REVISION
    assert calls[0]["filename"] == "tokenizer.json"


def test_loader_caches_a_verified_tokenizer(tmp_path, monkeypatch) -> None:
    good = tmp_path / "tokenizer.json"
    data = _small_tokenizer().to_str().encode()
    good.write_bytes(data)
    monkeypatch.setattr(
        rt, "DEEPSEEK_TOKENIZER_SHA256", hashlib.sha256(data).hexdigest()
    )
    calls: list[dict] = []

    def fetch(**kwargs):
        calls.append(kwargs)
        return str(good)

    first = rt.load_deepseek_tokenizer(download=fetch)
    second = rt.load_deepseek_tokenizer(download=fetch)

    assert first is second
    assert len(calls) == 1
    assert len(first.encode("a b")) == 2
