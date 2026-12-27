"""Scheduled delivery message renderer tests (T6)."""

from __future__ import annotations

import unicodedata
from datetime import UTC, date, datetime

import pytest

from ai_news_agent.delivery.render import (
    DEFAULT_WHATSAPP_VARIABLE_KEYS,
    WECOM_MARKDOWN_MAX_BYTES,
    EmailMessage,
    WeComMessage,
    WhatsAppMessage,
    render_email,
    render_wecom,
    render_whatsapp,
    sample_message,
)
from ai_news_agent.models import Digest, DigestEntry, FollowUpAction, SourceKind
from ai_news_agent.scheduling.models import ScheduledRun


def _entry(
    *,
    title: str,
    source_kind: SourceKind = SourceKind.JUYA,
    source_name: str = "Juya",
    source_id: str = "story-1",
    source_url: str = "https://example.com/story-1",
    summary: str = "Summary text.",
    why: str = "Why it matters text.",
    background: str = "Background text.",
    action: FollowUpAction = FollowUpAction.READ,
    caveat: str | None = None,
) -> DigestEntry:
    return DigestEntry(
        source_kind=source_kind,
        source_id=source_id,
        title=title,
        source_name=source_name,
        source_url=source_url,
        summary=summary,
        why_it_matters=why,
        background_knowledge=background,
        follow_up_action=action,
        confidence_caveat=caveat,
    )


def _digest(entries: list[DigestEntry], **overrides: object) -> Digest:
    defaults: dict[str, object] = {
        "generated_at": datetime(2026, 12, 6, 1, 30, tzinfo=UTC),
        "entries": entries,
        "topics": ["Agents", "RAG"],
        "timeframe": "last 24 hours",
    }
    defaults.update(overrides)
    return Digest(**defaults)  # type: ignore[arg-type]


def _run(**overrides: object) -> ScheduledRun:
    defaults: dict[str, object] = {
        "scheduled_date": date(2026, 12, 6),
        "status": "generated",
        "scheduled_for": datetime(2026, 12, 6, 0, 0, tzinfo=UTC),
        "collected_at": datetime(2026, 12, 6, 0, 15, tzinfo=UTC),
        "failed_sources": (),
        "juya_omitted_count": 0,
    }
    defaults.update(overrides)
    return ScheduledRun(**defaults)  # type: ignore[arg-type]


# --- Pair 1: full email and shared metadata ---


def test_email_full_text_holds_complete_digest_in_saved_order() -> None:
    entries = [
        _entry(
            title="First saved headline",
            source_kind=SourceKind.JUYA,
            source_name="Juya",
            source_id="story-1",
            source_url="https://example.com/story-1",
            summary="Summary one.",
            why="Why one.",
            background="Background one.",
            action=FollowUpAction.READ,
            caveat="Low confidence caveat.",
        ),
        _entry(
            title="Second saved headline",
            source_kind=SourceKind.GITHUB,
            source_name="GitHub Trending",
            source_id="repo-2",
            source_url="https://github.com/example/repo-2",
            summary="Summary two.",
            why="Why two.",
            background="Background two.",
            action=FollowUpAction.TRY,
        ),
        _entry(
            title="Third saved headline",
            source_kind=SourceKind.JUYA,
            source_name="Juya",
            source_id="story-3",
            source_url="https://example.com/story-3",
            summary="Summary three.",
            why="Why three.",
            background="Background three.",
            action=FollowUpAction.WATCH,
        ),
    ]
    digest = _digest(entries)
    run = _run(failed_sources=(SourceKind.GITHUB, SourceKind.ZHIHU), juya_omitted_count=14)

    message = render_email(digest, run)

    assert isinstance(message, EmailMessage)
    assert message.subject == "AI News Digest - 2026-12-06"
    text = message.text
    # Metadata shared by all channels.
    assert "Scheduled date: 2026-12-06" in text
    assert "Collection time: 2026-12-06T00:15:00+00:00" in text
    assert "Generated: 2026-12-06T01:30:00+00:00" in text
    assert "Topics: Agents, RAG" in text
    assert "Timeframe: last 24 hours" in text
    assert "Failed sources: GitHub, Zhihu" in text
    assert "14 Juya stories omitted by cap" in text
    # All entries in saved order with original ranks and every field.
    positions = [
        text.index("#1 First saved headline"),
        text.index("#2 Second saved headline"),
        text.index("#3 Third saved headline"),
    ]
    assert positions == sorted(positions)
    for needle in (
        "Summary one.",
        "Why one.",
        "Background one.",
        "Low confidence caveat.",
        "https://example.com/story-1",
        "Summary two.",
        "Why two.",
        "Background two.",
        "https://github.com/example/repo-2",
        "Summary three.",
        "Why three.",
        "Background three.",
        "https://example.com/story-3",
    ):
        assert needle in text
    assert "GitHub Trending" in text
    assert "github" in text
    assert "try" in text.lower()
    assert "watch" in text.lower()


def test_email_keeps_scheduled_date_distinct_from_collection_time() -> None:
    digest = _digest(
        [_entry(title="Late catch-up")],
        generated_at=datetime(2026, 12, 7, 0, 20, tzinfo=UTC),
    )
    run = _run(
        scheduled_date=date(2026, 12, 6),
        scheduled_for=datetime(2026, 12, 6, 0, 0, tzinfo=UTC),
        collected_at=datetime(2026, 12, 7, 0, 5, tzinfo=UTC),
    )

    message = render_email(digest, run)

    assert "Scheduled date: 2026-12-06" in message.text
    assert "Collection time: 2026-12-07T00:05:00+00:00" in message.text
    assert "Collection time: 2026-12-06" not in message.text


