"""Scheduled digest generation and supervision (T4)."""

from __future__ import annotations

import asyncio
import logging
import multiprocessing
import os
import sqlite3
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo

from ai_news_agent.collection_outcomes import SOURCE_FAILURE_CODES
from ai_news_agent.credentials import CredentialsProvider, key_file_path_for
from ai_news_agent.graph.workflow import run_digest
from ai_news_agent.models import ConnectorWarning, SourceKind
from ai_news_agent.ranking import JUYA_ALL_CAP_SELECTION_REASON
from ai_news_agent.request import DigestRequest
from ai_news_agent.scheduling.models import DigestSchedule, ScheduledRun
from ai_news_agent.scheduling.request import build_scheduled_request
from ai_news_agent.scheduling.store import ScheduleStore
from ai_news_agent.scheduling.timing import (
    can_start,
    due_target,
    effective_due_instant,
    missed_run_rows,
)
from ai_news_agent.source_settings import SourceSettingsService
from ai_news_agent.storage import DigestStore

logger = logging.getLogger(__name__)

DEFAULT_SCHEDULED_TIMEOUT_SECONDS = 1800.0
DEFAULT_SCHEDULED_ATTEMPTS = 2
_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS = 9
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000

if os.name == "nt":
    import ctypes
    from ctypes import wintypes

    _ULONG_PTR = ctypes.c_size_t
    _LARGE_INTEGER = ctypes.c_longlong

    class _IO_COUNTERS(ctypes.Structure):
        _fields_ = [
            ("ReadOperationCount", ctypes.c_ulonglong),
            ("WriteOperationCount", ctypes.c_ulonglong),
            ("OtherOperationCount", ctypes.c_ulonglong),
            ("ReadTransferCount", ctypes.c_ulonglong),
            ("WriteTransferCount", ctypes.c_ulonglong),
            ("OtherTransferCount", ctypes.c_ulonglong),
        ]

    class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", _LARGE_INTEGER),
            ("PerJobUserTimeLimit", _LARGE_INTEGER),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", _ULONG_PTR),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
            ("IoInfo", _IO_COUNTERS),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    _KERNEL32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _KERNEL32.CreateJobObjectW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p]
    _KERNEL32.CreateJobObjectW.restype = ctypes.c_void_p
    _KERNEL32.SetInformationJobObject.argtypes = [
        ctypes.c_void_p,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
    ]
    _KERNEL32.SetInformationJobObject.restype = wintypes.BOOL
    _KERNEL32.AssignProcessToJobObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    _KERNEL32.AssignProcessToJobObject.restype = wintypes.BOOL
    _KERNEL32.CloseHandle.argtypes = [ctypes.c_void_p]
    _KERNEL32.CloseHandle.restype = wintypes.BOOL


def _create_kill_on_close_job() -> int | None:
    if os.name != "nt":
        return None
    handle = _KERNEL32.CreateJobObjectW(None, None)
    if not handle:
        return None
    info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
    info.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    ok = _KERNEL32.SetInformationJobObject(
        handle,
        _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS,
        ctypes.byref(info),
        ctypes.sizeof(info),
    )
    if not ok:
        _KERNEL32.CloseHandle(handle)
        return None
    return int(handle)


def _assign_process_to_job(job: int, process: Any) -> bool:
    if os.name != "nt":
        return True
    return bool(
        _KERNEL32.AssignProcessToJobObject(
            ctypes.c_void_p(job), ctypes.c_void_p(int(process.sentinel))
        )
    )


def _close_job(job: int | None) -> None:
    if os.name == "nt" and job is not None:
        _KERNEL32.CloseHandle(ctypes.c_void_p(job))

CheckStatus = Literal["not_due", "quiet", "generated", "failed"]
_SAFE_ERROR_STAGES = frozenset(
    {"parse", "collect", "rank", "summarize", "store", "render"}
)
SCHEDULED_SOURCE_FAILURE_CODES: frozenset[str] = SOURCE_FAILURE_CODES | frozenset(
    {
        "credential_unreadable",
        "auth_rejected",
        "quota_exhausted",
        # Whole-query/target fetch failures emitted by connectors that abort
        # that branch without producing items (e.g. a single-topic Bilibili
        # keyword search returning only keyword_search_failed).
        "keyword_search_failed",
        "space_search_failed",
        "user_search_failed",
        "view_fetch_failed",
        "repo_fetch_failed",
        "owner_repos_failed",
    }
)
_JUYA_STORY_UNAVAILABLE_CODES: frozenset[str] = frozenset(
    {"juya_stories_unavailable", "juya_markdown_unavailable"}
)


def _failed_sources_from_warnings(
    warnings: Sequence[ConnectorWarning],
    news_items: Sequence[Any],
) -> tuple[SourceKind, ...]:
    has_juya_items = any(
        getattr(item, "source", None) is SourceKind.JUYA for item in news_items
    )
    found: set[SourceKind] = set()
    for warning in warnings:
        try:
            kind = SourceKind(warning.connector)
        except ValueError:
            continue
        if warning.code in SCHEDULED_SOURCE_FAILURE_CODES:
            found.add(kind)
        elif (
            kind is SourceKind.JUYA
            and warning.code in _JUYA_STORY_UNAVAILABLE_CODES
            and not has_juya_items
        ):
            found.add(kind)
    return tuple(sorted(found, key=lambda kind: kind.value))


def _juya_omitted_count(ranked_items: Sequence[Any]) -> int:
    return sum(
        1
        for ranked in ranked_items
        if getattr(ranked, "selection_reason", None)
        == JUYA_ALL_CAP_SELECTION_REASON
    )


@dataclass(frozen=True)
class CheckOutcome:
    """Result of one scheduled check invocation."""

    status: CheckStatus
    reason: str | None = None
    scheduled_date: date | None = None
    run_id: int | None = None
    deliveries: tuple[Any, ...] = ()
    delivery_error: str | None = None


@dataclass(frozen=True)
class DeliveryRuntime:
    """Composition of channels, renderers, clock, and health observer for one check."""

    registry: Any
    renderers: Mapping[str, Any] | None = None
    health_observer: Any | None = None
    now_fn: Callable[[], datetime] | None = None
    monotonic_fn: Callable[[], float] | None = None


_CHANNEL_HEALTH_SOURCES: dict[str, str] = {
    "email": "smtp",
    "wecom": "wecom",
    "whatsapp": "twilio",
}


def _default_renderers() -> dict[str, Any]:
    from ai_news_agent.delivery.render import (
        render_email,
        render_wecom,
        render_whatsapp,
    )

    return {
        "email": render_email,
        "wecom": render_wecom,
        "whatsapp": render_whatsapp,
    }


def default_delivery_health_observer(db_path: str | Path) -> Any:
    """Record explicit delivery acceptances and auth rejections; never raise."""
    db = Path(db_path)

    def observe(
        channel: str,
        kind: str,
        credential_version: str | None,
        accepted: bool,
        auth_rejected: bool,
    ) -> None:
        source = _CHANNEL_HEALTH_SOURCES.get(channel)
        if (
            source is None
            or not isinstance(credential_version, str)
            or not credential_version
        ):
            return
        try:
            from ai_news_agent.credential_health import (
                CredentialHealthStore,
                record_delivery_health,
            )

            record_delivery_health(
                CredentialHealthStore(db),
                source=source,
                credential_version=credential_version,
                kind=kind,  # type: ignore[arg-type]
                accepted=bool(accepted),
                auth_rejected=bool(auth_rejected),
            )
        except Exception:
            return

    return observe


