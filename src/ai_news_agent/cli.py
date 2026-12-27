"""CLI smoke entry point for digest generation (Task T12).

Friendly shape::

    python -m ai_news_agent.cli digest --timeframe today --sources github,bilibili

Use ``--fake`` for deterministic offline runs (tests, CI).
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import time
from collections.abc import Sequence
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, TextIO
from zoneinfo import ZoneInfoNotFoundError

from ai_news_agent.digest_request_builder import (
    normalize_output_language_hint,
    normalize_output_style_hint,
)
from ai_news_agent.env import configure_bilibili_network_from_env, load_local_env
from ai_news_agent.graph.workflow import run_digest
from ai_news_agent.history import validate_history_search_query
from ai_news_agent.history_interface import HISTORY_NOT_FOUND, format_history_search_text
from ai_news_agent.history_search import search_digest_history, show_historical_item
from ai_news_agent.llm import build_chat_model
from ai_news_agent.logging_setup import configure_logging, get_logger
from ai_news_agent.request import DigestRequest, huggingface_fields_from_structured_sources, primary_source_from_names
from ai_news_agent.scheduling import (
    CheckOutcome,
    ScheduleStore,
    acquire_run_lock,
    next_due,
    run_scheduled_check,
)
from ai_news_agent.scheduling.preview import (
    DryRunResult,
    dry_run,
)
from ai_news_agent.sources import (
    DEFAULT_SOURCE_NAMES,
    FakeDigestModel,
    build_connectors,
    normalize_source_names,
    parse_sources_csv,
)
from ai_news_agent.storage import DigestStore

# Backward-compatible aliases for tests.
from ai_news_agent.sources import (
    FakeBilibiliConnector as _FakeBilibiliConnector,
    FakeDigestModel as _FakeDigestModel,
    FakeGitHubConnector as _FakeGitHubConnector,
)

logger = get_logger("cli")


def _split_csv(value: str | None) -> list[str]:
    if value is None or value.strip() == "":
        return []
    return [p.strip() for p in value.split(",") if p.strip()]


def _parse_cli_date(value: str | None) -> date | None:
    if value is None or value.strip() == "":
        return None
    return datetime.strptime(value.strip(), "%Y-%m-%d").date()


def build_history_search_query(ns: argparse.Namespace) -> Any:
    """Build a :class:`~ai_news_agent.history.HistorySearchQuery` from CLI flags."""
    sources = parse_sources_csv(getattr(ns, "sources", None))
    topics = _split_csv(getattr(ns, "topics", None))
    text = getattr(ns, "query", None)
    if isinstance(text, str):
        stripped = text.strip()
        text = stripped if stripped else None
    kwargs: dict[str, Any] = {
        "text": text,
        "sources": sources or None,
        "topics": topics or None,
        "since": _parse_cli_date(getattr(ns, "since", None)),
        "until": _parse_cli_date(getattr(ns, "until", None)),
        "limit": getattr(ns, "limit", 10),
    }
    return validate_history_search_query(**kwargs)


def build_digest_request(
    ns: argparse.Namespace,
    *,
    source_settings_service: Any | None = None,
) -> DigestRequest:
    """Build a :class:`~ai_news_agent.request.DigestRequest` from parsed CLI flags."""
    topics_csv = getattr(ns, "topics", None)
    if topics_csv is None:
        topics: list[str] | None = None
    else:
        parts = _split_csv(topics_csv)
        topics = parts

    kw: dict[str, Any] = {}
    if topics is not None:
        kw["topics"] = topics
    if getattr(ns, "timeframe", None) is not None:
        kw["timeframe"] = ns.timeframe
    if getattr(ns, "top_n", None) is not None:
        kw["top_n"] = ns.top_n
    if getattr(ns, "max_items", None) is not None:
        kw["items_per_source"] = ns.max_items
        kw["max_items_per_source"] = ns.max_items

    sources = parse_sources_csv(getattr(ns, "sources", "") or "")
    names: list[str] | None = None
    if sources:
        names = normalize_source_names(sources)
        kw["connector_names"] = names
        kw["primary_source"] = primary_source_from_names(names)

    output_style = normalize_output_style_hint(getattr(ns, "output_style", None))
    if output_style is not None:
        kw["output_style"] = output_style
    output_language = normalize_output_language_hint(getattr(ns, "output_language", None))
    if output_language is not None:
        kw["output_language"] = output_language

    kw.update(
        huggingface_fields_from_structured_sources(
            connector_names=names,
            topics=topics,
            topics_explicit=topics is not None,
        )
    )

    request = DigestRequest(**kw)
    if source_settings_service is not None:
        request = source_settings_service.apply(request)
    return request


def _resolve_db_path(ns: argparse.Namespace) -> Path:
    raw = getattr(ns, "db_path", None)
    if raw is not None:
        return Path(raw)
    return Path.cwd() / "digest.sqlite"


def _pick_connector_names(ns: argparse.Namespace) -> list[str]:
    """Default to both sources when unspecified."""
    sources = parse_sources_csv(getattr(ns, "sources", "") or "")
    if not sources:
        return list(DEFAULT_SOURCE_NAMES)
    return normalize_source_names(sources)


async def _aclose_connectors(connectors: Sequence[SourceConnector]) -> None:
    for c in connectors:
        closer = getattr(c, "aclose", None)
        if closer is not None:
            await closer()


async def _run_digest_async(
    req: DigestRequest,
    *,
    store: DigestStore,
    connectors: Sequence[SourceConnector],
    model: Any,
) -> Any:
    """Run digest and always close httpx-backed connectors when present."""
    try:
        return await run_digest(
            req,
            connectors=list(connectors),
            model=model,
            store=store,
        )
    finally:
        await _aclose_connectors(connectors)


class DigestSetupError(Exception):
    """Safe, user-facing setup failure for the digest command."""


def _resolve_digest_model(credentials: Any, *, fake: bool) -> Any:
    """Resolve the model for a digest run without leaking credential values."""
    if fake:
        return FakeDigestModel()
    llm = credentials.resolve_llm()
    if llm.status == "unreadable":
        raise DigestSetupError(
            "Saved credentials cannot be read; restore the matching "
            "<database>.key or set AI_NEWS_AGENT_SECRET_KEY."
        )
    if llm.status == "unset" or not llm.api_key:
        raise DigestSetupError(
            "Configure an LLM in Settings (API key) to generate digests."
        )
    try:
        return build_chat_model(
            api_key=llm.api_key,
            base_url=llm.base_url,
            model=llm.model,
        )
    except ValueError as e:
        raise DigestSetupError(str(e)) from e


def _compose_connectors_and_model(
    db_path: Path,
    *,
    fake: bool,
    names: Sequence[str],
) -> tuple[Any, list[SourceConnector], Any]:
    """Build credentials, connectors, and model shared by digest commands."""
    from ai_news_agent.credentials import CredentialsProvider, key_file_path_for

    credentials = CredentialsProvider(
        db_path, key_file=None if fake else key_file_path_for(db_path)
    )
    connectors = build_connectors(
        fake=fake,
        names=names,
        credentials=None if fake else credentials,
    )
    model = _resolve_digest_model(credentials, fake=fake)
    return credentials, connectors, model


def compose_scheduled_runtime(
    db_path: Path, request: DigestRequest
) -> tuple[list[SourceConnector], Any]:
    """Worker-side composition for scheduled generation (no secrets cross spawn)."""
    from ai_news_agent.credentials import CredentialsProvider, key_file_path_for
    from ai_news_agent.scheduling.runner import ScheduledLlmUnavailable

    credentials = CredentialsProvider(
        Path(db_path), key_file=key_file_path_for(Path(db_path))
    )
    llm = credentials.resolve_llm()
    if llm.status == "unreadable":
        raise ScheduledLlmUnavailable("llm_unreadable")
    if llm.status == "unset" or not llm.api_key or not llm.api_key.strip():
        raise ScheduledLlmUnavailable("llm_unset")
    names = list(request.connector_names or [])
    connectors = build_connectors(
        fake=False,
        names=names,
        credentials=credentials,
    )
    model = build_chat_model(
        api_key=llm.api_key,
        base_url=llm.base_url,
        model=llm.model,
    )
    return connectors, model


def compose_scheduled_delivery(db_path: Path) -> Any:
    """Build the default scheduled delivery runtime (injectable in tests)."""
    from ai_news_agent.scheduling.runner import default_delivery_runtime

    return default_delivery_runtime(Path(db_path))


def _add_digest_parser(sub: Any) -> argparse.ArgumentParser:
    p = sub.add_parser("digest", help="Generate an AI news digest")
    p.add_argument(
        "--timeframe",
        default=None,
        help="Optional timeframe string passed to connectors (e.g. today, last_7_days)",
    )
    p.add_argument(
        "--topics",
        default=None,
        help="Comma-separated topics; omit for built-in defaults",
    )
    p.add_argument(
        "--sources",
        default="juya",
        help="Comma-separated connector names (juya, huggingface, github, zhihu, bilibili). Default: juya",
    )
    p.add_argument("--top-n", type=int, default=None, help="Override top_n (default: 5)")
    p.add_argument(
        "--max-items",
        type=int,
        default=None,
        help="Override max items per source (default: 20)",
    )
    p.add_argument(
        "--db-path",
        type=Path,
        default=None,
        help="SQLite path for DigestStore (default: ./digest.sqlite in cwd)",
    )
    p.add_argument(
        "--fake",
        action="store_true",
        help="Offline deterministic run (no network, no OpenAI key)",
    )
    p.add_argument(
        "--output-style",
        default=None,
        help="Digest output style (editorial/newsletter or default bulletin)",
    )
    p.add_argument(
        "--output-language",
        default=None,
        help="BCP-47 output language hint (e.g. zh-CN)",
    )
    return p


def _add_history_search_parser(sub: Any) -> argparse.ArgumentParser:
    p = sub.add_parser("history-search", help="Search saved digest entries")
    p.add_argument("--query", default=None, help="Text query")
    p.add_argument(
        "--sources",
        default=None,
        help="Comma-separated source names (juya, huggingface, github, zhihu, bilibili)",
    )
    p.add_argument("--topics", default=None, help="Comma-separated digest topics")
    p.add_argument("--since", default=None, help="Inclusive start date (YYYY-MM-DD, UTC)")
    p.add_argument("--until", default=None, help="Inclusive end date (YYYY-MM-DD, UTC)")
    p.add_argument("--limit", type=int, default=10, help="Maximum matches (default: 10)")
    p.add_argument(
        "--db-path",
        type=Path,
        default=None,
        help="SQLite path for DigestStore (default: ./digest.sqlite in cwd)",
    )
    return p


def _add_history_show_parser(sub: Any) -> argparse.ArgumentParser:
    p = sub.add_parser("history-show", help="Show one saved digest entry by dN:rN token")
    p.add_argument("token", help="Historical item reference (d<digest_id>:r<rank>)")
    p.add_argument(
        "--db-path",
        type=Path,
        default=None,
        help="SQLite path for DigestStore (default: ./digest.sqlite in cwd)",
    )
    return p


def _add_demo_db_parser(sub: Any) -> argparse.ArgumentParser:
    p = sub.add_parser(
        "demo-db",
        help="Write the prototype demo SQLite database",
    )
    p.add_argument(
        "--db-path",
        type=Path,
        default=Path(".demo") / "prototype.sqlite",
        help="SQLite path to create (default: .demo/prototype.sqlite)",
    )
    p.add_argument(
        "--force",
        action="store_true",
        help="Replace the database if it already exists",
    )
    return p


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _write_scheduled_result(
    stdout: TextIO, result: DryRunResult, *, dry_run_mode: bool
) -> None:
    if result.reason == "no_schedule":
        stdout.write("Not due: no schedule exists; no work\n")
    elif result.reason == "disabled":
        stdout.write("Not due: schedule disabled; no work\n")
    elif result.reason == "not_due":
        if result.next_due_at is not None:
            next_at = result.next_due_at.astimezone(UTC).isoformat()
            stdout.write(f"Not due: no eligible run now; next due {next_at}\n")
        else:
            stdout.write("Not due: no eligible run now; no work\n")
    elif result.reason == "due":
        if dry_run_mode:
            stdout.write(
                "Due: scheduled time reached; would run the scheduled check\n"
            )
        else:
            stdout.write("Due: scheduled time reached\n")
    else:
        raise ValueError("unknown scheduled result reason")


_CONFIG_ERRORS = (ValueError, ZoneInfoNotFoundError)


def _run_scheduled_run_command(ns: argparse.Namespace, *, stdout: TextIO) -> int:
    db_path: Path = ns.db_path
    if ns.dry_run:
        try:
            result = dry_run(db_path, now=_utc_now())
        except _CONFIG_ERRORS:
            print(
                "scheduled-run failed: invalid schedule configuration",
                file=sys.stderr,
            )
            return 2
        except Exception:  # noqa: BLE001 - CLI top-level error surface
            logger.error("cli scheduled-run dry run failed")
            print(
                "scheduled-run failed: could not read the database",
                file=sys.stderr,
            )
            return 1
        _write_scheduled_result(stdout, result, dry_run_mode=True)
        return 0
    invocation_started = time.monotonic()
    try:
        with acquire_run_lock(db_path) as acquired:
            if not acquired:
                stdout.write("Skipped: another scheduled check is running\n")
                return 0
            return _run_locked_scheduled_check(
                db_path, stdout=stdout, invocation_started=invocation_started
            )
    except Exception:  # noqa: BLE001 - CLI top-level error surface
        logger.error("cli scheduled-run lock failed")
        print(
            "scheduled-run failed: could not update or read the database",
            file=sys.stderr,
        )
        return 1


_FAILED_CHECK_MESSAGES: dict[str, str] = {
    "llm_unset": "scheduled-run failed: LLM is not configured (llm_unset)",
    "llm_unreadable": (
        "scheduled-run failed: saved LLM credentials cannot be read "
        "(llm_unreadable)"
    ),
    "timeout": "scheduled-run failed: generation timed out (timeout)",
    "worker_crashed": (
        "scheduled-run failed: generation stopped unexpectedly (worker_crashed)"
    ),
    "source_failed": (
        "scheduled-run failed: a source failure left no digest entries "
        "(source_failed)"
    ),
    "summarize_failed": (
        "scheduled-run failed: summarization failed (summarize_failed)"
    ),
    "persist_failed": (
        "scheduled-run failed: could not save the digest (persist_failed)"
    ),
    "store_failed": (
        "scheduled-run failed: could not record the generation outcome (store_failed)"
    ),
}


def _write_generation_outcome(
    db_path: Path, *, now: datetime, outcome: CheckOutcome, stdout: TextIO
) -> int:
    if outcome.status == "not_due":
        if outcome.reason == "no_schedule":
            stdout.write("Not due: no schedule exists; no work\n")
        elif outcome.reason == "disabled":
            stdout.write("Not due: schedule disabled; no work\n")
        elif outcome.reason == "attempts_exhausted":
            day = (
                outcome.scheduled_date.isoformat()
                if outcome.scheduled_date
                else "today"
            )
            stdout.write(
                f"Not due: generation attempts exhausted for {day}; no work\n"
            )
        else:
            next_at: datetime | None = None
            try:
                schedule_store = ScheduleStore(db_path)
                schedule = schedule_store.get_schedule()
                if schedule is not None:
                    next_at = next_due(schedule, schedule_store.list_runs(), now)
            except Exception:  # noqa: BLE001 - display-only fallback
                next_at = None
            if next_at is not None:
                stdout.write(
                    "Not due: no eligible run now; next due "
                    f"{next_at.astimezone(UTC).isoformat()}\n"
                )
            else:
                stdout.write("Not due: no eligible run now; no work\n")
        return 0
    if outcome.status == "quiet":
        day = outcome.scheduled_date.isoformat() if outcome.scheduled_date else "today"
        stdout.write(f"Quiet: no eligible items for {day}\n")
        return 0
    if outcome.status == "generated":
        day = outcome.scheduled_date.isoformat() if outcome.scheduled_date else "today"
        stdout.write(f"Generated: scheduled digest saved for {day}\n")
        return 0
    reason = outcome.reason or "generation_failed"
    if reason == "config_invalid":
        print("scheduled-run failed: invalid configuration", file=sys.stderr)
        return 2
    message = _FAILED_CHECK_MESSAGES.get(
        reason, f"scheduled-run failed: generation failed ({reason})"
    )
    print(message, file=sys.stderr)
    return 1


_INFORMATIVE_DELIVERY_SKIPS = frozenset(
    {
        "not_ready",
        "unreadable",
        "unconfirmed",
        "destination_changed",
        "channel_unavailable",
        "renderer_unavailable",
    }
)


def _write_deliveries(outcome: CheckOutcome, stdout: TextIO) -> None:
    for delivery in getattr(outcome, "deliveries", ()):
        status = delivery.status
        if status == "skipped":
            if delivery.reason in _INFORMATIVE_DELIVERY_SKIPS:
                stdout.write(
                    f"Delivery {delivery.channel}: skipped ({delivery.reason})\n"
                )
            continue
        channel = delivery.channel
        if status == "accepted":
            stdout.write(f"Delivery {channel}: accepted by provider\n")
        elif status == "retryable":
            next_at = delivery.next_attempt_at
            if next_at is not None:
                stdout.write(
                    f"Delivery {channel}: temporary failure; next attempt "
                    f"{next_at.astimezone(UTC).isoformat()}\n"
                )
            else:
                stdout.write(f"Delivery {channel}: temporary failure\n")
        elif status == "failed":
            suffix = f" ({delivery.reason})" if delivery.reason else ""
            stdout.write(f"Delivery {channel}: failed{suffix}\n")
        elif status == "unknown":
            stdout.write(f"Delivery {channel}: unknown outcome\n")
        elif status == "cancelled":
            stdout.write(f"Delivery {channel}: cancelled (destination changed)\n")
        else:
            stdout.write(f"Delivery {channel}: {status}\n")


def _delivery_failed(outcome: CheckOutcome) -> bool:
    if getattr(outcome, "delivery_error", None):
        return True
    for delivery in getattr(outcome, "deliveries", ()):
        if delivery.status in ("failed", "unknown"):
            return True
        if delivery.status == "skipped" and delivery.reason == "deadline":
            return True
    return False


def _write_check_outcome(
    db_path: Path, *, now: datetime, outcome: CheckOutcome, stdout: TextIO
) -> int:
    code = _write_generation_outcome(
        db_path, now=now, outcome=outcome, stdout=stdout
    )
    _write_deliveries(outcome, stdout)
    delivery_error = getattr(outcome, "delivery_error", None)
    if delivery_error:
        print(
            f"scheduled-run failed: delivery {delivery_error}", file=sys.stderr
        )
    if code != 0:
        return code
    if _delivery_failed(outcome):
        return 1
    return 0


def _run_locked_scheduled_check(
    db_path: Path, *, stdout: TextIO, invocation_started: float
) -> int:
    try:
        DigestStore(db_path).init_schema()
        now = _utc_now()
        store = ScheduleStore(db_path)
        store.mark_checked(now)
        outcome = _evaluate_scheduled_check(
            db_path, now=now, invocation_started=invocation_started
        )
        return _write_check_outcome(
            db_path, now=_utc_now(), outcome=outcome, stdout=stdout
        )
    except _CONFIG_ERRORS:
        print(
            "scheduled-run failed: invalid schedule configuration",
            file=sys.stderr,
        )
        return 2
    except Exception:  # noqa: BLE001 - CLI top-level error surface
        logger.error("cli scheduled-run failed")
        print(
            "scheduled-run failed: could not update or read the database",
            file=sys.stderr,
        )
        return 1


def _evaluate_scheduled_check(
    db_path: Path, *, now: datetime, invocation_started: float
) -> CheckOutcome:
    """Single in-lock seam: generate the due date's digest."""
    return run_scheduled_check(
        db_path,
        now=now,
        invocation_started=invocation_started,
        composition=compose_scheduled_runtime,
        now_fn=_utc_now,
        delivery_factory=compose_scheduled_delivery,
    )


