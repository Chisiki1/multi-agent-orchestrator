"""Small, deterministic recovery primitives.

These are intentionally generic: classify an error, retry only transient ones,
write a heartbeat, and make side-effect keys idempotent.
"""
from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, TypeVar

T = TypeVar("T")

TRANSIENT_NAMES = {"TimeoutError", "ConnectionError", "TransientSeatError",
                   "SeatTransientError", "RateLimitError"}
SEAT_NAMES = {"SeatError", "SeatTimeout", "SeatCrash", "StalledSeatError"}


class SeatTransientError(RuntimeError):
    pass


class SeatFailedError(RuntimeError):
    pass


def classify_exception(exc: BaseException) -> str:
    name = type(exc).__name__
    text = str(exc).lower()
    if name in TRANSIENT_NAMES or "timeout" in name.lower() or "rate limit" in text:
        return "transient"
    if name in SEAT_NAMES or "seat" in name.lower() or "acp" in text:
        return "seat_failure"
    if isinstance(exc, (FileNotFoundError, PermissionError, OSError)):
        return "environment"
    if isinstance(exc, (ValueError, TypeError, KeyError, AssertionError)):
        return "invariant"
    return "unknown"


@dataclass(frozen=True)
class RetryPolicy:
    max_attempts: int = 2
    base_seconds: float = 0.5
    max_seconds: float = 4.0

    def delay(self, attempt: int) -> float:
        return min(self.max_seconds, self.base_seconds * (2 ** max(0, attempt - 1)))


def retry_call(fn: Callable[[], T], policy: RetryPolicy | None = None,
               *, sleep: Callable[[float], None] = time.sleep) -> T:
    policy = policy or RetryPolicy()
    last: BaseException | None = None
    for attempt in range(1, policy.max_attempts + 1):
        try:
            return fn()
        except Exception as exc:  # noqa: BLE001 - classification decides
            last = exc
            if classify_exception(exc) != "transient" or attempt >= policy.max_attempts:
                raise
            sleep(policy.delay(attempt))
    assert last is not None
    raise last


class Heartbeat:
    def __init__(self, unit_dir: str | os.PathLike):
        self.path = Path(unit_dir) / "heartbeat.json"

    def write(self, stage: str, *, extra: dict | None = None, now: float | None = None) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        rec = {"stage": stage, "t": time.time() if now is None else float(now)}
        if extra:
            rec.update(extra)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(rec, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, self.path)

    def read(self) -> dict | None:
        try:
            obj = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return obj if isinstance(obj, dict) else None

    def stale(self, *, stale_seconds: float = 900.0, now: float | None = None) -> bool:
        rec = self.read()
        if not rec or not isinstance(rec.get("t"), (int, float)):
            return True
        now = time.time() if now is None else now
        return float(now) - float(rec["t"]) > stale_seconds


def idempotency_key(unit_id: str, action: str, subject: str = "") -> str:
    import hashlib
    return hashlib.sha256(f"{unit_id}\0{action}\0{subject}".encode("utf-8")).hexdigest()


def write_stop_report(unit_dir: str | os.PathLike, state: dict) -> dict:
    """Persist the facts a human/host needs to decide what happens next."""
    path = Path(unit_dir) / "stop_report.json"
    report = {
        "unit_id": state.get("unit_id"),
        "stage": state.get("stage"),
        "round": state.get("round", 1),
        "stop_reason": state.get("stop_reason"),
        "status": state.get("status"),
        "issues": state.get("issues") or {},
        "budget_used": state.get("budget_used") or {},
        "pending_decision": state.get("pending_decision"),
        "artifacts": state.get("artifacts") or [],
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)
    return report