def test_email_collection_time_unavailable_never_falls_back_to_other_times() -> None:
    digest = _digest(
        [_entry(title="No collection timestamp")],
        generated_at=datetime(2026, 12, 7, 5, 0, tzinfo=UTC),
    )
    run = _run(
        scheduled_date=date(2026, 12, 6),
        scheduled_for=datetime(2026, 12, 6, 3, 45, tzinfo=UTC),
        collected_at=None,
    )

    message = render_email(digest, run)

    collection_lines = [
        line for line in message.text.splitlines() if line.startswith("Collection time:")
    ]
    assert collection_lines == ["Collection time: Unavailable"]
    assert "2026-12-07T05:00:00+00:00" not in collection_lines[0]
    assert "2026-12-06T03:45:00+00:00" not in message.text


def test_email_omits_caveat_when_absent_and_never_leaks_run_reason() -> None:
    digest = _digest([_entry(title="Clean entry", caveat=None)])
    run = _run(reason="SECRET_RAW_REASON_DO_NOT_RENDER")

    message = render_email(digest, run)

    assert "Caveat:" not in message.text
    assert "SECRET_RAW_REASON_DO_NOT_RENDER" not in message.text


# --- Pair 2: HTML, header, and URL safety ---


def test_email_html_contains_full_digest_and_escapes_all_source_text() -> None:
    entries = [
        _entry(
            title='<script>alert("title")</script>',
            source_kind=SourceKind.GITHUB,
            source_name="Evil <img src=x onerror=1>",
            source_id="evil-1",
            source_url="https://example.com/path?a=1&b=2",
            summary="Summary & <b>bold</b> 'single' \"double\"",
            why='<a href="https://evil.example/injected">click</a>',
            background="<iframe src=x></iframe>",
            action=FollowUpAction.READ,
            caveat="</div><script>caveat()</script>",
        ),
        _entry(
            title="Second <em>entry</em>",
            source_kind=SourceKind.JUYA,
            source_name="Juya & Co",
            source_id="story-2",
            source_url="https://example.org/story/2",
            summary="Plain summary.",
            why="Plain why.",
            background="Plain background.",
            action=FollowUpAction.WATCH,
        ),
    ]
    digest = _digest(entries)
    run = _run(failed_sources=(SourceKind.ZHIHU,))

    message = render_email(digest, run)
    html = message.html

    assert html.startswith("<!DOCTYPE html>")
    assert '<meta charset="utf-8">' in html
    for needle in (
        "Scheduled date: 2026-12-06",
        "Collection time: 2026-12-06T00:15:00+00:00",
        "Failed sources: Zhihu",
        "#1",
        "#2",
        "Summary &amp; &lt;b&gt;bold&lt;/b&gt; &#x27;single&#x27; &quot;double&quot;",
        "&lt;script&gt;alert(&quot;title&quot;)&lt;/script&gt;",
        "Evil &lt;img src=x onerror=1&gt;",
        "&lt;iframe src=x&gt;&lt;/iframe&gt;",
        "&lt;/div&gt;&lt;script&gt;caveat()&lt;/script&gt;",
        "Second &lt;em&gt;entry&lt;/em&gt;",
        "Juya &amp; Co",
        "Plain background.",
    ):
        assert needle in html
    assert html.count("<article") == 2
    # Source Markdown/HTML cannot add links: only the renderer's one anchor.
    assert html.count("<a ") == 2
    assert '<a href="https://example.com/path?a=1&amp;b=2">' in html
    assert '<a href="https://example.org/story/2">' in html
    assert 'href="https://evil.example/injected"' not in html
    for raw in ("<script>", "<img", "<b>", "<iframe", "<em>", '<a href="https://evil'):
        assert raw not in html


def test_email_html_escapes_title_metadata_and_keeps_safe_subject_header() -> None:
    digest = _digest(
        [_entry(title="Title\r\nBcc: evil@example.com", summary="s")]
    )
    run = _run(
        failed_sources=(SourceKind.GITHUB,),
        reason="IGNORE\r\nSubject: injected",
    )

    message = render_email(digest, run)

    assert message.subject == "AI News Digest - 2026-12-06"
    assert "\r" not in message.subject
    assert "\n" not in message.subject
    assert "Bcc:" not in message.subject
    assert "injected" not in message.subject
    assert "AI News Digest - 2026-12-06" in message.html
    assert "IGNORE" not in message.html
    assert "IGNORE" not in message.text


@pytest.mark.parametrize(
    "bad_url",
    [
        "javascript:alert(1)",
        "data:text/html,<script>alert(1)</script>",
        "ftp://example.com/file",
        "//example.com/protocol-relative",
        "http://",
        "https:///missing-host",
        "https://user:pass@example.com/secret",
        "https://user@example.com/secret",
        "https://example.com\\@evil.example/x",
        "https://exa\tmple.com/x",
        "https://example.com/a\nb",
        "https://example.com/a b",
        "https://example.com:abc/x",
        "https://example.com:99999/x",
        "https://example.com:/x",
        "https://example..com/x",
        "https://-bad.example.com/x",
        "https://bad-.example.com/x",
        "https://exa_mple.com/x",
        'https://example.com/a"b',
        "https://example.com/<script>",
    ],
)
def test_email_rejects_unsafe_or_malformed_urls_in_text_and_html(bad_url: str) -> None:
    message = render_email(_digest([_entry(title="Unsafe link", source_url=bad_url)]), _run())

    assert bad_url not in message.text
    assert bad_url not in message.html
    assert "<a " not in message.html
    assert "Link:" not in message.text


def test_email_accepts_valid_absolute_http_urls_and_escapes_ampersand_in_href() -> None:
    digest = _digest(
        [
            _entry(
                title="Valid query link",
                source_id="valid-1",
                source_url="https://example.com:8443/a_(b)?x=1&y=2#frag",
            ),
            _entry(
                title="Valid plain http link",
                source_id="valid-2",
                source_url="http://example.com/story",
            ),
        ]
    )

    message = render_email(digest, _run())

    assert "Link: https://example.com:8443/a_(b)?x=1&y=2#frag" in message.text
    assert "Link: http://example.com/story" in message.text
    assert (
        '<a href="https://example.com:8443/a_(b)?x=1&amp;y=2#frag">'
        in message.html
    )
    assert '<a href="http://example.com/story">' in message.html


