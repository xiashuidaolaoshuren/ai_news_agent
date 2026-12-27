"""Render saved digests into per-channel scheduled delivery messages (T6).

Pure leaf module: it depends only on domain models and scheduling records and
performs no transport, storage, credential, or network work.
"""

from __future__ import annotations

import html
import ipaddress
import re
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime
from urllib.parse import quote, urlsplit

from ai_news_agent.models import Digest, DigestEntry, FollowUpAction, SourceKind
from ai_news_agent.scheduling.models import ChannelName, ScheduledRun

WECOM_MARKDOWN_MAX_BYTES = 4096

WHATSAPP_VARIABLE_MAX_CHARS = 249
WHATSAPP_VARIABLE_ROLES = ("scheduled_date", "details", "headlines")
DEFAULT_WHATSAPP_VARIABLE_KEYS: dict[str, str] = {
    "scheduled_date": "1",
    "details": "2",
    "headlines": "3",
}


@dataclass(frozen=True)
class EmailMessage:
    """Full-digest email rendered as plain text with an HTML alternative."""

    subject: str
    text: str
    html: str


@dataclass(frozen=True)
class WeComMessage:
    """Compact WeCom group-bot Markdown message bounded in UTF-8 bytes."""

    markdown: str


@dataclass(frozen=True)
class WhatsAppMessage:
    """Twilio WhatsApp template variables keyed by numbered placeholder keys."""

    variables: dict[str, str]


RenderedMessage = EmailMessage | WeComMessage | WhatsAppMessage

_SOURCE_LABELS: dict[SourceKind, str] = {
    SourceKind.JUYA: "Juya",
    SourceKind.HUGGINGFACE: "Hugging Face",
    SourceKind.OPENROUTER: "OpenRouter",
    SourceKind.GITHUB: "GitHub",
    SourceKind.ZHIHU: "Zhihu",
    SourceKind.BILIBILI: "Bilibili",
}


def _source_label(kind: SourceKind) -> str:
    return _SOURCE_LABELS.get(kind, str(kind.value).title())


def _scheduled_date_text(run: ScheduledRun) -> str:
    return run.scheduled_date.isoformat()


def _collection_time_text(run: ScheduledRun) -> str:
    if run.collected_at is None:
        return "Unavailable"
    return run.collected_at.isoformat()


def _failed_sources_text(run: ScheduledRun) -> str:
    return ", ".join(_source_label(kind) for kind in run.failed_sources)


def _juya_notice(count: int) -> str:
    if count == 1:
        return "1 Juya story omitted by cap"
    return f"{count} Juya stories omitted by cap"


def _size_notice(count: int) -> str:
    if count == 1:
        return "1 saved entry remains in app"
    return f"{count} saved entries remain in app"


def _subject_for(run: ScheduledRun) -> str:
    return f"AI News Digest - {_scheduled_date_text(run)}"


def _email_metadata_lines(digest: Digest, run: ScheduledRun) -> list[str]:
    lines = [
        f"Scheduled date: {_scheduled_date_text(run)}",
        f"Collection time: {_collection_time_text(run)}",
        f"Generated: {digest.generated_at.isoformat()}",
    ]
    if digest.topics:
        lines.append(f"Topics: {', '.join(digest.topics)}")
    if digest.timeframe:
        lines.append(f"Timeframe: {digest.timeframe}")
    if run.failed_sources:
        lines.append(f"Failed sources: {_failed_sources_text(run)}")
    if run.juya_omitted_count > 0:
        lines.append(_juya_notice(run.juya_omitted_count))
    return lines


_URL_FORBIDDEN_CHARS = frozenset('<>"\'`{}|^\\')


