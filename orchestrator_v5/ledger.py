"""Issue ledger and deterministic escalation.

The old implementation used a trailing list and cleared it whenever an
intermediate integrate pass succeeded.  This ledger is keyed by a stable
fingerprint and is never cleared by a partial success.
"""
from __future__ import annotations

import hashlib
import json
from typing import Any


def fingerprint(reason: str, subjects: list[str] | None = None) -> str:
    payload = [str(reason), sorted({str(x) for x in (subjects or []) if str(x)})]
    return hashlib.sha256(json.dumps(payload, ensure_ascii=False,
                                     separators=(",", ":")).encode("utf-8")).hexdigest()


def open_issues(issues: dict) -> list[dict]:
    return [v for v in (issues or {}).values()
            if isinstance(v, dict) and v.get("status") == "open"]


def record_failure(issues: dict | None, reason: str, subjects: list[str] | None,
                   round_no: int, *, owner: str = "implement") -> tuple[dict, str, dict]:
    """Increment the issue for this fingerprint.  Never reset on a partial pass."""
    out = dict(issues or {})
    fp = fingerprint(reason, subjects)
    old = out.get(fp)
    if isinstance(old, dict) and old.get("status") == "open":
        rec = dict(old)
        rec["attempts"] = int(old.get("attempts", 0)) + 1
        rec["last_round"] = int(round_no)
    else:
        rec = {
            "fingerprint": fp,
            "reason": str(reason),
            "subjects": sorted({str(x) for x in (subjects or [])}),
            "owner": owner,
            "attempts": 1,
            "status": "open",
            "first_round": int(round_no),
            "last_round": int(round_no),
        }
    out[fp] = rec
    return out, fp, rec


def resolve(issues: dict | None, fp: str) -> dict:
    out = dict(issues or {})
    rec = out.get(fp)
    if isinstance(rec, dict):
        rec = dict(rec)
        rec["status"] = "resolved"
        out[fp] = rec
    return out


def escalation_target(attempts: int, *, max_attempts: int = 5) -> str:
    """Return work / plan / host_decision for an issue attempt count.

    Attempt 1 is an implementation rework.  Attempts 2..max_attempts-1 get a
    planning pass.  Once the cap is reached, a human/host decision is required.
    """
    if attempts <= 1:
        return "work"
    if attempts >= max_attempts:
        return "host_decision"
    return "plan"


def unresolved_count(issues: dict | None) -> int:
    return len(open_issues(issues or {}))


def summary(issues: dict | None) -> dict:
    items = list((issues or {}).values())
    return {
        "total": len(items),
        "open": sum(1 for x in items if x.get("status") == "open"),
        "resolved": sum(1 for x in items if x.get("status") == "resolved"),
        "max_attempts": max((int(x.get("attempts", 0)) for x in items
                             if isinstance(x, dict)), default=0),
    }
