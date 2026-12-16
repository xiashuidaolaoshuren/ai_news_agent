"""Shared topic matching for connectors that filter on request topics."""

from __future__ import annotations

import re

#: Common AI vocabulary bridged across English requests and Chinese bulletin text.
_TOPIC_ALIASES: dict[str, tuple[str, ...]] = {
    "model": ("\u6a21\u578b",),
    "models": ("\u6a21\u578b",),
    "open": ("\u5f00\u6e90", "\u5f00\u653e"),
    "weight": ("\u6743\u91cd",),
    "weights": ("\u6743\u91cd",),
    "open-weight": ("\u5f00\u6e90", "\u5f00\u653e\u6743\u91cd"),
    "open-weights": ("\u5f00\u6e90", "\u5f00\u653e\u6743\u91cd"),
    "open-source": ("\u5f00\u6e90",),
    "agent": ("\u667a\u80fd\u4f53", "agent"),
    "agents": ("\u667a\u80fd\u4f53", "agent"),
    "tool": ("\u5de5\u5177",),
    "tooling": ("\u5de5\u5177",),
    "release": ("\u53d1\u5e03", "\u4e0a\u7ebf"),
    "released": ("\u53d1\u5e03", "\u4e0a\u7ebf"),
    "launch": ("\u53d1\u5e03", "\u4e0a\u7ebf"),
    "video": ("\u89c6\u9891",),
}
_TOPIC_STOPWORDS = frozenset({"the", "a", "an", "of", "for", "in", "on", "and", "to"})


def text_matches_topic(text: str, topic: str) -> bool:
    haystack = text.casefold()
    token_groups: list[tuple[str, ...]] = []
    for token in re.split(r"[\s\-]+", topic.casefold()):
        if not token or token in _TOPIC_STOPWORDS:
            continue
        aliases = _TOPIC_ALIASES.get(token) or _TOPIC_ALIASES.get(token.rstrip("s"))
        token_groups.append(aliases or (token,))
    if not token_groups:
        return False
    return all(any(alt.casefold() in haystack for alt in group) for group in token_groups)


_CATALOG_ALIASES: dict[str, tuple[str, ...]] = {
    **_TOPIC_ALIASES,
    "agent": (*_TOPIC_ALIASES["agent"], "智能體"),
    "agents": (*_TOPIC_ALIASES["agents"], "智能體"),
}
_CJK = re.compile(r"[一-鿿]")


def catalog_text_matches_topic(text: str, topic: str) -> bool:
    """Match a model-catalog topic using word boundaries and additive aliases."""
    haystack = text.casefold()
    groups: list[tuple[str, ...]] = []
    for token in re.split(r"[\s\-_/]+", topic.casefold()):
        if not token or token in _TOPIC_STOPWORDS:
            continue
        aliases = _CATALOG_ALIASES.get(token) or _CATALOG_ALIASES.get(token.rstrip("s"))
        group = tuple(dict.fromkeys((token, *aliases))) if aliases else (token,)
        groups.append(group)
    if not groups:
        return False

    def matches(alternative: str) -> bool:
        alt = alternative.casefold()
        if _CJK.search(alt):
            return alt in haystack
        stem = alt[:-1] if alt.endswith("s") and len(alt) > 1 else alt
        pattern = rf"(?<![a-z0-9]){re.escape(stem)}(?:s|ic)?(?![a-z0-9])"
        return re.search(pattern, haystack) is not None

    return all(any(matches(alt) for alt in group) for group in groups)


__all__ = ["catalog_text_matches_topic", "text_matches_topic"]