def _validated_url(raw: object) -> str | None:
    """Return ``raw`` only when it is a safe absolute http/https URL."""
    if not isinstance(raw, str) or not raw:
        return None
    if raw != raw.strip():
        return None
    for ch in raw:
        if (
            ch.isspace()
            or ch in _URL_FORBIDDEN_CHARS
            or unicodedata.category(ch) == "Cc"
        ):
            return None
    try:
        parts = urlsplit(raw)
        hostname = parts.hostname
        port = parts.port
    except ValueError:
        return None
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https"):
        return None
    if not raw.lower().startswith(f"{scheme}://"):
        return None
    netloc = parts.netloc
    if not netloc or not hostname:
        return None
    if "@" in netloc or parts.username is not None or parts.password is not None:
        return None
    if netloc.startswith(":") or netloc.endswith(":"):
        return None
    if port is not None and not 1 <= port <= 65535:
        return None
    if ":" in hostname:
        try:
            ipaddress.IPv6Address(hostname)
        except ValueError:
            return None
    else:
        if any(ch.isspace() or ch in "/?#@\\" for ch in hostname):
            return None
        try:
            ascii_host = hostname.encode("idna").decode("ascii")
        except UnicodeError:
            return None
        if not ascii_host or len(ascii_host) > 253:
            return None
        for label in ascii_host.split("."):
            if not label or len(label) > 63:
                return None
            if label.startswith("-") or label.endswith("-"):
                return None
            if not all(
                (ch.isascii() and ch.isalnum()) or ch == "-" for ch in label
            ):
                return None
    return raw


def _escaped(value: str) -> str:
    return html.escape(value, quote=True)


def _email_text_entry(rank: int, entry: DigestEntry) -> str:
    lines = [
        f"#{rank} {entry.title}",
        f"Source: {entry.source_name} ({entry.source_kind.value})",
    ]
    link = _validated_url(entry.source_url)
    if link is not None:
        lines.append(f"Link: {link}")
    lines.extend(
        [
            f"Summary: {entry.summary}",
            f"Why it matters: {entry.why_it_matters}",
            f"Background: {entry.background_knowledge}",
            f"Follow-up: {entry.follow_up_action.value}",
        ]
    )
    if entry.confidence_caveat:
        lines.append(f"Caveat: {entry.confidence_caveat}")
    return "\n".join(lines)


def _email_html_entry(rank: int, entry: DigestEntry) -> str:
    parts = [
        "<article>",
        f"<h3>#{rank} {_escaped(entry.title)}</h3>",
        (
            "<p>Source: "
            f"{_escaped(entry.source_name)} ({_escaped(entry.source_kind.value)})"
            "</p>"
        ),
    ]
    link = _validated_url(entry.source_url)
    if link is not None:
        safe_link = _escaped(link)
        parts.append(f'<p>Link: <a href="{safe_link}">{safe_link}</a></p>')
    parts.extend(
        [
            f'<p>Summary: <span class="pre">{_escaped(entry.summary)}</span></p>',
            (
                "<p>Why it matters: "
                f'<span class="pre">{_escaped(entry.why_it_matters)}</span></p>'
            ),
            (
                "<p>Background: "
                f'<span class="pre">{_escaped(entry.background_knowledge)}</span></p>'
            ),
            f"<p>Follow-up: {_escaped(entry.follow_up_action.value)}</p>",
        ]
    )
    if entry.confidence_caveat:
        parts.append(
            f'<p>Caveat: <span class="pre">{_escaped(entry.confidence_caveat)}</span></p>'
        )
    parts.append("</article>")
    return "\n".join(parts)


def render_email(digest: Digest, run: ScheduledRun) -> EmailMessage:
    """Render the full saved digest as an email message."""
    subject = _subject_for(run)
    metadata = _email_metadata_lines(digest, run)
    sections = ["AI News Digest", *metadata]
    if digest.entries:
        sections.extend(
            _email_text_entry(rank, entry)
            for rank, entry in enumerate(digest.entries, 1)
        )
    else:
        sections.append("No entries in this digest.")
    text = "\n\n".join(sections) + "\n"

    html_parts = [
        "<!DOCTYPE html>",
        '<html lang="en">',
        "<head>",
        '<meta charset="utf-8">',
        f"<title>{_escaped(subject)}</title>",
        "<style>body{font-family:sans-serif}.pre{white-space:pre-wrap}</style>",
        "</head>",
        "<body>",
        "<h1>AI News Digest</h1>",
        "<section>",
        "<br>\n".join(_escaped(line) for line in metadata),
        "</section>",
    ]
    if digest.entries:
        html_parts.extend(
            _email_html_entry(rank, entry)
            for rank, entry in enumerate(digest.entries, 1)
        )
    else:
        html_parts.append("<p>No entries in this digest.</p>")
    html_parts.extend(["</body>", "</html>"])
    return EmailMessage(subject=subject, text=text, html="\n".join(html_parts))