def _run_demo_db_command(ns: argparse.Namespace, *, stdout: TextIO) -> int:
    from ai_news_agent.dev.prototype_demo import write_prototype_demo

    try:
        write_prototype_demo(ns.db_path, force=ns.force)
    except FileExistsError:
        print(
            f"demo database already exists: {ns.db_path} (pass --force to replace)",
            file=sys.stderr,
        )
        return 2
    stdout.write(f"wrote {ns.db_path}\n")
    return 0


def _add_service_parser(sub: Any) -> argparse.ArgumentParser:
    from ai_news_agent.app.digest_service import main as service_main

    p = sub.add_parser(
        "service",
        help="Run the persistent local digest HTTP service",
    )
    p.add_argument("--host", default="127.0.0.1", help="Bind host")
    p.add_argument("--port", type=int, default=8765, help="Bind port")
    p.add_argument(
        "--db-path",
        type=Path,
        default=Path.cwd() / "digest.sqlite",
        help="SQLite path for DigestStore",
    )
    p.add_argument(
        "--fake",
        action="store_true",
        help="Offline deterministic mode",
    )
    p.add_argument(
        "--remote",
        action="store_true",
        help="Remote mode: require AI_NEWS_AGENT_ACCESS_TOKEN",
    )
    p.set_defaults(_handler=service_main)
    return p


