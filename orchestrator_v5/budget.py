"""Budget checks.  Wall-clock is measured from a caller-supplied timestamp."""
from __future__ import annotations

from typing import Any


def zero_usage() -> dict[str, int]:
    return {"tokens": 0, "seat_calls": 0, "artifact_bytes": 0}


def add_usage(usage: dict | None, *, tokens: int = 0, seat_calls: int = 0,
              artifact_bytes: int = 0) -> dict:
    out = dict(usage or {})
    out["tokens"] = int(out.get("tokens", 0)) + int(tokens)
    out["seat_calls"] = int(out.get("seat_calls", 0)) + int(seat_calls)
    out["artifact_bytes"] = int(out.get("artifact_bytes", 0)) + int(artifact_bytes)
    return out


def exceeded(limits: dict | None, usage: dict | None, started_at: float,
             now: float) -> list[str]:
    limits = limits or {}
    usage = usage or {}
    out: list[str] = []
    wall = float(now) - float(started_at)
    if wall > float(limits.get("max_wall_seconds", float("inf"))):
        out.append("wall_seconds")
    if int(usage.get("tokens", 0)) > int(limits.get("max_tokens", 10 ** 18)):
        out.append("tokens")
    if int(usage.get("seat_calls", 0)) > int(limits.get("max_seat_calls", 10 ** 18)):
        out.append("seat_calls")
    if int(usage.get("artifact_bytes", 0)) > int(limits.get("max_artifact_bytes", 10 ** 18)):
        out.append("artifact_bytes")
    return out


def status(limits: dict | None, usage: dict | None, started_at: float,
           now: float) -> dict:
    return {
        "usage": dict(usage or zero_usage()),
        "limits": dict(limits or {}),
        "wall_seconds": max(0.0, float(now) - float(started_at)),
        "exceeded": exceeded(limits, usage, started_at, now),
    }