# --- Pair 3: WeCom original-rank round-robin with links ---


def test_wecom_round_robin_keeps_saved_ranks_and_source_links() -> None:
    entries = [
        _entry(title="J one", source_kind=SourceKind.JUYA, source_name="Juya", source_id="j1", source_url="https://example.com/j1"),
        _entry(title="J two", source_kind=SourceKind.JUYA, source_name="Juya", source_id="j2", source_url="https://example.com/j2"),
        _entry(title="J three", source_kind=SourceKind.JUYA, source_name="Juya", source_id="j3", source_url="https://example.com/j3"),
        _entry(title="G one", source_kind=SourceKind.GITHUB, source_name="GitHub", source_id="g1", source_url="https://github.com/o/r1"),
        _entry(title="G two", source_kind=SourceKind.GITHUB, source_name="GitHub", source_id="g2", source_url="https://github.com/o/r2"),
        _entry(title="H one", source_kind=SourceKind.HUGGINGFACE, source_name="Hugging Face", source_id="h1", source_url="https://huggingface.co/h1"),
    ]
    digest = _digest(entries)
    run = _run(
        scheduled_date=date(2026, 12, 6),
        collected_at=datetime(2026, 12, 7, 0, 5, tzinfo=UTC),
        failed_sources=(SourceKind.ZHIHU,),
        juya_omitted_count=14,
        reason="SECRET_REASON_NOT_RENDERED",
    )

    message = render_wecom(digest, run)

    assert isinstance(message, WeComMessage)
    markdown = message.markdown
    # One headline per source first, original saved ranks preserved.
    order = ["#1 J one", "#4 G one", "#6 H one", "#2 J two", "#5 G two", "#3 J three"]
    positions = [markdown.index(headline) for headline in order]
    assert positions == sorted(positions)
    # Renderer-generated source links only.
    for url in (
        "https://example.com/j1",
        "https://example.com/j2",
        "https://example.com/j3",
        "https://github.com/o/r1",
        "https://github.com/o/r2",
        "https://huggingface.co/h1",
    ):
        assert f"[Source]({url})" in markdown
    assert markdown.count("[Source](") == 6
    # Shared metadata and distinct times.
    assert "Scheduled date: 2026-12-06" in markdown
    assert "Collection time: 2026-12-07T00:05:00+00:00" in markdown
    assert "Failed sources: Zhihu" in markdown
    assert "14 Juya stories omitted by cap" in markdown
    assert "SECRET_REASON_NOT_RENDERED" not in markdown
    assert len(markdown.encode("utf-8")) <= 4096


def test_wecom_collection_time_unavailable_is_explicit() -> None:
    digest = _digest(
        [_entry(title="No collection")],
        generated_at=datetime(2026, 12, 7, 5, 0, tzinfo=UTC),
    )
    run = _run(
        collected_at=None,
        scheduled_for=datetime(2026, 12, 6, 3, 45, tzinfo=UTC),
    )

    markdown = render_wecom(digest, run).markdown

    collection_lines = [
        line for line in markdown.splitlines() if line.startswith("Collection time:")
    ]
    assert collection_lines == ["Collection time: Unavailable"]
    assert "2026-12-07T05:00:00+00:00" not in markdown
    assert "2026-12-06T03:45:00+00:00" not in markdown


def test_wecom_percent_encodes_markdown_url_delimiters_without_corrupting_queries() -> None:
    digest = _digest(
        [
            _entry(
                title="Encoded link",
                source_url="https://example.com/wiki/AI_(model)?q=a%20b&x=1&lang=zh#top",
            )
        ]
    )

    markdown = render_wecom(digest, _run()).markdown

    assert (
        "[Source](https://example.com/wiki/AI_%28model%29?q=a%20b&x=1&lang=zh#top)"
        in markdown
    )
    assert "AI_(model)" not in markdown


def test_wecom_omits_unlinkable_items_with_explicit_reason_distinct_from_size() -> None:
    digest = _digest(
        [
            _entry(title="Linkable headline", source_url="https://example.com/ok"),
            _entry(
                title="Unlinkable headline",
                source_kind=SourceKind.JUYA,
                source_id="bad",
                source_url="javascript:alert(1)",
            ),
        ]
    )

    markdown = render_wecom(digest, _run()).markdown

    assert "Linkable headline" in markdown
    assert "[Source](https://example.com/ok)" in markdown
    assert "Unlinkable headline" not in markdown
    assert "javascript:" not in markdown
    assert "1 entry omitted: no valid source link" in markdown
    assert "saved entries remain in app" not in markdown
    assert "saved entry remains in app" not in markdown


# --- Pair 4: WeCom Markdown literal safety and injection defense ---


def test_wecom_escapes_source_markup_and_cannot_add_links_or_mentions() -> None:
    entry = _entry(
        title=(
            "# Heading\n> quote\n[evil](https://evil.example/x) "
            "<@all> `<code>` **bold** _em_ ~strike~ \\ "
            "www.evil.example/path &lt;@all&gt;"
        ),
        source_name="Evil Source [x](https://evil.example/y) <@all>\nBcc: evil",
        source_url="https://example.com/ok",
    )
    markdown = render_wecom(_digest([entry]), _run()).markdown

    assert "[Source](https://example.com/ok)" in markdown
    # Only the renderer-generated link survives.
    assert markdown.count("[Source](") == 1
    assert markdown.count("://") == 1
    for forbidden in (
        "[evil](",
        "https://evil.example",
        "www.evil.example",
        "<@all>",
        "<font",
        "`<code>`",
        "**bold**",
        "_em_",
        "~strike~",
        "\n> quote",
        "\n# Heading",
        "\nBcc:",
    ):
        assert forbidden not in markdown, forbidden
    assert "&lt;@all&gt;" in markdown
    assert "&amp;lt;@all&amp;gt;" in markdown
    item_lines = [line for line in markdown.splitlines() if line.startswith("**#1 ")]
    assert len(item_lines) == 1
    line = item_lines[0]
    assert r"\# Heading" in line
    assert "&gt; quote" in line
    assert r"\[evil\]\(" in line
    assert r"\*\*bold\*\*" in line
    assert r"\_em\_" in line
    assert r"\~strike\~" in line
    assert r"\`" + "&lt;code&gt;" + r"\`" in line
    assert r"\\" in line


