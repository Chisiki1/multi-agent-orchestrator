"""Standalone judgment logic for the orchestrator.

This module is importable with the standard library only (no graph or
agent-protocol dependencies).  It contains the pure functions and small
ledgers the graph and the agent server wire to; value-range checks live
here while gate evidence stays in the graph.

Nothing in this module decides whether an answer is *good*; it decides
where work should start and who owns a defect, from the real artifacts on
disk.  Seat names, producer profiles and other deployment vocabulary come
from :mod:`config`.
"""
from __future__ import annotations

import ast
import difflib
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from config import get_config

# ---------------------------------------------------------------- vocabulary
DESIGN_MODES = ("fresh", "delta", "adopt")
RESEARCH_DEPTHS = ("none", "light", "standard", "thorough")
RESEARCH_OWNERS = ("organize", "design", "implement")
REUSE_ROLES = ("design", "tests", "deliverable")
CAPABILITY_STATES = ("verified", "configured_unverified", "unverified")
LOOKUP_STATUSES = ("found", "not_found", "tool_unavailable")
DELIVERABLE_KINDS = ("code", "document")
DELEGATED_LOOKUP_FILE = "delegated-lookup.json"
SPLIT_LEDGER = "split-runs.jsonl"
SPLIT_OUTCOMES = ("pass", "fail", "timeout", "no_tests")
SEED_NAMES = ("design.md", "test_unit.py", "coverage.json")
STRUCTURAL_CALLS = ("ast.parse", "ast.walk", "inspect.getsource",
                    "inspect.getsourcelines")
# Escalation: when the same failure fingerprint has already been sent to the
# owning stage, the next routing step moves one rung up this ladder.
ESCALATION_LADDER = {"implement": "design", "design": "organize",
                     "organize": "adjudicate", "review": "adjudicate",
                     "adjudicate": "adjudicate"}


def _producers() -> tuple[str, ...]:
    return get_config().producers


# ---------------------------------------------------------------- research
def default_research_depth(triage: dict) -> str:
    """Pick the external-collection population from triage (not a hard cap)."""
    triage = triage or {}
    ut = triage.get("unit_type")
    ambiguity = triage.get("ambiguity")
    volume = triage.get("design_volume")
    tags = triage.get("tags") or []
    if ut == "research" and ambiguity == "high" and volume == "detailed":
        return "thorough"
    if ut == "research" or ambiguity == "high":
        return "standard"
    if "external_freshness" in tags or ut in ("feature", "ops"):
        return "light"
    return "none"


def default_research_owner(triage: dict, depth: str) -> str | None:
    if depth == "none":
        return None
    ut = (triage or {}).get("unit_type")
    if ut in ("bugfix", "ops", "smoke"):
        return "implement"
    return "design"


def assign_lookup_owner(stage: str, depth: str, capabilities: dict) -> dict:
    """Who performs external lookups for a stage.

    The stage's own seat does it when its external capability is verified;
    otherwise the work is delegated to the first verified seat, or to the
    host when no seat is verified.
    """
    cfg = get_config()
    if stage not in cfg.stage_seat:
        raise ValueError(f"unknown stage: {stage}")
    if depth == "none":
        return {"seat": None, "delegated": False}
    caps = capabilities or {}
    own = cfg.stage_seat[stage]
    if caps.get(own) == "verified":
        return {"seat": own, "delegated": False}
    for seat in cfg.seat_priority:
        if caps.get(seat) == "verified":
            return {"seat": seat, "delegated": True}
    return {"seat": "host", "delegated": True}


def load_seat_capabilities(path) -> dict:
    """Read the seat-capability registry; unknown seats default unverified."""
    cfg = get_config()
    seats = {name: "unverified" for name in cfg.seats}
    try:
        obj = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return seats
    raw = obj.get("seats") if isinstance(obj, dict) else None
    if not isinstance(raw, dict):
        return seats
    for seat, info in raw.items():
        state = info.get("external") if isinstance(info, dict) else None
        seats[seat] = state if state in CAPABILITY_STATES else "unverified"
    return seats


def observe_capability(current: str, observed_ok: bool) -> str:
    """Fold one observed lookup outcome into a capability state."""
    if observed_ok:
        return "verified"
    return current if current in CAPABILITY_STATES else "unverified"


# ---------------------------------------------------------------- stage plan
def default_stage_plan(triage: dict) -> dict:
    triage = triage or {}
    unit_type = triage.get("unit_type")
    producers = _producers()
    producer = producers[-1] if (unit_type == "research" and len(producers) > 1) \
        else producers[0]
    depth = default_research_depth(triage)
    return {
        "producer": producer,
        "design_mode": "fresh",
        "reuse": [],
        "research": {"depth": depth, "targets": [],
                     "owner": default_research_owner(triage, depth)},
        "design_views": 2 if triage.get("ambiguity") == "high" else 0,
        "work_packages": triage.get("design_volume") in ("standard", "detailed"),
        "reason": "",
    }


_STAGE_PLAN_KEYS = ("producer", "design_mode", "reuse", "research",
                    "design_views", "work_packages", "reason")
_HEX64 = re.compile(r"^[0-9a-fA-F]{64}$")


def _find_fence_block(text: str, label: str) -> str | None:
    """Return the body of the last ```<label> fenced block, or None."""
    lines = (text or "").splitlines()
    start_re = re.compile(r"^```" + re.escape(label) + r"[ \t]*$")
    end_re = re.compile(r"^```[ \t]*$")
    blocks: list[str] = []
    i = 0
    while i < len(lines):
        if start_re.match(lines[i]):
            j = i + 1
            body: list[str] = []
            closed = False
            while j < len(lines):
                if end_re.match(lines[j]):
                    closed = True
                    break
                body.append(lines[j])
                j += 1
            if not closed:
                return None
            blocks.append("\n".join(body))
            i = j + 1
        else:
            i += 1
    if not blocks:
        return None
    return blocks[-1]


def _valid_reuse_item(item) -> bool:
    if not isinstance(item, dict):
        return False
    path = item.get("path")
    if not isinstance(path, str) or not os.path.isabs(path):
        return False
    sha = item.get("sha256")
    if not isinstance(sha, str) or not _HEX64.match(sha):
        return False
    if item.get("role") not in REUSE_ROLES:
        return False
    return True


def parse_stage_plan(plan_text: str, triage: dict) -> tuple[dict, list[str]]:
    """Parse a ```stage_plan fence, validating values and returning problems.

    Any override of a default must carry a non-empty ``reason``; an
    ``adopt`` design mode requires a verified reuse item to adopt from.
    """
    default = default_stage_plan(triage)
    raw = _find_fence_block(plan_text, "stage_plan")
    if raw is None:
        return default, []
    try:
        obj = json.loads(raw)
    except ValueError as e:
        return default, [f"stage_plan invalid JSON: {e}"]
    if not isinstance(obj, dict):
        return default, ["stage_plan is not a JSON object"]

    problems: list[str] = []
    plan = json.loads(json.dumps(default))
    for key in obj:
        if key not in _STAGE_PLAN_KEYS:
            problems.append(f"stage_plan key not allowed: {key}")

    if "producer" in obj:
        if obj["producer"] in _producers():
            plan["producer"] = obj["producer"]
        else:
            problems.append(f"stage_plan producer out of range: {obj['producer']!r}")
    if "design_mode" in obj:
        if obj["design_mode"] in DESIGN_MODES:
            plan["design_mode"] = obj["design_mode"]
        else:
            problems.append(f"stage_plan design_mode out of range: {obj['design_mode']!r}")
    if "design_views" in obj:
        v = obj["design_views"]
        if isinstance(v, bool) or not isinstance(v, int) or v < 0:
            problems.append(f"stage_plan design_views invalid: {v!r}")
        else:
            plan["design_views"] = v
    if "work_packages" in obj:
        v = obj["work_packages"]
        if not isinstance(v, bool):
            problems.append(f"stage_plan work_packages invalid: {v!r}")
        else:
            plan["work_packages"] = v
    if "reason" in obj:
        if isinstance(obj["reason"], str):
            plan["reason"] = obj["reason"]
        else:
            problems.append("stage_plan reason must be a string")

    if "reuse" in obj:
        v = obj["reuse"]
        if not isinstance(v, list):
            problems.append("stage_plan reuse must be a list")
        else:
            kept = []
            for item in v:
                if _valid_reuse_item(item):
                    kept.append(item)
                else:
                    problems.append(f"stage_plan reuse item invalid: {item!r}")
            plan["reuse"] = kept

    if "research" in obj:
        r = obj["research"]
        if not isinstance(r, dict):
            problems.append("stage_plan research must be an object")
        else:
            if "depth" in r:
                if r["depth"] in RESEARCH_DEPTHS:
                    plan["research"]["depth"] = r["depth"]
                else:
                    problems.append(f"stage_plan research.depth out of range: {r['depth']!r}")
            if "owner" in r:
                if r["owner"] in RESEARCH_OWNERS:
                    plan["research"]["owner"] = r["owner"]
                else:
                    problems.append(f"stage_plan research.owner out of range: {r['owner']!r}")
            if "targets" in r:
                t = r["targets"]
                if isinstance(t, list) and all(isinstance(x, str) for x in t):
                    plan["research"]["targets"] = list(t)
                else:
                    problems.append("stage_plan research.targets must be a string list")

    if plan["design_mode"] == "adopt" and not any(
            it.get("role") in ("design", "tests") for it in plan["reuse"]):
        problems.append("stage_plan adopt requires reuse with role design or tests")

    if not (plan.get("reason") or "").strip():
        changed = (
            plan["producer"] != default["producer"]
            or plan["research"]["depth"] != default["research"]["depth"]
            or plan["research"]["owner"] != default["research"]["owner"]
            or plan["design_views"] != default["design_views"]
            or plan["work_packages"] != default["work_packages"]
        )
        if changed:
            problems.append("stage_plan override without reason")
    return plan, problems


