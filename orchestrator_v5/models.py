"""Small, JSON-serializable vocabulary for the v5 orchestrator.

Only IDs, hashes, counters and short references belong in graph state.  Artifact
bodies live in files managed by store.ArtifactStore.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class WorkKind(str, Enum):
    INVESTIGATION = "investigation"
    IMPLEMENTATION = "implementation"
    REVIEW = "review"
    OPERATION = "operation"
    DOCUMENT = "document"


class TaskSize(str, Enum):
    SMALL = "small"
    NORMAL = "normal"
    LARGE = "large"


class Role(str, Enum):
    PLANNER = "planner"
    IMPLEMENTER = "implementer"
    VERIFIER = "verifier"
    RESEARCHER = "researcher"
    DISTILLER = "distiller"


def role_for_work_kind(work_kind: str) -> str:
    if work_kind == WorkKind.INVESTIGATION.value:
        return Role.RESEARCHER.value
    if work_kind == WorkKind.REVIEW.value:
        return Role.VERIFIER.value
    return Role.IMPLEMENTER.value


_TOTAL_KEYS = ("total", "totalTokens", "total_tokens")

_USAGE_KEY_MAP = {
    "totalTokens": "total",
    "inputTokens": "input",
    "outputTokens": "output",
    "cachedReadTokens": "cache_read",
    "cachedWriteTokens": "cache_write",
}


def normalize_usage(raw: dict | None) -> dict:
    """Map a seat driver's usage dict to the v5 vocabulary.

    A seat driver may write camelCase keys (totalTokens, inputTokens, ...).
    Without this mapping total_tokens() cannot see the total and its
    fallback sum counts the total a second time.
    """
    out: dict[str, Any] = {}
    for key, value in dict(raw or {}).items():
        out[_USAGE_KEY_MAP.get(key, key)] = value
    return out


@dataclass
class SeatResult:
    """Normalized return value of one seat call."""

    text: str = ""
    ok: bool = True
    usage: dict[str, int] = field(default_factory=dict)
    meta: dict[str, Any] = field(default_factory=dict)
    exit_code: int | None = 0

    def total_tokens(self) -> int:
        usage = self.usage or {}
        for key in _TOTAL_KEYS:
            total = usage.get(key)
            if isinstance(total, (int, float)) and not isinstance(total, bool):
                return int(total)
        return int(sum(v for k, v in usage.items()
                       if k not in _TOTAL_KEYS
                       and isinstance(v, (int, float)) and not isinstance(v, bool)))


@dataclass(frozen=True)
class SeatProfile:
    """A pre-assigned model for a role.  There is no per-task model router."""

    role: str
    seat: str
    model: str
    reasoning_effort: str = "high"
    timeout_seconds: int = 900

    def as_dict(self) -> dict[str, Any]:
        return {
            "role": self.role,
            "seat": self.seat,
            "model": self.model,
            "reasoning_effort": self.reasoning_effort,
            "timeout_seconds": self.timeout_seconds,
        }


@dataclass(frozen=True)
class HostDecision:
    """The only decision shape accepted from a host at an interrupt."""

    id: str
    decision: str
    note: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {"id": self.id, "decision": self.decision, "note": self.note}