def default_delivery_runtime(db_path: str | Path) -> DeliveryRuntime:
    """Build the real email, WeCom, and WhatsApp channels for one check."""
    from ai_news_agent.credentials import CredentialsProvider, key_file_path_for
    from ai_news_agent.delivery.channel import ChannelRegistry
    from ai_news_agent.delivery.email import EmailChannel
    from ai_news_agent.delivery.whatsapp import WhatsAppChannel
    from ai_news_agent.delivery.wecom import WeComChannel

    db = Path(db_path)
    provider = CredentialsProvider(db, key_file=key_file_path_for(db))
    registry = ChannelRegistry(
        {
            "email": EmailChannel(provider),
            "wecom": WeComChannel(provider),
            "whatsapp": WhatsAppChannel(provider),
        }
    )
    return DeliveryRuntime(registry=registry)


def _normalize_delivery_runtime(value: Any) -> DeliveryRuntime:
    if isinstance(value, DeliveryRuntime):
        return value
    from ai_news_agent.delivery.channel import ChannelRegistry

    if isinstance(value, ChannelRegistry):
        return DeliveryRuntime(registry=value)
    raise TypeError("delivery factory must return DeliveryRuntime or ChannelRegistry")


def _default_utc_now() -> datetime:
    return datetime.now(UTC)


def _outcome_to_dict(outcome: Any) -> dict[str, object]:
    return {
        "channel": outcome.channel,
        "kind": outcome.kind,
        "status": outcome.status,
        "scheduled_date": (
            outcome.scheduled_date.isoformat()
            if outcome.scheduled_date is not None
            else None
        ),
        "record_id": outcome.record_id,
        "attempt_count": outcome.attempt_count,
        "reason": outcome.reason,
        "detail": outcome.detail,
        "next_attempt_at": (
            outcome.next_attempt_at.isoformat()
            if outcome.next_attempt_at is not None
            else None
        ),
        "recovered": bool(outcome.recovered),
    }


def _outcome_from_dict(item: object) -> Any | None:
    if not isinstance(item, Mapping):
        return None
    from ai_news_agent.delivery.dispatch import DispatchOutcome

    try:
        channel = item.get("channel")
        kind = item.get("kind")
        status = item.get("status")
        if channel not in ("email", "wecom", "whatsapp"):
            return None
        if kind not in ("scheduled", "test"):
            return None
        if status not in (
            "accepted",
            "retryable",
            "failed",
            "unknown",
            "cancelled",
            "skipped",
        ):
            return None
        raw_day = item.get("scheduled_date")
        scheduled_date = (
            date.fromisoformat(raw_day) if isinstance(raw_day, str) else None
        )
        raw_next = item.get("next_attempt_at")
        next_attempt_at = (
            datetime.fromisoformat(raw_next) if isinstance(raw_next, str) else None
        )
        record_id = item.get("record_id")
        if record_id is not None and (
            not isinstance(record_id, int) or isinstance(record_id, bool)
        ):
            return None
        attempt_count = item.get("attempt_count", 0)
        if not isinstance(attempt_count, int) or isinstance(attempt_count, bool):
            return None
        reason = item.get("reason")
        detail = item.get("detail")
        if reason is not None and not isinstance(reason, str):
            return None
        if detail is not None and not isinstance(detail, str):
            return None
        return DispatchOutcome(
            channel=channel,  # type: ignore[arg-type]
            kind=kind,  # type: ignore[arg-type]
            status=status,  # type: ignore[arg-type]
            scheduled_date=scheduled_date,
            record_id=record_id,
            attempt_count=attempt_count,
            reason=reason,
            detail=detail,
            next_attempt_at=next_attempt_at,
            recovered=bool(item.get("recovered", False)),
        )
    except Exception:
        return None


def _delivery_worker_main(
    db_path: str,
    scheduled_date: date,
    admitted_at: datetime,
    deadline: float,
    factory: Callable[[Path], Any],
    result_send: Any,
) -> None:
    """Supervised delivery process: dispatch under the shared deadline."""
    logging.disable(logging.CRITICAL)
    payload: dict[str, object] = {"outcome": "error", "reason": "worker_failed"}
    try:
        from ai_news_agent.delivery.dispatch import dispatch_scheduled

        db = Path(db_path)
        runtime = _normalize_delivery_runtime(factory(db))
        renderers = (
            runtime.renderers
            if runtime.renderers is not None
            else _default_renderers()
        )
        observer = (
            runtime.health_observer
            if runtime.health_observer is not None
            else default_delivery_health_observer(db)
        )
        now_fn = (
            runtime.now_fn
            if runtime.now_fn is not None
            else _default_utc_now
        )
        monotonic_fn = (
            runtime.monotonic_fn
            if runtime.monotonic_fn is not None
            else time.monotonic
        )
        outcomes = dispatch_scheduled(
            db,
            scheduled_date,
            registry=runtime.registry,
            admitted_at=admitted_at,
            renderers=renderers,
            now_fn=now_fn,
            deadline=deadline,
            monotonic_fn=monotonic_fn,
            health_observer=observer,
        )
        payload = {
            "outcome": "done",
            "items": [_outcome_to_dict(outcome) for outcome in outcomes],
        }
    except BaseException:  # noqa: BLE001 - worker never leaks tracebacks
        payload = {"outcome": "error", "reason": "worker_failed"}
    try:
        result_send.send(payload)
    except Exception:
        pass
    finally:
        try:
            result_send.close()
        except Exception:
            pass


def _run_supervised_delivery(
    db_path: Path,
    scheduled_date: date,
    *,
    admitted_at: datetime,
    deadline: float,
    factory: Callable[[Path], Any],
) -> tuple[list[Any], str | None]:
    if deadline <= time.monotonic():
        return [], "deadline"
    remaining_total = deadline - time.monotonic()
    stop_reserve = min(1.0, max(0.05, remaining_total * 0.05))
    worker_deadline = deadline - stop_reserve
    ctx = multiprocessing.get_context("spawn")
    result_recv, result_send = ctx.Pipe(duplex=False)
    proc = ctx.Process(
        target=_delivery_worker_main,
        args=(
            str(db_path),
            scheduled_date,
            admitted_at,
            worker_deadline,
            factory,
            result_send,
        ),
        daemon=True,
    )
    job: int | None = None
    if os.name == "nt":
        job = _create_kill_on_close_job()
        if job is None:
            try:
                result_recv.close()
            except Exception:
                pass
            try:
                result_send.close()
            except Exception:
                pass
            return [], "worker_failed"
    try:
        try:
            proc.start()
        except Exception:
            return [], "worker_failed"
        try:
            result_send.close()
        except Exception:
            pass
        if job is not None and not _assign_process_to_job(job, proc):
            _stop_worker(proc, deadline=deadline)
            return [], "worker_failed"
        while proc.is_alive():
            remaining = worker_deadline - time.monotonic()
            if remaining <= 0:
                break
            proc.join(timeout=min(0.05, remaining))
        timed_out = proc.is_alive()
        if timed_out:
            _stop_worker(proc, deadline=deadline)
        message = _read_worker_message(result_recv)
        exitcode = proc.exitcode
        if timed_out:
            return [], "timeout"
        if exitcode != 0 or message is None:
            return [], "worker_crashed"
        if message.get("outcome") != "done":
            raw_reason = message.get("reason")
            return (
                [],
                raw_reason
                if isinstance(raw_reason, str)
                and raw_reason in {"worker_failed", "deadline"}
                else "worker_failed",
            )
        raw_items = message.get("items")
        if not isinstance(raw_items, list):
            return [], "worker_failed"
        outcomes: list[Any] = []
        for item in raw_items:
            parsed = _outcome_from_dict(item)
            if parsed is None:
                return [], "worker_failed"
            outcomes.append(parsed)
        error = (
            "deadline"
            if any(
                outcome.status == "skipped" and outcome.reason == "deadline"
                for outcome in outcomes
            )
            else None
        )
        return outcomes, error
    finally:
        try:
            result_recv.close()
        except Exception:
            pass
        try:
            result_send.close()
        except Exception:
            pass
        if proc.is_alive():
            _stop_worker(proc, deadline=deadline)
        _close_job(job)