def seat_for(stage: str, plan: dict) -> str:
    """Resolve the seat that runs a stage under a stage plan."""
    cfg = get_config()
    if stage == "implement":
        producer = (plan or {}).get("producer")
        return cfg.producer_seat.get(producer, cfg.stage_seat.get("implement", ""))
    return cfg.stage_seat.get(stage, cfg.stage_seat.get("review", ""))


# ---------------------------------------------------------------- ledger / reuse
def stage_key(stage: str, template_version: str, input_sha256s: list[str],
              seat: str) -> str:
    """Content key for a stage invocation: same inputs -> same key."""
    payload = [stage, template_version, sorted(input_sha256s or []), seat]
    return hashlib.sha256(json.dumps(payload).encode("utf-8")).hexdigest()


def _sha_file(path) -> str | None:
    try:
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()
    except OSError:
        return None


class StageLedger:
    """Append-only JSONL ledger of stage results and accepted outputs."""

    def __init__(self, path):
        self.path = Path(path)

    def _read(self) -> list[dict]:
        try:
            text = self.path.read_text(encoding="utf-8")
        except OSError:
            return []
        rows = []
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if isinstance(obj, dict):
                rows.append(obj)
        return rows

    def _append(self, obj: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.path, "a", encoding="utf-8") as f:
            f.write(json.dumps(obj, ensure_ascii=False) + "\n")
            f.flush()
            os.fsync(f.fileno())

    def record(self, key: str, *, unit: str, thread: str, stage: str,
               outputs: list[dict]) -> None:
        self._append({"type": "record", "key": key, "unit": unit,
                      "thread": thread, "stage": stage, "outputs": outputs})

    def accept(self, outputs: list[dict], *, unit: str) -> None:
        self._append({"type": "accept", "unit": unit, "outputs": outputs})

    def is_accepted(self, path, sha256: str) -> bool:
        p = str(path)
        for row in self._read():
            if row.get("type") != "accept":
                continue
            for out in row.get("outputs") or []:
                if str(out.get("path")) == p and out.get("sha256") == sha256:
                    return True
        return False

    def lookup(self, key: str) -> list[dict] | None:
        """Latest recorded outputs for a key, only if files still match."""
        latest = None
        for row in self._read():
            if row.get("type") == "record" and row.get("key") == key:
                latest = row
        if latest is None:
            return None
        outputs = list(latest.get("outputs") or [])
        for out in outputs:
            current = _sha_file(out.get("path"))
            if current is None or current != out.get("sha256"):
                return None
        return outputs


def verify_reuse(items: list[dict], ledger: StageLedger):
    """Split reuse candidates into (accepted, rejected-with-reason).

    An item is reusable only when the file still exists, its hash still
    matches the declaration, and that exact content was accepted before.
    """
    accepted: list[dict] = []
    rejected: list[dict] = []
    for item in items or []:
        path = item.get("path")
        sha = item.get("sha256")
        current = _sha_file(path) if path else None
        if current is None:
            rejected.append({"item": item, "reason": "missing"})
        elif current != sha:
            rejected.append({"item": item, "reason": "sha256_mismatch"})
        elif not ledger.is_accepted(path, sha):
            rejected.append({"item": item, "reason": "not_accepted"})
        else:
            accepted.append(item)
    return accepted, rejected


def decide_design_mode(requested: str, verified_reuse: list[dict], *,
                       reentry: bool, has_prior: bool) -> str:
    if any(it.get("role") in ("design", "tests") for it in verified_reuse or []):
        return "adopt"
    if reentry and has_prior:
        return "delta"
    return "fresh"


# ---------------------------------------------------------------- work packages
def check_work_packages(packages: list[dict], test_names: set[str]) -> list[str]:
    """Validate a work-package split: unique ids, disjoint paths, acyclic
    dependencies, and every test covered by some package."""
    problems: list[str] = []
    packages = packages or []
    ids = [p.get("id") for p in packages]
    if len(ids) != len(set(ids)):
        problems.append("work package id duplicated")
    seen_paths: dict[str, str] = {}
    for p in packages:
        pid = p.get("id")
        for path in p.get("paths") or []:
            if not isinstance(path, str) or not os.path.isabs(path):
                problems.append(f"work package {pid}: path not absolute: {path!r}")
            key = str(path)
            if key in seen_paths and seen_paths[key] != pid:
                problems.append(f"work package paths overlap: {key}")
            seen_paths[key] = pid
    known = set(ids)
    for p in packages:
        for dep in list(p.get("depends_on") or []):
            if dep not in known:
                problems.append(
                    f"work package {p.get('id')}: unknown dependency {dep!r}")
    try:
        package_waves(packages)
    except ValueError:
        problems.append("work package dependency cycle")
    covered: set[str] = set()
    for p in packages:
        covered.update(p.get("tests") or [])
    for name in sorted(set(test_names or []) - covered):
        problems.append(f"test not covered by any work package: {name}")
    return problems


def package_waves(packages: list[dict]) -> list[list[str]]:
    """Topological waves of package ids; raises ValueError on a cycle."""
    packages = packages or []
    deps = {p.get("id"): set(p.get("depends_on") or []) for p in packages}
    remaining = set(deps)
    waves: list[list[str]] = []
    done: set[str] = set()
    while remaining:
        ready = sorted(pid for pid in remaining if deps[pid] <= done)
        if not ready:
            raise ValueError("work package dependency cycle")
        waves.append(ready)
        done.update(ready)
        remaining -= set(ready)
    return waves


# ---------------------------------------------------------------- failure routing
def failure_fingerprint(category: str, subjects) -> str:
    payload = [category, sorted(set(subjects or []))]
    return hashlib.sha256(json.dumps(payload).encode("utf-8")).hexdigest()


def owner_stage(category: str, *, reason_class: str | None = None,
                review_target: str | None = None,
                producing_stage: str | None = None) -> str:
    """The stage that owns a failure category."""
    if category in ("impl_bug", "scope_violation"):
        return "implement"
    if category == "test_defect":
        return "design"
    if category == "spec_mismatch":
        if reason_class == "deliverable_missing":
            return "implement"
        if review_target == "plan":
            return "organize"
        return "design"
    if category == "handoff_invalid":
        if not producing_stage:
            raise ValueError("handoff_invalid requires producing_stage")
        return producing_stage
    raise ValueError(f"unknown failure category: {category}")


#: Reason classes that mean "the deliverable did not change".  For these,
#: the fingerprint is taken over the unchanged subjects alone (see
#: :func:`unchanged_fingerprint`), so extra subjects accumulated in a
#: rejection batch cannot change the fingerprint and defeat escalation.
UNCHANGED_REASON_CLASSES = ("live_unchanged", "unchanged", "no_change")


def _normalize_unchanged_subject(subject) -> str:
    """Reduce one unchanged subject to the stable thing that did not change.

    Accepts a bare path, a ``"unchanged live file: <path>"`` style problem
    string, or a mapping with a ``path`` / ``subject`` field.  Volatile
    decoration (round numbers, problem wording) is dropped.
    """
    if isinstance(subject, dict):
        subject = subject.get("path") or subject.get("subject") or ""
    text = str(subject or "").strip()
    if ":" in text and "unchanged" in text.split(":", 1)[0].lower():
        text = text.split(":", 1)[1].strip()
    return text


def unchanged_fingerprint(subjects) -> str:
    """Fingerprint of a no-change failure, over its unchanged subjects only.

    The same set of unchanged paths always yields the same fingerprint,
    regardless of what other subjects the surrounding rejection batch
    carried, so a repeated no-change round trip is recognised as the
    *same* failure by :func:`route_failure` and climbs the ladder.
    """
    normalized = sorted({_normalize_unchanged_subject(s)
                         for s in (subjects or [])} - {""})
    return failure_fingerprint("unchanged", normalized)