def _ranked_entries(digest: Digest) -> list[tuple[int, DigestEntry]]:
    return list(enumerate(digest.entries, 1))


def _source_queues(digest: Digest) -> dict[SourceKind, list[tuple[int, DigestEntry]]]:
    """Group ranked entries by source kind in first-seen source order."""
    grouped: dict[SourceKind, list[tuple[int, DigestEntry]]] = {}
    for rank, entry in _ranked_entries(digest):
        grouped.setdefault(entry.source_kind, []).append((rank, entry))
    return grouped


_MARKDOWN_URL_SAFE = ":/?#@!$&'*+,;=%-._~"


def _markdown_url(url: str) -> str:
    """Percent-encode Markdown link delimiters while preserving query/escapes."""
    return quote(url, safe=_MARKDOWN_URL_SAFE)


def _unlinkable_notice(count: int) -> str:
    if count == 1:
        return "1 entry omitted: no valid source link"
    return f"{count} entries omitted: no valid source link"


def _wecom_metadata_lines(run: ScheduledRun) -> list[str]:
    lines = [
        f"Scheduled date: {_scheduled_date_text(run)}",
        f"Collection time: {_collection_time_text(run)}",
    ]
    if run.failed_sources:
        lines.append(f"Failed sources: {_failed_sources_text(run)}")
    if run.juya_omitted_count > 0:
        lines.append(_juya_notice(run.juya_omitted_count))
    return lines


_ZWSP = "\u200b"
_WECOM_ESCAPE_RE = re.compile(r"([\\`*_{}\[\]()#+\-.!|~:/])")
_SCHEME_RE = re.compile(r"(?i)(?<![a-z0-9])([a-z][a-z0-9+.\-]{1,15}):")
_WWW_RE = re.compile(r"(?i)(?<![a-z0-9])www\.")


def _single_line(text: str) -> str:
    chars: list[str] = []
    for ch in text:
        if ch.isspace() or unicodedata.category(ch) == "Cc":
            chars.append(" ")
        else:
            chars.append(ch)
    return " ".join("".join(chars).split())


def _neutralize_embedded_urls(text: str) -> str:
    text = _SCHEME_RE.sub(lambda match: f"{match.group(1)}:{_ZWSP}", text)
    text = _WWW_RE.sub(f"ww{_ZWSP}w.", text)
    return text.replace(".", f".{_ZWSP}")


def _escape_wecom_text(text: str) -> str:
    """Make untrusted source text a single line of inert Markdown literal text."""
    neutralized = _neutralize_embedded_urls(_single_line(text))
    escaped = (
        neutralized.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )
    return _WECOM_ESCAPE_RE.sub(r"\\\1", escaped)


def _wecom_item(rank: int, entry: DigestEntry, encoded_url: str) -> str:
    title = _escape_wecom_text(entry.title)
    source_name = _escape_wecom_text(entry.source_name)
    return (
        f"**#{rank} {title}**\n"
        f"{source_name} ({entry.source_kind.value}) · [Source]({encoded_url})"
    )


def _wecom_markdown(
    run: ScheduledRun,
    item_blocks: list[str],
    *,
    size_omitted: int,
    unlinkable_count: int,
) -> str:
    blocks = ["## AI News Digest", "\n".join(_wecom_metadata_lines(run))]
    blocks.extend(item_blocks)
    notices: list[str] = []
    if size_omitted > 0:
        notices.append(_size_notice(size_omitted))
    if unlinkable_count > 0:
        notices.append(_unlinkable_notice(unlinkable_count))
    if notices:
        blocks.append("\n".join(notices))
    return "\n\n".join(blocks) + "\n"