def _parse_scheduled_db_path(value: str) -> Path:
    raw = Path(value)
    if not raw.is_absolute():
        raise argparse.ArgumentTypeError("must be absolute")
    try:
        resolved = raw.resolve(strict=True)
    except (OSError, RuntimeError, ValueError) as exc:
        raise argparse.ArgumentTypeError(
            "must point to an existing database file"
        ) from exc
    if not resolved.is_file():
        raise argparse.ArgumentTypeError(
            "must point to an existing database file"
        )
    return resolved


def _add_scheduled_run_parser(sub: Any) -> argparse.ArgumentParser:
    p = sub.add_parser(
        "scheduled-run",
        help="Run one scheduled digest check",
        allow_abbrev=False,
    )
    p.add_argument(
        "--db-path",
        type=_parse_scheduled_db_path,
        required=True,
        help="Absolute path to the existing SQLite database",
    )
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="Report whether a scheduled check is due without changing anything",
    )
    return p


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="ai-news-agent")
    sub = parser.add_subparsers(dest="command", required=True)
    _add_digest_parser(sub)
    _add_history_search_parser(sub)
    _add_history_show_parser(sub)
    _add_demo_db_parser(sub)
    _add_scheduled_run_parser(sub)
    _add_service_parser(sub)
    return parser