def route_failure(category: str, subjects, history: list[dict],
                  **owner_kwargs) -> dict:
    """Route a failure to its owner; the same fingerprint already sent to
    that owner escalates one rung instead of looping.

    A no-change failure (``reason_class`` in
    :data:`UNCHANGED_REASON_CLASSES`, or explicit ``unchanged_subjects``)
    is fingerprinted over the unchanged subjects alone, so the review /
    send-back path escalates on a repeated unchanged result exactly like
    any other repeated fingerprint.  The graph side only has to record
    the unchanged result in the failure history (fingerprint + sent_to);
    this function does the rest.
    """
    unchanged_subjects = owner_kwargs.pop("unchanged_subjects", None)
    is_unchanged = unchanged_subjects is not None or (
        owner_kwargs.get("reason_class") in UNCHANGED_REASON_CLASSES
        or category in UNCHANGED_REASON_CLASSES)
    candidate = owner_stage(category, **owner_kwargs)
    if is_unchanged:
        fp = unchanged_fingerprint(
            unchanged_subjects if unchanged_subjects is not None else subjects)
    else:
        fp = failure_fingerprint(category, subjects)
    sent = {(h.get("fingerprint"), h.get("sent_to")) for h in (history or [])
            if isinstance(h, dict)}
    if is_unchanged:
        # History rows written before unchanged fingerprinting (or by a
        # caller that stored the raw subjects) still count as the same
        # failure when their recorded subjects normalise to this one.
        for h in history or []:
            if isinstance(h, dict) and h.get("subjects"):
                sent.add((unchanged_fingerprint(h["subjects"]),
                          h.get("sent_to")))
    escalated = False
    while (fp, candidate) in sent:
        nxt = ESCALATION_LADDER.get(candidate, "adjudicate")
        if nxt == candidate:
            break
        candidate = nxt
        escalated = True
    return {"next": candidate, "fingerprint": fp, "escalated": escalated,
            "unchanged": bool(is_unchanged)}


# ---------------------------------------------------------------- deliverables
class DeliverableError(ValueError):
    """Raised when a ```deliverable declaration is malformed."""


def find_deliverable(text: str) -> dict | None:
    """Parse the single ```deliverable fenced JSON declaration in a text.

    Returns {"kind", "paths", "data_modules"} with absolute paths, or None
    when no declaration is present.  Malformed declarations raise
    DeliverableError rather than being silently ignored.
    """
    lines = (text or "").splitlines()
    start_re = re.compile(r"^```deliverable[ \t]*$")
    end_re = re.compile(r"^```[ \t]*$")
    blocks: list[str] = []
    i = 0
    while i < len(lines):
        if start_re.match(lines[i]):
            j = i + 1
            body: list[str] = []
            closed = False
            while j < len(lines):
                if end_re.match(lines[j]):
                    closed = True
                    break
                body.append(lines[j])
                j += 1
            if not closed:
                raise DeliverableError("unterminated deliverable block")
            blocks.append("\n".join(body))
            i = j + 1
        else:
            i += 1
    if not blocks:
        return None
    if len(blocks) > 1:
        raise DeliverableError("multiple deliverable blocks")
    try:
        obj = json.loads(blocks[0])
    except ValueError as e:
        raise DeliverableError(f"invalid deliverable JSON: {e}") from e
    if not isinstance(obj, dict):
        raise DeliverableError("deliverable is not a JSON object")
    kind = obj.get("kind")
    if kind not in DELIVERABLE_KINDS:
        raise DeliverableError(f"missing or unknown deliverable kind: {kind!r}")
    raw_paths: list = []
    if obj.get("path") is not None:
        raw_paths.append(obj.get("path"))
    paths_val = obj.get("paths", [])
    if not isinstance(paths_val, list):
        raise DeliverableError("deliverable paths must be a list")
    raw_paths.extend(paths_val)
    paths: list[str] = []
    for p in raw_paths:
        if not isinstance(p, str):
            raise DeliverableError(f"deliverable path is not a string: {p!r}")
        ep = os.path.expanduser(p)
        if not os.path.isabs(ep):
            raise DeliverableError(f"deliverable path is not absolute: {p!r}")
        if ep not in paths:
            paths.append(ep)
    dms_val = obj.get("data_modules", [])
    if not isinstance(dms_val, list):
        raise DeliverableError("deliverable data_modules must be a list")
    data_modules: list[str] = []
    for m in dms_val:
        if not isinstance(m, str):
            raise DeliverableError(f"data module path is not a string: {m!r}")
        em = os.path.expanduser(m)
        if not os.path.isabs(em):
            raise DeliverableError(f"data module path is not absolute: {m!r}")
        if not em.endswith(".py"):
            raise DeliverableError(f"data module is not a .py file: {m!r}")
        if em not in data_modules:
            data_modules.append(em)
    if kind == "document" and not paths:
        raise DeliverableError("document deliverable has no paths")
    return {"kind": kind, "paths": paths, "data_modules": data_modules}


_ABS_RE = re.compile(r"(?<![\w./~-])(/(?:[^\s/,;:]|/(?=\S))+?\.[A-Za-z0-9]+)")


def legacy_candidates(order_text: str, *, shared_root=None) -> list[str]:
    """Fallback deliverable candidates from an order with no declaration:
    absolute paths it mentions, plus bare filenames named next to the
    configured shared directory."""
    cfg = get_config()
    text = order_text or ""
    out: list[str] = []
    for m in _ABS_RE.finditer(text):
        out.append(m.group(1))
    root = Path(shared_root) if shared_root is not None else cfg.base_dir
    shared = cfg.shared_dir_name
    for sentence in re.split(r"[.\n]", text):
        if shared not in sentence:
            continue
        for m in re.finditer(r"(?<![/\w.-])([A-Za-z0-9_][A-Za-z0-9_.-]*\.[A-Za-z0-9]+)(?![\w.-])", sentence):
            out.append(str(root / shared / m.group(1)))
    seen: set[str] = set()
    uniq = []
    for c in out:
        if c not in seen:
            seen.add(c)
            uniq.append(c)
    return uniq


def _creation_context(text: str, start: int, end: int) -> bool:
    hints = get_config().creation_hints
    window = text[max(0, start - 40):min(len(text), end + 40)]
    return any(h in window for h in hints)


def order_creation_targets(order_text: str, *, shared_root=None) -> list[str]:
    """Paths the order explicitly asks to *create* (not material references).

    A match only counts when a creation verb appears in its local context,
    so referenced materials never become deliverables by accident.
    """
    cfg = get_config()
    text = order_text or ""
    root = Path(shared_root) if shared_root is not None else cfg.base_dir
    out: list[str] = []
    for m in _ABS_RE.finditer(text):
        if _creation_context(text, m.start(), m.end()):
            out.append(os.path.expanduser(m.group(1)))
    shared = cfg.shared_dir_name
    for sentence in re.split(r"[.\n]", text):
        if shared not in sentence:
            continue
        sm = re.search(re.escape(shared), sentence)
        if not sm or not _creation_context(sentence, sm.start(), sm.end()):
            continue
        for bm in re.finditer(r"(?<![/\w.-])([A-Za-z0-9_][A-Za-z0-9_.-]*\.[A-Za-z0-9]+)(?![\w.-])", sentence):
            out.append(str(root / shared / bm.group(1)))
    seen: set[str] = set()
    uniq: list[str] = []
    for p in out:
        if p not in seen:
            seen.add(p)
            uniq.append(p)
    return uniq


def expected_deliverables(order_text: str, design_decl: dict | None) -> dict:
    """Union of the order's and the design's deliverable declarations."""
    order_decl = find_deliverable(order_text or "")
    has_design = bool(design_decl)
    declared = order_decl is not None or has_design
    paths: set[str] = set()
    for decl in (order_decl, design_decl):
        if not decl:
            continue
        paths.update(decl.get("paths") or [])
        paths.update(decl.get("data_modules") or [])
    if not declared:
        return {"paths": [], "source": "none",
                "candidates": legacy_candidates(order_text)}
    return {"paths": sorted(paths, key=str), "source": "declared",
            "candidates": []}


# ---------------------------------------------------------------- external lookups
def _valid_lookup_record(rec) -> bool:
    if not isinstance(rec, dict):
        return False
    if rec.get("kind") not in ("freshness", "blocker"):
        return False
    if rec.get("status") not in LOOKUP_STATUSES:
        return False
    sources = rec.get("sources")
    if not isinstance(sources, list):
        return False
    for src in sources:
        if not isinstance(src, dict) or "url" not in src or "retrieved" not in src:
            return False
    return True