def test_wecom_neutralizes_embedded_urls_and_preserves_chinese_and_emoji() -> None:
    entry = _entry(
        title="中文标题 🚀 (测试) [链接](https://evil.example/中文) mailto:a@evil.example",
        source_name="来源 www.evil.example",
        source_url="https://example.com/ok",
    )
    markdown = render_wecom(_digest([entry]), _run()).markdown

    assert "中文标题 🚀" in markdown
    assert "来源" in markdown
    assert "https://evil.example" not in markdown
    assert "mailto:a@evil.example" not in markdown
    assert "www.evil.example" not in markdown
    assert "://" not in markdown.replace("://example.com/ok", "")
    line = next(line for line in markdown.splitlines() if line.startswith("**#1 "))
    assert r"\(测试\)" in line
    assert r"\[链接\]\(" in line


def test_wecom_neutralizes_urls_adjacent_to_chinese_text() -> None:
    entry = _entry(
        title="请看https://evil.example/x和www.evil.example/y以及evil.example/z",
        source_url="https://example.com/ok",
    )
    markdown = render_wecom(_digest([entry]), _run()).markdown

    assert "请看" in markdown
    assert "https://evil.example" not in markdown
    assert "www.evil.example" not in markdown
    assert "evil.example" not in markdown
    assert markdown.count("://") == 1


# --- Pair 5: WeCom UTF-8 whole-item packing, counts, and edge budgets ---


def test_wecom_utf8_byte_limit_with_chinese_and_emoji_drops_whole_items_only() -> None:
    titles = [f"中文标题{i}号：模型发布 🚀" for i in range(1, 7)]
    entries = [
        _entry(
            title=title,
            source_kind=SourceKind.JUYA,
            source_name="聚呀",
            source_id=f"cn-{i}",
            source_url=f"https://example.com/cn/{i}",
        )
        for i, title in enumerate(titles, 1)
    ]
    digest = _digest(entries)
    run = _run()

    full = render_wecom(digest, run, max_bytes=100_000).markdown
    assert full.count("[Source](") == 6

    markdown = render_wecom(digest, run, max_bytes=500).markdown
    assert len(markdown.encode("utf-8")) <= 500
    shown_count = markdown.count("[Source](")
    assert 1 <= shown_count < 6
    shown = 0
    for rank, entry in enumerate(entries, 1):
        title_present = f"**#{rank} {entry.title}**" in markdown
        link_present = f"[Source]({entry.source_url})" in markdown
        assert title_present == link_present, entry.title
        if title_present:
            shown += 1
    assert shown == shown_count
    assert f"{6 - shown} saved entries remain in app" in markdown
    assert "saved entries remain in app" in markdown


def test_wecom_scenario_11_counts_size_omission_separately_from_juya_cap() -> None:
    entries = []
    for index in range(1, 21):
        is_juya = index <= 10
        entries.append(
            _entry(
                title=f"Story {index:02d} headline",
                source_kind=SourceKind.JUYA if is_juya else SourceKind.GITHUB,
                source_name="Juya" if is_juya else "GitHub",
                source_id=f"story-{index:02d}",
                source_url=f"https://example.com/story/{index:02d}",
            )
        )
    digest = _digest(entries)
    run = _run(juya_omitted_count=14)

    full = render_wecom(digest, run, max_bytes=100_000).markdown
    assert full.count("[Source](") == 20
    assert "saved entries remain in app" not in full
    assert "14 Juya stories omitted by cap" in full

    chosen_budget = None
    chosen_markdown = ""
    for budget in range(100, 3000):
        try:
            markdown = render_wecom(digest, run, max_bytes=budget).markdown
        except ValueError:
            continue
        if markdown.count("[Source](") >= 5:
            chosen_budget = budget
            chosen_markdown = markdown
            break
    assert chosen_budget is not None
    assert chosen_markdown.count("[Source](") == 5
    assert len(chosen_markdown.encode("utf-8")) <= chosen_budget
    # One per source first: #1 Juya, #11 GitHub, #2 Juya, #12 GitHub, #3 Juya.
    shown_ranks = ["#1 ", "#11 ", "#2 ", "#12 ", "#3 "]
    positions = [chosen_markdown.index(f"**{rank}") for rank in shown_ranks]
    assert positions == sorted(positions)
    for absent in ("**#4 ", "**#5 ", "**#13 ", "**#20 "):
        assert absent not in chosen_markdown
    assert "15 saved entries remain in app" in chosen_markdown
    assert "14 Juya stories omitted by cap" in chosen_markdown


def test_wecom_skips_oversized_headline_and_tries_later_items() -> None:
    entries = [
        _entry(
            title="Huge " + "Z" * 600,
            source_kind=SourceKind.JUYA,
            source_id="huge",
            source_url="https://example.com/huge",
        ),
        _entry(
            title="Small item",
            source_kind=SourceKind.JUYA,
            source_id="small",
            source_url="https://example.com/small-item",
        ),
    ]
    markdown = render_wecom(_digest(entries), _run(), max_bytes=400).markdown

    assert "Small item" in markdown
    assert "**#2 Small item**" in markdown
    assert "ZZZZZZZZZZ" not in markdown
    assert "https://example.com/huge" not in markdown
    assert "1 saved entry remains in app" in markdown
    assert len(markdown.encode("utf-8")) <= 400