def _run_in_process_delivery(
    db_path: Path,
    scheduled_date: date,
    *,
    admitted_at: datetime,
    now_fn: Callable[[], datetime],
    deadline: float,
    monotonic_fn: Callable[[], float] | None,
    registry: Any,
    renderers: Mapping[str, Any] | None,
    health_observer: Any | None,
) -> tuple[list[Any], str | None]:
    from ai_news_agent.delivery.dispatch import dispatch_scheduled

    outcomes = dispatch_scheduled(
        db_path,
        scheduled_date,
        registry=registry,
        admitted_at=admitted_at,
        renderers=renderers if renderers is not None else _default_renderers(),
        now_fn=now_fn,
        deadline=deadline,
        monotonic_fn=monotonic_fn,
        health_observer=(
            health_observer
            if health_observer is not None
            else default_delivery_health_observer(db_path)
        ),
    )
    error = (
        "deadline"
        if any(
            outcome.status == "skipped" and outcome.reason == "deadline"
            for outcome in outcomes
        )
        else None
    )
    return list(outcomes), error


@dataclass(frozen=True)
class _DeliveryInspection:
    """Per-channel delivery readiness and digest availability snapshot."""

    has_usable_digest: bool = False
    has_enabled: bool = False
    invalid_channels: tuple[str, ...] = ()
    store_failed: bool = False


def _inspect_delivery_work(
    db_path: Path,
    day: date,
    *,
    deadline: float | None = None,
    monotonic_fn: Callable[[], float] | None = None,
) -> _DeliveryInspection:
    """Inspect each persisted channel separately without suppressing errors."""
    from ai_news_agent.delivery.channel import CHANNEL_ORDER

    has_enabled = False
    invalid: list[str] = []
    for name in CHANNEL_ORDER:
        store = _bounded_store(db_path, deadline, monotonic_fn=monotonic_fn)
        try:
            channel = store.get_channel(name)
        except (ValueError, TypeError):
            invalid.append(name)
            continue
        except TimeoutError:
            raise
        except Exception:
            return _DeliveryInspection(store_failed=True)
        if channel is not None and channel.enabled:
            has_enabled = True
    try:
        run_store = _bounded_store(db_path, deadline, monotonic_fn=monotonic_fn)
        run = run_store.get_run(day)
        if (
            run is not None
            and run.status == "generated"
            and run.run_id is not None
            and run.delivery_closed_at is None
        ):
            usable_store = _bounded_store(db_path, deadline, monotonic_fn=monotonic_fn)
            has_usable = usable_store.find_usable_run_id(day) == run.run_id
        else:
            has_usable = False
    except TimeoutError:
        raise
    except Exception:
        return _DeliveryInspection(store_failed=True)
    return _DeliveryInspection(
        has_usable_digest=has_usable,
        has_enabled=has_enabled,
        invalid_channels=tuple(invalid),
    )