def render_wecom(
    digest: Digest,
    run: ScheduledRun,
    *,
    max_bytes: int = WECOM_MARKDOWN_MAX_BYTES,
) -> WeComMessage:
    """Render a compact WeCom Markdown message within ``max_bytes`` UTF-8 bytes."""
    if isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or max_bytes <= 0:
        raise ValueError("WeCom message byte limit must be a positive integer")
    queues: dict[SourceKind, list[tuple[int, DigestEntry, str]]] = {}
    unlinkable_count = 0
    linkable_count = 0
    for kind, bucket in _source_queues(digest).items():
        valid: list[tuple[int, DigestEntry, str]] = []
        for rank, entry in bucket:
            url = _validated_url(entry.source_url)
            if url is None:
                unlinkable_count += 1
                continue
            valid.append((rank, entry, _markdown_url(url)))
        if valid:
            queues[kind] = valid
            linkable_count += len(valid)
    kept_blocks: list[str] = []
    kind_order = list(queues)
    while True:
        added = False
        for kind in kind_order:
            queue = queues[kind]
            while queue:
                rank, entry, encoded_url = queue.pop(0)
                candidate_block = _wecom_item(rank, entry, encoded_url)
                tentative_blocks = [*kept_blocks, candidate_block]
                size_omitted = linkable_count - len(tentative_blocks)
                tentative = _wecom_markdown(
                    run,
                    tentative_blocks,
                    size_omitted=size_omitted,
                    unlinkable_count=unlinkable_count,
                )
                if len(tentative.encode("utf-8")) <= max_bytes:
                    kept_blocks = tentative_blocks
                    added = True
                    break
        if not added:
            break
    size_omitted = linkable_count - len(kept_blocks)
    markdown = _wecom_markdown(
        run,
        kept_blocks,
        size_omitted=size_omitted,
        unlinkable_count=unlinkable_count,
    )
    if len(markdown.encode("utf-8")) > max_bytes:
        raise ValueError("WeCom message metadata exceeds the configured byte limit")
    return WeComMessage(markdown=markdown)


_WHATSAPP_MD_LINK_RE = re.compile(r"\[([^\]]*)\]\([^)]*\)")
_WHATSAPP_IPV4_CORE = (
    r"(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)"
    r"(?:\.(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)){3}"
)
_WHATSAPP_PORT_OR_PATH = r"(?::\d{1,5}(?:/\S*)?|/\S*)"
_WHATSAPP_ASCII_TLD = r"(?:[a-z]{2,}|xn--[a-z0-9-]{2,59})"
_WHATSAPP_UNICODE_TLD = r"[^\W\d_]{2,}"
_WHATSAPP_DOMAIN_CORE = (
    rf"(?:[a-z0-9-]+\.)+{_WHATSAPP_ASCII_TLD}"
    r"|(?:[^\W\d_][\w-]*\.)+" + _WHATSAPP_UNICODE_TLD
)
_WHATSAPP_EMAIL_CORE = (
    r"[a-z0-9._%+-]+@(?:[a-z0-9-]+\.)+"
    + _WHATSAPP_ASCII_TLD
)
_WHATSAPP_SCHEME_URL_RE = re.compile(
    r"(?i)(?:[a-z][a-z0-9+.\-]*://|"
    r"(?<![a-z0-9])(?:mailto|tel|sms|data|javascript|file):)\S*"
)
_WHATSAPP_WWW_RE = re.compile(r"(?i)(?<![a-z0-9])www\.\S*")
_WHATSAPP_EMAIL_RE = re.compile(
    rf"(?i)(?<![a-z0-9._%+-]){_WHATSAPP_EMAIL_CORE}(?![a-z0-9-])"
)
_WHATSAPP_IPV4_RE = re.compile(
    rf"(?i)(?<![a-z0-9-]){_WHATSAPP_IPV4_CORE}{_WHATSAPP_PORT_OR_PATH}"
)
_WHATSAPP_DOMAIN_RE = re.compile(
    rf"(?i)(?<![a-z0-9-])(?:{_WHATSAPP_DOMAIN_CORE})(?![a-z0-9-])"
    rf"(?:{_WHATSAPP_PORT_OR_PATH})?"
)
_WHATSAPP_LINK_DETECT_RE = re.compile(
    r"(?i)(?:[a-z][a-z0-9+.\-]*://|(?<![a-z0-9])(?:mailto|tel|sms|data|javascript|file):|"
    r"(?<![a-z0-9])www\.|"
    rf"(?<![a-z0-9-]){_WHATSAPP_IPV4_CORE}{_WHATSAPP_PORT_OR_PATH}|"
    rf"(?<![a-z0-9-])(?:{_WHATSAPP_DOMAIN_CORE})(?![a-z0-9-])|"
    rf"(?<![a-z0-9._%+-]){_WHATSAPP_EMAIL_CORE}(?![a-z0-9-]))"
)