def test_wecom_compact_round_robin_uses_next_item_when_first_is_oversized() -> None:
    entries = [
        _entry(
            title="A1 story",
            source_kind=SourceKind.JUYA,
            source_name="Juya",
            source_id="a1",
            source_url="https://example.com/a1",
        ),
        _entry(
            title="A2 " + "a" * 150,
            source_kind=SourceKind.JUYA,
            source_name="Juya",
            source_id="a2",
            source_url="https://example.com/a2",
        ),
        _entry(
            title="Huge " + "Z" * 600,
            source_kind=SourceKind.GITHUB,
            source_name="GitHub",
            source_id="b1",
            source_url="https://github.com/o/b1",
        ),
        _entry(
            title="B2 story",
            source_kind=SourceKind.GITHUB,
            source_name="GitHub",
            source_id="b2",
            source_url="https://github.com/o/b2",
        ),
    ]
    markdown = render_wecom(_digest(entries), _run(), max_bytes=400).markdown

    assert "**#1 A1 story**" in markdown
    assert "**#4 B2 story**" in markdown
    assert "**#2 A2" not in markdown
    assert "ZZZZZZZZZZ" not in markdown
    assert "2 saved entries remain in app" in markdown
    assert len(markdown.encode("utf-8")) <= 400


def test_wecom_compact_round_robin_prefilters_unlinkable_items_per_source() -> None:
    entries = [
        _entry(
            title="A1 story",
            source_kind=SourceKind.JUYA,
            source_name="Juya",
            source_id="a1",
            source_url="https://example.com/a1",
        ),
        _entry(
            title="A2 " + "a" * 150,
            source_kind=SourceKind.JUYA,
            source_name="Juya",
            source_id="a2",
            source_url="https://example.com/a2",
        ),
        _entry(
            title="B1 unavailable",
            source_kind=SourceKind.GITHUB,
            source_name="GitHub",
            source_id="b1",
            source_url="not-a-url",
        ),
        _entry(
            title="B2 story",
            source_kind=SourceKind.GITHUB,
            source_name="GitHub",
            source_id="b2",
            source_url="https://github.com/o/b2",
        ),
    ]
    markdown = render_wecom(_digest(entries), _run(), max_bytes=400).markdown

    assert "**#1 A1 story**" in markdown
    assert "**#4 B2 story**" in markdown
    assert "**#2 A2" not in markdown
    assert "1 entry omitted: no valid source link" in markdown
    assert "1 saved entry remains in app" in markdown
    assert len(markdown.encode("utf-8")) <= 400


def test_wecom_zero_items_fit_emits_metadata_and_counts() -> None:
    entries = [
        _entry(
            title="Massive " + "Q" * 800,
            source_url="https://example.com/massive",
        )
    ]
    run = _run(failed_sources=(SourceKind.ZHIHU,))
    markdown = render_wecom(_digest(entries), run, max_bytes=400).markdown

    assert "Scheduled date: 2026-12-06" in markdown
    assert "Collection time: 2026-12-06T00:15:00+00:00" in markdown
    assert "Failed sources: Zhihu" in markdown
    assert "1 saved entry remains in app" in markdown
    assert "Massive" not in markdown
    assert "[Source](" not in markdown
    assert len(markdown.encode("utf-8")) <= 400


@pytest.mark.parametrize("max_bytes", [0, -1, 10])
def test_wecom_raises_sanitized_error_when_metadata_cannot_fit(max_bytes: int) -> None:
    run = _run(reason="SECRET_REASON")
    entries = [_entry(title="Secret title", source_url="https://example.com/secret")]

    with pytest.raises(ValueError) as excinfo:
        render_wecom(_digest(entries), run, max_bytes=max_bytes)

    message = str(excinfo.value)
    assert "Secret title" not in message
    assert "SECRET_REASON" not in message
    assert "example.com" not in message


def test_wecom_exact_byte_boundary_includes_final_newline() -> None:
    entries = [
        _entry(
            title=f"Item {index:02d}",
            source_kind=SourceKind.JUYA,
            source_id=f"item-{index:02d}",
            source_url=f"https://example.com/i/{index:02d}",
        )
        for index in range(1, 9)
    ]
    digest = _digest(entries)
    run = _run()

    def _shown_count(candidate: int) -> int:
        try:
            return render_wecom(digest, run, max_bytes=candidate).markdown.count("[Source](")
        except ValueError:
            return 0

    budget = next(
        candidate
        for candidate in range(100, 3000)
        if _shown_count(candidate) >= 3
    )
    three = render_wecom(digest, run, max_bytes=budget).markdown
    assert three.count("[Source](") == 3
    exact = len(three.encode("utf-8"))

    at_boundary = render_wecom(digest, run, max_bytes=exact).markdown
    assert at_boundary.count("[Source](") == 3
    assert len(at_boundary.encode("utf-8")) <= exact
    below_boundary = render_wecom(digest, run, max_bytes=exact - 1).markdown
    assert below_boundary.count("[Source](") == 2
    assert len(below_boundary.encode("utf-8")) <= exact - 1


# --- Pair 6: WhatsApp bounded, link-free numbered variables ---


def _assert_whatsapp_value_rules(value: str, max_chars: int) -> None:
    assert isinstance(value, str)
    assert value != ""
    assert len(value) <= max_chars
    assert "\t" not in value
    assert "\n" not in value
    assert "\r" not in value
    assert "    " not in value
    assert all(unicodedata.category(ch) != "Cc" for ch in value)


