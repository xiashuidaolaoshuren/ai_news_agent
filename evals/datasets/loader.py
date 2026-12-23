"""Load and validate JSONL benchmark datasets."""

from __future__ import annotations

import json
from pathlib import Path
from typing import TypeVar

from pydantic import BaseModel, ValidationError

from evals.models import AskCase, DigestCase, ResearchCase, RoutingCase, ToolAgentCase

_DATASETS_DIR = Path(__file__).resolve().parent
DEFAULT_ROUTING_DATASET = _DATASETS_DIR / "routing.jsonl"
DEFAULT_ASK_DATASET = _DATASETS_DIR / "ask_about_this.jsonl"
DEFAULT_DIGEST_DATASET = _DATASETS_DIR / "digest.jsonl"
DEFAULT_TOOL_AGENT_DATASET = _DATASETS_DIR / "tool_agent.jsonl"
DEFAULT_RESEARCH_DATASET = _DATASETS_DIR / "research.jsonl"

_T = TypeVar("_T", bound=BaseModel)


def _load_jsonl(path: Path, model_cls: type[_T]) -> list[_T]:
    if not path.is_file():
        raise FileNotFoundError(f"Dataset file not found: {path}")
    items: list[_T] = []
    seen_ids: set[str] = set()
    for lineno, raw_line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        line = raw_line.strip()
        if not line:
            continue
        try:
            payload = json.loads(line)
        except json.JSONDecodeError as exc:
            raise ValueError(f"Invalid JSON at {path}:{lineno}: {exc}") from exc
        try:
            item = model_cls.model_validate(payload)
        except ValidationError as exc:
            raise ValueError(f"Invalid case schema at {path}:{lineno}: {exc}") from exc
        case_id = getattr(item, "id", "")
        if case_id in seen_ids:
            raise ValueError(f"Duplicate case id {case_id!r} at {path}:{lineno}")
        seen_ids.add(case_id)
        items.append(item)
    return items


def load_routing_cases(path: Path = DEFAULT_ROUTING_DATASET) -> list[RoutingCase]:
    """Load Suite A routing cases from JSONL."""
    return _load_jsonl(path, RoutingCase)


def load_ask_cases(path: Path = DEFAULT_ASK_DATASET) -> list[AskCase]:
    """Load Suite D evidence-only Q&A cases from JSONL."""
    return _load_jsonl(path, AskCase)


def load_digest_cases(path: Path = DEFAULT_DIGEST_DATASET) -> list[DigestCase]:
    """Load Suite B digest workflow cases from JSONL."""
    return _load_jsonl(path, DigestCase)


def load_tool_agent_cases(path: Path = DEFAULT_TOOL_AGENT_DATASET) -> list[ToolAgentCase]:
    """Load Suite C tool-agent follow-up cases from JSONL."""
    return _load_jsonl(path, ToolAgentCase)


def load_research_cases(path: Path = DEFAULT_RESEARCH_DATASET) -> list[ResearchCase]:
    """Load Suite E entry-bound research cases from JSONL."""
    return _load_jsonl(path, ResearchCase)