def _clean_whatsapp_text(text: str) -> str:
    chars: list[str] = []
    for ch in text:
        if ch.isspace() or unicodedata.category(ch) == "Cc":
            chars.append(" ")
        else:
            chars.append(ch)
    return " ".join("".join(chars).split())


def _strip_whatsapp_links(text: str) -> str:
    text = _WHATSAPP_MD_LINK_RE.sub(r" \1 ", text)
    text = _WHATSAPP_SCHEME_URL_RE.sub(" ", text)
    text = _WHATSAPP_WWW_RE.sub(" ", text)
    text = _WHATSAPP_EMAIL_RE.sub(" ", text)
    text = _WHATSAPP_IPV4_RE.sub(" ", text)
    return _WHATSAPP_DOMAIN_RE.sub(" ", text)


def _whatsapp_text(text: str) -> str:
    cleaned = _clean_whatsapp_text(text)
    return _clean_whatsapp_text(_strip_whatsapp_links(cleaned))


def _resolve_whatsapp_keys(
    variable_keys: Mapping[str, str] | None,
) -> dict[str, str]:
    if variable_keys is None:
        return dict(DEFAULT_WHATSAPP_VARIABLE_KEYS)
    mapping = dict(variable_keys)
    if set(mapping) != set(WHATSAPP_VARIABLE_ROLES):
        raise ValueError(
            "WhatsApp variable keys must define scheduled_date, details, and headlines"
        )
    seen: set[str] = set()
    for role in WHATSAPP_VARIABLE_ROLES:
        key = mapping[role]
        if (
            not isinstance(key, str)
            or not key
            or not (key.isascii() and key.isdigit())
        ):
            raise ValueError("WhatsApp variable keys must be non-empty numbered strings")
        if key in seen:
            raise ValueError("WhatsApp variable keys must be unique")
        seen.add(key)
    return {role: mapping[role] for role in WHATSAPP_VARIABLE_ROLES}


def _finalize_whatsapp_value(value: str, max_chars: int) -> str:
    cleaned = _whatsapp_text(value)
    if len(cleaned) > max_chars:
        cleaned = cleaned[:max_chars].rstrip()
    if not cleaned:
        raise ValueError("WhatsApp template variable values must be non-empty")
    if len(cleaned) > max_chars:
        raise ValueError("WhatsApp template variable value exceeds the character limit")
    if "\t" in cleaned or "\n" in cleaned or "\r" in cleaned:
        raise ValueError("WhatsApp template variable values must be single-line")
    if any(unicodedata.category(ch) == "Cc" for ch in cleaned):
        raise ValueError("WhatsApp template variable values must not contain control characters")
    if "    " in cleaned:
        raise ValueError("WhatsApp template variable values must not contain long space runs")
    if _WHATSAPP_LINK_DETECT_RE.search(cleaned):
        raise ValueError("WhatsApp template variables must not contain links")
    return cleaned