def test_whatsapp_round_robin_link_free_variables_and_shared_metadata() -> None:
    entries = [
        _entry(
            title="J one https://evil.example/j1 [click](https://evil.example/click) www.evil.example",
            source_kind=SourceKind.JUYA,
            source_name="Juya www.evil.example",
            source_id="j1",
            source_url="https://example.com/j1",
        ),
        _entry(
            title="J two",
            source_kind=SourceKind.JUYA,
            source_name="Juya",
            source_id="j2",
            source_url="https://example.com/j2",
        ),
        _entry(
            title="J three",
            source_kind=SourceKind.JUYA,
            source_name="Juya",
            source_id="j3",
            source_url="https://example.com/j3",
        ),
        _entry(
            title="G one",
            source_kind=SourceKind.GITHUB,
            source_name="GitHub",
            source_id="g1",
            source_url="https://github.com/o/r1",
        ),
        _entry(
            title="G two",
            source_kind=SourceKind.GITHUB,
            source_name="GitHub",
            source_id="g2",
            source_url="https://github.com/o/r2",
        ),
        _entry(
            title="H one",
            source_kind=SourceKind.HUGGINGFACE,
            source_name="Hugging Face",
            source_id="h1",
            source_url="https://huggingface.co/h1",
        ),
    ]
    run = _run(
        scheduled_date=date(2026, 12, 6),
        collected_at=datetime(2026, 12, 7, 0, 5, tzinfo=UTC),
        failed_sources=(SourceKind.ZHIHU,),
        juya_omitted_count=14,
        reason="SECRET_REASON_NOT_RENDERED",
    )

    message = render_whatsapp(_digest(entries), run)

    assert isinstance(message, WhatsAppMessage)
    assert message.variables.keys() == set(DEFAULT_WHATSAPP_VARIABLE_KEYS.values())
    assert set(message.variables) == {"1", "2", "3"}
    for value in message.variables.values():
        _assert_whatsapp_value_rules(value, 249)
        for forbidden in ("http", "://", "www.", "evil.example", "example.com", "github.com", "huggingface.co", "SECRET_REASON"):
            assert forbidden not in value
    assert message.variables["1"] == "2026-12-06"
    details = message.variables["2"]
    assert "Collection time: 2026-12-07T00:05:00+00:00" in details
    assert "Failed sources: Zhihu" in details
    assert "14 Juya stories omitted by cap" in details
    assert "saved entries remain in app" not in details
    headlines = message.variables["3"]
    order = ["#1 Juya: J one", "#4 GitHub: G one", "#6 Hugging Face: H one", "#2 Juya: J two", "#5 GitHub: G two", "#3 Juya: J three"]
    positions = [headlines.index(snippet) for snippet in order]
    assert positions == sorted(positions)


def test_whatsapp_distinguishes_scheduled_date_and_collection_time_unavailable() -> None:
    digest = _digest(
        [_entry(title="No collection")],
        generated_at=datetime(2026, 12, 7, 5, 0, tzinfo=UTC),
    )
    run = _run(
        scheduled_date=date(2026, 12, 6),
        scheduled_for=datetime(2026, 12, 6, 3, 45, tzinfo=UTC),
        collected_at=None,
    )

    variables = render_whatsapp(digest, run).variables

    assert variables["1"] == "2026-12-06"
    assert variables["2"].startswith("Collection time: Unavailable")
    joined = " ".join(variables.values())
    assert "2026-12-07T05:00:00+00:00" not in joined
    assert "2026-12-06T03:45:00+00:00" not in joined
    assert "2026-12-06" in variables["1"]


def test_whatsapp_bounds_headlines_with_whole_items_and_size_notice() -> None:
    entries = []
    for index in range(1, 21):
        is_juya = index <= 10
        entries.append(
            _entry(
                title=f"Story {index:02d} headline",
                source_kind=SourceKind.JUYA if is_juya else SourceKind.GITHUB,
                source_name="Juya" if is_juya else "GitHub",
                source_id=f"story-{index:02d}",
                source_url=f"https://example.com/story/{index:02d}",
            )
        )
    run = _run(juya_omitted_count=14)

    variables = render_whatsapp(_digest(entries), run, max_chars=150).variables

    for value in variables.values():
        _assert_whatsapp_value_rules(value, 150)
    headlines = variables["3"]
    for snippet in ("#1 Juya: Story 01 headline", "#11 GitHub: Story 11 headline", "#2 Juya: Story 02 headline", "#12 GitHub: Story 12 headline", "#3 Juya: Story 03 headline"):
        assert snippet in headlines
    assert "#13 GitHub" not in headlines
    assert "#4 Juya" not in headlines
    details = variables["2"]
    assert "15 saved entries remain in app" in details
    assert "14 Juya stories omitted by cap" in details


def test_whatsapp_no_headline_fits_fallback_and_size_notice() -> None:
    digest = _digest(
        [
            _entry(
                title="Very long " + "Word " * 80,
                source_kind=SourceKind.JUYA,
                source_name="Juya",
                source_url="https://example.com/long",
            )
        ]
    )

    variables = render_whatsapp(digest, _run()).variables

    assert variables["3"] == "No headlines fit"
    assert "1 saved entry remains in app" in variables["2"]
    for value in variables.values():
        _assert_whatsapp_value_rules(value, 249)


def test_whatsapp_custom_variable_keys_and_char_limit_are_applied() -> None:
    entry = _entry(title="Tiny item", source_kind=SourceKind.JUYA, source_name="Juya")
    run = _run(juya_omitted_count=3)

    mapping = {"scheduled_date": "3", "details": "1", "headlines": "2"}
    variables = render_whatsapp(_digest([entry]), run, variable_keys=mapping, max_chars=100).variables

    assert set(variables) == {"3", "1", "2"}
    assert variables["3"] == "2026-12-06"
    assert "Collection time: 2026-12-06T00:15:00+00:00" in variables["1"]
    assert "3 Juya stories omitted by cap" in variables["1"]
    assert "Tiny item" in variables["2"]
    for value in variables.values():
        _assert_whatsapp_value_rules(value, 100)

    tight = render_whatsapp(_digest([entry]), run, max_chars=20).variables
    assert set(tight) == {"1", "2", "3"}
    for value in tight.values():
        _assert_whatsapp_value_rules(value, 20)