def _run_digest_command(ns: argparse.Namespace, *, stdout: TextIO) -> int:
    try:
        db_path = _resolve_db_path(ns)
        store = DigestStore(db_path)
        store.init_schema()
        from ai_news_agent.source_settings import SourceSettingsService

        settings = SourceSettingsService(db_path)
        req = build_digest_request(ns, source_settings_service=settings)
    except ValueError as e:
        print(str(e), file=sys.stderr)
        return 2

    try:
        names = _pick_connector_names(ns)
    except ValueError as e:
        print(str(e), file=sys.stderr)
        return 2

    try:
        credentials, connectors, model = _compose_connectors_and_model(
            db_path,
            fake=ns.fake,
            names=names,
        )
    except DigestSetupError as e:
        print(str(e), file=sys.stderr)
        return 2

    async def _go():
        return await _run_digest_async(req, store=store, connectors=connectors, model=model)

    logger.info(
        "cli digest start fake=%s sources=%s db_path=%s",
        ns.fake,
        names,
        db_path,
    )
    try:
        result = asyncio.run(_go())
    except Exception as exc:  # noqa: BLE001 - CLI top-level error surface
        logger.exception("cli digest failed")
        print(f"digest failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1

    logger.info(
        "cli digest done run_id=%s warnings=%d errors=%d",
        result.run_id,
        len(result.warnings),
        len(result.errors),
    )

    if not ns.fake:
        from ai_news_agent.credential_health import (
            CredentialHealthStore,
            record_connector_health_from_digest,
        )

        health_store = CredentialHealthStore(db_path)
        record_connector_health_from_digest(
            store=health_store,
            provider=credentials,
            warnings=list(result.warnings),
            connector_names=set(names),
        )

    text = result.text
    if not text.endswith("\n"):
        text += "\n"
    stdout.write(text)
    return 0


def _run_history_search_command(ns: argparse.Namespace, *, stdout: TextIO) -> int:
    try:
        query = build_history_search_query(ns)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2

    db_path = _resolve_db_path(ns)
    store = DigestStore(db_path)
    try:
        store.init_schema()
        result = search_digest_history(store, query)
    except Exception as exc:  # noqa: BLE001 - CLI top-level error surface
        logger.exception("cli history-search failed")
        print(f"history-search failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1

    text = format_history_search_text(result)
    if text and not text.endswith("\n"):
        text += "\n"
    stdout.write(text)
    return 0


def _run_history_show_command(ns: argparse.Namespace, *, stdout: TextIO) -> int:
    db_path = _resolve_db_path(ns)
    store = DigestStore(db_path)
    try:
        store.init_schema()
        text = show_historical_item(store, ns.token)
    except Exception as exc:  # noqa: BLE001 - CLI top-level error surface
        logger.exception("cli history-show failed")
        print(f"history-show failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1

    if text is None:
        print(HISTORY_NOT_FOUND, file=sys.stderr)
        return 2

    if not text.endswith("\n"):
        text += "\n"
    stdout.write(text)
    return 0


def _namespace_to_argv(ns: argparse.Namespace) -> list[str]:
    argv: list[str] = []
    for key, value in sorted(vars(ns).items()):
        if key in ("command", "_handler"):
            continue
        flag = "--" + key.replace("_", "-")
        if value is None:
            continue
        if isinstance(value, bool):
            if value:
                argv.append(flag)
            continue
        argv.extend([flag, str(value)])
    return argv


def main(argv: list[str] | None = None, *, stdout: TextIO | None = None) -> int:
    """CLI entry. Returns process exit code."""
    load_local_env()
    configure_bilibili_network_from_env()
    configure_logging()
    out = stdout or sys.stdout
    args = argv if argv is not None else sys.argv[1:]
    parser = build_arg_parser()
    try:
        ns = parser.parse_args(args)
    except SystemExit as e:
        code = e.code
        return int(code) if isinstance(code, int) else 2

    if ns.command == "digest":
        return _run_digest_command(ns, stdout=out)

    if ns.command == "history-search":
        return _run_history_search_command(ns, stdout=out)

    if ns.command == "history-show":
        return _run_history_show_command(ns, stdout=out)

    if ns.command == "demo-db":
        return _run_demo_db_command(ns, stdout=out)

    if ns.command == "scheduled-run":
        return _run_scheduled_run_command(ns, stdout=out)

    handler = getattr(ns, "_handler", None)
    if handler is None:
        print(f"Unsupported command: {ns.command}", file=sys.stderr)
        return 2

    service_argv = _namespace_to_argv(ns)
    return int(handler(service_argv))


if __name__ == "__main__":
    raise SystemExit(main())