def render_whatsapp(
    digest: Digest,
    run: ScheduledRun,
    *,
    variable_keys: Mapping[str, str] | None = None,
    max_chars: int = WHATSAPP_VARIABLE_MAX_CHARS,
) -> WhatsAppMessage:
    """Render link-free, bounded Twilio WhatsApp template variables."""
    if isinstance(max_chars, bool) or not isinstance(max_chars, int) or max_chars <= 0:
        raise ValueError("WhatsApp variable character limit must be a positive integer")
    keys = _resolve_whatsapp_keys(variable_keys)

    queues = {
        kind: list(bucket) for kind, bucket in _source_queues(digest).items()
    }
    kind_order = list(queues)
    kept_snippets: list[str] = []
    while True:
        added = False
        for kind in kind_order:
            queue = queues[kind]
            while queue:
                rank, entry = queue.pop(0)
                source = _whatsapp_text(entry.source_name) or _source_label(
                    entry.source_kind
                )
                title = _whatsapp_text(entry.title) or "Untitled"
                snippet = f"#{rank} {source}: {title}"
                candidate = "; ".join([*kept_snippets, snippet])
                if len(candidate) <= max_chars:
                    kept_snippets.append(snippet)
                    added = True
                    break
        if not added:
            break
    size_omitted = len(digest.entries) - len(kept_snippets)
    headlines_value = "; ".join(kept_snippets) if kept_snippets else "No headlines fit"

    detail_parts = [f"Collection time: {_collection_time_text(run)}"]
    if run.failed_sources:
        detail_parts.append(f"Failed sources: {_failed_sources_text(run)}")
    if size_omitted > 0:
        detail_parts.append(_size_notice(size_omitted))
    if run.juya_omitted_count > 0:
        detail_parts.append(_juya_notice(run.juya_omitted_count))
    details_value = ". ".join(detail_parts) + "."

    variables = {
        keys["scheduled_date"]: _finalize_whatsapp_value(
            _scheduled_date_text(run), max_chars
        ),
        keys["details"]: _finalize_whatsapp_value(details_value, max_chars),
        keys["headlines"]: _finalize_whatsapp_value(headlines_value, max_chars),
    }
    return WhatsAppMessage(variables=variables)


def _sample_digest() -> Digest:
    return Digest(
        generated_at=datetime(2026, 1, 15, 8, 6, tzinfo=UTC),
        entries=[
            DigestEntry(
                source_kind=SourceKind.JUYA,
                source_id="sample-juya-1",
                title="Sample headline about a small open model release",
                source_name="Sample Juya",
                source_url="https://example.com/sample/juya-1",
                summary="Sample summary for the Juya story.",
                why_it_matters="Sample reason this Juya story matters.",
                background_knowledge="Sample background for the Juya story.",
                follow_up_action=FollowUpAction.READ,
                confidence_caveat=None,
                language="en",
            ),
            DigestEntry(
                source_kind=SourceKind.GITHUB,
                source_id="sample-github-1",
                title="Sample headline about an agent toolkit update",
                source_name="Sample GitHub",
                source_url="https://example.com/sample/github-1",
                summary="Sample summary for the GitHub project.",
                why_it_matters="Sample reason this GitHub project matters.",
                background_knowledge="Sample background for the GitHub project.",
                follow_up_action=FollowUpAction.TRY,
                confidence_caveat=None,
                language="en",
            ),
            DigestEntry(
                source_kind=SourceKind.HUGGINGFACE,
                source_id="sample-huggingface-1",
                title="Sample headline about a trending vision model",
                source_name="Sample Hugging Face",
                source_url="https://example.com/sample/huggingface-1",
                summary="Sample summary for the Hugging Face model.",
                why_it_matters="Sample reason this Hugging Face model matters.",
                background_knowledge="Sample background for the Hugging Face model.",
                follow_up_action=FollowUpAction.WATCH,
                confidence_caveat=None,
                language="en",
            ),
        ],
        topics=["Sample topic"],
        timeframe="last 24 hours",
    )


def _sample_run() -> ScheduledRun:
    return ScheduledRun(
        scheduled_date=date(2026, 1, 15),
        status="generated",
        scheduled_for=datetime(2026, 1, 15, 8, 0, tzinfo=UTC),
        collected_at=datetime(2026, 1, 15, 8, 5, tzinfo=UTC),
        failed_sources=(),
        juya_omitted_count=0,
        reason=None,
    )


def sample_message(channel: ChannelName) -> RenderedMessage:
    """Render the fixed, deterministic per-channel sample message."""
    digest = _sample_digest()
    run = _sample_run()
    if channel == "email":
        return render_email(digest, run)
    if channel == "wecom":
        return render_wecom(digest, run)
    if channel == "whatsapp":
        return render_whatsapp(digest, run)
    raise ValueError("Unsupported sample channel")


__all__ = [
    "DEFAULT_WHATSAPP_VARIABLE_KEYS",
    "EmailMessage",
    "RenderedMessage",
    "WECOM_MARKDOWN_MAX_BYTES",
    "WHATSAPP_VARIABLE_MAX_CHARS",
    "WHATSAPP_VARIABLE_ROLES",
    "WeComMessage",
    "WhatsAppMessage",
    "render_email",
    "render_wecom",
    "render_whatsapp",
    "sample_message",
]