def check_external_lookups(handoff: dict, *, research: dict, stage: str,
                           blocked: bool) -> list[str]:
    """Validate a stage handoff's external-lookup records.

    The stage that owns research at a non-``none`` depth must produce one
    freshness record per declared target, or a reasoned ``none`` marker;
    a blocked handoff must carry records or a reasoned none as well.
    """
    problems: list[str] = []
    handoff = handoff or {}
    research = research or {}
    field_present = "external_lookups" in handoff
    val = handoff.get("external_lookups")
    records: list[dict] = []
    if field_present:
        if isinstance(val, dict):
            if val.get("none") is not True:
                problems.append("external_lookups: not a list and not a none marker")
            else:
                reason = val.get("reason")
                if not isinstance(reason, str) or not reason.strip():
                    problems.append("external_lookups: none marker requires a non-empty reason")
        elif isinstance(val, list):
            records = val
            for rec in val:
                if not _valid_lookup_record(rec):
                    problems.append(f"external_lookups: malformed record: {rec!r}")
        else:
            problems.append("external_lookups: must be a list or a none marker")

    depth = research.get("depth")
    is_owner = depth not in (None, "none") and stage == research.get("owner")
    targets = [t for t in (research.get("targets") or []) if isinstance(t, str)]
    if is_owner:
        for target in targets:
            ok = any(rec.get("kind") == "freshness" and rec.get("target") == target
                     for rec in records if isinstance(rec, dict))
            if not ok:
                problems.append(f"external lookup missing for target: {target}")
        if not targets and not field_present:
            problems.append(
                "external_lookups: owner stage must record lookups or a reasoned none")

    if blocked:
        ok = (field_present and isinstance(val, list) and len(val) > 0) or (
            field_present and isinstance(val, dict) and val.get("none") is True
            and isinstance(val.get("reason"), str) and val["reason"].strip())
        if not ok:
            problems.append("external_lookups: blocked handoff needs a record or reasoned none")
    return problems


def normalize_url(url: str) -> str:
    try:
        parts = urlsplit(url)
    except ValueError:
        return url
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower(),
                       parts.path.rstrip("/"), "", ""))


def observed_web_calls(transcript_path) -> list[dict]:
    """Extract web tool calls from a seat transcript (JSON lines).

    The transcript format is the seat driver's own: each line is a JSON
    object whose ``msg.params.update`` may carry a tool-call update with
    ``toolCallId``, ``kind``, ``title``, ``rawInput`` and ``content``.
    Returns one record per web call: {id, tool, status, urls, queries, text}.
    """
    cfg = get_config()
    path = Path(transcript_path)
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    order: list[str] = []
    calls: dict[str, dict] = {}
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue
        msg = obj.get("msg") if isinstance(obj.get("msg"), dict) else {}
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
        update = params.get("update") if isinstance(params.get("update"), dict) else None
        if update is None:
            continue
        call_id = update.get("toolCallId")
        if not isinstance(call_id, str) or not call_id:
            continue
        meta = update.get("_meta") if isinstance(update.get("_meta"), dict) else {}
        tool = ""
        for value in meta.values():
            if isinstance(value, dict) and isinstance(value.get("toolName"), str):
                tool = value["toolName"]
                break
        title = update.get("title")
        word = title.split()[0] if isinstance(title, str) and title.split() else ""
        kind = update.get("kind")
        if call_id not in calls:
            calls[call_id] = {"id": call_id, "tool": tool, "status": None,
                              "urls": [], "queries": [], "text": "",
                              "_web": False, "_texts": []}
            order.append(call_id)
        rec = calls[call_id]
        if tool and not rec["tool"]:
            rec["tool"] = tool
        if not rec["tool"] and word:
            rec["tool"] = word
        if kind == "fetch" or (tool or word).lower() in cfg.web_tool_names:
            rec["_web"] = True
        if isinstance(update.get("status"), str):
            rec["status"] = update["status"]
        raw_input = update.get("rawInput") if isinstance(update.get("rawInput"), dict) else {}
        url = raw_input.get("url")
        if isinstance(url, str) and url and url not in rec["urls"]:
            rec["urls"].append(url)
        if isinstance(title, str):
            for m in re.finditer(r"https?://[^\s)]+", title):
                if m.group(0) not in rec["urls"]:
                    rec["urls"].append(m.group(0))
        query = raw_input.get("query")
        if isinstance(query, str) and query:
            rec["queries"].append(query)
        content = update.get("content")
        if isinstance(content, list):
            for item in content:
                if isinstance(item, dict) and isinstance(item.get("content"), dict):
                    text = item["content"].get("text")
                    if isinstance(text, str):
                        rec["_texts"].append(text)
        raw_output = update.get("rawOutput")
        if isinstance(raw_output, str):
            rec["_texts"].append(raw_output)
    out: list[dict] = []
    for call_id in order:
        rec = calls[call_id]
        if not rec.pop("_web"):
            continue
        rec["text"] = "\n".join(rec.pop("_texts"))
        out.append(rec)
    return out


def ungrounded_lookups(records, calls) -> list[str]:
    """Targets whose lookup records are not grounded in observed web calls.

    A ``found`` record is grounded when one of its source URLs was actually
    fetched to completion (or appears in a completed call's text).  A
    ``not_found`` record is ungrounded when no web call happened at all.
    """
    calls = calls or []
    completed = [c for c in calls if c.get("status") == "completed"]
    completed_urls = set()
    for c in completed:
        for url in c.get("urls") or []:
            if isinstance(url, str):
                completed_urls.add(normalize_url(url))
    any_call = bool(calls)

    def grounded(rec) -> bool:
        for src in rec.get("sources") or []:
            if not isinstance(src, dict):
                continue
            url = src.get("url")
            if not isinstance(url, str):
                continue
            nu = normalize_url(url)
            if nu in completed_urls:
                return True
            for c in completed:
                text = c.get("text") or ""
                if url in text or nu in text:
                    return True
        return False

    out: list[str] = []
    for rec in records or []:
        if not isinstance(rec, dict):
            continue
        status = rec.get("status")
        target = rec.get("target")
        if status == "found":
            if not grounded(rec):
                out.append(target)
        elif status == "not_found":
            if not any_call:
                out.append(target)
    return out


def plan_reground(targets: list[str], capabilities: dict) -> dict:
    """Plan a re-grounding pass for ungrounded targets: which seats could
    redo the lookup, given current capability states."""
    targets = [t for t in targets or [] if isinstance(t, str)]
    caps = capabilities or {}
    if not targets:
        return {"run": False, "targets": [], "seats": []}
    seats = [s for s, st in caps.items() if st == "verified"]
    return {"run": bool(seats), "targets": targets, "seats": seats}


# ---------------------------------------------------------------- gate invariant
def assert_gate_path(executed: list[str], *, closing_pass: bool,
                     acceptance_enabled: bool = True) -> list[str]:
    """Invariant: after the last producing stage, the gate stages must have
    run in order (fast_check -> [acceptance_check] -> review -> final_check)
    before a unit may close as passed."""
    if not closing_pass:
        return []
    seq = list(executed or [])
    last_producer = -1
    for i, stage in enumerate(seq):
        if stage in ("design", "implement"):
            last_producer = i
    tail = seq[last_producer + 1:]
    required = ["fast_check", "review", "final_check"]
    if acceptance_enabled:
        required = ["fast_check", "acceptance_check", "review", "final_check"]
    problems: list[str] = []
    cursor = 0
    for gate in required:
        try:
            idx = tail.index(gate, cursor)
        except ValueError:
            problems.append(f"gate missing after last producer: {gate}")
            continue
        cursor = idx + 1
    return problems


# ---------------------------------------------------------------- unit identity / resume
UNIT_JSON = "unit.json"


def unit_identity(*, thread: str, checkpoint_db: str, order: str,
                  requires_approval: bool, created_at: float) -> dict:
    for name, value in (("thread", thread), ("checkpoint_db", checkpoint_db),
                        ("order", order)):
        if not isinstance(value, str) or not value:
            raise ValueError(f"unit identity requires non-empty {name}")
    return {"thread": thread, "checkpoint_db": checkpoint_db, "order": order,
            "requires_approval": bool(requires_approval),
            "created_at": created_at}


