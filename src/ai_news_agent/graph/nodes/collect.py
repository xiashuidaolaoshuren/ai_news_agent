"""Collection node factory for digest workflow (T10b)."""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Callable, Sequence
from typing import Literal

from ai_news_agent.connectors.base import ConnectorRequest, ConnectorResult, SourceConnector
from ai_news_agent.graph.state import DigestGraphState, WorkflowError
from ai_news_agent.models import ConnectorWarning, SourceKind
from ai_news_agent.sources import resolve_connector_names
from ai_news_agent.progress import emit_progress

logger = logging.getLogger(__name__)

_SCHEDULED_ALLOWED_WARNING_CODES: frozenset[str] = frozenset(
    {
        "anti_bot_blocked",
        "auth_missing",
        "auth_rejected",
        "auth_required_missing",
        "auth_required_rejected",
        "connector_warning",
        "cookies_not_loaded",
        "credential_unreadable",
        "degraded",
        "enrichment_degraded",
        "enrichment_partial",
        "incomplete_results",
        "invalid_manual_url",
        "invalid_search_response",
        "juya_feed_window_limited",
        "juya_issue_date_unavailable",
        "juya_markdown_unavailable",
        "juya_no_recent_issues",
        "juya_no_topic_matches",
        "juya_rss_unavailable",
        "juya_stories_unavailable",
        "keyword_search_failed",
        "keyword_search_fallback",
        "metadata_limited",
        "missing_trend_evidence",
        "model_card_unavailable",
        "no_input",
        "no_topic_matches",
        "owner_repos_failed",
        "proxy_connection_failed",
        "quota_exhausted",
        "rate_limited",
        "repo_fetch_failed",
        "request_failed",
        "search_failed",
        "skipped_malformed_model",
        "skipped_malformed_repo",
        "skipped_malformed_video",
        "space_search_failed",
        "subtitle_fetch_failed",
        "subtitle_unavailable",
        "timeout",
        "unresolved_channel",
        "unsupported_timeframe",
        "user_search_failed",
        "view_fetch_failed",
        "window_widened",
    }
)


def _source_kind_for_name(name: str) -> SourceKind | None:
    try:
        return SourceKind(name)
    except ValueError:
        return None


def _sanitize_scheduled_warning(
    warning: ConnectorWarning,
    *,
    selected_name: str,
    selected_names: set[str],
) -> ConnectorWarning:
    connector = warning.connector if warning.connector in selected_names else selected_name
    code = (
        warning.code
        if warning.code in _SCHEDULED_ALLOWED_WARNING_CODES
        else "connector_warning"
    )
    if code == "connector_warning":
        message = f"{connector} reported a warning"
    else:
        message = f"{connector} reported {code}"
    return ConnectorWarning(
        connector=connector,
        code=code,
        message=message,
        detail=None,
    )


def _format_connector_call_start(name: str) -> str:
    return f"Calling {name}…"


def _format_connector_call_done(name: str, item_count: int) -> str:
    suffix = "result" if item_count == 1 else "results"
    return f"Done {name}: Found {item_count} {name} {suffix}."


def _format_connector_call_failed(name: str) -> str:
    return f"Tool failed {name}: collection failed."


_CALLING_RE = re.compile(r"^Calling (.+)…$")
_DONE_RE = re.compile(r"^Done (.+): Found (\d+) \1 (?:result|results)\.$")
_FAILED_RE = re.compile(r"^Tool failed (.+): collection failed\.$")


def parse_connector_progress(
    line: str,
) -> tuple[str, Literal["running", "done", "failed"], int | None] | None:
    """Parse a collect-node progress line into structured connector fields."""
    match = _CALLING_RE.match(line)
    if match is not None:
        return match.group(1), "running", None
    match = _DONE_RE.match(line)
    if match is not None:
        return match.group(1), "done", int(match.group(2))
    match = _FAILED_RE.match(line)
    if match is not None:
        return match.group(1), "failed", None
    return None


def make_collect_sources_node(
    connectors: Sequence[SourceConnector],
    *,
    on_progress: Callable[[str], None] | None = None,
):
    def _report(line: str) -> None:
        if on_progress is not None:
            on_progress(line)
        emit_progress(line)

    async def _collect_connector(
        connector: SourceConnector,
        request: ConnectorRequest,
        *,
        scheduled: bool,
    ) -> tuple[SourceConnector, ConnectorResult | None, Exception | None]:
        name = connector.name()
        try:
            result = await connector.collect(request)
            if isinstance(result, ConnectorResult):
                _report(_format_connector_call_done(name, len(result.items)))
                return connector, result, None
            if isinstance(result, Exception):
                if scheduled:
                    logger.warning("%s collect failed", name)
                else:
                    logger.exception("%s collect returned exception", name)
                _report(_format_connector_call_failed(name))
                return connector, None, result
            raise TypeError(f"{name} collect returned unexpected type")
        except Exception as exc:
            if scheduled:
                logger.warning("%s collect failed", name)
            else:
                logger.exception("%s collect failed", name)
            _report(_format_connector_call_failed(name))
            return connector, None, exc

    async def collect_sources_node(state: DigestGraphState) -> dict[str, object]:
        request = state.get("connector_request")
        if request is None:
            return {
                "errors": [
                    WorkflowError(
                        stage="collect", message="missing ConnectorRequest in state"
                    )
                ]
            }

        scheduled = state.get("scheduled_date") is not None
        digest_request = state.get("request")
        if digest_request is not None:
            allowed_names = resolve_connector_names(digest_request.connector_names)
        else:
            allowed_names = resolve_connector_names(None)
        allowed = set(allowed_names)
        selected = [c for c in connectors if c.name() in allowed]
        if not selected:
            return {
                "errors": [
                    WorkflowError(
                        stage="collect",
                        message="no matching connectors",
                        detail=", ".join(allowed_names),
                    )
                ]
            }

        _report("Collecting from sources…")

        for connector in selected:
            _report(_format_connector_call_start(connector.name()))

        results = await asyncio.gather(
            *[
                _collect_connector(connector, request, scheduled=scheduled)
                for connector in selected
            ]
        )
        selected_names = {connector.name() for connector in selected}
        items = []
        warnings = []
        errors = []
        for connector, result, error in results:
            if result is not None:
                items.extend(result.items)
                if scheduled:
                    warnings.extend(
                        _sanitize_scheduled_warning(
                            warning,
                            selected_name=connector.name(),
                            selected_names=selected_names,
                        )
                        for warning in result.warnings
                    )
                else:
                    warnings.extend(result.warnings)
                continue
            if error is not None:
                connector_kind = _source_kind_for_name(connector.name())
                if scheduled:
                    errors.append(
                        WorkflowError(
                            stage="collect",
                            message=f"{connector.name()} collection failed",
                            detail=None,
                            connector=connector_kind,
                        )
                    )
                    warnings.append(
                        ConnectorWarning(
                            connector=connector.name(),
                            code="request_failed",
                            message=f"{connector.name()} collection failed",
                        )
                    )
                else:
                    errors.append(
                        WorkflowError(
                            stage="collect",
                            message=f"{connector.name()} raised {type(error).__name__}",
                            detail=str(error),
                            connector=connector_kind,
                        )
                    )
        out: dict[str, object] = {}
        if items:
            out["collected_items"] = items
        if warnings:
            out["warnings"] = warnings
        if errors:
            out["errors"] = errors
        return out

    return collect_sources_node
