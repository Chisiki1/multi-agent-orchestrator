"""Distribution-layer selector for the self-improvement playbook.

Only entries already promoted to the distribution layer (tier
``playbook``/``skill``) are eligible.  Selection is by the unit's type and
keyword overlap, capped so the whole playbook is never injected into a
seat's context.

The unit-type vocabulary is fixed by configuration; stored values are
normalized through a configuration mapping table before use.
"""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

from config import get_config

# Initial defaults for selection: the stop-word set, the per-unit cap
# (``limit`` in :func:`select_for_unit`), and the type-match bonus (+10 in
# the scoring below) are starting values a deployment can tune.
STOP = {"the", "and", "for", "with", "this", "that"}


def _entries(path: Path) -> dict:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data.get("entries") or {}


def normalize_unit_type(value) -> str:
    """Map a stored/spoken unit type to the fixed vocabulary or raise."""
    cfg = get_config()
    v = str(value if value is not None else "").strip().lower()
    if v in cfg.unit_types:
        return v
    if v in cfg.legacy_unit_type_map:
        return cfg.legacy_unit_type_map[v]
    raise ValueError(f"unknown unit_type: {value!r}")


def _try_normalize(value):
    try:
        return normalize_unit_type(value)
    except ValueError:
        return None


def infer_unit_type(order_text: str) -> str:
    """Provisional unit type from the order text.  Always a vocabulary value.

    Keyword rules come from configuration and are applied top-to-bottom
    (first match wins); the fallback is the first configured type that is
    not a special-purpose one -- ``feature`` when present.
    """
    cfg = get_config()
    low = (order_text or "").lower()
    for unit_type, keywords in cfg.unit_type_keywords:
        if any(k.lower() in low for k in keywords):
            return unit_type
    return "feature" if "feature" in cfg.unit_types else cfg.unit_types[0]


def _tokens(text: str) -> set[str]:
    return {t for t in re.findall(r"[A-Za-z0-9_]{3,}", (text or "").lower())
            if t not in STOP}


def select_for_unit(path: Path, unit_type: str, order_text: str,
                    limit: int = 3, stage: str | None = None) -> list[dict]:
    """Pick at most ``limit`` distribution-tier lessons relevant to a unit."""
    reg = _entries(path)
    want = _try_normalize(unit_type)
    order_tokens = _tokens(order_text)
    scored = []
    for i, v in reg.items():
        if v.get("tier") not in ("playbook", "skill"):
            continue
        stages = v.get("stages")
        if isinstance(stages, list) and stage is not None and stage not in stages:
            continue
        types = [_try_normalize(t) for t in (v.get("unit_types") or [])]
        types = [t for t in types if t]
        type_hit = bool(want) and want in types
        body = " ".join(str(v.get(k) or "") for k in ("condition", "action", "reason"))
        overlap = len(order_tokens & _tokens(body))
        if not type_hit and overlap == 0:
            continue
        score = (10 if type_hit else 0) + overlap
        scored.append((score, i, v))
    scored.sort(key=lambda x: (-x[0], x[1]))
    out = []
    for _, i, v in scored[:limit]:
        out.append({"id": i, "tier": v.get("tier"),
                    "condition": v.get("condition"), "action": v.get("action"),
                    "reason": v.get("reason"),
                    "unit_types": v.get("unit_types") or [],
                    "stages": v.get("stages")})
    return out


def injection_block(entries: list[dict]) -> str:
    """Render selected lessons as a prompt block (never the whole registry)."""
    if not entries:
        return ""
    lines = ["Distributed lessons (only those relevant to this unit's type):"]
    for e in entries:
        lines.append(f"- [{e['id']}] condition: {e.get('condition')} / "
                     f"action: {e.get('action')} / reason: {e.get('reason')}")
    return "\n".join(lines) + "\n\n"


def provisional_block(events: list[dict]) -> str:
    """Render captured provisional rejections for one unit as a separate block.

    The block is clearly marked as provisional and is distinct from the
    distribution-lesson block, so seats can tell them apart.
    """
    if not events:
        return ""
    lines = ["Provisional lessons (rejections captured earlier in this unit; "
             "not yet confirmed):"]
    for e in events:
        stage = e.get("stage") or "?"
        cat = e.get("reason_category") or "?"
        text = str(e.get("text") or "").strip().splitlines()
        what = text[0] if text else ""
        lines.append(f"- [provisional] stage={stage} category={cat}: {what}")
    return "\n".join(lines) + "\n\n"


def registry_sha(path: Path) -> str | None:
    try:
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()
    except OSError:
        return None