def write_unit_identity(unit_dir, identity: dict) -> Path:
    target = Path(unit_dir) / UNIT_JSON
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + ".tmp")
    tmp.write_text(json.dumps(identity, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, target)
    return target


def read_unit_identity(unit_dir) -> dict | None:
    try:
        info = json.loads((Path(unit_dir) / UNIT_JSON).read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None
    if not isinstance(info, dict):
        return None
    if not isinstance(info.get("thread"), str) or not info["thread"]:
        return None
    if not isinstance(info.get("checkpoint_db"), str) or not info["checkpoint_db"]:
        return None
    return info


#: Checkpoint probe states that mean the checkpoint can be continued.
#: Both spellings occur in the wild: a generic probe says "live", the
#: checkpoint reader in the interrupt layer says "interrupted".
PROBE_LIVE_STATES = ("live", "interrupted")
#: Probe states that refuse the target as a resume source.
PROBE_REJECTED_STATES = ("rejected", "refused", "denied")
#: Ordered steps every resume plan carries.  The reread step is explicit:
#: before the resumed unit may close, it re-reads the code it itself
#: rewrote (its view of that code may predate the interruption).
RESUME_STEPS = ("confirm_identity", "probe_checkpoint",
                "reread_own_code_changes", "resume", "close_after_reread")


def identity_match_score(target: dict, identity: dict | None, *,
                         source: str, default_db: str | None = None) -> int:
    """How strongly a candidate's identity record matches its target.

    Deterministic and drawn only from the two resume sources — the unit
    identity record and the checkpoint state: a real identity record
    outranks an inferred one, an identity whose thread is the target's
    unit id matches, and an identity pointing at the expected checkpoint
    database matches.  Used to break competition between candidates.
    """
    if not isinstance(identity, dict):
        return 0
    score = 0
    if source == "unit_json":
        score += 4
    unit_id = target.get("unit_id")
    if isinstance(unit_id, str) and unit_id and identity.get("thread") == unit_id:
        score += 2
    if default_db and identity.get("checkpoint_db") == default_db:
        score += 2
    order = identity.get("order")
    order_path = target.get("order_path")
    if isinstance(order, str) and order and isinstance(order_path, str) \
            and order_path and order == order_path:
        score += 1
    return score


def plan_resume(target: dict, probe, *, default_db: str | None = None) -> dict:
    """Decide whether a resume target continues an old unit or starts new.

    The resume target is decided from exactly two sources, both named in
    the returned plan under ``sources``: the unit identity record
    (``unit.json`` in the unit directory) and the checkpoint state, via
    ``probe(db_path, thread)``.  Nothing else (session display state,
    caller optimism) selects a target.

    ``probe`` returns one of "live" / "interrupted" (continuable),
    "missing" / "error" / "terminal", or a rejection ("rejected" /
    "refused" / "denied").  A rejected probe, an unreadable or unknown
    probe state, a changed order, or a missing unit identity all mean:
    do not resume this target — start a new unit, with the reason kept.
    A probe that raises is a rejection, not a continuation.

    A continuation plan carries ``steps`` (:data:`RESUME_STEPS`), which
    include the explicit reread step: the resumed unit re-reads the code
    it itself rewrote before it may close.
    """
    unit_dir = Path(target.get("unit_dir", ""))
    info = read_unit_identity(unit_dir)
    source = "unit_json"
    if info is None:
        unit_id = target.get("unit_id")
        if isinstance(default_db, str) and default_db and isinstance(unit_id, str) and unit_id:
            info = {"thread": unit_id, "checkpoint_db": default_db}
            source = "inferred"
        else:
            return {"action": "new_unit", "reason": "no_unit_json",
                    "sources": {"identity": None, "checkpoint_state": None}}

    order_path = Path(target.get("order_path", ""))
    try:
        current_sha = hashlib.sha256(order_path.read_bytes()).hexdigest()
    except OSError:
        current_sha = ""
    if current_sha != target.get("order_sha256"):
        return {"action": "new_unit", "reason": "order_changed",
                "sources": {"identity": source, "checkpoint_state": None}}

    try:
        state = probe(info["checkpoint_db"], info["thread"])
    except Exception:  # noqa: BLE001 - a failed probe rejects the target
        state = "rejected"
    sources = {"identity": source, "checkpoint_state": state}
    reason_by_state = {"missing": "checkpoint_missing",
                       "error": "checkpoint_unreadable", "terminal": "terminal"}
    if state in PROBE_REJECTED_STATES:
        return {"action": "new_unit", "reason": "probe_rejected",
                "sources": sources}
    if state == "missing" and source == "inferred":
        return {"action": "new_unit", "reason": "no_unit_json",
                "sources": sources}
    if state in reason_by_state:
        return {"action": "new_unit", "reason": reason_by_state[state],
                "sources": sources}
    if state not in PROBE_LIVE_STATES:
        return {"action": "new_unit", "reason": "checkpoint_unknown_state",
                "sources": sources}
    live_reason = "checkpoint_live" if source == "unit_json" else "checkpoint_live_inferred"
    return {"action": "continue", "thread": info["thread"],
            "checkpoint_db": info["checkpoint_db"], "unit_dir": str(unit_dir),
            "reason": live_reason, "source": source, "sources": sources,
            "identity_score": identity_match_score(
                target, info, source=source, default_db=default_db),
            "steps": list(RESUME_STEPS),
            "reload_code_before_close": True}


def select_resume_target(candidates: list[dict], probe, *,
                         default_db: str | None = None) -> dict:
    """Choose one resume target among competing candidates.

    Each candidate is judged by :func:`plan_resume` (identity record +
    checkpoint probe; a rejected probe removes the candidate).  When
    several candidates remain continuable, the one with the strongest
    identity match (:func:`identity_match_score`) wins.  When the match
    cannot decide — a tie at the top — nothing is resumed: the result is
    ``{"action": "undecided", ...}`` with every competing plan kept in
    ``candidates`` so the decision stays on record.
    """
    plans: list[dict] = []
    rejected: list[dict] = []
    for target in candidates or []:
        if not isinstance(target, dict):
            continue
        plan = plan_resume(target, probe, default_db=default_db)
        plan = {**plan, "unit_dir": plan.get("unit_dir")
                or str(target.get("unit_dir", ""))}
        if plan.get("action") == "continue":
            plans.append(plan)
        else:
            rejected.append(plan)
    if not plans:
        reason = rejected[0]["reason"] if len(rejected) == 1 else "no_live_candidate"
        return {"action": "new_unit", "reason": reason,
                "candidates": rejected}
    if len(plans) == 1:
        return {**plans[0], "selection": {"candidates": 1, "tied": False}}
    best = max(p.get("identity_score", 0) for p in plans)
    winners = [p for p in plans if p.get("identity_score", 0) == best]
    if len(winners) != 1:
        return {"action": "undecided", "reason": "ambiguous_resume_candidates",
                "candidates": plans, "identity_score": best}
    return {**winners[0],
            "selection": {"candidates": len(plans), "tied": False,
                          "identity_score": best}}


RESUME_HEADER_KEYS = ("resumed_unit", "source_order_path", "source_order_sha256")


def resume_lineage(order_text: str) -> dict | None:
    """Parse the resume header block at the top of an order, if present."""
    got: dict[str, str] = {}
    started = False
    for line in (order_text or "").splitlines():
        m = re.match(r"^([A-Za-z0-9_]+):[ \t]?(.*)$", line)
        if not started:
            stripped = line.strip()
            if not stripped:
                continue
            if stripped.startswith("[") and stripped.endswith("]"):
                continue
        if not m or m.group(1) not in RESUME_HEADER_KEYS:
            break
        started = True
        got[m.group(1)] = m.group(2)
        if all(k in got for k in RESUME_HEADER_KEYS):
            break
    if all(k in got for k in RESUME_HEADER_KEYS):
        return {k: got[k] for k in RESUME_HEADER_KEYS}
    return None


def resume_unit_dir(lineage: dict | None, units_root) -> Path | None:
    if not isinstance(lineage, dict) or not lineage:
        return None
    order_path = lineage.get("source_order_path")
    if isinstance(order_path, str) and order_path.strip():
        parent = Path(order_path).expanduser().parent
        if parent.is_dir():
            return parent
    resumed_unit = lineage.get("resumed_unit")
    if not isinstance(resumed_unit, str) or not resumed_unit.strip():
        return None
    id_dir = Path(units_root) / resumed_unit
    if id_dir.is_dir():
        return id_dir
    abs_path = Path(resumed_unit).expanduser()
    if abs_path.is_absolute() and abs_path.is_dir():
        return abs_path
    return None


def resume_seed_source(order_text: str, units_root) -> Path | None:
    lineage = resume_lineage(order_text)
    if lineage is None:
        return None
    unit_dir = resume_unit_dir(lineage, units_root)
    if unit_dir is None:
        return None
    return latest_design_round(unit_dir)


RESUME_MAX_CHARS = 1000


def is_resume_boilerplate(text: str | None) -> bool:
    """True if this text is only the host's post-restart boilerplate.

    Banner prefixes and template prefixes come from configuration: they are
    strings emitted by whatever hosts the agent server, not by the user.
    """
    if not text:
        return False
    cfg = get_config()
    lines = text.lstrip().split("\n")
    while lines:
        head = lines[0].strip()
        if any(head.startswith(p) and head.endswith("]") for p in cfg.host_banner_prefixes):
            lines.pop(0)
            continue
        break
    stripped = "\n".join(lines).strip()
    if not stripped:
        return False
    if len(stripped) > RESUME_MAX_CHARS:
        return False
    return any(stripped.startswith(p) for p in cfg.resume_boilerplate_prefixes)


def _resume_preamble(head: str) -> str:
    pos = 0
    started = False
    for line in head.splitlines(keepends=True):
        stripped = line.strip()
        if not started:
            if not stripped:
                pos += len(line)
                continue
            if stripped.startswith("[") and stripped.endswith("]"):
                pos += len(line)
                continue
        m = re.match(r"^([A-Za-z0-9_]+):[ \t]?(.*)$", line.rstrip("\n"))
        if not m or m.group(1) not in RESUME_HEADER_KEYS:
            break
        started = True
        pos += len(line)
    return head[pos:]


RESUME_MARKER = "\n---\n# Resumed request"


def original_order_body(order_text: str, is_boilerplate=None) -> str:
    """Recover the original request body from a flattened resume order."""
    text = order_text or ""
    if resume_lineage(text) is None:
        return text
    idx = text.find(RESUME_MARKER)
    if idx < 0:
        return text
    judge = is_boilerplate if is_boilerplate is not None else is_resume_boilerplate
    preamble = _resume_preamble(text[:idx])
    if preamble.strip() and not judge(preamble):
        return text
    after = text[idx + len("\n---\n"):]
    lines = after.splitlines()
    rest = lines[1:]
    if rest and not rest[0].strip():
        rest = rest[1:]
    return "\n".join(rest)


# ---------------------------------------------------------------- locks / admission
class KeyedLocks:
    """One lock per key; different keys never block each other."""

    def __init__(self, factory=threading.Lock):
        self._factory = factory
        self._guard = threading.Lock()
        self._locks: dict[str, object] = {}

    def get(self, key: str):
        with self._guard:
            lock = self._locks.get(key)
            if lock is None:
                lock = self._factory()
                self._locks[key] = lock
            return lock


def admit_seat(free_bytes: int, need_bytes: int) -> bool:
    """Memory admission control for starting a seat process."""
    return free_bytes >= need_bytes


# ---------------------------------------------------------------- rework detection
def detect_rework(events: list[dict]) -> list[str]:
    """Stages that were started 'fresh' two or more times in one unit:
    a signal that earlier work was thrown away instead of resumed."""
    counts: dict[str, int] = {}
    order: list[str] = []
    for ev in events or []:
        if not isinstance(ev, dict) or ev.get("event") != "start":
            continue
        stage = ev.get("stage")
        if not stage:
            continue
        mode = ev.get("mode") or "fresh"
        if mode != "fresh":
            continue
        if stage not in counts:
            counts[stage] = 0
            order.append(stage)
        counts[stage] += 1
    return [stage for stage in order if counts[stage] >= 2]


# ---------------------------------------------------------------- delegated lookups
def plan_lookup_delegation(stage: str, research: dict, capabilities: dict) -> dict:
    """Decide whether a stage's external lookups are delegated, and to whom."""
    research = research or {}
    depth = research.get("depth")
    targets = [t for t in (research.get("targets") or []) if isinstance(t, str)]
    base = {"run": False, "seat": None, "delegated": False, "host_request": False,
            "depth": depth if isinstance(depth, str) else "none",
            "targets": targets}
    if not research or depth in (None, "none") or stage != research.get("owner"):
        return base
    a = assign_lookup_owner(stage, depth, capabilities or {})
    if not a.get("delegated"):
        return {**base, "seat": a.get("seat"), "delegated": False}
    if a.get("seat") == "host":
        return {**base, "delegated": True, "host_request": True}
    return {**base, "run": True, "seat": a.get("seat"), "delegated": True}


def delegated_lookup_prompt(*, stage: str, depth: str, targets: list[str],
                            order_path: str, out_path: str) -> str:
    """Prompt for the seat that takes over external lookups by delegation."""
    if targets:
        target_lines = "\n".join(f"- {t}" for t in targets)
    else:
        target_lines = ("- Choose the changeable external facts the order "
                        "relies on yourself, and verify at least one.")
    return (
        f"You are the seat taking over external lookups for the orchestrator. "
        f"Stage: {stage}, depth: {depth}.\n"
        f"Order: {order_path}\n"
        "Verify the following targets against primary or near-primary web "
        f"sources:\n{target_lines}\n"
        "Write only the results, as a JSON array, to this absolute path "
        f"(do not touch the deliverables, create nothing else): {out_path}\n"
        "Each element is a freshness record with keys: kind, trigger, query, "
        "target, sources (array of {url, retrieved}), status "
        "(found/not_found/tool_unavailable), verdict, conclusion.  Use the "
        "targets above verbatim in the target field.\n"
        "Reply with DONE only at the end."
    )


def parse_delegated_lookups(path, *, seat: str, targets: list[str]):
    """Read a delegated lookup output file into (records, problems)."""
    p = Path(path)
    try:
        text = p.read_text(encoding="utf-8")
    except FileNotFoundError:
        return [], [f"delegated lookup output missing: {p}"]
    except OSError:
        return [], [f"delegated lookup output unreadable: {p}"]
    try:
        obj = json.loads(text)
    except ValueError:
        return [], [f"delegated lookup output unreadable: {p}"]
    if not isinstance(obj, list):
        return [], [f"delegated lookup output not a list: {p}"]
    records: list[dict] = []
    problems: list[str] = []
    for item in obj:
        if not _valid_lookup_record(item):
            problems.append(f"delegated lookup malformed record: {item!r}")
            continue
        rec = dict(item)
        rec["delegated_to"] = seat
        records.append(rec)
    for target in targets or []:
        ok = any(r.get("kind") == "freshness" and r.get("target") == target
                 for r in records)
        if not ok:
            problems.append(f"delegated lookup missing target: {target}")
    return records, problems


# ---------------------------------------------------------------- instructions
def research_instructions(stage: str, research: dict, *,
                          delegation: dict | None = None,
                          delegated_records: list[dict] | None = None,
                          delegation_problems: list[str] | None = None) -> str:
    """Assemble the research part of a stage prompt: handoff obligations,
    the stage's own lookup duties, and any delegated results to adopt."""
    research = research or {}
    parts: list[str] = []
    parts.append(
        "Handoff notes:\n"
        "- sticking_points must name at least one sticking point you noticed "
        '(or {"none": true, "reason": "..."}).\n'
        "- When you raise material_requests, also record external_lookups "
        '(at least one record, or {"none": true, "reason": "..."}).')
    depth = research.get("depth")
    owner = research.get("owner")
    if depth not in (None, "none") and stage == owner:
        targets = [t for t in (research.get("targets") or [])
                   if isinstance(t, str)]
        parts.append(f"External lookup depth: {depth}")
        if targets:
            for t in targets:
                parts.append(f'- {t}: record a "freshness" record with '
                             f'target "{t}" in external_lookups.')
        else:
            parts.append(
                "Choose the changeable external facts the order relies on "
                "yourself, and record them in external_lookups (at least one "
                "record, or a reasoned none).")
        parts.append(
            'Record format: {"kind": "freshness", "trigger": "...", '
            '"query": "...", "target": "...", "sources": [{"url": '
            '"https://...", "retrieved": "YYYY-MM-DD"}], "status": '
            '"found|not_found|tool_unavailable", "verdict": "...", '
            '"conclusion": "..."}')
    if delegated_records:
        seat = (delegation or {}).get("seat") or ""
        parts.append(f"Delegated lookup results (delegated_to: {seat}):")
        parts.append(json.dumps(delegated_records, ensure_ascii=False, indent=2))
        parts.append("Copy the records above into external_lookups, keeping "
                     "delegated_to.")
    if delegation_problems:
        parts.append("Delegated lookup problems:")
        for p in delegation_problems:
            parts.append(f"- {p}")
        parts.append(
            'Record unverified targets with status "tool_unavailable" in '
            "external_lookups, and also request them via material_requests "
            '([{"kind": "external", "what": "..."}]).')
    if delegation and delegation.get("host_request"):
        parts.append(
            "No verified seat exists, so external lookups cannot run. "
            'Request them via material_requests (kind "external").')
    return "\n\n".join(parts)


# ---------------------------------------------------------------- directed feedback
def _feedback_owner(rej: dict) -> str | None:
    category = rej.get("reason_category") or rej.get("reason_class")
    if not isinstance(category, str):
        return None
    try:
        return owner_stage(category, reason_class=rej.get("reason_class"),
                           review_target=rej.get("review_target"),
                           producing_stage=rej.get("producing_stage"))
    except ValueError:
        return None


def directed_feedback(stage: str, rejections: list[dict],
                      failure_history: list[dict] | None = None) -> list[dict]:
    """Feedback blocks that belong to *this* stage.

    A rejection's feedback is directed to the stage that owns its failure
    category; when the latest failure was escalated to this stage, the most
    recent feedback is included as well.  Duplicates are folded.
    """
    out: list[dict] = []
    seen: set[str] = set()

    def add(fb) -> None:
        if not isinstance(fb, dict):
            return
        key = json.dumps(fb, sort_keys=True, ensure_ascii=False)
        if key in seen:
            return
        seen.add(key)
        out.append(fb)

    hist = failure_history or []
    escalated = bool(hist) and isinstance(hist[-1], dict) \
        and hist[-1].get("sent_to") == stage
    last_fb = None
    for rej in rejections or []:
        if not isinstance(rej, dict):
            continue
        if rej.get("reason_class") == "handoff_invalid" \
                or rej.get("reason_category") == "handoff_invalid":
            continue
        fb = rej.get("feedback")
        if not isinstance(fb, dict):
            continue
        last_fb = fb
        if _feedback_owner(rej) == stage:
            add(fb)
    if escalated and last_fb is not None:
        add(last_fb)
    return out


def design_stage_inputs(*, order_text: str, plan_text: str,
                        feedback: list[dict]) -> list[str]:
    """Content hashes that key the design stage's ledger entry."""
    def _h(s: str) -> str:
        return hashlib.sha256((s or "").encode("utf-8")).hexdigest()
    return [_h(order_text), _h(plan_text),
            _h(json.dumps(feedback, sort_keys=True, ensure_ascii=False))]


# ---------------------------------------------------------------- run a stage
def run_stage(*, stage: str, research: dict, capabilities: dict,
              call_lookup, call_seat,
              ledger: "StageLedger | None" = None, key: str | None = None,
              required_roles: tuple[str, ...] = ()) -> dict:
    """Run one stage with ledger reuse and delegated lookups.

    If the ledger holds still-valid outputs for ``key`` covering
    ``required_roles``, the seat is not called at all.  Otherwise delegated
    lookups run first (a failed lookup never stops the stage), their
    records are folded into the seat instructions, and the seat is called.
    """
    if ledger is not None and key is not None:
        found = ledger.lookup(key)
        if found is not None:
            roles = {o.get("role") for o in found}
            if all(r in roles for r in required_roles):
                return {"reused": True, "outputs": found, "result": None,
                        "delegation": None, "records": [], "problems": [],
                        "instructions": ""}
    delegation = plan_lookup_delegation(stage, research or {}, capabilities or {})
    records: list[dict] = []
    problems: list[str] = []
    if delegation.get("run"):
        try:
            records, problems = call_lookup(delegation)
        except Exception as e:  # noqa: BLE001 - a failed lookup must not stop the stage
            records = []
            problems = [f"delegated lookup failed: {type(e).__name__}: {e}"]
    instructions = research_instructions(
        stage, research or {}, delegation=delegation,
        delegated_records=records, delegation_problems=problems)
    result = call_seat(instructions)
    return {"reused": False, "outputs": None, "result": result,
            "delegation": delegation, "records": records,
            "problems": problems, "instructions": instructions}


def parallel_packages_enabled(wiring_path) -> bool:
    """Feature flag read from a wiring JSON file (absent file = disabled)."""
    try:
        obj = json.loads(Path(wiring_path).read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return False
    return isinstance(obj, dict) and obj.get("parallel_work_packages") is True


# ---------------------------------------------------------------- split test runs
def parse_unittest_tail(text: str) -> dict:
    out = {"ran": 0, "failures": 0, "errors": 0, "skipped": 0}
    text = text or ""
    m = re.search(r"Ran (\d+) tests?", text)
    if m:
        out["ran"] = int(m.group(1))
    failed = re.search(r"FAILED \(([^)]*)\)", text)
    if failed:
        for key in ("failures", "errors", "skipped"):
            mm = re.search(rf"{key}=(\d+)", failed.group(1))
            if mm:
                out[key] = int(mm.group(1))
    else:
        ok = re.search(r"OK \(skipped=(\d+)\)", text)
        if ok:
            out["skipped"] = int(ok.group(1))
    return out


def _default_runner(argv, cwd, timeout):
    p = subprocess.run(argv, cwd=cwd, capture_output=True, text=True,
                       timeout=timeout)
    return p.returncode, p.stdout, p.stderr


_LIST_CLASSES_CODE = r"""
import importlib, json, sys, unittest
m = importlib.import_module(sys.argv[1])
out = []
for name in dir(m):
    obj = getattr(m, name)
    if isinstance(obj, type) and issubclass(obj, unittest.TestCase) and obj is not unittest.TestCase:
        if any(k.startswith("test") and callable(getattr(obj, k, None)) for k in dir(obj)):
            out.append(sys.argv[1] + "." + name)
print(json.dumps(sorted(out)))
"""


def list_test_classes(cwd, *, module: str = "test_unit", python: str | None = None,
                      runner=None) -> list[str]:
    python = python or sys.executable
    runner = runner or _default_runner
    argv = [python, "-c", _LIST_CLASSES_CODE, module]
    try:
        rc, out, _err = runner(argv, str(cwd), None)
    except Exception:  # noqa: BLE001 - a failed listing falls back to the module
        return [module]
    if rc != 0:
        return [module]
    try:
        names = json.loads((out or "").strip().splitlines()[-1])
    except (ValueError, IndexError):
        return [module]
    if not isinstance(names, list):
        return [module]
    return [n for n in names if isinstance(n, str)] or [module]


def split_key(paths) -> str:
    """Content key over a set of files: any content change changes the key."""
    items = []
    for p in paths or []:
        sp = str(p)
        digest = _sha_file(Path(p))
        items.append((sp, digest or "absent"))
    payload = sorted(items)
    return hashlib.sha256(json.dumps(payload).encode("utf-8")).hexdigest()


def _read_ledger(path: Path) -> list[dict]:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return []
    rows = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict):
            rows.append(obj)
    return rows


def _append_ledger(path: Path, obj: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(obj, ensure_ascii=False) + "\n")
        f.flush()
        os.fsync(f.fileno())


def run_split_tests(cwd, *, module: str = "test_unit", ledger_path=None,
                    timeout=None, key: str | None = None,
                    python: str | None = None, runner=None,
                    targets: list[str] | None = None) -> dict:
    """Run test classes one by one, recording every outcome in a ledger.

    Results are keyed by content: when ``key`` is given, classes that
    already passed under the same key are reused instead of re-run.
    """
    cwd = Path(cwd)
    python = python or sys.executable
    runner = runner or _default_runner
    ledger = Path(ledger_path) if ledger_path else cwd / SPLIT_LEDGER
    if targets is None:
        targets = list_test_classes(cwd, module=module, python=python,
                                    runner=runner)
    records = _read_ledger(ledger)
    reuse: dict[tuple, str] = {}
    if key is not None:
        for rec in records:
            if rec.get("key") == key and rec.get("test_id"):
                reuse[(key, rec["test_id"])] = rec.get("outcome")
    reused: list[str] = []
    results: list[dict] = []
    for target in targets:
        if key is not None and reuse.get((key, target)) == "pass":
            reused.append(target)
            results.append({"test_id": target, "outcome": "reused",
                            "ran": 0, "seconds": 0.0})
            continue
        t0 = time.monotonic()
        rc = None
        stdout = ""
        stderr = ""
        outcome = "fail"
        try:
            rc, stdout, stderr = runner(
                [python, "-m", "unittest", "-q", target], str(cwd), timeout)
        except subprocess.TimeoutExpired:
            outcome = "timeout"
        except Exception as e:  # noqa: BLE001 - a broken runner is a failed class, not a crash
            stderr = f"{type(e).__name__}: {e}"
            rc = 99
        tail_text = ((stdout or "") + "\n" + (stderr or ""))[-2000:]
        parsed = parse_unittest_tail((stdout or "") + "\n" + (stderr or ""))
        if outcome != "timeout":
            if rc == 0:
                outcome = "pass"
            elif rc == 5:
                outcome = "no_tests"
            else:
                outcome = "fail"
        seconds = round(time.monotonic() - t0, 3)
        rec = {"key": key, "test_id": target, "outcome": outcome, "rc": rc,
               "ran": parsed["ran"], "failures": parsed["failures"],
               "errors": parsed["errors"], "skipped": parsed["skipped"],
               "seconds": seconds, "tail": tail_text, "t": time.time()}
        _append_ledger(ledger, rec)
        records.append(rec)
        results.append({"test_id": target, "outcome": outcome,
                        "ran": parsed["ran"], "seconds": seconds,
                        "skipped": parsed["skipped"],
                        "tail": tail_text if outcome != "pass" else ""})
    summary = summarize_split(records, targets)
    summary["reused"] = reused
    summary["ledger"] = str(ledger)
    summary["results"] = results
    return summary


def summarize_split(records: list[dict], targets: list[str]) -> dict:
    last: dict[str, dict] = {}
    for rec in records or []:
        tid = rec.get("test_id")
        if isinstance(tid, str):
            last[tid] = rec
    passed: list[str] = []
    failed: list[str] = []
    timedout: list[str] = []
    no_tests: list[str] = []
    missing: list[str] = []
    ran = 0
    skipped = 0
    for target in targets or []:
        rec = last.get(target)
        if rec is None:
            missing.append(target)
            continue
        outcome = rec.get("outcome")
        if outcome == "pass":
            passed.append(target)
        elif outcome == "fail":
            failed.append(target)
        elif outcome == "timeout":
            timedout.append(target)
        elif outcome == "no_tests":
            no_tests.append(target)
        ran += int(rec.get("ran") or 0)
        skipped += int(rec.get("skipped") or 0)
    executed = ran - skipped
    complete = not missing
    ok = (complete and not failed and not timedout and not no_tests
          and executed > 0)
    return {"targets_total": len(targets or []),
            "targets_done": len(targets or []) - len(missing),
            "passed": passed, "failed": failed, "timeout": timedout,
            "no_tests": no_tests, "missing": missing,
            "ran": ran, "skipped": skipped, "executed": executed,
            "complete": complete, "ok": ok}


def test_class_timeout(wiring_path) -> float | None:
    """Per-class timeout read from a wiring JSON file, if configured."""
    try:
        obj = json.loads(Path(wiring_path).read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None
    value = obj.get("per_class_timeout_seconds") if isinstance(obj, dict) else None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value if value > 0 else None


# ---------------------------------------------------------------- structural tests
def _walk_body(body):
    for stmt in body or []:
        yield from ast.walk(stmt)


def _dotted(func) -> str:
    parts = []
    cur = func
    while isinstance(cur, ast.Attribute):
        parts.append(cur.attr)
        cur = cur.value
    if isinstance(cur, ast.Name):
        parts.append(cur.id)
    return ".".join(reversed(parts))


def _direct_structural(body, py_names) -> bool:
    has_read = False
    has_py = False
    for node in _walk_body(body):
        if isinstance(node, ast.Call):
            name = _dotted(node.func)
            last = name.split(".")[-1]
            if name in STRUCTURAL_CALLS or last in ("getsource", "getsourcelines"):
                return True
            if isinstance(node.func, ast.Attribute) and node.func.attr in ("read_text", "read_bytes"):
                has_read = True
            if isinstance(node.func, ast.Name) and node.func.id == "open":
                has_read = True
        if isinstance(node, ast.Constant) and isinstance(node.value, str) \
                and node.value.endswith(".py"):
            has_py = True
        if isinstance(node, ast.Name) and node.id in py_names:
            has_py = True
        if isinstance(node, ast.Attribute) and node.attr in py_names:
            has_py = True
    return has_read and has_py


def classify_test_methods(test_source: str) -> dict[str, str]:
    """Classify each test method as "structure" or "behavior".

    A test is structural when it only inspects source text (ast / getsource
    / reading a .py file) instead of executing the behavior it names --
    such tests cannot discriminate a broken implementation.
    """
    try:
        tree = ast.parse(test_source or "")
    except SyntaxError:
        return {}
    py_names: set[str] = set()
    funcs: dict[str, list] = {}
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for value in (node.value,):
                if any(isinstance(n, ast.Constant) and isinstance(n.value, str)
                       and n.value.endswith(".py") for n in ast.walk(value)):
                    for tgt in node.targets:
                        if isinstance(tgt, ast.Name):
                            py_names.add(tgt.id)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            funcs[node.name] = node.body
    classes: dict[str, dict] = {}
    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            classes[node.name] = {
                m.name: m.body for m in node.body
                if isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef))}
            for mname, body in classes[node.name].items():
                funcs.setdefault(mname, body)
    kinds: dict[str, str] = {}
    for cname, methods in classes.items():
        for mname, body in methods.items():
            if not mname.startswith("test"):
                continue
            structural = _direct_structural(body, py_names)
            if not structural:
                for name in {_dotted(n.func) for n in _walk_body(body)
                             if isinstance(n, ast.Call)}:
                    base = name.split(".")[-1]
                    helper = funcs.get(base)
                    if helper is not None and _direct_structural(helper, py_names):
                        structural = True
                        break
            kinds[f"{cname}.{mname}"] = "structure" if structural else "behavior"
    return kinds


def spec_items_without_behavior(coverage: dict | None,
                                kinds: dict[str, str]) -> list[str]:
    """Spec items whose mapped tests are all structural (or unmapped)."""
    kinds = kinds or {}
    items = coverage.get("items") if isinstance(coverage, dict) else None
    if not isinstance(items, list):
        if kinds and all(v == "structure" for v in kinds.values()):
            return ["*"]
        return []
    out: list[str] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        spec = item.get("spec")
        names = item.get("tests") or []
        ok = False
        for name in names:
            if not isinstance(name, str):
                continue
            for key, value in kinds.items():
                if key == name or key.split(".")[-1] == name \
                        or key.endswith("." + name):
                    if value == "behavior":
                        ok = True
            if ok:
                break
        if not ok:
            out.append(spec)
    return out


# ---------------------------------------------------------------- red baseline
def behavior_delta(before: dict, after: dict) -> dict:
    """Compare a red baseline with a later split-test summary."""
    before = before or {}
    after = after or {}

    def _l(d, k):
        return list(d.get(k) or [])
    baseline_red = sorted(set(_l(before, "failed")) | set(_l(before, "timeout"))
                          | set(_l(before, "no_tests")))
    after_pass = set(_l(after, "passed"))
    turned_green = [t for t in baseline_red if t in after_pass]
    still_red = [t for t in baseline_red if t not in after_pass]
    regressed = sorted(set(_l(before, "passed")) - after_pass)
    return {"baseline_red": baseline_red, "turned_green": turned_green,
            "still_red": still_red, "regressed": regressed}


def red_baseline_verdict(summary: dict) -> str | None:
    """When a complete re-run still has red classes under a baseline that
    was supposed to turn green, the tests are not discriminating."""
    summary = summary or {}
    if not summary.get("complete"):
        return None
    if any(summary.get(k) for k in ("failed", "timeout", "no_tests", "missing")):
        return None
    return "tests_not_discriminating"


# ---------------------------------------------------------------- declaration verdict
def declaration_verdict(problems: dict[str, str], disputes) -> dict | None:
    """Judge live-change problems against the implementer's disputes.

    When every problem is "unchanged" and every unchanged path is disputed
    with a reason, the declaration (not the code) was inaccurate; otherwise
    the undisputed paths are a real live-unchanged failure.
    """
    if not problems:
        return None
    valid: dict[str, str] = {}
    if isinstance(disputes, list):
        for d in disputes:
            if isinstance(d, dict):
                path = d.get("path")
                reason = d.get("reason")
                if isinstance(path, str) and isinstance(reason, str) and reason.strip():
                    valid[path] = reason
    unchanged = [p for p, kind in problems.items() if kind == "unchanged"]
    other = [p for p, kind in problems.items() if kind != "unchanged"]
    disputed = [p for p in unchanged if p in valid]
    if unchanged and not other and len(disputed) == len(unchanged):
        return {"reason_class": "declaration_inaccurate",
                "paths": sorted(problems), "disputed": sorted(disputed)}
    undisputed = [p for p in problems if p not in disputed]
    return {"reason_class": "live_unchanged", "paths": sorted(undisputed),
            "disputed": sorted(disputed)}


# ---------------------------------------------------------------- seeded delta design
def latest_design_round(unit_dir) -> Path | None:
    """The newest artifacts/*/design_v<N> directory holding a design.md."""
    base = Path(unit_dir) / "artifacts"
    if not base.is_dir():
        return None
    best = None
    best_n = -1
    for p in base.glob("*/design_v*"):
        m = re.match(r"design_v(\d+)$", p.name)
        if not m or not (p / "design.md").is_file():
            continue
        n = int(m.group(1))
        if n > best_n:
            best_n = n
            best = p
    return best


def seed_round_files(src_dir, dst_dir, names=SEED_NAMES) -> list[str]:
    """Copy the seed files of a delta-design round without overwriting."""
    src = Path(src_dir)
    dst = Path(dst_dir)
    if not src.is_dir():
        return []
    dst.mkdir(parents=True, exist_ok=True)
    copied: list[str] = []
    for name in names:
        s = src / name
        if not s.is_file():
            continue
        d = dst / name
        if d.exists():
            continue
        shutil.copy2(s, d)
        copied.append(name)
    return copied


def edit_ratio(before: str, after: str) -> float:
    """Fraction of lines changed between two texts (0 = identical)."""
    a = (before or "").splitlines()
    b = (after or "").splitlines()
    sm = difflib.SequenceMatcher(None, a, b)
    return round(1 - sm.ratio(), 3)
