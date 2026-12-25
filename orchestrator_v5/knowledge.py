"""Two-layer knowledge: append-only events and a small curated playbook.

No effect counters and no self-reported proof of use.  Promotion is an
explicit caller action that records its reason, and appends an evidence
reference when one is supplied.
"""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
import time
from pathlib import Path
from typing import Any, Iterable

from .store import EventLog


def _lesson_id(condition: str, action: str) -> str:
    raw = json.dumps([condition, action], ensure_ascii=False, separators=(",", ":"))
    return "L-" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


class Playbook:
    def __init__(self, path: str | os.PathLike):
        self.path = Path(path)
        self.entries: list[dict] = []
        self._load()

    def _load(self) -> None:
        try:
            obj = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self.entries = []
            return
        self.entries = list(obj.get("entries") or []) if isinstance(obj, dict) else []

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps({"version": 1, "entries": self.entries},
                             ensure_ascii=False, indent=2)
        fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=str(self.path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
            os.replace(tmp, self.path)
        finally:
            try:
                os.unlink(tmp)
            except OSError:
                pass

    def active(self) -> list[dict]:
        return [e for e in self.entries if e.get("status") == "active"]

    def add_candidate(self, *, condition: str, action: str, reason: str,
                      evidence_refs: Iterable[str], work_kinds: Iterable[str],
                      owner: str = "distiller") -> dict:
        for e in self.entries:
            if e.get("condition") == condition and e.get("action") == action:
                return e
        entry = {
            "id": _lesson_id(condition, action),
            "condition": condition,
            "action": action,
            "reason": reason,
            "evidence_refs": sorted(set(str(x) for x in evidence_refs)),
            "work_kinds": sorted(set(str(x) for x in work_kinds)),
            "status": "candidate",
            "owner": owner,
            "created_at": time.time(),
        }
        self.entries.append(entry)
        self.save()
        return entry

    def promote(self, lesson_id: str, *, evidence_ref: str | None = None,
                reason: str = "recurrence_or_verified") -> bool:
        for e in self.entries:
            if e.get("id") == lesson_id and e.get("status") == "candidate":
                e["status"] = "active"
                e["promoted_at"] = time.time()
                e["promotion_reason"] = reason
                if evidence_ref:
                    e.setdefault("evidence_refs", []).append(evidence_ref)
                self.save()
                return True
        return False

    def retire(self, lesson_id: str, reason: str) -> bool:
        for e in self.entries:
            if e.get("id") == lesson_id:
                e["status"] = "retired"
                e["retired_reason"] = reason
                self.save()
                return True
        return False

    def select(self, work_kind: str, limit: int = 3) -> list[dict]:
        out = [e for e in self.active()
               if not e.get("work_kinds") or work_kind in e.get("work_kinds", [])]
        return out[:max(0, limit)]


class KnowledgeManager:
    """Event log + playbook + deterministic candidate capture."""

    def __init__(self, root: str | os.PathLike):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.events = EventLog(self.root / "events.jsonl")
        self.playbook = Playbook(self.root / "playbook.json")

    def inject_for(self, work_kind: str, limit: int = 3) -> tuple[list[dict], str]:
        entries = self.playbook.select(work_kind, limit=limit)
        if not entries:
            return [], ""
        lines = ["## Playbook（前回までの学び）"]
        for e in entries:
            lines.append(f"- {e['condition']} → {e['action']}（理由: {e['reason']}）")
        return entries, "\n".join(lines) + "\n\n"

    def close_unit(self, state: dict, artifact_refs: list[dict]) -> dict:
        unit_id = state.get("unit_id")
        issues = state.get("issues") or {}
        open_issues = [v for v in issues.values()
                       if isinstance(v, dict) and v.get("status") == "open"]
        self.events.append(
            "unit_closed", unit_id=unit_id, status=state.get("status"),
            work_kind=state.get("work_kind"), size=state.get("task_size"),
            round=state.get("round", 1), open_issues=len(open_issues),
            budget_used=state.get("budget_used") or {},
        )
        # Deterministic, conservative candidate capture.  A real Distiller seat
        # may produce better text later; this guarantees every close leaves a
        # factual, attributable candidate without blocking on a model.
        for issue in open_issues:
            reason = str(issue.get("reason") or "unknown")
            kind = str(state.get("work_kind") or "implementation")
            evidence = [str(r.get("path")) for r in artifact_refs[-3:] if r.get("path")]
            self.playbook.add_candidate(
                condition=f"{kind} の検証で {reason} が再発したとき",
                action="同じ fingerprint の指摘を直す前に、凍結した受け入れ条件と独立検証の根拠を再確認する",
                reason="同じ検証失敗がこの unit の Issue Ledger に残った",
                evidence_refs=evidence,
                work_kinds=[kind],
            )
        return {"open_issues": len(open_issues), "events": str(self.events.path)}
