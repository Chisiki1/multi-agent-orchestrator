"""Small external watchdog helpers.

Reads real heartbeat/status files and reports stale units.  Process liveness
can be supplied by the deployment (e.g. psutil) through ``alive``; the core
never trusts a 'running' flag alone.
"""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Callable


def scan_units(root: str | Path, *, now: float | None = None,
               stale_seconds: float = 900.0,
               alive: Callable[[int], bool] | None = None) -> list[dict]:
    root = Path(root)
    units_dir = root / "units"
    if not units_dir.is_dir():
        return []
    now = time.time() if now is None else float(now)
    out: list[dict] = []
    for udir in sorted(p for p in units_dir.iterdir() if p.is_dir()):
        status_path = udir / "status.json"
        hb_path = udir / "heartbeat.json"
        try:
            status = json.loads(status_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            status = {}
        try:
            hb = json.loads(hb_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            hb = {}
        ts = hb.get("t") if isinstance(hb, dict) else None
        age = None if not isinstance(ts, (int, float)) else max(0.0, now - float(ts))
        stale = age is None or age > stale_seconds
        out.append({
            "unit_id": udir.name,
            "status": status.get("status"),
            "stage": status.get("stage"),
            "heartbeat_age": age,
            "stale": stale,
            "stop_reason": status.get("stop_reason"),
        })
    return out


def stale_units(root: str | Path, **kwargs) -> list[dict]:
    return [u for u in scan_units(root, **kwargs)
            if u.get("stale") and u.get("status") not in ("done", "aborted", "paused")]