def test_whatsapp_compact_round_robin_uses_next_item_when_first_is_oversized() -> None:
    entries = [
        _entry(
            title="Alpha one",
            source_kind=SourceKind.JUYA,
            source_name="Juya",
            source_id="a1",
        ),
        _entry(
            title="A2 " + "a" * 200,
            source_kind=SourceKind.JUYA,
            source_name="Juya",
            source_id="a2",
        ),
        _entry(
            title="B1 " + "z" * 300,
            source_kind=SourceKind.GITHUB,
            source_name="GitHub",
            source_id="b1",
        ),
        _entry(
            title="Beta two",
            source_kind=SourceKind.GITHUB,
            source_name="GitHub",
            source_id="b2",
        ),
    ]
    variables = render_whatsapp(
        _digest(entries), _run(), max_chars=100
    ).variables

    headlines = variables["3"]
    assert headlines == "#1 Juya: Alpha one; #4 GitHub: Beta two"
    assert "#2 " not in headlines
    assert "zzzz" not in headlines
    assert "2 saved entries remain in app" in variables["2"]
    _assert_whatsapp_value_rules(headlines, 100)


def test_whatsapp_sanitizes_tabs_newlines_nulls_and_whitespace() -> None:
    entry = _entry(
        title="Tab\there\nnew\x00 null    five   spaces",
        source_name="Src\r\nName",
        source_kind=SourceKind.JUYA,
        source_url="https://example.com/ok",
    )

    variables = render_whatsapp(_digest([entry]), _run()).variables

    for value in variables.values():
        _assert_whatsapp_value_rules(value, 249)
        assert "\x00" not in value
    headlines = variables["3"]
    assert "Tab here new null five spaces" in headlines
    assert "Src Name" in headlines


def test_whatsapp_strips_all_embedded_link_forms() -> None:
    entry = _entry(
        title=(
            "See https://evil.example/a and [x](https://evil.example/b) and "
            "www.evil.example and evil.example/c and a@evil.example "
            "mailto:b@evil.example and ftp://evil.example/d"
        ),
        source_name="https://evil.example/src",
        source_kind=SourceKind.JUYA,
        source_url="https://example.com/ok",
    )

    variables = render_whatsapp(_digest([entry]), _run()).variables

    joined = "\n".join(variables.values())
    for forbidden in (
        "http",
        "ftp",
        "www.",
        "evil.example",
        "example.com",
        "@evil",
        "mailto",
        "://",
    ):
        assert forbidden not in joined


def test_whatsapp_strips_urls_adjacent_to_chinese_text() -> None:
    entry = _entry(
        title="请看https://evil.example/x和www.evil.example/y以及evil.example/z",
        source_url="https://example.com/ok",
    )

    variables = render_whatsapp(_digest([entry]), _run()).variables

    assert "请看" in variables["3"]
    joined = "\n".join(variables.values())
    for forbidden in ("http", "www.", "evil.example", "example.com", "://"):
        assert forbidden not in joined


@pytest.mark.parametrize(
    ("title", "kept"),
    [
        ("Release s3://bucket/path now", ("Release", "now")),
        ("Dataset hf://datasets/foo here", ("Dataset", "here")),
        ("Run --config.json flag", ("Run", "flag")),
    ],
)
def test_whatsapp_strips_arbitrary_schemes_and_flag_like_domains(
    title: str, kept: tuple[str, ...]
) -> None:
    entry = _entry(
        title=title,
        source_name="Src",
        source_url="https://example.com/ok",
    )

    variables = render_whatsapp(_digest([entry]), _run()).variables

    joined = "\n".join(variables.values())
    for token in ("s3://", "hf://", "--config.json", "bucket", "datasets"):
        assert token not in joined
    for word in kept:
        assert word in variables["3"]


@pytest.mark.parametrize(
    "link",
    [
        "93.184.216.34/pay",
        "93.184.216.34:8080/pay",
        "evil.xn--p1ai/pay",
        "evil.рф/x",
        "пример.рф/x",
    ],
)
def test_whatsapp_strips_and_detects_ipv4_punycode_and_idn_links(link: str) -> None:
    from ai_news_agent.delivery.render import (
        _WHATSAPP_LINK_DETECT_RE,
        _strip_whatsapp_links,
    )

    assert _WHATSAPP_LINK_DETECT_RE.search(link)
    stripped = _strip_whatsapp_links(f"Go {link} now")
    assert link.split("/")[0] not in stripped
    assert "Go" in stripped and "now" in stripped

    entry = _entry(
        title=f"Go {link} now",
        source_name="Src",
        source_url="https://example.com/ok",
    )
    variables = render_whatsapp(_digest([entry]), _run()).variables
    joined = "\n".join(variables.values())
    assert link.split("/")[0] not in joined
    assert "Go" in variables["3"] and "now" in variables["3"]


def test_whatsapp_preserves_non_links_and_cjk_adjacent_text() -> None:
    from ai_news_agent.delivery.render import (
        _WHATSAPP_LINK_DETECT_RE,
        _strip_whatsapp_links,
    )

    assert not _WHATSAPP_LINK_DETECT_RE.search("v2.0.1")
    assert _strip_whatsapp_links("v2.0.1") == "v2.0.1"
    stripped = _strip_whatsapp_links("请看 evil.example/z 和 пример.рф/x 报道")
    assert "请看" in stripped
    assert "和" in stripped
    assert "报道" in stripped
    assert "evil.example" not in stripped
    assert "пример.рф" not in stripped


@pytest.mark.parametrize(
    "mapping",
    [
        {"scheduled_date": "1", "details": "2"},
        {"scheduled_date": "1", "details": "1", "headlines": "3"},
        {"scheduled_date": "", "details": "2", "headlines": "3"},
        {"scheduled_date": "date", "details": "2", "headlines": "3"},
    ],
)
def test_whatsapp_rejects_invalid_variable_key_mappings(mapping: dict[str, str]) -> None:
    with pytest.raises(ValueError) as excinfo:
        render_whatsapp(_digest([_entry(title="Secret title")]), _run(), variable_keys=mapping)
    assert "Secret title" not in str(excinfo.value)