def _require_aware(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("now must be timezone-aware")
    return value.astimezone(UTC)


class ScheduledLlmUnavailable(ValueError):
    """Raised by scheduled composition when the LLM is unset or unreadable."""

    _MESSAGES = {
        "llm_unreadable": "saved credentials cannot be read",
        "llm_unset": "LLM is not configured",
    }

    def __init__(self, reason: Literal["llm_unreadable", "llm_unset"]) -> None:
        self.reason = reason
        super().__init__(self._MESSAGES[reason])


def default_scheduled_composition(
    db_path: Path, request: DigestRequest
) -> tuple[Sequence[Any], Any]:
    """Build live connectors and model inside the worker (never across spawn)."""
    from ai_news_agent.llm import build_chat_model
    from ai_news_agent.sources import build_connectors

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


async def _execute_digest(
    request: DigestRequest,
    connectors: Sequence[Any],
    model: Any,
    db_path: str,
    scheduled_date: date,
) -> Any:
    store = DigestStore(db_path)
    try:
        return await run_digest(
            request,
            connectors=list(connectors),
            model=model,
            store=store,
            scheduled_date=scheduled_date,
        )
    finally:
        for connector in connectors:
            closer = getattr(connector, "aclose", None)
            if closer is not None:
                try:
                    await closer()
                except Exception:
                    pass


def _scheduled_worker_main(
    db_path: str,
    scheduled_date: date,
    composition: Callable[[Path, DigestRequest], tuple[Sequence[Any], Any]] | None,
    result_send: Any,
    admit_recv: Any,
) -> None:
    """Worker process entry: wait for admission, then generate and report."""
    try:
        admitted = admit_recv.recv_bytes(1)
    except (EOFError, OSError):
        admitted = b""
    finally:
        try:
            admit_recv.close()
        except Exception:
            pass
    if not admitted:
        try:
            result_send.close()
        except Exception:
            pass
        return
    logging.disable(logging.CRITICAL)
    payload: dict[str, object] = {"outcome": "error", "reason": "worker_failed"}
    try:
        schedule = ScheduleStore(db_path).get_schedule()
        if schedule is None:
            payload = {"outcome": "error", "reason": "no_schedule"}
        else:
            settings = SourceSettingsService(db_path)
            request = build_scheduled_request(schedule, settings)
            from ai_news_agent.credential_health import (
                CredentialHealthStore,
                health_version_for_source,
                record_connector_health_from_digest,
            )

            # Snapshot credential versions before composition builds any
            # connector, so health observations bind to the version the
            # connectors were actually built with. A capture failure records
            # nothing instead of falling back to post-generation lookups.
            credential_versions: dict[str, str] = {}
            health_provider: CredentialsProvider | None = None
            try:
                health_provider = CredentialsProvider(
                    db_path, key_file=key_file_path_for(Path(db_path))
                )
                credential_versions = {
                    source: health_version_for_source(health_provider, source)
                    for source in set(request.connector_names or [])
                }
            except Exception:
                health_provider = None
                credential_versions = {}
            compose = composition or default_scheduled_composition
            llm_unavailable: str | None = None
            try:
                connectors, model = compose(Path(db_path), request)
            except ScheduledLlmUnavailable as exc:
                llm_unavailable = exc.reason
                connectors, model = (), None
            if llm_unavailable is not None:
                payload = {
                    "outcome": "llm_unavailable",
                    "reason": llm_unavailable,
                }
            else:
                result = asyncio.run(
                    _execute_digest(request, connectors, model, db_path, scheduled_date)
                )
                try:
                    if health_provider is None:
                        health_provider = CredentialsProvider(
                            db_path, key_file=key_file_path_for(Path(db_path))
                        )
                    record_connector_health_from_digest(
                        store=CredentialHealthStore(db_path),
                        provider=health_provider,
                        warnings=list(result.warnings),
                        connector_names=set(request.connector_names or []),
                        credential_versions=credential_versions,
                    )
                except Exception:
                    pass
                stages = tuple(
                    sorted(
                        {
                            error.stage
                            for error in result.errors
                            if error.stage in _SAFE_ERROR_STAGES
                        }
                    )
                )
                collect_connectors = tuple(
                    sorted(
                        {
                            error.connector.value
                            for error in result.errors
                            if error.stage == "collect" and error.connector is not None
                        }
                    )
                )
                payload = {
                    "outcome": "done",
                    "run_id": result.run_id,
                    "error_stages": stages,
                    "error_connectors": collect_connectors,
                }
    except BaseException:  # noqa: BLE001 - worker never leaks tracebacks
        payload = {"outcome": "error", "reason": "worker_failed"}
    try:
        result_send.send(payload)
    except Exception:
        pass
    finally:
        try:
            result_send.close()
        except Exception:
            pass


def _spawn_worker(
    db_path: Path,
    scheduled_date: date,
    composition: Callable[[Path, DigestRequest], tuple[Sequence[Any], Any]] | None,
) -> tuple[Any, Any, Any]:
    ctx = multiprocessing.get_context("spawn")
    result_recv, result_send = ctx.Pipe(duplex=False)
    admit_recv, admit_send = ctx.Pipe(duplex=False)
    proc = ctx.Process(
        target=_scheduled_worker_main,
        args=(
            str(db_path),
            scheduled_date,
            composition,
            result_send,
            admit_recv,
        ),
        daemon=True,
    )
    try:
        proc.start()
    except Exception:
        result_recv.close()
        result_send.close()
        admit_recv.close()
        admit_send.close()
        raise
    result_send.close()
    admit_recv.close()
    return proc, result_recv, admit_send


def _read_worker_message(result_recv: Any) -> dict[str, object] | None:
    try:
        if result_recv.poll(0):
            message = result_recv.recv()
            if isinstance(message, dict) and all(
                isinstance(key, str) for key in message
            ):
                return message
    except (EOFError, OSError):
        return None
    return None


def _llm_unavailable_reason(db_path: Path) -> str | None:
    credentials = CredentialsProvider(
        db_path, key_file=key_file_path_for(db_path)
    )
    llm = credentials.resolve_llm()
    if llm.status == "unreadable":
        return "llm_unreadable"
    if llm.status == "unset" or not llm.api_key or not llm.api_key.strip():
        return "llm_unset"
    return None


def _llm_failure_row(
    *,
    day: date,
    existing: ScheduledRun | None,
    scheduled_for: datetime | None,
    reason: str,
) -> ScheduledRun:
    if existing is not None:
        return existing.model_copy(
            update={
                "status": "failed",
                "run_id": None,
                "scheduled_for": scheduled_for,
                "reason": reason,
            }
        )
    return ScheduledRun(
        scheduled_date=day,
        status="failed",
        generation_attempts=0,
        run_id=None,
        scheduled_for=scheduled_for,
        collected_at=None,
        failed_sources=(),
        juya_omitted_count=0,
        reason=reason,
    )


_CLEANUP_DB_TIMEOUT_SECONDS = 0.25
# Before the worker deadline, ordinary write contention is worth waiting out.
_PRE_WORKER_DB_TIMEOUT_SECONDS = 5.0


def _bounded_store(
    db_path: Path,
    deadline: float | None,
    *,
    monotonic_fn: Callable[[], float] | None = None,
    max_timeout: float = _CLEANUP_DB_TIMEOUT_SECONDS,
) -> ScheduleStore:
    """Build a cleanup store whose SQLite busy wait cannot outlive ``deadline``."""
    if deadline is None:
        return ScheduleStore(db_path)
    clock = monotonic_fn if monotonic_fn is not None else time.monotonic
    remaining = deadline - clock()
    if remaining <= 0:
        raise TimeoutError("cleanup deadline exceeded")
    return ScheduleStore(db_path, timeout=min(max_timeout, remaining))


def _unstarted_store(
    db_path: Path, deadline: float | None, worker_deadline: float | None
) -> ScheduleStore:
    """Store for undoing an unadmitted attempt within the invocation budget."""
    max_timeout = (
        _PRE_WORKER_DB_TIMEOUT_SECONDS
        if worker_deadline is not None and time.monotonic() < worker_deadline
        else _CLEANUP_DB_TIMEOUT_SECONDS
    )
    return _bounded_store(db_path, deadline, max_timeout=max_timeout)


def _load_persisted_context(
    db_path: Path,
    run_id: int,
    *,
    deadline: float | None = None,
    max_timeout: float = _CLEANUP_DB_TIMEOUT_SECONDS,
) -> Any | None:
    if deadline is None:
        digest_store = DigestStore(db_path)
        digest_id = digest_store.get_digest_id_for_run(run_id)
        if digest_id is None:
            return None
        return digest_store.get_followup_context_for_digest(digest_id)
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("cleanup deadline exceeded")
    conn = sqlite3.connect(db_path, timeout=min(max_timeout, remaining))
    try:
        conn.row_factory = sqlite3.Row
        digest_store = DigestStore(db_path, conn=conn)
        digest_id = digest_store.get_digest_id_for_run(run_id)
        if digest_id is None:
            return None
        return digest_store.get_followup_context_for_digest(digest_id)
    finally:
        conn.close()


_STAGE_FAILURE_REASONS: tuple[tuple[str, str], ...] = (
    ("parse", "parse_failed"),
    ("collect", "collect_failed"),
    ("summarize", "summarize_failed"),
    ("store", "persist_failed"),
    ("render", "render_failed"),
)


def _failure_reason(
    error_stages: Sequence[str], failed_sources: Sequence[SourceKind]
) -> str:
    if failed_sources:
        return "source_failed"
    for stage, reason in _STAGE_FAILURE_REASONS:
        if stage in error_stages:
            return reason
    return "generation_failed"


def _restore_unstarted_attempt(
    db_path: Path,
    day: date,
    existing: ScheduledRun | None,
    *,
    deadline: float | None = None,
    worker_deadline: float | None = None,
) -> None:
    """Undo a generating row when disabled/closed before worker admission.

    Fails closed once the deadline passes or the lock cannot be had in time;
    the next check reconciles the leftover generating row.
    """
    try:
        _unstarted_store(
            db_path, deadline, worker_deadline
        ).restore_unstarted_generating_run(day, existing)
    except (TimeoutError, sqlite3.OperationalError):
        pass


def _revert_unstarted_attempt(
    db_path: Path,
    day: date,
    existing: ScheduledRun | None,
    scheduled_for: datetime | None,
    *,
    deadline: float | None = None,
    worker_deadline: float | None = None,
) -> None:
    """Undo a generating row written for a worker that was never admitted."""
    if existing is not None:
        row = existing.model_copy(update={"status": "missed"})
    else:
        row = ScheduledRun(
            scheduled_date=day,
            status="missed",
            generation_attempts=0,
            run_id=None,
            scheduled_for=scheduled_for,
            collected_at=None,
            failed_sources=(),
            juya_omitted_count=0,
            reason=None,
        )
    try:
        _unstarted_store(db_path, deadline, worker_deadline).save_run(row)
    except (TimeoutError, sqlite3.OperationalError):
        pass


def _finish_failed(
    store: ScheduleStore,
    row: ScheduledRun | None,
    *,
    day: date,
    reason: str,
    failed_sources: tuple[SourceKind, ...],
    omitted: int,
    deadline: float | None = None,
) -> CheckOutcome:
    if row is not None:
        failed = row.model_copy(
            update={
                "status": "failed",
                "run_id": None,
                "reason": reason,
                "failed_sources": failed_sources,
                "juya_omitted_count": omitted,
            }
        )
        if not store.finalize_failed_generating_run(day, failed):
            return _generated_from_late_marker(store, day, deadline=deadline)
    return CheckOutcome("failed", reason=reason, scheduled_date=day)


def _generated_from_late_marker(
    store: ScheduleStore, day: date, *, deadline: float | None
) -> CheckOutcome:
    """Reconcile a digest that appeared while a failure was being recorded."""
    marker = store.find_usable_run_id(day)
    assert marker is not None
    _save_generated_from_marker(
        store.db_path, day, store.get_run(day), marker, deadline=deadline
    )
    return CheckOutcome("generated", scheduled_date=day, run_id=marker)


def _reconcile_marker_and_finish(
    db_path: Path,
    day: date,
    message: dict[str, object] | None,
    *,
    process_failed: bool,
    timed_out: bool,
    previous_row: ScheduledRun | None = None,
    deadline: float | None = None,
) -> CheckOutcome:
    store = _bounded_store(db_path, deadline)
    marker = store.find_usable_run_id(day)
    row = store.get_run(day)
    if marker is not None:
        _save_generated_from_marker(db_path, day, row, marker, deadline=deadline)
        return CheckOutcome("generated", scheduled_date=day, run_id=marker)

    if timed_out:
        return _finish_failed(
            store,
            row,
            day=day,
            reason="timeout",
            failed_sources=(),
            omitted=0,
            deadline=deadline,
        )
    if message is None or process_failed:
        return _finish_failed(
            store,
            row,
            day=day,
            reason="worker_crashed",
            failed_sources=(),
            omitted=0,
            deadline=deadline,
        )

    error_stages: tuple[str, ...] = ()
    collect_connectors: set[SourceKind] = set()
    run_id: int | None = None
    worker_outcome: str | None = None
    worker_reason: str | None = None
    if message is not None:
        raw_outcome = message.get("outcome")
        if isinstance(raw_outcome, str):
            worker_outcome = raw_outcome
        raw_reason = message.get("reason")
        if isinstance(raw_reason, str) and raw_reason in {
            "config_invalid",
            "no_schedule",
            "worker_failed",
            "llm_unreadable",
            "llm_unset",
        }:
            worker_reason = raw_reason
    if worker_outcome == "llm_unavailable" and worker_reason in {
        "llm_unreadable",
        "llm_unset",
    }:
        prev_attempts = (
            max(0, row.generation_attempts - 1) if row is not None else 0
        )
        base_row = previous_row
        if base_row is not None:
            base_row = base_row.model_copy(
                update={"generation_attempts": prev_attempts}
            )
        scheduled_for = (
            row.scheduled_for
            if row is not None and row.scheduled_for is not None
            else (base_row.scheduled_for if base_row is not None else None)
        )
        rolled_back = _llm_failure_row(
            day=day,
            existing=base_row,
            scheduled_for=scheduled_for,
            reason=worker_reason,
        )
        if not store.finalize_failed_generating_run(day, rolled_back):
            return _generated_from_late_marker(store, day, deadline=deadline)
        return CheckOutcome("failed", reason=worker_reason, scheduled_date=day)
    if worker_outcome == "done" and message is not None:
        raw_stages = message.get("error_stages")
        if isinstance(raw_stages, tuple):
            error_stages = tuple(
                stage for stage in raw_stages if stage in _SAFE_ERROR_STAGES
            )
        raw_connectors = message.get("error_connectors")
        if isinstance(raw_connectors, tuple):
            for name in raw_connectors:
                if isinstance(name, str):
                    try:
                        collect_connectors.add(SourceKind(name))
                    except ValueError:
                        continue
        raw_run_id = message.get("run_id")
        if isinstance(raw_run_id, int) and not isinstance(raw_run_id, bool):
            run_id = raw_run_id

    context = (
        _load_persisted_context(db_path, run_id, deadline=deadline)
        if run_id is not None and _has_budget(deadline)
        else None
    )
    omitted = 0
    failed_sources: tuple[SourceKind, ...] = ()
    if context is not None and context.digest is not None:
        failed_sources = _failed_sources_from_warnings(
            context.warnings, context.news_items
        )
        omitted = _juya_omitted_count(context.ranked_items)
        merged = set(failed_sources) | collect_connectors
        failed_sources = tuple(sorted(merged, key=lambda kind: kind.value))
        if context.digest.entries:
            if row is not None:
                store.save_run(
                    row.model_copy(
                        update={
                            "status": "generated",
                            "run_id": run_id,
                            "reason": None,
                            "failed_sources": failed_sources,
                            "juya_omitted_count": omitted,
                        }
                    )
                )
            return CheckOutcome("generated", scheduled_date=day, run_id=run_id)
        if not error_stages and not failed_sources:
            if row is not None:
                store.save_run(
                    row.model_copy(
                        update={
                            "status": "quiet",
                            "run_id": run_id,
                            "reason": None,
                            "failed_sources": (),
                            "juya_omitted_count": 0,
                        }
                    )
                )
            return CheckOutcome("quiet", scheduled_date=day, run_id=run_id)
        reason = _failure_reason(error_stages, failed_sources)
        return _finish_failed(
            store,
            row,
            day=day,
            reason=reason,
            failed_sources=failed_sources,
            omitted=omitted,
            deadline=deadline,
        )

    if worker_outcome == "error":
        reason = worker_reason or "worker_failed"
        return _finish_failed(
            store,
            row,
            day=day,
            reason=reason,
            failed_sources=tuple(
                sorted(collect_connectors, key=lambda kind: kind.value)
            ),
            omitted=0,
            deadline=deadline,
        )
    reason = _failure_reason(error_stages, tuple(collect_connectors))
    return _finish_failed(
        store,
        row,
        day=day,
        reason=reason,
        failed_sources=tuple(sorted(collect_connectors, key=lambda kind: kind.value)),
        omitted=0,
        deadline=deadline,
    )


def _has_budget(deadline: float | None) -> bool:
    return deadline is None or time.monotonic() < deadline


def _classify_or_recover(
    db_path: Path,
    day: date,
    message: dict[str, object] | None,
    *,
    process_failed: bool,
    timed_out: bool,
    previous_row: ScheduledRun | None = None,
    deadline: float | None = None,
) -> CheckOutcome:
    if deadline is not None and time.monotonic() >= deadline:
        return CheckOutcome(
            "failed",
            reason="timeout" if timed_out else "store_failed",
            scheduled_date=day,
        )
    try:
        return _reconcile_marker_and_finish(
            db_path,
            day,
            message,
            process_failed=process_failed,
            timed_out=timed_out,
            previous_row=previous_row,
            deadline=deadline,
        )
    except Exception:
        marker: int | None = None
        if _has_budget(deadline):
            try:
                marker = _bounded_store(db_path, deadline).find_usable_run_id(day)
            except Exception:
                marker = None
        if marker is not None:
            if _has_budget(deadline):
                try:
                    row = _bounded_store(db_path, deadline).get_run(day)
                    _save_generated_from_marker(
                        db_path, day, row, marker, deadline=deadline
                    )
                except Exception:
                    pass
            return CheckOutcome("generated", scheduled_date=day, run_id=marker)
        if _has_budget(deadline):
            try:
                bounded = _bounded_store(db_path, deadline)
                row = bounded.get_run(day)
                if row is not None:
                    failed = row.model_copy(
                        update={
                            "status": "failed",
                            "run_id": None,
                            "reason": "store_failed",
                        }
                    )
                    if not bounded.finalize_failed_generating_run(day, failed):
                        return _generated_from_late_marker(
                            bounded, day, deadline=deadline
                        )
            except Exception:
                pass
        if timed_out and not _has_budget(deadline):
            reason = "timeout"
        else:
            reason = "store_failed"
        return CheckOutcome("failed", reason=reason, scheduled_date=day)


def _save_generated_from_marker(
    db_path: Path,
    day: date,
    row: ScheduledRun | None,
    marker: int,
    *,
    deadline: float | None = None,
    worker_deadline: float | None = None,
) -> ScheduledRun:
    max_timeout = (
        _PRE_WORKER_DB_TIMEOUT_SECONDS
        if worker_deadline is not None and time.monotonic() < worker_deadline
        else _CLEANUP_DB_TIMEOUT_SECONDS
    )
    context = _load_persisted_context(
        db_path, marker, deadline=deadline, max_timeout=max_timeout
    )
    failed_sources: tuple[SourceKind, ...] = ()
    omitted = 0
    collected_at = row.collected_at if row is not None else None
    if context is not None and context.digest is not None:
        failed_sources = _failed_sources_from_warnings(
            context.warnings, context.news_items
        )
        omitted = _juya_omitted_count(context.ranked_items)
        if collected_at is None:
            collected_at = context.digest.generated_at
    if row is None:
        updated = ScheduledRun(
            scheduled_date=day,
            status="generated",
            generation_attempts=1,
            run_id=marker,
            scheduled_for=None,
            collected_at=collected_at,
            failed_sources=failed_sources,
            juya_omitted_count=omitted,
            reason=None,
        )
    else:
        updated = row.model_copy(
            update={
                "status": "generated",
                "run_id": marker,
                "reason": None,
                "failed_sources": failed_sources,
                "juya_omitted_count": omitted,
                "collected_at": collected_at,
            }
        )
    _bounded_store(db_path, deadline, max_timeout=max_timeout).save_run(updated)
    return updated


def _reconcile_generating_rows(
    db_path: Path,
    *,
    today: date,
    deadline: float | None = None,
    worker_deadline: float | None = None,
) -> tuple[dict[date, ScheduledRun], dict[date, ScheduledRun]]:
    def store() -> ScheduleStore:
        # Rebuilt per operation so each lock wait gets only the budget left.
        # Past the deadline it still runs, but never waits for a lock.
        if deadline is None:
            return ScheduleStore(db_path)
        now_mono = time.monotonic()
        max_timeout = (
            _PRE_WORKER_DB_TIMEOUT_SECONDS
            if worker_deadline is not None and now_mono < worker_deadline
            else _CLEANUP_DB_TIMEOUT_SECONDS
        )
        return ScheduleStore(
            db_path, timeout=max(0.0, min(max_timeout, deadline - now_mono))
        )

    def save_from_marker(
        day: date, row: ScheduledRun, marker: int
    ) -> ScheduledRun:
        return _save_generated_from_marker(
            db_path,
            day,
            row,
            marker,
            deadline=deadline,
            worker_deadline=worker_deadline,
        )

    runs = store().list_runs()
    recovered: dict[date, ScheduledRun] = {}
    for run_day, run in list(runs.items()):
        if (
            run.status == "generated"
            and run.delivery_closed_at is not None
            and run.collected_at is None
            and run.run_id is not None
        ):
            updated = save_from_marker(run_day, run, run.run_id)
            runs[run_day] = updated
            recovered[run_day] = updated
            continue
        if run.status not in ("generating", "failed", "pending"):
            continue
        marker = store().find_usable_run_id(run_day)
        if marker is not None:
            updated = save_from_marker(run_day, run, marker)
            runs[run_day] = updated
            recovered[run_day] = updated
            continue
        if run.status != "generating":
            continue
        attempts = max(
            1, min(DEFAULT_SCHEDULED_ATTEMPTS, run.generation_attempts)
        )
        updated = run.model_copy(
            update={
                # No retry can start once the date's midnight has passed.
                "status": "missed" if run_day < today else "failed",
                "generation_attempts": attempts,
                "run_id": None,
                "reason": "interrupted",
            }
        )
        if store().finalize_failed_generating_run(run_day, updated):
            current = store().get_run(run_day)
            assert current is not None
            runs[run_day] = current
            continue
        marker = store().find_usable_run_id(run_day)
        assert marker is not None
        updated = save_from_marker(run_day, run, marker)
        runs[run_day] = updated
        recovered[run_day] = updated
    return runs, recovered


def _mark_missed_dates(
    db_path: Path,
    schedule: DigestSchedule,
    runs: dict[date, ScheduledRun],
    now_utc: datetime,
) -> None:
    store = ScheduleStore(db_path)
    for row in missed_run_rows(schedule, runs, now_utc).values():
        store.save_run(row)


def _stop_worker(proc: Any, *, deadline: float | None = None) -> None:
    """Kill the worker immediately and reap it without passing ``deadline``."""
    if proc.is_alive():
        try:
            proc.kill()
        except Exception:
            pass
    if deadline is None:
        deadline = time.monotonic() + 10.0
    while proc.is_alive():
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        try:
            proc.join(timeout=min(0.05, remaining))
        except Exception:
            break
        if proc.is_alive():
            try:
                proc.kill()
            except Exception:
                pass


def _supervise_worker(
    proc: Any,
    result_recv: Any,
    worker_deadline: float,
    *,
    stop_deadline: float | None = None,
) -> tuple[dict[str, object] | None, bool]:
    """Wait for the worker until its deadline, then kill and reap it."""
    try:
        while proc.is_alive():
            remaining = worker_deadline - time.monotonic()
            if remaining <= 0:
                break
            proc.join(timeout=min(0.05, remaining))
        timed_out = proc.is_alive()
        if timed_out:
            _stop_worker(
                proc,
                deadline=(
                    stop_deadline if stop_deadline is not None else worker_deadline
                ),
            )
        message = _read_worker_message(result_recv)
        return message, timed_out
    finally:
        try:
            result_recv.close()
        except Exception:
            pass


def _run_generation_check(
    db_path: str | Path,
    *,
    now: datetime,
    invocation_started: float,
    composition: Callable[[Path, DigestRequest], tuple[Sequence[Any], Any]]
    | None = None,
    timeout_seconds: float | None = None,
    now_fn: Callable[[], datetime] | None = None,
) -> CheckOutcome:
    """Run the generation phase of one scheduled check under the run lock."""
    if timeout_seconds is None:
        timeout_seconds = DEFAULT_SCHEDULED_TIMEOUT_SECONDS
    deadline = invocation_started + float(timeout_seconds)
    cleanup_reserve = min(5.0, max(0.05, float(timeout_seconds) * 0.05))
    worker_deadline = deadline - cleanup_reserve
    # Spend at most half of the cleanup reserve stopping the worker so the
    # remaining budget can classify and persist the outcome before deadline.
    stop_deadline = min(deadline, worker_deadline + cleanup_reserve * 0.5)

    db = Path(db_path)
    now_utc = _require_aware(now)
    schedule_store = ScheduleStore(db)
    schedule = schedule_store.get_schedule()
    if schedule is None:
        return CheckOutcome("not_due", reason="no_schedule")
    if not schedule.enabled:
        return CheckOutcome("not_due", reason="disabled")

    try:
        runs, recovered = _reconcile_generating_rows(
            db,
            today=now_utc.astimezone(ZoneInfo(schedule.timezone)).date(),
            deadline=deadline,
            worker_deadline=worker_deadline,
        )
    except (TimeoutError, sqlite3.OperationalError):
        if time.monotonic() < worker_deadline:
            raise
        # Whatever was not reconciled is picked up by the next check.
        return CheckOutcome("failed", reason="timeout")
    _mark_missed_dates(db, schedule, runs, now_utc)
    # Sample a fresh instant after reconciliation/bookkeeping so a database
    # wait that crosses midnight cannot admit a prior-day attempt later.
    now_utc = _require_aware(now_fn() if now_fn is not None else now)
    today = now_utc.astimezone(ZoneInfo(schedule.timezone)).date()
    if today in recovered:
        recovered_row = recovered[today]
        return CheckOutcome(
            "generated", scheduled_date=today, run_id=recovered_row.run_id
        )
    target = due_target(schedule, runs, now_utc)
    if target is None:
        today_run = runs.get(today)
        if (
            today_run is not None
            and today_run.status == "failed"
            and today_run.generation_attempts >= DEFAULT_SCHEDULED_ATTEMPTS
        ):
            due_at = today_run.scheduled_for or effective_due_instant(schedule, today)
            if now_utc >= due_at.astimezone(UTC):
                return CheckOutcome(
                    "not_due", reason="attempts_exhausted", scheduled_date=today
                )
        return CheckOutcome("not_due", reason="not_due")
    day = target.scheduled_date
    if not can_start(schedule, day, now_utc):
        return CheckOutcome("not_due", reason="not_due")

    existing = runs.get(day)
    usable_marker = schedule_store.find_usable_run_id(day)
    if usable_marker is not None:
        _save_generated_from_marker(db, day, existing, usable_marker)
        return CheckOutcome("generated", scheduled_date=day, run_id=usable_marker)
    llm_reason = _llm_unavailable_reason(db)
    if llm_reason is not None:
        ScheduleStore(db).save_run(
            _llm_failure_row(
                day=day,
                existing=existing,
                scheduled_for=target.scheduled_for,
                reason=llm_reason,
            )
        )
        return CheckOutcome("failed", reason=llm_reason, scheduled_date=day)

    # Re-sample after the credential preflight and re-check eligibility under
    # a short BEGIN IMMEDIATE transaction so a concurrent disable, re-enable,
    # closure, or midnight crossing cannot start generation for a stale target.
    start_now = _require_aware(now_fn() if now_fn is not None else now)
    now_utc = start_now
    abort_outcome: CheckOutcome | None = None
    now_mono = time.monotonic()
    remaining = max(0.0, deadline - now_mono)
    # Past the deadline the transaction still runs, but never waits for a lock.
    tx_timeout = min(
        _PRE_WORKER_DB_TIMEOUT_SECONDS
        if now_mono < worker_deadline
        else _CLEANUP_DB_TIMEOUT_SECONDS,
        remaining,
    )
    try:
        with ScheduleStore(db, timeout=tx_timeout).immediate_transaction() as tx:
            tx_schedule = tx.get_schedule()
            if tx_schedule is None:
                abort_outcome = CheckOutcome("not_due", reason="no_schedule")
            elif not tx_schedule.enabled:
                abort_outcome = CheckOutcome("not_due", reason="disabled")
            elif not can_start(tx_schedule, day, start_now):
                missed_runs = dict(tx.list_runs())
                if day not in missed_runs:
                    missed_runs[day] = ScheduledRun(
                        scheduled_date=day,
                        status="pending",
                        generation_attempts=0,
                        scheduled_for=target.scheduled_for,
                    )
                for missed_row in missed_run_rows(tx_schedule, missed_runs, start_now).values():
                    tx.save_run(missed_row)
                tx.commit()
                abort_outcome = CheckOutcome("not_due", reason="not_due")
            else:
                tx_runs = tx.list_runs()
                tx_existing = tx_runs.get(day)
                tx_target = due_target(tx_schedule, tx_runs, start_now)
                if (
                    (tx_existing is not None and tx_existing.delivery_closed_at is not None)
                or tx.find_usable_run_id(day) is not None
                    or tx_target is None
                    or tx_target.scheduled_date != day
                ):
                    abort_outcome = CheckOutcome("not_due", reason="not_due")
                else:
                    existing = tx_existing
                    attempts = (
                        tx_existing.generation_attempts if tx_existing is not None else 0
                    ) + 1
                    tx.save_run(
                        ScheduledRun(
                            scheduled_date=day,
                            status="generating",
                            generation_attempts=attempts,
                            run_id=None,
                            scheduled_for=tx_target.scheduled_for,
                            collected_at=start_now,
                            failed_sources=(),
                            juya_omitted_count=0,
                            reason=None,
                        )
                    )
                    tx.commit()
    except (TimeoutError, sqlite3.OperationalError):
        if time.monotonic() < worker_deadline:
            raise
        return CheckOutcome("failed", reason="timeout", scheduled_date=day)
    if abort_outcome is not None:
        return abort_outcome

    if time.monotonic() >= worker_deadline:
        return _classify_or_recover(
            db,
            day,
            None,
            process_failed=True,
            timed_out=True,
            previous_row=existing,
            deadline=deadline,
        )

    job: int | None = None
    if os.name == "nt":
        job = _create_kill_on_close_job()
        if job is None:
            return _classify_or_recover(
                db,
                day,
                {"outcome": "error", "reason": "worker_failed"},
                process_failed=False,
                timed_out=False,
                previous_row=existing,
                deadline=deadline,
            )

    proc, result_recv, admit_send = _spawn_worker(db, day, composition)
    message: dict[str, object] | None = None
    timed_out = False
    try:
        if job is not None and not _assign_process_to_job(job, proc):
            try:
                admit_send.close()
            except Exception:
                pass
            _stop_worker(proc, deadline=stop_deadline)
            message = _read_worker_message(result_recv)
            try:
                result_recv.close()
            except Exception:
                pass
            return _classify_or_recover(
                db,
                day,
                {"outcome": "error", "reason": "worker_failed"},
                process_failed=False,
                timed_out=False,
                previous_row=existing,
                deadline=deadline,
            )
        admit_schedule: DigestSchedule | None = None
        admit_run: ScheduledRun | None = None
        admit_error = time.monotonic() >= worker_deadline
        if not admit_error:
            try:
                admit_schedule = _bounded_store(
                    db, worker_deadline, max_timeout=_PRE_WORKER_DB_TIMEOUT_SECONDS
                ).get_schedule()
                admit_run = _bounded_store(
                    db, worker_deadline, max_timeout=_PRE_WORKER_DB_TIMEOUT_SECONDS
                ).get_run(day)
            except (TimeoutError, sqlite3.OperationalError):
                admit_error = True
        if admit_error:
            try:
                admit_send.close()
            except Exception:
                pass
            _stop_worker(proc, deadline=stop_deadline)
            try:
                result_recv.close()
            except Exception:
                pass
            if time.monotonic() >= worker_deadline:
                return _classify_or_recover(
                    db,
                    day,
                    None,
                    process_failed=True,
                    timed_out=True,
                    previous_row=existing,
                    deadline=deadline,
                )
            _restore_unstarted_attempt(
                db,
                day,
                existing,
                deadline=deadline,
                worker_deadline=worker_deadline,
            )
            return CheckOutcome("failed", reason="store_failed", scheduled_date=day)
        if (
            admit_schedule is None
            or not admit_schedule.enabled
            or (admit_run is not None and admit_run.delivery_closed_at is not None)
        ):
            try:
                admit_send.close()
            except Exception:
                pass
            _stop_worker(proc, deadline=stop_deadline)
            try:
                result_recv.close()
            except Exception:
                pass
            _restore_unstarted_attempt(
                db,
                day,
                existing,
                deadline=deadline,
                worker_deadline=worker_deadline,
            )
            return CheckOutcome(
                "not_due",
                reason="disabled"
                if admit_schedule is None or not admit_schedule.enabled
                else "not_due",
            )
        # Sampled after the admission reads: a slow read may cross midnight.
        admit_now = _require_aware(now_fn() if now_fn is not None else now)
        if not can_start(admit_schedule, day, admit_now):
            try:
                admit_send.close()
            except Exception:
                pass
            _stop_worker(proc, deadline=stop_deadline)
            try:
                result_recv.close()
            except Exception:
                pass
            _revert_unstarted_attempt(
                db,
                day,
                existing,
                target.scheduled_for,
                deadline=deadline,
                worker_deadline=worker_deadline,
            )
            return CheckOutcome("not_due", reason="not_due")
        try:
            admit_send.send_bytes(b"1")
        except OSError:
            pass
        try:
            admit_send.close()
        except Exception:
            pass
        try:
            message, timed_out = _supervise_worker(
                proc,
                result_recv,
                worker_deadline,
                stop_deadline=stop_deadline,
            )
        except BaseException:
            if proc.is_alive():
                _stop_worker(proc, deadline=stop_deadline)
            raise
        exitcode = proc.exitcode
        return _classify_or_recover(
            db,
            day,
            message,
            process_failed=exitcode != 0 or message is None,
            timed_out=timed_out,
            previous_row=existing,
            deadline=deadline,
        )
    finally:
        try:
            admit_send.close()
        except Exception:
            pass
        if proc.is_alive():
            _stop_worker(proc, deadline=stop_deadline)
        _close_job(job)


def _reconcile_interrupted_deliveries(
    db_path: Path,
    *,
    now_utc: datetime,
    deadline: float,
    monotonic_fn: Callable[[], float] | None,
) -> list[Any]:
    from ai_news_agent.delivery.dispatch import reconcile_interrupted_deliveries

    return list(
        reconcile_interrupted_deliveries(
            db_path,
            now_fn=lambda: now_utc,
            deadline=deadline,
            monotonic_fn=monotonic_fn,
        )
    )


def run_scheduled_check(
    db_path: str | Path,
    *,
    now: datetime,
    invocation_started: float,
    composition: Callable[[Path, DigestRequest], tuple[Sequence[Any], Any]]
    | None = None,
    timeout_seconds: float | None = None,
    now_fn: Callable[[], datetime] | None = None,
    registry: Any | None = None,
    renderers: Mapping[str, Any] | None = None,
    health_observer: Any | None = None,
    delivery_factory: Callable[[Path], Any] | None = None,
    monotonic_fn: Callable[[], float] | None = None,
) -> CheckOutcome:
    """Run one scheduled check under the caller's run lock.

    Reconciliation of interrupted deliveries happens on every real check, even
    when the schedule is disabled, not due, or no digest is generated. A saved
    digest for the check's admitted local date is then dispatched without
    regenerating anything.
    """
    if timeout_seconds is None:
        timeout_seconds = DEFAULT_SCHEDULED_TIMEOUT_SECONDS
    deadline = invocation_started + float(timeout_seconds)
    monotonic = monotonic_fn if monotonic_fn is not None else time.monotonic
    initial_now = _require_aware(now)
    clock_now = (
        (lambda: _require_aware(now_fn()))  # type: ignore[misc]
        if now_fn is not None
        else (lambda: initial_now)
    )
    db = Path(db_path)

    recovered = _reconcile_interrupted_deliveries(
        db,
        now_utc=initial_now,
        deadline=deadline,
        monotonic_fn=monotonic_fn,
    )
    outcome = _run_generation_check(
        db,
        now=now,
        invocation_started=invocation_started,
        composition=composition,
        timeout_seconds=timeout_seconds,
        now_fn=now_fn,
    )

    deliveries: list[Any] = list(recovered)
    delivery_error: str | None = None
    if monotonic() >= deadline:
        if outcome.status != "failed" and outcome.reason not in (
            "no_schedule",
            "disabled",
        ):
            delivery_error = "deadline"
    else:
        schedule: DigestSchedule | None = None
        store_failed = False
        try:
            schedule = _bounded_store(
                db, deadline, monotonic_fn=monotonic_fn
            ).get_schedule()
        except TimeoutError:
            delivery_error = "deadline"
        except Exception:
            schedule = None
            store_failed = True
        if delivery_error is None:
            if store_failed:
                delivery_error = "store_failed"
            elif schedule is not None and schedule.enabled:
                admitted_day = initial_now.astimezone(
                    ZoneInfo(schedule.timezone)
                ).date()
                if outcome.status == "generated" and outcome.scheduled_date is not None:
                    day = outcome.scheduled_date
                else:
                    day = admitted_day
                inspection: _DeliveryInspection | None
                try:
                    inspection = _inspect_delivery_work(
                        db, day, deadline=deadline, monotonic_fn=monotonic_fn
                    )
                except TimeoutError:
                    delivery_error = "deadline"
                    inspection = None
                if inspection is not None:
                    if inspection.store_failed:
                        delivery_error = "store_failed"
                    elif (
                        inspection.invalid_channels
                        and not inspection.has_usable_digest
                    ):
                        delivery_error = "invalid_config"
                    elif inspection.has_usable_digest and (
                        inspection.has_enabled or inspection.invalid_channels
                    ):
                        if monotonic() >= deadline:
                            delivery_error = "deadline"
                        else:
                            if registry is not None:
                                extra, delivery_error = _run_in_process_delivery(
                                    db,
                                    day,
                                    admitted_at=initial_now,
                                    now_fn=clock_now,
                                    deadline=deadline,
                                    monotonic_fn=monotonic_fn,
                                    registry=registry,
                                    renderers=renderers,
                                    health_observer=health_observer,
                                )
                            else:
                                factory = (
                                    delivery_factory or default_delivery_runtime
                                )
                                extra, delivery_error = _run_supervised_delivery(
                                    db,
                                    day,
                                    admitted_at=initial_now,
                                    deadline=deadline,
                                    factory=factory,
                                )
                            deliveries.extend(extra)
    return replace(
        outcome,
        deliveries=tuple(deliveries),
        delivery_error=delivery_error,
    )


__all__ = [
    "CheckOutcome",
    "DEFAULT_SCHEDULED_TIMEOUT_SECONDS",
    "DeliveryRuntime",
    "build_scheduled_request",
    "default_delivery_health_observer",
    "default_delivery_runtime",
    "default_scheduled_composition",
    "run_scheduled_check",
]
