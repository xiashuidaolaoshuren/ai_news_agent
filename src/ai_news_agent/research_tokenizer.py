"""Official DeepSeek tokenizer for research token accounting (plan R7).

The file is the tokenizer DeepSeek publishes for its V4.1 Flash model, pinned to
one Hugging Face commit and one SHA-256. Any other bytes, or a failed download,
raises ``TokenizerUnavailable`` so research fails closed instead of guessing.
"""

from __future__ import annotations

import hashlib
import re
import threading
from collections.abc import Callable
from typing import Any

DEEPSEEK_TOKENIZER_REPO = "deepseek-ai/DeepSeek-V4.1-Flash"
DEEPSEEK_TOKENIZER_REVISION = "314113f8a7dadb388215396ba5fbee2c610a04d6"
DEEPSEEK_TOKENIZER_SHA256 = (
    "c90dfa01249db1be4245780a052ede752e1361c612ac6d08e2bdada7d599476b"
)

Download = Callable[..., str]


class TokenizerUnavailable(Exception):
    """The pinned tokenizer could not be obtained, verified, or loaded."""


_lock = threading.Lock()
_loaded: _Encoding | None = None


def _hf_download(**kwargs: Any) -> str:
    from huggingface_hub import hf_hub_download

    return hf_hub_download(**kwargs)


def load_deepseek_tokenizer(*, download: Download | None = None) -> _Encoding:
    """Return the verified tokenizer; a failure is never cached."""
    global _loaded
    with _lock:
        if _loaded is not None:
            return _loaded
        fetch = download or _hf_download
        try:
            path = fetch(
                repo_id=DEEPSEEK_TOKENIZER_REPO,
                filename="tokenizer.json",
                revision=DEEPSEEK_TOKENIZER_REVISION,
                token=False,
            )
            with open(path, "rb") as handle:
                data = handle.read()
        except Exception as exc:
            raise TokenizerUnavailable(
                "the DeepSeek tokenizer could not be downloaded"
            ) from exc
        if hashlib.sha256(data).hexdigest() != DEEPSEEK_TOKENIZER_SHA256:
            raise TokenizerUnavailable(
                "the DeepSeek tokenizer did not match its pinned checksum"
            )
        try:
            from tokenizers import Tokenizer

            tokenizer = Tokenizer.from_buffer(data)
        except Exception as exc:
            raise TokenizerUnavailable(
                "the DeepSeek tokenizer could not be loaded"
            ) from exc
        _loaded = build_encoding(tokenizer)
        return _loaded


def reset_tokenizer_cache() -> None:
    """Forget the loaded tokenizer (tests and explicit refresh only)."""
    global _loaded
    with _lock:
        _loaded = None


def build_encoding(tokenizer: Any) -> _Encoding:
    return _Encoding(tokenizer)


class _Encoding:
    """Counts special-token text as ordinary characters, so it cannot be undercounted."""

    def __init__(self, tokenizer: Any) -> None:
        self._tokenizer = tokenizer
        contents = sorted(
            {
                token.content
                for token in tokenizer.get_added_tokens_decoder().values()
                if token.content
            },
            key=len,
            reverse=True,
        )
        self._special = (
            re.compile("|".join(re.escape(content) for content in contents))
            if contents
            else None
        )

    def encode(self, text: str) -> list[int]:
        ids: list[int] = []
        position = 0
        if self._special is not None:
            for match in self._special.finditer(text):
                ids.extend(self._plain(text[position : match.start()]))
                # One placeholder per character: an upper bound, never an undercount.
                ids.extend([0] * len(match.group()))
                position = match.end()
        ids.extend(self._plain(text[position:]))
        return ids

    def _plain(self, text: str) -> list[int]:
        if not text:
            return []
        return list(self._tokenizer.encode(text, add_special_tokens=False).ids)


__all__ = [
    "DEEPSEEK_TOKENIZER_REPO",
    "DEEPSEEK_TOKENIZER_REVISION",
    "DEEPSEEK_TOKENIZER_SHA256",
    "TokenizerUnavailable",
    "build_encoding",
    "load_deepseek_tokenizer",
    "reset_tokenizer_cache",
]