@pytest.mark.parametrize("max_chars", [0, -1, True])
def test_whatsapp_rejects_invalid_char_limit(max_chars: int) -> None:
    with pytest.raises(ValueError) as excinfo:
        render_whatsapp(_digest([_entry(title="Secret title")]), _run(), max_chars=max_chars)
    assert "Secret title" not in str(excinfo.value)


# --- Pair 7: fixed deterministic sample messages ---


def test_sample_message_email_is_deterministic_and_uses_reserved_example_links() -> None:
    first = sample_message("email")
    second = sample_message("email")

    assert isinstance(first, EmailMessage)
    assert first == second
    assert first.subject == "AI News Digest - 2026-01-15"
    titles = [
        line.split(" ", 1)[1]
        for line in first.text.splitlines()
        if line.startswith("#")
        and len(line) > 3
        and line[1].isdigit()
        and line[2] == " "
    ]
    assert titles
    assert all(title.startswith("Sample headline about") for title in titles)
    assert "https://example.com/" in first.text
    assert "https://example.com/" in first.html
    assert "example.org" not in first.text
    assert "Scheduled date: 2026-01-15" in first.text
    assert "Collection time: 2026-01-15T08:05:00+00:00" in first.text


def test_sample_message_wecom_is_deterministic_and_within_limit() -> None:
    first = sample_message("wecom")
    second = sample_message("wecom")

    assert isinstance(first, WeComMessage)
    assert first == second
    assert len(first.markdown.encode("utf-8")) <= WECOM_MARKDOWN_MAX_BYTES
    assert "Scheduled date: 2026-01-15" in first.markdown
    assert "Collection time: 2026-01-15T08:05:00+00:00" in first.markdown
    assert "[Source](https://example.com/" in first.markdown
    assert "Sample headline about" in first.markdown


def test_sample_message_whatsapp_is_deterministic_link_free_and_numbered() -> None:
    first = sample_message("whatsapp")
    second = sample_message("whatsapp")

    assert isinstance(first, WhatsAppMessage)
    assert first == second
    assert set(first.variables) == {"1", "2", "3"}
    assert first.variables["1"] == "2026-01-15"
    assert "Collection time: 2026-01-15T08:05:00+00:00" in first.variables["2"]
    assert "Sample headline about" in first.variables["3"]
    for value in first.variables.values():
        _assert_whatsapp_value_rules(value, 249)
        assert "http" not in value
        assert "www." not in value
        assert "example.com" not in value


def test_sample_message_renders_same_fixed_sample_across_all_channels() -> None:
    email = sample_message("email")
    wecom = sample_message("wecom")
    whatsapp = sample_message("whatsapp")
    assert isinstance(email, EmailMessage)
    assert isinstance(wecom, WeComMessage)
    assert isinstance(whatsapp, WhatsAppMessage)

    titles = [
        line.split(" ", 1)[1]
        for line in email.text.splitlines()
        if line.startswith("#")
        and len(line) > 3
        and line[1].isdigit()
        and line[2] == " "
    ]
    assert len(titles) >= 2
    for title in titles:
        assert title in wecom.markdown
        assert title in whatsapp.variables["3"]
    assert "2026-01-15" in email.subject
    assert "2026-01-15" in wecom.markdown
    assert whatsapp.variables["1"] == "2026-01-15"
    # Sample output is deterministic across repeated calls.
    assert sample_message("email") == email
    assert sample_message("wecom") == wecom
    assert sample_message("whatsapp") == whatsapp


def test_sample_message_rejects_unknown_channel() -> None:
    with pytest.raises(ValueError) as excinfo:
        sample_message("sms")  # type: ignore[arg-type]
    assert "sms" not in str(excinfo.value)


def test_message_dataclasses_are_frozen_and_wecom_limit_constant() -> None:
    import dataclasses

    assert WECOM_MARKDOWN_MAX_BYTES == 4096
    email = EmailMessage(subject="s", text="t", html="h")
    wecom = WeComMessage(markdown="m")
    whatsapp = WhatsAppMessage(variables={"1": "x"})
    for message in (email, wecom, whatsapp):
        assert dataclasses.is_dataclass(message)
    with pytest.raises(dataclasses.FrozenInstanceError):
        email.subject = "changed"  # type: ignore[misc]
    with pytest.raises(dataclasses.FrozenInstanceError):
        wecom.markdown = "changed"  # type: ignore[misc]
    with pytest.raises(dataclasses.FrozenInstanceError):
        whatsapp.variables = {}  # type: ignore[misc]


@pytest.mark.parametrize(
    ("title", "must_exclude"),
    [
        ("Top 5https://example.com/x release notes", "https://"),
        ("Upgrade pkg@v1.rc1 today", "http"),
        ("Deploy owner/model@v1.beta2 weights", "http"),
    ],
)
def test_r2_whatsapp_strip_and_detect_boundaries_match(
    title: str, must_exclude: str
) -> None:
    entry = DigestEntry(
        title=title,
        source_kind=SourceKind.GITHUB,
        source_id="gh-1",
        source_name="GitHub",
        source_url="https://github.com/example/repo",
        summary="Summary text.",
        why_it_matters="Matters.",
        background_knowledge="Background.",
        follow_up_action="read",
    )
    digest = Digest(generated_at=datetime(2026, 12, 26, 8, 5, tzinfo=UTC), entries=[entry])
    run = ScheduledRun(
        scheduled_date=date(2026, 12, 26),
        status="generated",
        collected_at=datetime(2026, 12, 26, 8, 5, tzinfo=UTC),
    )

    msg = render_whatsapp(digest, run)

    for value in msg.variables.values():
        _assert_whatsapp_value_rules(value, 249)
        assert must_exclude not in value.lower()
    assert "Top 5" in msg.variables["3"] or "pkg@v1.rc1" in msg.variables["3"] or "owner/model@v1.beta2" in msg.variables["3"]
