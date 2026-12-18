"""The unit graph: a LangGraph state machine that runs one work unit through
intake -> organize -> design -> implement -> fast_check -> (acceptance_check)
-> review -> final_check -> approval -> dispatch -> close -> report, with
adjudication as a side exit whenever a failure escalates.

Design rules that this module enforces mechanically:

* State carries only short strings and artifact references
  (``{kind, path, sha256}``); bodies live on disk. A stage that claims an
  artifact must produce the file, and references are hash-checked.
* Every stage that produces a handoff (organize/design/implement/review)
  must leave a *valid* handoff: each field is either a non-empty list of
  references that resolve to real files with matching sha256, or an explicit
  ``{"none": true, "reason": ...}`` marker. An invalid handoff closes the
  unit instead of letting unverified context flow downstream.
* Failures are classified into a fixed category set (:data:`REASON_CATEGORIES`,
  defined in this module); unmapped classes raise instead of being
  silently bucketed.
  Routing uses failure fingerprints: the same failure goes back to its owner
  stage once, then escalates one rung up the ladder, and a second escalation
  of the same category opens an adjudication interrupt.
* Approval and adjudication are graph interrupts. The approval node performs
  no side effects before the interrupt; a resume value whose id does not
  match the pending approval id is never treated as consent, denial words
  win over approval words, and an ambiguous reply denies.
* Whether approval is required is decided from the order's *declared*
  operations and destinations (the ``approval_declaration`` fence), never
  from free-text wording: only an operation kind in the approval-required
  set, declared as data, stops the unit at the approval interrupt. An
  order with no declaration requires no approval, and that fact is
  recorded in the unit state.
* Closure is decided by an item gate: the order's acceptance items are
  collated, item by item, against the artifacts and evidence that
  actually exist, and the collated result (pass / partial / fail) — plus
  a check that the closure bundle (result, evidence, distillation,
  judgments) is complete — is what the close node records.
* There is no changed-lines gate. Change plans are kept as material for
  planning and verification, but no change is sent back for its size;
  the scope of a fix is bounded by the scope of the review findings
  that sent it back (see :func:`check_change_plan`).
* Checkpointing is the caller's job (see :mod:`runner`): compile the graph
  with a checkpointer and a stable ``thread_id`` and a crashed or paused run
  resumes without re-running completed stages.

Seat calls go through :func:`seats.run_seat`, so any seat kind (mock,
command, ACP adapter) can drive the graph. Stage-internal protocol work
(stage plans, delegation checks, reuse verification) lives in :mod:`flow`.
"""

from __future__ import annotations

import ast
import difflib
import hashlib
import json
import operator
import os
import re
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Annotated, TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.types import Send, interrupt

import accounting
import flow
import live_wiring
import playbook
import seats
import self_improvement
from config import OrchestratorConfig, get_config
from flow import (
    DeliverableError,
    StageLedger,
    assert_gate_path,
    check_external_lookups,
    check_work_packages,
    decide_design_mode,
    failure_fingerprint,
    find_deliverable,
    package_waves,
    parse_stage_plan,
    plan_resume,
    route_failure,
    run_stage,
    verify_reuse,
)
from playbook import (
    infer_unit_type,
    injection_block,
    normalize_unit_type,
    provisional_block,
    select_for_unit,
)


def sha256_file(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


# --------------------------------------------------------------------------
# small utilities
# --------------------------------------------------------------------------

def now() -> float:
    return time.time()


def log(msg: str) -> None:
    sys.stderr.write(f"[graph {time.strftime('%H:%M:%S')}] {msg}\n")
    sys.stderr.flush()


def write_json(path: Path, obj) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".tmp.{os.getpid()}")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def append_jsonl(path: Path, obj) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(obj, ensure_ascii=False) + "\n")
        f.flush()
        os.fsync(f.fileno())


KINDS = {"plan", "design", "tests", "code", "review", "test_log", "closure",
         "report", "document", "data_module", "coverage", "acceptance_log",
         "independent_view", "change_plan"}

CANON = ["intake", "organize", "design", "implement", "review", "final_check",
         "close", "report"]


def ref(kind: str, path: Path) -> dict:
    if kind not in KINDS:
        raise ValueError(f"bad kind: {kind}")
    path = Path(path)
    if not path.is_file():
        raise FileNotFoundError(f"artifact missing: {path}")
    return {"kind": kind, "path": str(path.resolve()), "sha256": sha256_file(path)}


def latest(refs: list, kind: str) -> dict | None:
    for r in reversed(refs or []):
        if r.get("kind") == kind:
            return r
    return None


def extract_json(text: str) -> dict | None:
    """Return the last JSON object in ``text`` that carries a ``result`` key."""
    dec = json.JSONDecoder()
    found = []
    i = 0
    text = text or ""
    while True:
        j = text.find("{", i)
        if j < 0:
            break
        try:
            obj, end = dec.raw_decode(text[j:])
            if isinstance(obj, dict):
                found.append(obj)
            i = j + max(1, end)
        except json.JSONDecodeError:
            i = j + 1
    for o in reversed(found):
        if "result" in o:
            return o
    return None


def norm_result(v) -> str:
    s = str(v).strip().lower()
    return "pass" if s in ("pass", "passed", "ok", "true") else "fail"


# --------------------------------------------------------------------------
# approval / adjudication reply parsing
# --------------------------------------------------------------------------

# --------------------------------------------------------------------------
# declared operations (approval) and acceptance items (closure gate)
# --------------------------------------------------------------------------
#
# An order may carry a machine-readable declaration fence:
#
#     ```approval_declaration
#     {"operations": [{"kind": "external_send", "destination": "requester"},
#                      {"kind": "internal"}],
#      "items": [{"id": "report", "text": "...", "evidence_kinds": ["report"]}]}
#     ```
#
# Approval is judged from that declaration alone — the declared operation
# kinds and destinations — never from free-text wording or substring
# markers in the order prose. The vocabulary below ships as code defaults;
# a deployment may override it through config (see the handover note in
# the build record): ``approval_required_operations`` (kinds that stop for
# approval), ``approval_operation_aliases`` (extra exact-token aliases) and
# ``approval_declaration_fence`` (the fence name). graph.py reads those
# with getattr defaults, so it runs unchanged when config does not (yet)
# define them.

#: Canonical operation kinds. ``internal`` is the only kind that never
#: requires approval; an *unknown* declared kind fails closed (approval
#: required) and is recorded as a declaration problem.
APPROVAL_REQUIRED_OPERATIONS = ("external_send", "charge", "delete",
                                "irreversible")
APPROVAL_INTERNAL_OPERATIONS = ("internal",)
_OPERATION_ALIASES = {
    "external_send": "external_send", "send": "external_send",
    "external": "external_send", "dispatch": "external_send",
    "publish": "external_send", "email": "external_send",
    "外部送信": "external_send", "送信": "external_send",
    "charge": "charge", "payment": "charge", "billing": "charge",
    "課金": "charge", "支払い": "charge",
    "delete": "delete", "deletion": "delete", "remove": "delete",
    "削除": "delete",
    "irreversible": "irreversible", "irreversible_change": "irreversible",
    "不可逆変更": "irreversible", "不可逆": "irreversible",
    "internal": "internal", "internal_work": "internal",
    "内部作業": "internal", "内部": "internal",
}


def _fenced_json_blocks(text: str, fence: str) -> list[str]:
    """Raw bodies of every ```<fence> block in ``text``."""
    pat = re.compile(r"^```" + re.escape(fence) + r"[ \t]*\n(.*?)^```[ \t]*$",
                     re.S | re.M)
    return pat.findall(text or "")


def _normalize_operation_kind(raw, aliases: dict) -> str | None:
    if not isinstance(raw, str):
        return None
    return aliases.get(raw.strip().lower()) or aliases.get(raw.strip())


def parse_approval_declaration(text: str,
                               config: OrchestratorConfig | None = None) -> dict:
    """Parse the order's declared operations (and, optionally, its items).

    Returns a record with ``present``, the normalized ``operations`` (each
    ``{"kind", "destination", "declared_kind"}``), the subset that
    requires approval, ``requires_approval``, any ``problems``, and the
    declaration's acceptance ``items`` (unnormalized; see
    :func:`parse_acceptance_items`). No declaration at all is a valid,
    recorded outcome: ``present`` is False and nothing requires approval.
    A declaration that is present but malformed fails closed.
    """
    cfg = config or get_config()
    fence = str(getattr(cfg, "approval_declaration_fence",
                        "approval_declaration") or "approval_declaration")
    required = tuple(getattr(cfg, "approval_required_operations",
                             APPROVAL_REQUIRED_OPERATIONS)
                     or APPROVAL_REQUIRED_OPERATIONS)
    aliases = dict(_OPERATION_ALIASES)
    for k, v in (getattr(cfg, "approval_operation_aliases", None) or {}).items():
        aliases[str(k).strip().lower()] = str(v)
    out: dict = {"present": False, "fence": fence, "operations": [],
                 "approval_operations": [], "requires_approval": False,
                 "problems": [], "items": []}
    blocks = _fenced_json_blocks(text or "", fence)
    if not blocks:
        return out
    out["present"] = True
    if len(blocks) > 1:
        out["problems"].append("multiple approval declaration blocks")
        out["requires_approval"] = True
        return out
    try:
        obj = json.loads(blocks[0])
    except (ValueError, TypeError) as e:
        out["problems"].append(f"approval declaration JSON invalid: {e}")
        out["requires_approval"] = True
        return out
    if not isinstance(obj, dict):
        out["problems"].append("approval declaration must be a JSON object")
        out["requires_approval"] = True
        return out
    raw_ops = obj.get("operations")
    if raw_ops is None and obj.get("operation") is not None:
        raw_ops = [obj.get("operation")]
    if raw_ops is None:
        raw_ops = []
    if not isinstance(raw_ops, list):
        out["problems"].append("approval declaration operations must be a list")
        out["requires_approval"] = True
        return out
    for i, entry in enumerate(raw_ops):
        if isinstance(entry, str):
            entry = {"kind": entry}
        if not isinstance(entry, dict):
            out["problems"].append(f"operation[{i}] must be an object")
            continue
        kind = _normalize_operation_kind(entry.get("kind"), aliases)
        dest = entry.get("destination", entry.get("to", entry.get("target")))
        if kind is None:
            out["problems"].append(
                f"operation[{i}] kind not in the declared vocabulary: "
                f"{entry.get('kind')!r}")
            kind = str(entry.get("kind") or "unknown")
            needs = True  # unknown declared kinds fail closed
        else:
            needs = kind in required
            if needs and not (isinstance(dest, str) and dest.strip()):
                out["problems"].append(
                    f"operation[{i}] ({kind}) declares no destination")
        rec = {"kind": kind,
               "destination": dest if isinstance(dest, str) else None,
               "declared_kind": entry.get("kind")}
        out["operations"].append(rec)
        if needs:
            out["approval_operations"].append(rec)
    items = obj.get("items", obj.get("acceptance_items"))
    if isinstance(items, list):
        out["items"] = items
    elif items is not None:
        out["problems"].append("approval declaration items must be a list")
    out["requires_approval"] = bool(out["approval_operations"]) \
        or bool(out["problems"] and not out["operations"])
    return out


def needs_approval(text: str, config: OrchestratorConfig | None = None) -> bool:
    """Whether the order's *declared* operations need the approval stop.

    Declaration-based only: an approval-required operation kind (external
    send, charge, delete, irreversible change) must appear as data in the
    order's ``approval_declaration`` fence. Free-text wording never makes
    a unit require approval, and an order with no declaration requires
    none. The caller can also force approval per unit (the ``requires_
    approval`` state field, OR-ed in at intake).
    """
    return bool(parse_approval_declaration(text, config)["requires_approval"])


def _normalize_acceptance_item(raw, idx: int) -> dict | None:
    if isinstance(raw, str):
        text = raw.strip()
        return {"id": f"item-{idx}", "text": text} if text else None
    if not isinstance(raw, dict):
        return None
    text = str(raw.get("text") or raw.get("title")
               or raw.get("description") or "").strip()
    if not text:
        return None
    item = {"id": str(raw.get("id") or raw.get("key") or f"item-{idx}"),
            "text": text}
    for key in ("evidence_kinds", "evidence_paths"):
        val = raw.get(key)
        if isinstance(val, list):
            item[key] = [str(v) for v in val]
    if raw.get("required") is False:
        item["required"] = False
    return item


def parse_acceptance_items(text: str,
                           declaration: dict | None = None) -> list[dict]:
    """Read the order's acceptance items for the closure item gate.

    Sources, in order: the approval declaration's ``items`` list, an
    ``acceptance_items`` / ``items`` JSON fence, then the list items under
    an acceptance heading (a Markdown heading mentioning acceptance /
    到達条件 / 受け入れ条件) in the order prose. Item *lists* are read
    mechanically; free prose is never split into items.
    """
    decl_items = (declaration or {}).get("items") or []
    items = [it for it in
             (_normalize_acceptance_item(r, i + 1)
              for i, r in enumerate(decl_items)) if it]
    if items:
        return items
    for fence in ("acceptance_items", "items"):
        for body in _fenced_json_blocks(text or "", fence):
            try:
                obj = json.loads(body)
            except (ValueError, TypeError):
                continue
            raw_list = obj.get("items") if isinstance(obj, dict) else obj
            if isinstance(raw_list, list):
                items = [it for it in
                         (_normalize_acceptance_item(r, i + 1)
                          for i, r in enumerate(raw_list)) if it]
                if items:
                    return items
    lines = (text or "").splitlines()
    in_section = False
    found: list[dict] = []
    for line in lines:
        if re.match(r"^#{1,6}\s", line) or re.match(r"^\*\*.+\*\*\s*$", line):
            low = line.lower()
            in_section = ("acceptance" in low or "到達条件" in line
                          or "受け入れ条件" in line)
            continue
        if not in_section:
            continue
        m = re.match(r"^\s*(?:[-*+]|\d+[.)])\s+(?:\[[ xX]\]\s+)?(.+?)\s*$", line)
        if m and m.group(1).strip():
            found.append({"id": f"item-{len(found) + 1}",
                          "text": m.group(1).strip()})
    return found


def _artifact_resolves(r) -> bool:
    """An artifact reference resolves when its file exists and, when the
    reference carries a sha256, the file still hashes to it."""
    if not isinstance(r, dict) or not r.get("path"):
        return False
    p = Path(os.path.expanduser(str(r["path"])))
    if not p.is_file():
        return False
    sha = r.get("sha256")
    return not sha or sha256_file(p) == str(sha).lower()


def evaluate_acceptance_items(items: list, artifacts: list,
                              final_result: str | None) -> dict:
    """Collate acceptance items, one by one, against facts on disk.

    An item that declares its own evidence (``evidence_paths`` /
    ``evidence_kinds``) is reached only when that evidence exists and
    resolves. An item without declared evidence is reached when the unit
    passed its final check and at least one artifact resolves — the
    item's ``basis`` records which rule decided it, so the verdict is
    auditable rather than asserted.

    Result: all items reached and the final check passed -> ``pass``;
    a major shortfall — no artifacts/evidence at all, or a failed unit
    in which nothing was reached — -> ``fail``; any other shortfall
    (some items unreached while work product exists) -> ``partial``.
    With no items the gate does not decide (``result`` is None).
    """
    arts = list(artifacts or [])
    resolving = [r for r in arts if _artifact_resolves(r)]
    evaluated: list[dict] = []
    for item in items or []:
        ev = dict(item)
        paths = item.get("evidence_paths") or []
        kinds = item.get("evidence_kinds") or []
        if paths:
            ok = all(Path(os.path.expanduser(p)).is_file() for p in paths)
            ev["basis"] = "evidence_paths"
        elif kinds:
            ok = any(r.get("kind") in kinds and _artifact_resolves(r)
                     for r in arts)
            ev["basis"] = "evidence_kinds"
        else:
            ok = final_result == "pass" and bool(resolving)
            ev["basis"] = "unit_passed_with_artifacts"
        ev["reached"] = bool(ok)
        ev["major"] = item.get("required") is not False
        evaluated.append(ev)
    total = len(evaluated)
    reached = sum(1 for e in evaluated if e["reached"])
    major_missed = [e for e in evaluated if not e["reached"] and e["major"]]
    if total == 0:
        result = None
    elif reached == total and final_result == "pass":
        result = "pass"
    elif not resolving or (reached == 0 and final_result != "pass") \
            or (major_missed and final_result == "fail" and reached == 0):
        # Major shortfall: no deliverable/evidence at all, or a failed
        # unit in which nothing was reached.
        result = "fail"
    else:
        result = "partial"
    return {"items": evaluated, "total": total, "reached": reached,
            "result": result}


def check_closure_bundle(closure: dict, *,
                         distillation: str | None = None) -> dict:
    """Check the closure bundle the README claims: result, verification
    evidence, distillation and judgments must all be in place.

    ``distillation`` is the caller-supplied status of the self-improvement
    capture for this closure (``"recorded"`` when the close node runs the
    capture wiring, ``"disabled"`` when improvement was explicitly turned
    off for the orchestrator, ``"error"`` when capture failed). Returns
    ``{"ok", "problems", "checks"}``; the close node downgrades its
    recorded result when this is not ok instead of writing the record
    unconditionally.
    """
    problems: list[str] = []
    checks: dict = {}
    result = closure.get("closure_result") or closure.get("final_result")
    checks["result"] = bool(result)
    if not result:
        problems.append("closure has no result")
    arts = list(closure.get("artifacts") or [])
    # Artifact lists accumulate one reference per round; a superseded
    # reference (same path, older hash) is history, not evidence. The
    # evidence check therefore judges the *latest* reference per path.
    latest_by_path: dict = {}
    for r in arts:
        if isinstance(r, dict) and r.get("path"):
            latest_by_path[str(r["path"])] = r
    current = list(latest_by_path.values())
    resolving = [r for r in current if _artifact_resolves(r)]
    checks["evidence"] = bool(current) and len(resolving) == len(current)
    if not arts:
        problems.append("closure has no evidence artifacts")
    elif not checks["evidence"]:
        problems.append("closure evidence artifacts do not all resolve")
    gate = closure.get("acceptance_gate") or {}
    checks["items_collated"] = "result" in gate
    if not checks["items_collated"]:
        problems.append("acceptance items were not collated at closure")
    checks["distillation"] = distillation in ("recorded", "disabled")
    if distillation == "error":
        problems.append("distillation capture failed at closure")
    elif not checks["distillation"]:
        problems.append("distillation status not recorded at closure")
    judgments = ("adjudications" in closure
                 and (closure.get("review_result") is not None
                      or result == "fail"))
    checks["judgments"] = bool(judgments)
    if not judgments:
        problems.append("closure judgments (review / adjudications) missing")
    return {"ok": not problems, "problems": problems, "checks": checks}


def parse_decision(text, config: OrchestratorConfig | None = None) -> str:
    """Parse a free-text approval reply. Denial wins; ambiguity denies."""
    cfg = config or get_config()
    t = str(text or "").strip().lower()
    tokens = set(re.findall(r"[a-z0-9]+", t))
    deny = any(k in t for k in cfg.deny_words) or bool(tokens & set(cfg.deny_words))
    approve = any(k in t for k in cfg.approve_words) \
        or bool(tokens & set(cfg.approve_words))
    if deny:
        return "denied"
    if approve:
        return "approved"
    return "denied"


def parse_resume(reply, approval_id: str, config: OrchestratorConfig | None = None) -> str:
    """Resume value for an approval: a dict with a matching id, or
    ``APPROVE <id>`` / ``DENY <id>`` text. A mismatched id is never consent."""
    if isinstance(reply, dict):
        if str(reply.get("approval_id")) != str(approval_id):
            return "invalid"
        d = str(reply.get("decision", "")).lower()
        if d in ("approve", "approved"):
            return "approved"
        if d in ("deny", "denied"):
            return "denied"
        return "invalid"
    m = re.match(r"^\s*(APPROVE|DENY)\s+(\S+)\s*$", str(reply or ""), re.I | re.M)
    if m:
        if m.group(2) != str(approval_id):
            return "invalid"
        return "approved" if m.group(1).upper() == "APPROVE" else "denied"
    return parse_decision(reply, config)


def parse_adjudication(reply, adjudication_id: str) -> str:
    """Resume value for an adjudication: dict with matching id, or
    ``ADJUDICATE <id> continue|design|organize|abort`` text."""
    if isinstance(reply, dict):
        if str(reply.get("adjudication_id")) != str(adjudication_id):
            return "invalid"
        d = str(reply.get("decision", "")).lower()
        return d if d in ("continue", "design", "organize", "abort") else "invalid"
    m = re.match(r"^\s*ADJUDICATE\s+(\S+)\s+(continue|design|organize|abort)\s*$",
                 str(reply or ""), re.I | re.M)
    if m:
        if m.group(1) != str(adjudication_id):
            return "invalid"
        return m.group(2).lower()
    return "invalid"


# --------------------------------------------------------------------------
# fixed rejection-reason vocabulary
# --------------------------------------------------------------------------

#: The fixed category set every rejection is classified into. Routing,
#: escalation and adjudication all key off these five values only.
REASON_CATEGORIES = ("spec_mismatch", "test_defect", "impl_bug",
                     "scope_violation", "handoff_invalid")

#: Detailed reason class -> category. A class missing here is a code defect
#: (a missing table row), never a silent fallback.
REASON_CATEGORY_MAP = {
    "spec_mismatch": "spec_mismatch", "cli_mismatch": "spec_mismatch",
    "deliverable_missing": "spec_mismatch",
    "test_defect": "test_defect", "canary_zero_tests": "test_defect",
    "impl_bug": "impl_bug", "tests_failed": "impl_bug",
    "fast_check_failed": "impl_bug",
    "live_unchanged": "impl_bug", "canary_code_is_tests": "impl_bug",
    "acceptance_failed": "impl_bug",
    "declaration_inaccurate": "spec_mismatch",
    "tests_not_discriminating": "test_defect",
    "coverage_structural_only": "test_defect",
    "scope_violation": "scope_violation", "test_modified": "scope_violation",
    "artifact_mismatch": "scope_violation", "split_required": "scope_violation",
    "handoff_invalid": "handoff_invalid",
    "review_unstructured": "handoff_invalid",
}


def classify_reason(reason_class: str, declared: str | None = None) -> str:
    """Map a detailed reason_class to the fixed five-value category.

    A declared value that is already one of the five categories wins. Unknown
    reason classes raise: they are code defects (a missing table row) and are
    not swallowed.
    """
    if declared is not None and declared in REASON_CATEGORIES:
        return declared
    if reason_class in REASON_CATEGORY_MAP:
        return REASON_CATEGORY_MAP[reason_class]
    raise ValueError(f"unmapped reason_class: {reason_class!r}")


# --------------------------------------------------------------------------
# triage fence
# --------------------------------------------------------------------------

TRIAGE_KEYS = ("unit_type", "ambiguity", "design_volume", "tags")
AMBIGUITY_LEVELS = ("normal", "high")
DESIGN_VOLUMES = ("brief", "standard", "detailed")


def parse_triage(plan_text: str) -> tuple[dict, list[str]]:
    """Parse the optional ```triage fence. Always returns the four fixed keys."""
    triage = {"unit_type": None, "ambiguity": "normal",
              "design_volume": "standard", "tags": []}
    problems: list[str] = []
    m = re.search(r"^```triage[ \t]*\n(.*?)^```[ \t]*$", plan_text or "",
                  re.S | re.M)
    if not m:
        return triage, problems
    try:
        obj = json.loads(m.group(1))
    except (ValueError, TypeError) as e:
        problems.append(f"triage JSON invalid: {e}")
        return triage, problems
    if not isinstance(obj, dict):
        problems.append("triage must be a JSON object")
        return triage, problems
    for key in obj:
        if key not in TRIAGE_KEYS:
            problems.append(f"triage key not allowed: {key}")
    if "unit_type" in obj:
        try:
            triage["unit_type"] = normalize_unit_type(obj.get("unit_type"))
        except ValueError:
            problems.append(f"triage unit_type not allowed: {obj.get('unit_type')!r}")
    if "ambiguity" in obj:
        if obj.get("ambiguity") in AMBIGUITY_LEVELS:
            triage["ambiguity"] = obj.get("ambiguity")
        else:
            problems.append(f"triage ambiguity not allowed: {obj.get('ambiguity')!r}")
    if "design_volume" in obj:
        if obj.get("design_volume") in DESIGN_VOLUMES:
            triage["design_volume"] = obj.get("design_volume")
        else:
            problems.append(
                f"triage design_volume not allowed: {obj.get('design_volume')!r}")
    if "tags" in obj:
        tags = obj.get("tags")
        if isinstance(tags, list) and all(isinstance(t, str) for t in tags):
            triage["tags"] = list(tags)
        else:
            problems.append("triage tags must be a list of strings")
    return triage, problems


# --------------------------------------------------------------------------
# structured objections
# --------------------------------------------------------------------------

OBJECTION_FILE = "objection.json"
OBJECTION_TARGETS = ("order", "plan", "design", "tests")


def validate_objection(obj, base_dir: Path | None = None) -> list[str]:
    """Validate a structured objection. Empty list means valid.

    An objection is a seat's formal claim that an upstream artifact (the
    order, the plan, the design, or the tests) is wrong. It is only taken
    seriously with evidence: real files whose sha256 matches.
    """
    if not isinstance(obj, dict):
        return ["objection: top level must be a JSON object"]
    base = Path(base_dir) if base_dir is not None else Path.cwd()
    problems: list[str] = []
    if obj.get("target") not in OBJECTION_TARGETS:
        problems.append(f"objection target not allowed: {obj.get('target')!r}")
    claim = obj.get("claim")
    if not isinstance(claim, str) or not claim.strip():
        problems.append("objection claim is required")
    ruling = obj.get("requested_ruling")
    if not isinstance(ruling, str) or not ruling.strip():
        problems.append("objection requested_ruling is required")
    evidence = obj.get("evidence")
    if not isinstance(evidence, list) or not evidence:
        problems.append("objection evidence must be a non-empty list")
    else:
        for i, item in enumerate(evidence):
            if not isinstance(item, dict):
                problems.append(f"objection evidence[{i}] must be an object")
                continue
            path_s = item.get("path")
            sha = item.get("sha256")
            if not isinstance(path_s, str) or not path_s.strip():
                problems.append(f"objection evidence[{i}] path is required")
                continue
            p = Path(os.path.expanduser(path_s))
            if not p.is_absolute():
                p = base / p
            if not p.is_file():
                problems.append(f"objection evidence[{i}] file does not exist: {p}")
                continue
            if not isinstance(sha, str) or not _HEX64_RE.match(sha):
                problems.append(f"objection evidence[{i}] sha256 must be 64-char hex")
                continue
            if sha256_file(p) != sha.lower():
                problems.append(f"objection evidence[{i}] sha256 mismatch: {p}")
    return problems


FEEDBACK_KEYS = ("what", "why", "fix", "example_good", "example_bad")


def normalize_feedback(raw, reason: str, summary: str) -> dict:
    """Fill a feedback record's five fields, with generic defaults.

    Feedback travels with every rejection so the seat that redoes the work
    sees what was wrong, why, how to fix it, and one good / one bad example.
    """
    raw = raw if isinstance(raw, dict) else {}
    what_default = f"{reason}: {summary}".strip(": ") or "the rejected difference"
    defaults = {
        "what": what_default,
        "why": "the result does not satisfy the stage's acceptance criteria",
        "fix": "address each finding, then update the implementation "
               "and its tests",
        "example_good": "a small change that satisfies every acceptance "
                        "criterion, with tests",
        "example_bad": "a change that leaves the findings unaddressed",
    }
    return {k: ((str(raw.get(k) or "").strip() or defaults[k])[:400])
            for k in FEEDBACK_KEYS}


def format_feedback_block(reason: str, fb: dict) -> str:
    return (
        f"Previous rejection (reason class: {reason})\n"
        f"WHAT: {fb.get('what')}\n"
        f"WHY: {fb.get('why')}\n"
        f"FIX: {fb.get('fix')}\n"
        f"EXAMPLE (good): {fb.get('example_good')}\n"
        f"EXAMPLE (bad): {fb.get('example_bad')}\n"
    )


def ruling_state_update(s: dict, resolved: dict) -> dict:
    """Carry a design/test-defect adjudication ruling into the next design seat."""
    if resolved.get("decision") != "design":
        return {}
    objection = resolved.get("objection") or {}
    if not (resolved.get("category") == "test_defect"
            or objection.get("target") == "tests"):
        return {}
    aid = resolved.get("id") or resolved.get("adjudication_id") or ""
    ruling_text = str(resolved.get("ruling_text") or "")[:4000]
    feedback = {
        "what": str(objection.get("claim") or "")[:800],
        "why": ruling_text,
        "fix": ruling_text,
        "example_good": objection.get("requested_ruling") or "",
        "example_bad": "reissuing the same tests without applying the ruling",
    }
    rejection = {
        "reason_category": "test_defect",
        "reason_class": "test_defect",
        "stage": "adjudicate",
        "adjudication_id": aid,
        "feedback": feedback,
    }
    return {
        "rejections": [*(s.get("rejections") or []), rejection],
        "last_reason_category": "test_defect",
        "last_reason_class": "test_defect",
    }


def summarize_cost(entries: list) -> dict:
    agg: dict = {}
    for e in entries or []:
        st = e["stage"]
        if st not in agg:
            agg[st] = {"stage": st, "seat": e["seat"], "seconds": 0.0,
                       "tokens": None, "tokens_unavailable_reason": None}
        agg[st]["seconds"] += float(e.get("seconds") or 0.0)
        tok = e.get("tokens")
        if tok is None:
            if e.get("tokens_unavailable_reason"):
                agg[st]["tokens_unavailable_reason"] = e["tokens_unavailable_reason"]
        else:
            agg[st]["tokens"] = (agg[st]["tokens"] or 0) + int(tok)
    total = {"seconds": sum(v["seconds"] for v in agg.values()),
             "tokens": None}
    toks = [v["tokens"] for v in agg.values() if v["tokens"] is not None]
    if toks:
        total["tokens"] = sum(toks)
    return {"by_stage": list(agg.values()), "total": total}


def describe_outcome(out: dict) -> dict:
    """Summarize a graph invocation result for the layer above the graph.

    An interrupted run reports the pending payload (approval or
    adjudication); a finished run reports its result, with a denial at the
    approval stop surfaced as the result.
    """
    payload = pending_payload(out)
    if payload is not None:
        if isinstance(payload, dict) and payload.get("kind") == "adjudication":
            return {"status": "interrupted", "adjudication": payload}
        return {"status": "interrupted", "approval": payload}
    result = out.get("final_result")
    decision = out.get("approval_decision")
    if decision == "denied":
        result = "denied"
    rep = out.get("report") or {}
    summary = ""
    unit_id = out.get("unit_id")
    try:
        if rep.get("path"):
            data = json.loads(Path(rep["path"]).read_text(encoding="utf-8"))
            summary = data.get("summary", "")
            unit_id = data.get("unit_id", unit_id)
    except Exception:  # noqa: BLE001
        pass
    return {"status": "completed", "result": result,
            "approval_decision": decision, "unit_id": unit_id,
            "summary": summary}


def pending_payload(out) -> dict | None:
    """Extract the pending interrupt payload from a graph result, if any."""
    interrupts_ = getattr(out, "__interrupt__", None) if not isinstance(out, dict) \
        else out.get("__interrupt__")
    if not interrupts_:
        return None
    first = interrupts_[0]
    value = getattr(first, "value", first)
    return value if isinstance(value, dict) else {"value": value}


def _raw_deliverable_obj(text: str) -> dict | None:
    """The raw JSON object of the ```deliverable fence, unvalidated.

    :func:`flow.find_deliverable` returns the normalized declaration
    (kind/paths/data_modules); auxiliary declaration keys such as
    ``work_packages`` are read from the raw object here.
    """
    m = re.search(r"^```deliverable[ \t]*\n(.*?)^```[ \t]*$", text or "",
                  re.S | re.M)
    if not m:
        return None
    try:
        obj = json.loads(m.group(1))
    except (ValueError, TypeError):
        return None
    return obj if isinstance(obj, dict) else None


# --------------------------------------------------------------------------
# change plans, coverage maps, deliverable baselines
# --------------------------------------------------------------------------

def count_changed_lines(before: str | None, after: str | None) -> int:
    """Count added + deleted lines between two texts (None treated as empty)."""
    a = (before or "").splitlines()
    b = (after or "").splitlines()
    total = 0
    sm = difflib.SequenceMatcher(a=a, b=b)
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag != "equal":
            total += (i2 - i1) + (j2 - j1)
    return total


def check_change_plan(plan, changed_lines: int | None = None,
                      threshold: int | None = None) -> list[str]:
    """Structural problems with a change plan, when one was supplied.

    The changed-lines gate is removed: a plan is never *required* because
    of a change's size, and no change is sent back for exceeding a line
    threshold (the ``changed_lines`` / ``threshold`` arguments are kept
    only so existing callers keep working; they no longer decide
    anything). The plan itself stays as material — the design stage reads
    it and verification may use it — so a plan that *is* supplied is still
    validated structurally: an object whose steps each carry a summary
    and a non-empty path list.

    Successor rule, in place of the size gate: the scope of a fix is
    bounded by the scope of the review findings that sent the work back.
    Those findings travel to the implement stage in its request text (see
    ``Orchestrator._review_feedback_block``), which is what keeps a
    remand narrow — not a line count.
    """
    if plan is None:
        return []
    if not isinstance(plan, dict):
        return ["change plan must be a JSON object"]
    steps = plan.get("steps")
    if not isinstance(steps, list) or not steps:
        return ["change plan needs at least 1 step"]
    problems: list[str] = []
    for i, step in enumerate(steps):
        if not isinstance(step, dict):
            problems.append(f"change plan step[{i}] must be an object")
            continue
        summary = step.get("summary")
        if not isinstance(summary, str) or not summary.strip():
            problems.append(f"change plan step[{i}] summary is required")
        paths = step.get("paths")
        if not isinstance(paths, list) or not paths:
            problems.append(f"change plan step[{i}] paths must be a non-empty list")
    return problems


def list_test_names(test_path: Path) -> set[str]:
    """Collect ``test*`` methods of ``unittest.TestCase`` subclasses in a file."""
    names: set[str] = set()
    try:
        tree = ast.parse(Path(test_path).read_text(encoding="utf-8"))
    except (OSError, SyntaxError, UnicodeDecodeError):
        return names
    for node in ast.walk(tree):
        if not isinstance(node, ast.ClassDef):
            continue
        is_case = False
        for base in node.bases:
            if isinstance(base, ast.Attribute) and base.attr == "TestCase":
                is_case = True
            elif isinstance(base, ast.Name) and base.id and base.id.endswith("TestCase"):
                is_case = True
        if not is_case:
            continue
        for item in node.body:
            if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) \
                    and item.name.startswith("test"):
                names.add(item.name)
                names.add(f"{node.name}.{item.name}")
    return names


def check_coverage(map_obj, test_path: Path) -> dict:
    """Validate the design's spec->test coverage map. Never mutates the input."""
    result = {"status": "missing", "items": 0, "problems": [], "unmapped_tests": []}
    names = list_test_names(test_path)
    if map_obj is None:
        return result
    if not isinstance(map_obj, dict) or not isinstance(map_obj.get("items"), list):
        result["status"] = "invalid"
        result["problems"].append("coverage must be an object with an items list")
        return result
    items = map_obj["items"]
    if not items:
        result["status"] = "invalid"
        result["problems"].append("coverage items must be non-empty")
        return result
    problems: list[str] = []
    mapped: list[str] = []
    for i, item in enumerate(items):
        if not isinstance(item, dict):
            problems.append(f"coverage item[{i}] must be an object")
            continue
        spec = item.get("spec")
        tests = item.get("tests")
        if not isinstance(spec, str) or not spec.strip():
            problems.append(f"coverage item[{i}] spec is required")
        if not isinstance(tests, list) or not tests \
                or not all(isinstance(t, str) for t in tests):
            problems.append(f"coverage item[{i}] tests must be a non-empty list")
            continue
        for t in tests:
            if t not in names:
                problems.append(f"unknown test: {t}")
            mapped.append(t)
    result["items"] = len(items)
    result["problems"] = problems
    mapped_short = {t.split(".")[-1] for t in mapped}
    result["unmapped_tests"] = sorted(
        n for n in names if n.split(".")[-1] not in mapped_short)
    result["status"] = "invalid" if problems else "ok"
    return result


def store_baseline_copies(paths, dest) -> dict:
    """Copy each existing path's content into ``dest/<sha256>`` (content
    addressed). Returns ``{expanded_path: sha256|None}``; existing copies are
    never overwritten."""
    dest = Path(dest)
    dest.mkdir(parents=True, exist_ok=True)
    out: dict = {}
    for item in paths or []:
        ep = os.path.expanduser(str(item))
        p = Path(ep)
        if not p.is_file():
            out[ep] = None
            continue
        digest = sha256_file(p)
        target = dest / digest
        if not target.exists():
            try:
                target.write_bytes(p.read_bytes())
            except OSError:
                pass
        out[ep] = digest
    return out


def snapshot_paths(paths) -> dict:
    """``{path: sha256|None}`` for the given paths (None = does not exist)."""
    out: dict = {}
    for item in paths or []:
        ep = os.path.expanduser(str(item))
        p = Path(ep)
        out[ep] = sha256_file(p) if p.is_file() else None
    return out


def merge_baseline(base: dict, snap: dict) -> dict:
    """Merge snapshots without mutating inputs; the value recorded first
    wins (a later snapshot of an already-modified file must not replace the
    intake baseline)."""
    out = dict(base or {})
    for k, v in (snap or {}).items():
        if k not in out:
            out[k] = v
    return out


def is_live_code(decl: dict | None) -> bool:
    """A deliverable declaration points at live code when it names existing
    files outside the unit's own work area; those get baselined at intake so
    final_check can prove what actually changed."""
    if not isinstance(decl, dict):
        return False
    return decl.get("kind") == "code" and bool(decl.get("paths"))


# --------------------------------------------------------------------------
# handoffs
# --------------------------------------------------------------------------

HANDOFF_FIELDS = ("assumptions", "rejected_alternatives", "sticking_points")
HANDOFF_REASON = "handoff_invalid"
HANDOFF_STAGES = ("organize", "design", "implement", "review")
_HEX64_RE = re.compile(r"^[0-9a-fA-F]{64}$")


def handoff_file(stage_dir: Path, attempt: int) -> Path:
    """Versioned handoff path: attempt 1 -> handoff.json, n>=2 -> handoff_a{n}.json."""
    stage_dir = Path(stage_dir)
    if int(attempt) <= 1:
        return stage_dir / "handoff.json"
    return stage_dir / f"handoff_a{int(attempt)}.json"


def _handoff_resolve(path_str: str, base: Path) -> Path:
    p = Path(os.path.expanduser(str(path_str)))
    if not p.is_absolute():
        p = base / p
    return p


def _validate_handoff_item(field: str, i: int, item, base: Path) -> list[str]:
    prefix = f"{field}[{i}]"
    if not isinstance(item, dict):
        return [f"{prefix}: must be an object"]
    if field == "assumptions":
        path_s = item.get("path")
        if not isinstance(path_s, str) or not path_s.strip():
            return [f"{prefix}: path is required"]
        sha = item.get("sha256")
        if not isinstance(sha, str) or not _HEX64_RE.match(sha):
            return [f"{prefix}: sha256 must be a 64-char hex string"]
        p = _handoff_resolve(path_s, base)
        if not p.is_file():
            return [f"{prefix}: file does not exist: {p}"]
        if sha256_file(p) != sha.lower():
            return [f"{prefix}: sha256 mismatch: {p}"]
    elif field == "rejected_alternatives":
        name = item.get("name")
        if not isinstance(name, str) or not name.strip():
            return [f"{prefix}: name is required"]
    elif field == "sticking_points":
        path_s = item.get("path")
        if not isinstance(path_s, str) or not path_s.strip():
            return [f"{prefix}: path is required"]
        p = _handoff_resolve(path_s, base)
        if not p.is_file():
            return [f"{prefix}: file does not exist: {p}"]
        sha = item.get("sha256")
        if sha is not None:
            if not isinstance(sha, str) or not _HEX64_RE.match(sha):
                return [f"{prefix}: sha256 must be a 64-char hex string"]
            if sha256_file(p) != sha.lower():
                return [f"{prefix}: sha256 mismatch: {p}"]
        test = item.get("test")
        if test is not None:
            if not isinstance(test, str) or not test.strip():
                return [f"{prefix}: test must be a non-empty string"]
            last = test.split(".")[-1]
            if not last.startswith("test"):
                return [f"{prefix}: test name must start with test: {test}"]
            try:
                body = p.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                return [f"{prefix}: cannot read file for test lookup: {p}"]
            if f"def {last}" not in body:
                return [f"{prefix}: def {last} not found in {p}"]
    return []


def validate_handoff(obj, base_dir: Path | None = None) -> list[str]:
    """Validate a handoff object, returning problem strings (empty = valid).

    Prose is never judged; only references to concrete files, hashes and test
    names are checked. ``base_dir`` resolves relative paths (defaults to cwd).
    """
    if not isinstance(obj, dict):
        return ["handoff: top level must be a JSON object"]
    base = Path(base_dir) if base_dir is not None else Path.cwd()
    problems: list[str] = []
    for field in HANDOFF_FIELDS:
        if field not in obj:
            problems.append(f"{field}: missing")
            continue
        val = obj[field]
        if isinstance(val, dict):
            if val.get("none") is not True:
                problems.append(f"{field}: not a list and not a none marker")
                continue
            reason = val.get("reason")
            if not isinstance(reason, str) or not reason.strip():
                problems.append(f"{field}: none marker requires a non-empty reason")
            continue
        if not isinstance(val, list):
            problems.append(f"{field}: must be a list or a none marker")
            continue
        if not val:
            problems.append(f"{field}: empty list is not allowed")
            continue
        for i, item in enumerate(val):
            problems.extend(_validate_handoff_item(field, i, item, base))
    return problems


def load_handoff(path: Path, base_dir: Path | None = None) -> tuple[dict | None, list[str]]:
    p = Path(path)
    if not p.is_file():
        return None, [f"handoff missing: {p}"]
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except Exception as e:  # noqa: BLE001
        return None, [f"handoff unreadable: {e}"]
    return data, validate_handoff(data, base_dir if base_dir is not None else p.parent)


def handoff_record(stage: str, round_no: int, path: Path, data: dict, attempt: int) -> dict:
    p = Path(path)
    return {
        "stage": stage,
        "round": round_no,
        "attempt": attempt,
        "path": str(p.resolve()),
        "sha256": sha256_file(p),
        "handoff": data,
    }


def handoffs_for_stage(handoffs: list, stage: str) -> list[dict]:
    """Latest recorded handoff per stage, in canonical stage order."""
    out: list[dict] = []
    records = handoffs or []
    for st in HANDOFF_STAGES:
        latest_rec = None
        for h in records:
            if h.get("stage") == st:
                latest_rec = h
        if latest_rec is not None:
            out.append(latest_rec)
    return out


def handoff_prompt_block(path: Path, inputs: list[dict]) -> str:
    lines = [
        "Leave a handoff file for the next stages (required).",
        f"Write it to (absolute path): {path}",
        "JSON format:",
        "{",
        '  "assumptions": [{"path": "<existing file>", "sha256": "<64 hex>", "note": "optional"}],',
        '  "rejected_alternatives": [{"name": "<option name>", "reason": "optional"}],',
        '  "sticking_points": [{"path": "<existing file>", "test": "<optional test name>", "sha256": "<optional>", "note": "optional"}],',
        '  "notes_for_next": "optional (free text for the next seat; not validated)"',
        "}",
        "Each field (assumptions / rejected_alternatives / sticking_points) must be "
        "either a list with at least one entry, or an explicit none marker "
        '{"none": true, "reason": "<non-empty reason>"}. Empty fields and '
        "reason-less 'none' are invalid. References must match the real files "
        "(path and sha256).",
        'Also include "external_lookups": the freshness records for the '
        "research targets this stage owns, or a reasoned none marker "
        '{"none": true, "reason": "..."} when no external lookup was needed. '
        "A stage that owns research, and any handoff that reports sticking "
        "points, is invalid without it.",
    ]
    if inputs:
        lines.append("Handoffs received from earlier stages (read and build on them):")
        for h in inputs:
            lines.append(f"- {h.get('stage')} round {h.get('round')}: "
                         f"{h.get('path')} sha256={h.get('sha256')}")
    else:
        lines.append("Handoffs received from earlier stages: none (first stage).")
    return "\n".join(lines)


# --------------------------------------------------------------------------
# graph state
# --------------------------------------------------------------------------

class GState(TypedDict, total=False):
    unit_id: str
    run_dir: str
    unit_dir: str
    order_path: str
    order_text: str
    thread: str
    stage: str
    requires_approval: bool
    approval_declaration: dict
    acceptance_items: list
    closure_result: str
    deliverable_hashes: dict
    unchanged_detections: list
    residual_items: list
    deferrals: list
    premise_errors: list
    deliverable: dict
    impl_dir: str
    outbox_dir: str
    approval_id: str
    artifacts: list
    rejections: list
    objections: list
    cost_log: list
    plan_round: int
    impl_round: int
    last_reason_class: str
    same_reason_count: int
    review_result: str
    final_result: str
    fast_check_result: str
    deliverable_baseline: dict
    order_deliverable: dict | None
    deliverable_missing: list
    approval_decision: str
    approval_reply: str
    dispatch_path: str
    dispatch_sha256: str
    cost: dict
    closure: dict
    report: dict
    handoffs: list
    handoff_inputs: list
    handoff_result: str
    unit_type: str
    unit_type_source: str
    triage: dict
    triage_problems: list
    design_round: int
    design_result: str
    design_mode: str
    last_reason_category: str
    escalated_category: str
    adjudication: dict
    adjudications: list
    acceptance_result: str
    implement_result: str
    change_sizes: list
    change_plan: dict | None
    coverage: dict
    stage_plan: dict
    plan_problems: list
    work_packages: list
    next_on_fail: str
    failure_history: list
    stage_ledger: str
    lookup_owner: dict
    package: dict
    package_results: Annotated[list, operator.add]
    packages_done: Annotated[list, operator.add]


def initial_state(unit_dir: Path, order_path: Path, thread: str,
                  requires_approval: bool, outbox_dir: Path | None = None,
                  unit_id: str | None = None) -> dict:
    unit_dir = Path(unit_dir)
    return {
        "unit_id": unit_id or thread,
        "run_dir": str(unit_dir),
        "unit_dir": str(unit_dir),
        "order_path": str(order_path),
        "thread": thread,
        "stage": "",
        "requires_approval": requires_approval,
        "outbox_dir": str(outbox_dir or (unit_dir / "outbox")),
        "approval_id": "",
        "artifacts": [], "rejections": [], "objections": [], "cost_log": [],
        "plan_round": 0, "impl_round": 0,
        "last_reason_class": "", "same_reason_count": 0,
        "handoffs": [], "handoff_inputs": [], "handoff_result": "",
        "unit_type": "", "unit_type_source": "", "triage": {},
        "triage_problems": [], "design_round": 0, "last_reason_category": "",
        "escalated_category": "", "adjudication": {}, "adjudications": [],
        "acceptance_result": "", "implement_result": "", "change_sizes": [],
        "coverage": {},
        "approval_declaration": {}, "acceptance_items": [],
        "closure_result": "", "deliverable_hashes": {},
        "unchanged_detections": [],
    }


# --------------------------------------------------------------------------
# the orchestrator
# --------------------------------------------------------------------------

class Orchestrator:
    """Owns one run directory and implements every graph node.

    ``run`` is the run directory (holds ``run.json``, artifacts, transcripts
    and the stage ledger); ``order_path`` is the unit's order file. Seat
    selection, timeouts and vocabularies all come from the process config
    (:func:`config.get_config`).
    """

    def __init__(self, run: Path, order_path: Path, order_text: str,
                 cleanup_stale: bool = False, improvement: bool = True,
                 acceptance_stage: bool = True, mock_handler=None) -> None:
        # The acceptance_check stage is part of the standard gate path and
        # is enabled by default, so the gate level does not depend on how
        # the graph was launched. Passing acceptance_stage=False remains
        # possible only as an explicit, recorded opt-out for a caller that
        # deliberately runs a reduced gate (the report's gate-path check
        # then records acceptance as disabled).
        self.mock_handler = mock_handler
        self.cfg = get_config()
        self.run = Path(run)
        self.order_path = Path(order_path)
        self.order_text = order_text
        self.improvement = improvement
        self.acceptance_stage = acceptance_stage
        self.art = self.run / "artifacts"
        self.art.mkdir(parents=True, exist_ok=True)
        self.trans = self.run / "transcripts"
        self.trans.mkdir(parents=True, exist_ok=True)
        self.perm_path = self.run / "permission-log.jsonl"
        self.events_path = self.run / "stage-timeline.jsonl"
        self.inv_path = self.run / "seat-calls.jsonl"
        self.pid_log = self.run / "seat-processes.jsonl"
        try:
            self.run_id = json.loads((self.run / "run.json").read_text())["run_id"]
        except Exception:  # noqa: BLE001
            self.run_id = self.run.name
        self.invocations: list[dict] = []
        self.playbook_path = Path(os.environ.get(
            "ORCHESTRATOR_PLAYBOOK",
            str(self.cfg.base_dir / "rule-registry.json")))
        self.unit_type_override = os.environ.get("ORCHESTRATOR_UNIT_TYPE", "")
        if cleanup_stale:
            import liveness
            liveness.cleanup_stale_seats(self.pid_log, self.events_path)

    # ---- evidence ---------------------------------------------------------
    def log_event(self, thread: str, stage: str, event: str, **extra) -> None:
        rec = {"t": now(), "pid": os.getpid(), "thread": thread,
               "stage": stage, "event": event}
        rec.update(extra)
        append_jsonl(self.events_path, rec)

    # ---- seat calls ---------------------------------------------------------
    def _dir(self, thread: str, stage: str, round_no: int) -> Path:
        return self.art / thread / f"{stage}_v{round_no}"

    def _seat_for(self, stage: str) -> str:
        return self.cfg.stage_seat.get(stage) or "organizer"

    def _timeout(self, stage: str) -> float:
        return float(self.cfg.stage_timeouts.get(stage, 900))

    def _seat_call(self, thread: str, stage: str, round_no: int, cwd: Path,
                   prompt: str, timeout: float, *, seat: str | None = None) -> dict:
        if seat is None:
            seat = self._seat_for(stage)
            if stage == "implement" and getattr(self, "_impl_seat", None):
                seat = self._impl_seat
        tag = f"{stage}_v{round_no}"
        transcript = self.trans / thread / f"{tag}.jsonl"
        stderr = self.trans / thread / f"{tag}.stderr.log"
        log(f"{thread}/{stage}: {seat} cwd={cwd}")
        t0 = now()
        res = seats.run_seat(seat, cwd, prompt, transcript=transcript,
                             stderr_path=stderr, perm_path=self.perm_path,
                             timeout=timeout, pid_log=self.pid_log,
                             mock_handler=self.mock_handler)
        rec = {
            "thread": thread, "stage": stage, "seat": seat,
            "session_id": res.get("session_id"),
            "transcript": str(transcript.resolve()),
            "root_pid": res.get("root_pid"),
        }
        self.invocations.append(rec)
        append_jsonl(self.inv_path, rec)
        log(f"{thread}/{stage}: session={res.get('session_id')} ok={res.get('ok')} "
            f"seconds={now() - t0:.1f} err={res.get('error')}")
        res = dict(res)
        res["handoff_required"] = stage in HANDOFF_STAGES
        res["transcript"] = str(transcript.resolve())
        res["seconds"] = now() - t0
        return res

    def _cost_entry(self, stage: str, seat: str, seconds: float, tokens,
                    reason: str | None) -> dict:
        return {"stage": stage, "seat": seat, "seconds": round(float(seconds), 3),
                "tokens": tokens, "tokens_unavailable_reason": reason}

    def _cost_for(self, stage: str, res: dict) -> dict:
        tokens = res.get("tokens")
        if tokens is None and isinstance(res.get("usage"), dict):
            tokens = res["usage"].get("total_tokens")
        reason = None if tokens is not None else "seat did not report tokens"
        return self._cost_entry(stage, res.get("seat") or self._seat_for(stage),
                                res.get("seconds") or 0.0, tokens, reason)

    def _stage_ledger(self) -> StageLedger:
        return StageLedger(self.run / "stage-journal.jsonl")

    def _accept_artifacts(self, s: GState, decl: dict | None) -> None:
        """Record an accepted pass so later units can reuse verified outputs.

        Called when final_check passes: the unit's artifacts (and the
        declared deliverable paths) enter the stage ledger as *accepted*,
        which is what :func:`flow.verify_reuse` checks a reuse claim
        against.
        """
        outs: list[dict] = []
        seen: set[str] = set()
        for r in s.get("artifacts", []):
            if r.get("kind") not in ("plan", "design", "tests", "code",
                                     "data_module", "document"):
                continue
            if r["path"] in seen:
                continue
            seen.add(r["path"])
            outs.append({"path": r["path"], "sha256": r["sha256"]})
        for p in (decl or {}).get("paths", []):
            pp = Path(os.path.expanduser(str(p)))
            if pp.is_file() and str(pp) not in seen:
                seen.add(str(pp))
                outs.append({"path": str(pp), "sha256": sha256_file(pp)})
        if outs:
            self._stage_ledger().accept(outs, unit=s.get("unit_id", ""))

    # ---- handoffs -----------------------------------------------------------
    def _handoff_begin(self, s: GState, stage: str, rnd: int, stage_dir: Path):
        handoffs = list(s.get("handoffs") or [])
        inputs = handoffs_for_stage(handoffs, stage)
        consumed = [{"stage": h.get("stage"), "round": h.get("round"),
                     "path": h.get("path"), "sha256": h.get("sha256")}
                    for h in inputs]
        thread = s.get("thread", "?")
        self.log_event(thread, stage, "handoff_inputs", round=rnd, consumed=consumed)
        handoff_inputs = list(s.get("handoff_inputs") or []) + [
            {"stage": stage, "round": rnd, "consumed": consumed}]
        block = handoff_prompt_block(handoff_file(Path(stage_dir), 1), inputs)
        return block, {"handoff_inputs": handoff_inputs}

    def _handoff_finish(self, s: GState, stage: str, rnd: int, stage_dir: Path,
                        res: dict, seat_name: str) -> dict:
        """Collect and validate the stage's handoff, with bounded repair rounds.

        A stage whose handoff stays invalid after the repair budget marks the
        unit ``handoff_result == "invalid"``; the routers close the unit
        rather than letting unverified context flow downstream.
        """
        handoffs = list(s.get("handoffs") or [])
        rejections = list(s.get("rejections") or [])
        cost: list[dict] = []
        thread = s.get("thread", "?")
        stage_dir = Path(stage_dir)
        if not res.get("handoff_required"):
            return {"handoffs": handoffs, "handoff_result": "not_collected",
                    "rejections": rejections, "handoff_cost": cost}
        attempt = 1
        while True:
            target = handoff_file(stage_dir, attempt)
            data, problems = load_handoff(target)
            research = (s.get("stage_plan") or {}).get("research") or {}
            sticking = data.get("sticking_points") if isinstance(data, dict) else None
            blocked = bool(problems) or (isinstance(sticking, list) and len(sticking) > 0)
            problems = list(problems) + check_external_lookups(
                data or {}, research=research, stage=stage, blocked=blocked)
            if not problems:
                handoffs.append(handoff_record(stage, rnd, target, data, attempt))
                return {"handoffs": handoffs, "handoff_result": "pass",
                        "rejections": rejections, "handoff_cost": cost}
            fp = failure_fingerprint(HANDOFF_REASON, problems)
            rejections.append({
                "reason_class": HANDOFF_REASON, "stage": stage, "round": rnd,
                "attempt": attempt, "problems": problems, "fingerprint": fp,
                "feedback": normalize_feedback({
                    "what": "invalid handoff: " + "; ".join(problems),
                    "why": "downstream stages build on these references; "
                           "unverifiable references are not carried forward",
                    "fix": "rewrite the handoff so every reference resolves "
                           "to a real file with a matching sha256, or use an "
                           "explicit none marker with a reason",
                }, HANDOFF_REASON, "; ".join(problems)),
            })
            if attempt >= self.cfg.handoff_max_attempts:
                self.log_event(thread, stage, "handoff_invalid", round=rnd,
                               problems=problems)
                return {"handoffs": handoffs, "handoff_result": "invalid",
                        "rejections": rejections, "handoff_cost": cost}
            attempt += 1
            nxt = handoff_file(stage_dir, attempt)
            prompt = (
                "Your handoff file was invalid. Problems:\n- "
                + "\n- ".join(problems)
                + f"\nWrite a corrected handoff JSON to: {nxt}\n"
                + handoff_prompt_block(nxt, handoffs_for_stage(handoffs, stage))
            )
            res2 = self._seat_call(thread, stage, rnd, stage_dir, prompt,
                                   self._timeout(stage), seat=seat_name)
            cost.append(self._cost_for(stage, res2))

    def _handoff_from_record(self, s: GState, stage: str, rnd: int,
                             handoff_output: dict | None) -> dict:
        """Build the handoff-finish result for a ledger-reused stage.

        The recorded handoff file is re-validated (existence + hashes); a
        record that no longer validates is treated as invalid, exactly like
        a fresh handoff that fails validation.
        """
        handoffs = list(s.get("handoffs") or [])
        rejections = list(s.get("rejections") or [])
        if not handoff_output:
            return {"handoffs": handoffs, "handoff_result": "invalid",
                    "rejections": rejections, "handoff_cost": []}
        p = Path(handoff_output["path"])
        data, problems = load_handoff(p)
        if problems:
            return {"handoffs": handoffs, "handoff_result": "invalid",
                    "rejections": rejections, "handoff_cost": []}
        handoffs.append(handoff_record(stage, rnd, p, data, 1))
        return {"handoffs": handoffs, "handoff_result": "pass",
                "rejections": rejections, "handoff_cost": []}

    def _merge_handoff(self, out: dict, hfin: dict) -> dict:
        """Merge handoff-finish fields without clobbering stage-built rejections."""
        hfin = dict(hfin)
        rejs = hfin.pop("rejections", None)
        cost = hfin.pop("handoff_cost", None)
        out.update(hfin)
        if rejs is not None and "rejections" not in out:
            out["rejections"] = rejs
        if cost:
            out["cost_log"] = list(out.get("cost_log") or []) + cost
        return out

    # ---- post-processing: classify, route, capture, escalate -----------------
    def _trace(self, name: str, fn):
        def wrapped(s: GState):
            thread = s.get("thread", "?")
            t0 = now()
            self.log_event(thread, name, "start")
            try:
                out = fn(s)
            except BaseException as e:  # includes GraphInterrupt on pause
                self.log_event(thread, name, "pause", seconds=round(now() - t0, 3),
                               reason=type(e).__name__)
                raise
            self.log_event(thread, name, "end", seconds=round(now() - t0, 3))
            if isinstance(out, dict):
                out = self._postprocess(s, out)
            return out
        wrapped.__name__ = f"traced_{name}"
        return wrapped

    def _postprocess(self, s: GState, out: dict) -> dict:
        """Classify, capture, and escalate newly added rejections from any node."""
        if "rejections" not in out:
            return out
        prior = list(s.get("rejections") or [])
        all_rej = out.get("rejections") or []
        new = all_rej[len(prior):]
        if not new:
            return out
        last_cat = None
        for r in new:
            try:
                cat = classify_reason(r.get("reason_class"), r.get("reason_category"))
            except ValueError:
                cat = REASON_CATEGORY_MAP["review_unstructured"]
            r["reason_category"] = cat
            last_cat = cat
        if last_cat is not None:
            out["last_reason_category"] = last_cat
            try:
                subjects = [r.get("reason_class") for r in new if r.get("reason_class")]
                subjects += list(out.get("deliverable_missing") or [])
                last_stage = new[-1].get("stage")
                last_class = new[-1].get("reason_class")
                if last_stage == "fast_check" and last_class == "fast_check_failed":
                    # A failing fast_check is owned by implement first; when the
                    # very same failure returns after implement had it, the plan
                    # itself is the problem, so the ladder goes straight to
                    # organize (two identical fast_check failures -> organize).
                    fp = failure_fingerprint(last_class, subjects or [last_class])
                    hist = list(s.get("failure_history") or [])
                    sent_back = any(
                        h.get("fingerprint") == fp and h.get("sent_to") == "implement"
                        for h in hist)
                    nxt = "organize" if sent_back else "implement"
                    hist.append({"fingerprint": fp, "sent_to": nxt})
                    out["next_on_fail"] = nxt
                    out["failure_history"] = hist
                else:
                    hist = list(s.get("failure_history") or [])
                    # Unchanged round trips route on the normalized
                    # unchanged fingerprint (flow.unchanged_fingerprint),
                    # so the subjects are the unchanged deliverable paths,
                    # not the varying rejection batch.
                    unchanged_subjects = None
                    if new[-1].get("reason_class") in (
                            "live_unchanged", "unchanged", "no_change"):
                        det_paths = (out.get("unchanged_detections")
                                     or [{}])[-1].get("paths") or []
                        if det_paths:
                            unchanged_subjects = list(det_paths)
                    routed = route_failure(
                        last_cat, subjects or [last_cat],
                        history=hist,
                        reason_class=new[-1].get("reason_class"),
                        unchanged_subjects=unchanged_subjects)
                    hist.append({"fingerprint": routed["fingerprint"],
                                 "sent_to": routed["next"]})
                    out["next_on_fail"] = routed["next"]
                    out["failure_history"] = hist
                    if routed["escalated"]:
                        out["escalated_category"] = last_cat
            except (ValueError, TypeError) as e:
                log(f"{s.get('thread', '?')}/postprocess: route_failure skipped: {e}")
        if self.improvement:
            try:
                uid = s.get("unit_id")
                for r in new:
                    live_wiring.capture_rejection(uid, r)
            except Exception as e:  # noqa: BLE001 - capture must never stop a stage
                log(f"self-improvement capture_rejection: error {type(e).__name__}: {e}")
        escalated = out.get("escalated_category") or s.get("escalated_category")
        if escalated and any(r.get("reason_category") == escalated for r in new):
            if not (isinstance(out.get("adjudication"), dict)
                    and out["adjudication"].get("status") == "pending"):
                out["adjudication"] = {
                    "status": "pending", "trigger": "recurrence",
                    "category": escalated, "id": "RUL-" + uuid.uuid4().hex[:12],
                }
        return out

    # ---- playbook injection ---------------------------------------------------
    def _lesson_block(self, s: GState, stage: str) -> str:
        order_text = s.get("order_text") or self.order_text
        unit_type = s.get("unit_type") or self.unit_type_override \
            or infer_unit_type(order_text)
        entries = select_for_unit(self.playbook_path, unit_type, order_text,
                                  limit=3, stage=stage)
        provisional = []
        if self.improvement:
            try:
                provisional = live_wiring.provisional_lessons(s.get("unit_id"))
            except Exception as e:  # noqa: BLE001
                log(f"self-improvement provisional_lessons: error {type(e).__name__}: {e}")
                provisional = []
        block = injection_block(entries) + provisional_block(provisional)
        self._record_injection(s, stage, unit_type, entries, provisional)
        return block

    def _record_injection(self, s: GState, stage: str, unit_type: str,
                          entries: list[dict], provisional: list[dict]) -> None:
        if not self.playbook_path.exists() and not provisional:
            return
        path = self.run / "injected_rules.json"
        try:
            prev = json.loads(path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            prev = {}
        stages = sorted(set((prev.get("stages") or []) + [stage]))
        prov = list(prev.get("provisional") or [])
        seen = {p.get("event_id") for p in prov if isinstance(p, dict)}
        for e in provisional or []:
            eid = e.get("event_id") if isinstance(e, dict) else None
            if eid in seen:
                continue
            if eid:
                seen.add(eid)
            prov.append({"event_id": eid, "stage": e.get("stage"),
                         "reason_category": e.get("reason_category")})
        by_stage = dict(prev.get("by_stage") or {})
        by_stage[stage] = [e["id"] for e in entries]
        rec = {
            "unit_id": s.get("unit_id"),
            "unit_type": unit_type,
            "selected": [e["id"] for e in entries],
            "selected_entries": entries,
            "playbook": str(self.playbook_path),
            "stages": stages,
            "provisional": prov,
            "by_stage": by_stage,
        }
        try:
            rec["playbook_sha256"] = sha256_file(self.playbook_path)
        except OSError:
            rec["playbook_sha256"] = None
        write_json(path, rec)

    def _prompt(self, stage: str, default: str, **kw) -> str:
        """Render a stage prompt: a configured template wins; the built-in
        default (already rendered by the node) is the fallback."""
        tpl = self.cfg.prompt_templates.get(stage)
        if tpl:
            try:
                return tpl.format(**kw)
            except (KeyError, IndexError, ValueError):
                pass
        return default


    # ---- shared node helpers --------------------------------------------------
    def _seat_capabilities(self) -> dict:
        caps_path = self.cfg.base_dir / "capability-registry.json"
        if caps_path.is_file():
            try:
                return flow.load_seat_capabilities(caps_path)
            except Exception as e:  # noqa: BLE001
                log(f"seat capabilities unreadable: {e}")
        return {}

    def _call_delegated_lookup(self, thread: str, stage: str, rnd: int,
                               d: Path, delegation: dict):
        """Run a delegated external lookup on the delegation-owner seat."""
        targets = list(delegation.get("targets") or [])
        owner = delegation.get("seat") or self._seat_for(stage)
        prompt = flow.delegated_lookup_prompt(
            stage=stage, depth=delegation.get("depth") or "standard",
            targets=targets, order_path=str(self.order_path),
            out_path=str(d / "lookup-records.json"))
        self._seat_call(thread, stage, rnd, d, prompt, self._timeout(stage),
                        seat=owner)
        return flow.parse_delegated_lookups(d / "lookup-records.json", seat=owner,
                                            targets=targets)

    def _run_stage(self, s: GState, stage: str, rnd: int, d: Path, call_seat):
        return run_stage(
            stage=stage,
            research=(s.get("stage_plan") or {}).get("research") or {},
            capabilities=self._seat_capabilities(),
            call_lookup=lambda delegation: self._call_delegated_lookup(
                s["thread"], stage, rnd, d, delegation),
            call_seat=call_seat, ledger=None, key=None)

    def _feedback_extra(self, s: GState) -> str:
        reason = s.get("last_reason_class") or ""
        if not reason:
            return ""
        rejs = s.get("rejections") or []
        fb = rejs[-1].get("feedback") if rejs else None
        if isinstance(fb, dict):
            return "\n" + format_feedback_block(reason, fb) + "\n"
        return f"\nPrevious rejection reason class: {reason}. Fix it.\n"

    def _review_feedback_block(self, s: GState) -> str:
        """The remand wiring for the implement stage: the latest review
        rejection's findings *and* where the review and the design live.

        A remand is only actionable when the seat that redoes the work
        receives, in its own request text, (1) what the review found,
        (2) the review artifact to read, and (3) the design document's
        location. This block is appended to the implement request
        whenever the most recent rejection came from review (or carries
        review feedback); the generic last-rejection block alone did not
        name the review or design locations.
        """
        rejs = [r for r in (s.get("rejections") or []) if isinstance(r, dict)]
        review_rejs = [r for r in rejs if r.get("stage") == "review"]
        if not review_rejs:
            return ""
        last = review_rejs[-1]
        # Only wire it when the review rejection is the latest remand the
        # implement stage is answering (a later fast/final-check rejection
        # is already covered by _feedback_extra).
        if rejs and rejs[-1] is not last and \
                rejs[-1].get("stage") not in ("review",):
            return ""
        review_ref = latest(s.get("artifacts") or [], "review")
        design_ref = latest(s.get("artifacts") or [], "design")
        lines = ["", "Review findings that sent this work back "
                 "(fix scope: these findings only):"]
        fb = last.get("feedback")
        if isinstance(fb, dict):
            lines.append(format_feedback_block(
                last.get("reason_class") or "review", fb).rstrip())
        else:
            lines.append(f"Reason class: {last.get('reason_class')}")
        for prob in last.get("problems") or []:
            lines.append(f"- {prob}")
        if review_ref:
            lines.append(f"Review document (read it): {review_ref.get('path')}")
        if design_ref:
            lines.append(f"Design document (the design to implement): "
                         f"{design_ref.get('path')}")
        lines.append("")
        return "\n".join(lines) + "\n"

    @staticmethod
    def _reference_block(s: GState) -> str:
        """Artifact references handed from the evidence stages to review.

        The review seat judges the implementation against the plan, the
        design, the tests and the acceptance evidence — so those
        references (paths, as recorded in state) are listed explicitly in
        its request text instead of leaving the seat to guess locations
        from the implementation directory alone.
        """
        arts = s.get("artifacts") or []
        lines = []
        for kind, label in (("plan", "Plan"), ("design", "Design"),
                            ("tests", "Tests"),
                            ("acceptance_log", "Acceptance evidence"),
                            ("coverage", "Coverage map")):
            r = latest(arts, kind)
            if r:
                lines.append(f"{label}: {r.get('path')}")
        return ("\n".join(lines) + "\n") if lines else ""

    def _run_check_command(self, cwd: Path, test_name: str) -> tuple[bool, str]:
        stem = test_name[:-3] if test_name.endswith(".py") else test_name
        cmd = [a.replace("{test}", test_name).replace("{test_module}", stem)
               for a in self.cfg.fast_check_command]
        if not cmd:
            return True, ""
        try:
            p = subprocess.run(cmd, cwd=str(cwd), capture_output=True, text=True,
                               timeout=600)
        except (OSError, subprocess.TimeoutExpired) as e:
            return False, f"check command failed to run: {e}"
        tail = (p.stdout or "")[-2000:] + (p.stderr or "")[-1000:]
        return p.returncode == 0, tail

    def _deliverable_paths(self, s: GState) -> tuple[dict, list[str]]:
        """Resolve the current deliverable declaration to existing paths."""
        decl = s.get("deliverable") or s.get("order_deliverable") \
            or {"kind": "code", "paths": [], "data_modules": []}
        paths = [os.path.expanduser(p) for p in decl.get("paths") or []]
        paths += [os.path.expanduser(p) for p in decl.get("data_modules") or []]
        existing = [p for p in paths if Path(p).is_file()]
        missing = [p for p in paths if not Path(p).is_file()]
        return decl, missing, existing

    def _design_views(self, thread: str, rnd: int, d: Path,
                      count: int = 2) -> tuple[list[dict], list[dict]]:
        """Run the planned number of independent design views concurrently.

        Each view seat writes its own take on the order *without* seeing the
        main design or the other views; the files ride along as
        ``independent_view`` artifacts so the review stage can compare.
        Returns (artifacts, cost entries).
        """
        from concurrent.futures import ThreadPoolExecutor
        count = max(int(count or 0), 1)

        def one(n: int):
            target = d / f"view_{n}.md"
            prompt = (
                f"Write independent design view {n}. Do not look at any "
                "other view or at the main design.\n"
                f"Order file: {self.order_path}\n"
                f"Write your view in Markdown to this absolute path: {target}\n"
                "Reply with exactly: DONE"
            )
            return n, self._seat_call(thread, f"design_view_{n}", rnd, d,
                                      prompt, self._timeout("design"))

        arts: list[dict] = []
        cost: list[dict] = []
        with ThreadPoolExecutor(max_workers=count) as pool:
            results = list(pool.map(one, range(1, count + 1)))
        for n, res in results:
            target = d / f"view_{n}.md"
            cost.append(self._cost_for(f"design_view_{n}", res))
            if target.is_file():
                arts.append(ref("independent_view", target))
            else:
                log(f"design view {n} produced no output")
        return arts, cost

    # ---- nodes ---------------------------------------------------------------
    def intake(self, s: GState) -> dict:
        order = self.order_path.read_text(encoding="utf-8")
        # Approval is decided from the declared operations/destinations
        # only. With no declaration the record says so explicitly
        # (present=False) and no approval is required; the caller's
        # per-unit force flag still wins.
        declaration = parse_approval_declaration(order, self.cfg)
        req = bool(s.get("requires_approval")) or bool(
            declaration["requires_approval"])
        acceptance_items = parse_acceptance_items(order, declaration)
        if declaration["problems"]:
            self.log_event(s.get("thread", "?"), "intake",
                           "approval_declaration_problems",
                           problems=declaration["problems"])
        baseline = dict(s.get("deliverable_baseline") or {})
        try:
            decl = find_deliverable(order)
        except DeliverableError as e:
            log(f"intake: ignoring invalid deliverable declaration: {e}")
            decl = None
        if is_live_code(decl):
            snap = snapshot_paths(list(decl["paths"]) + list(decl["data_modules"]))
            baseline = merge_baseline(baseline, snap)
            copies = store_baseline_copies(
                decl["paths"] + decl["data_modules"], self.run / "baseline")
            baseline = merge_baseline(baseline, copies)
        unit_type = ""
        unit_type_source = ""
        if self.unit_type_override:
            try:
                unit_type = normalize_unit_type(self.unit_type_override)
                unit_type_source = "env"
            except ValueError:
                log(f"intake: ignoring invalid ORCHESTRATOR_UNIT_TYPE="
                    f"{self.unit_type_override!r}")
        if not unit_type:
            unit_type = infer_unit_type(order)
            unit_type_source = "intake"
        return {
            "order_text": order,
            "order_deliverable": decl,
            "deliverable_baseline": baseline,
            "requires_approval": req,
            "approval_declaration": declaration,
            "acceptance_items": acceptance_items,
            "unit_type": unit_type,
            "unit_type_source": unit_type_source,
            "stage": "intake",
        }

    def organize(self, s: GState) -> dict:
        thread = s["thread"]
        if self.improvement:
            try:
                live_wiring.kick_drain()
            except Exception as e:  # noqa: BLE001 - recovery must not block organize
                log(f"self-improvement kick_drain: error {type(e).__name__}: {e}")
        rnd = int(s.get("plan_round", 0)) + 1
        d = self._dir(thread, "plan", rnd)
        d.mkdir(parents=True, exist_ok=True)
        plan_path = d / "plan.md"
        lesson_block = self._lesson_block(s, "organize")
        hblock, hbegin = self._handoff_begin(s, "organize", rnd, d)
        extra = self._feedback_extra(s)

        def call_seat(instructions):
            default = (
                "You are the organize-stage seat of a multi-agent orchestrator.\n"
                f"{lesson_block}"
                f"Working directory: {d}\n"
                f"Order file: {self.order_path}\n"
                "Read the order with your tools and write a Markdown plan to "
                f"{plan_path} covering: the goal, the acceptance conditions "
                "(every specification item of the order, none omitted), and "
                "the constraints. Summarize in your own words; do not quote "
                f"the order verbatim. Create no other files, and no code or "
                f"tests.{extra}\n"
                "- At the end of the plan, optionally add a ```triage fence "
                "with a JSON object holding only these keys: unit_type (one of "
                "the configured unit types), ambiguity (normal/high), "
                "design_volume (brief/standard/detailed), tags (list of "
                "strings).\n"
                "- Optionally add a ```stage_plan fence (see the stage-plan "
                "schema in the instructions below) to declare research, reuse "
                "of earlier accepted stage outputs, or a work-package split. "
                "Overriding a default requires a reason.\n"
                f"{instructions}\n"
                f"{hblock}\n"
                "Reply with exactly: DONE organize"
            )
            prompt = self._prompt(
                "organize", default, lessons=lesson_block, work_dir=str(d),
                order_path=str(self.order_path), target_path=str(plan_path),
                extra=extra, instructions=instructions, handoff_block=hblock)
            return self._seat_call(thread, "organize", rnd, d, prompt,
                                   self._timeout("organize"))

        stage_out = self._run_stage(s, "organize", rnd, d, call_seat)
        res = stage_out["result"] or {}
        if not plan_path.is_file():
            raise RuntimeError(f"organize did not write {plan_path}: {res.get('error')}")
        plan_text = plan_path.read_text(encoding="utf-8")
        triage, triage_problems = parse_triage(plan_text)
        stage_plan, plan_problems = parse_stage_plan(plan_text, triage)
        reuse_ok, reuse_rejected = verify_reuse(
            list(stage_plan.get("reuse") or []), self._stage_ledger())
        for item in reuse_rejected:
            self.log_event(thread, "organize", "reuse_rejected",
                           reason=item.get("reason"),
                           path=str(item.get("item", {}).get("path")))
        if reuse_rejected:
            plan_problems = plan_problems + [
                f"reuse rejected: {r['reason']}: {r.get('item', {}).get('path')}"
                for r in reuse_rejected]
        if stage_plan.get("design_mode") == "adopt" and not reuse_ok:
            # An adopt mode without verified reuse is meaningless: the
            # design stage would adopt from outputs that were never
            # accepted into the ledger.
            stage_plan["design_mode"] = "fresh"
        stage_plan["reuse_verified"] = reuse_ok
        out = {
            "stage": "organize",
            "plan_round": rnd,
            "artifacts": list(s.get("artifacts") or []) + [ref("plan", plan_path)],
            "triage": triage,
            "triage_problems": triage_problems,
            "stage_plan": stage_plan,
            "plan_problems": plan_problems,
            "lookup_owner": stage_out.get("delegation"),
            "cost_log": list(s.get("cost_log") or []) + [self._cost_for("organize", res)],
        }
        if triage.get("unit_type"):
            out["unit_type"] = triage["unit_type"]
            out["unit_type_source"] = "triage"
        out.update(hbegin)
        hfin = self._handoff_finish(s, "organize", rnd, d, res,
                                    self._seat_for("organize"))
        return self._merge_handoff(out, hfin)

    def design(self, s: GState) -> dict:
        thread = s["thread"]
        rnd = int(s.get("design_round", 0)) + 1
        d = self._dir(thread, "design", rnd)
        d.mkdir(parents=True, exist_ok=True)
        stage_plan = s.get("stage_plan") or {}
        prior_design = latest(s.get("artifacts") or [], "design")
        design_mode = decide_design_mode(
            stage_plan.get("design_mode", "fresh"),
            list(stage_plan.get("reuse_verified") or []),
            reentry=bool(s.get("last_reason_category")),
            has_prior=prior_design is not None)
        if design_mode in ("delta", "adopt") and prior_design:
            # Seed the round with the previous design's files so the seat
            # edits the delta instead of regenerating (and silently
            # dropping) the parts that were already accepted.
            flow.seed_round_files(Path(prior_design["path"]).parent, d)
        design_path = d / "design.md"
        test_path = d / "test_unit.py"
        coverage_path = d / "coverage.json"
        plan_ref = latest(s.get("artifacts") or [], "plan")
        lesson_block = self._lesson_block(s, "design")
        hblock, hbegin = self._handoff_begin(s, "design", rnd, d)
        extra = self._feedback_extra(s)

        def call_seat(instructions):
            default = (
                "You are the design-stage seat of a multi-agent orchestrator.\n"
                f"{lesson_block}"
                f"Working directory: {d}\n"
                f"Inputs: order {self.order_path} / plan "
                f"{(plan_ref or {}).get('path', '')}\n"
                f"{extra}{instructions}\n"
                "Steps:\n"
                "1. Read the order and the plan with your tools.\n"
                f"2. Write the design document to {design_path} in Markdown "
                "(structure, public API/CLI specification, error handling, "
                "test policy). Do not quote the order verbatim. If the "
                "deliverable is not a program (a report, a document, ...), "
                "declare it inside the design with a ```deliverable fenced "
                "JSON block: {\"kind\": \"document\", \"paths\": [absolute "
                "paths]} (auxiliary .py data modules go in \"data_modules\"). "
                "For code deliverables the declaration may be omitted, and "
                "the implementation files will be discovered in the implement "
                "directory.\n"
                f"3. Write the tests to {test_path} using only the standard "
                "library's unittest, runnable as `python3 -m unittest -q` in "
                "the working directory. Cover every specification item of the "
                "order with at least one test. The tests are expected to fail "
                "now (there is no implementation yet).\n"
                "4. Optionally write the spec->test coverage map to "
                f"{coverage_path} as JSON: {{\"items\": [{{\"spec\": \"...\", "
                "\"tests\": [\"test name\"]}]}}. Test names must match the "
                "tests you actually wrote.\n"
                "5. Do not write implementation files (that is the implement "
                "stage's job) and no files other than the ones named.\n\n"
                f"{hblock}\n"
                "Reply with exactly: DONE design"
            )
            prompt = self._prompt(
                "design", default, lessons=lesson_block, work_dir=str(d),
                order_path=str(self.order_path),
                plan_path=(plan_ref or {}).get("path", ""),
                target_path=str(design_path), test_path=str(test_path),
                coverage_path=str(coverage_path), extra=extra,
                instructions=instructions, handoff_block=hblock)
            return self._seat_call(thread, "design", rnd, d, prompt,
                                   self._timeout("design"))

        # Ledger reuse: the design stage is keyed by (template, order, plan,
        # feedback). A previous round with the same key whose outputs are
        # still on disk, byte-identical, is reused instead of re-calling
        # the seat.
        plan_text = ""
        if plan_ref:
            try:
                plan_text = Path(plan_ref["path"]).read_text(encoding="utf-8")
            except OSError:
                plan_text = ""
        feedback = [r.get("feedback") for r in s.get("rejections") or []
                    if isinstance(r.get("feedback"), dict)]
        tpl_hash = hashlib.sha256(
            (self.cfg.prompt_templates.get("design")
             or "design-default-v1").encode("utf-8")).hexdigest()
        dkey = flow.stage_key(
            "design", tpl_hash,
            flow.design_stage_inputs(order_text=self.order_text or "",
                                     plan_text=plan_text, feedback=feedback),
            self._seat_for("design"))
        stage_out = run_stage(
            stage="design",
            research=(s.get("stage_plan") or {}).get("research") or {},
            capabilities=self._seat_capabilities(),
            call_lookup=lambda delegation: self._call_delegated_lookup(
                thread, "design", rnd, d, delegation),
            call_seat=call_seat, ledger=self._stage_ledger(), key=dkey,
            required_roles=("design", "tests"))
        reused_outputs: dict[str, dict] = {}
        if stage_out.get("reused"):
            reused_outputs = {o.get("role"): o
                              for o in stage_out.get("outputs") or []}
            design_path = Path(reused_outputs["design"]["path"])
            test_path = Path(reused_outputs["tests"]["path"])
            if "coverage" in reused_outputs:
                coverage_path = Path(reused_outputs["coverage"]["path"])
            res = {"ok": True, "seconds": 0.0, "seat": self._seat_for("design"),
                   "session_id": "ledger-reuse", "error": None,
                   "handoff_required": True}
            hfin = self._handoff_from_record(s, "design", rnd,
                                             reused_outputs.get("handoff"))
        else:
            res = stage_out["result"] or {}
            # Handoff first: the stage's own rejection list is seeded from
            # the handoff result (incoming + handoff rejections), as in
            # review.
            hfin = self._handoff_finish(s, "design", rnd, d, res,
                                        self._seat_for("design"))
        if not design_path.is_file():
            raise RuntimeError(f"design did not write {design_path}: {res.get('error')}")
        design_text = design_path.read_text(encoding="utf-8")
        try:
            decl = find_deliverable(design_text)
        except DeliverableError as e:
            raise RuntimeError(f"design deliverable declaration invalid: {e}") from e
        if decl is None:
            decl = s.get("order_deliverable")
        artifacts = list(s.get("artifacts") or []) + [ref("design", design_path)]
        if test_path.is_file():
            artifacts.append(ref("tests", test_path))
        view_cost: list[dict] = []
        n_views = int(stage_plan.get("design_views") or 0)
        if n_views > 0 and not reused_outputs:
            view_arts, view_cost = self._design_views(thread, rnd, d, n_views)
            artifacts += view_arts
        coverage = {"status": "missing", "items": 0, "problems": [],
                    "unmapped_tests": []}
        rejections = list(hfin.get("rejections") or [])
        base_rej_count = len(rejections)
        if coverage_path.is_file():
            artifacts.append(ref("coverage", coverage_path))
            try:
                map_obj = json.loads(coverage_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                map_obj = None
            coverage = check_coverage(map_obj, test_path)
            if coverage["status"] == "invalid":
                rejections.append({
                    "reason_class": "coverage_structural_only", "stage": "design",
                    "round": rnd, "problems": coverage["problems"],
                    "feedback": normalize_feedback(
                        {"what": "coverage map invalid: "
                                 + "; ".join(coverage["problems"])},
                        "coverage_structural_only", "coverage map invalid"),
                })
        if hfin.get("handoff_result") == "pass" and not reused_outputs:
            outputs = [
                {"path": str(design_path), "sha256": sha256_file(design_path),
                 "role": "design"},
                {"path": str(test_path), "sha256": sha256_file(test_path),
                 "role": "tests"},
            ]
            hp = handoff_file(d, 1)
            if hp.is_file():
                outputs.append({"path": str(hp), "sha256": sha256_file(hp),
                                "role": "handoff"})
            for art in artifacts:
                if art.get("kind") == "coverage":
                    outputs.append({"path": art["path"],
                                    "sha256": art["sha256"],
                                    "role": "coverage"})
            self._stage_ledger().record(
                dkey, unit=s.get("unit_id", ""), thread=thread, stage="design",
                outputs=outputs)
        change_plan = None
        cp_path = d / "change_plan.json"
        if cp_path.is_file():
            try:
                change_plan = json.loads(cp_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                change_plan = None
        # Work packages: declared either in the design's deliverable
        # declaration ("work_packages" list) or as a list in the stage plan.
        packages: list = []
        raw_decl = _raw_deliverable_obj(design_text)
        if isinstance(raw_decl, dict) and isinstance(
                raw_decl.get("work_packages"), list):
            packages = list(raw_decl["work_packages"])
        elif isinstance(stage_plan.get("work_packages"), list):
            packages = list(stage_plan["work_packages"])
        if packages and test_path.is_file():
            pkg_problems = check_work_packages(
                packages, list_test_names(test_path))
            if pkg_problems:
                rejections.append({
                    "reason_class": "split_required", "stage": "design",
                    "round": rnd, "problems": pkg_problems,
                    "feedback": normalize_feedback(
                        {"what": "work packages invalid: "
                                 + "; ".join(pkg_problems)},
                        "split_required", "work packages invalid"),
                })
                packages = []
        out = {
            "stage": "design",
            "design_round": rnd,
            "design_mode": design_mode,
            "artifacts": artifacts,
            "deliverable": decl,
            "coverage": coverage,
            "change_plan": change_plan,
            "work_packages": packages,
            "design_result": "rejected" if len(rejections) > base_rej_count else "ok",
            "rejections": rejections,
            "cost_log": list(s.get("cost_log") or [])
            + [self._cost_for("design", res)] + view_cost,
        }
        out.update(hbegin)
        return self._merge_handoff(out, hfin)


    def _make_impl_dir(self, s: GState, thread: str, rnd: int) -> tuple[Path, Path | None]:
        """Create the implement dir and copy the design's tests into it."""
        d = self._dir(thread, "implement", rnd)
        d.mkdir(parents=True, exist_ok=True)
        tests_ref = latest(s.get("artifacts") or [], "tests")
        test_dest = None
        if tests_ref:
            src = Path(tests_ref["path"])
            if src.is_file():
                test_dest = d / src.name
                if not test_dest.exists() or sha256_file(test_dest) != tests_ref["sha256"]:
                    test_dest.write_bytes(src.read_bytes())
        return d, test_dest

    def _finalize_implement(self, s: GState, d: Path, rnd: int, out: dict,
                            res: dict) -> dict:
        """Verify what an implement seat actually produced.

        The declaration (or, for undeclared code deliverables, discovery in
        the implement dir) fixes the expected paths. Missing paths and a
        modified test file are rejections — the seat's own claim of
        success is never trusted. The change's *size* is not a rejection
        ground (the changed-lines gate was removed; change sizes are
        still measured and recorded as material). A round whose outputs
        are byte-identical to the previous implement round's is counted
        as an unchanged round-trip: it is recorded as a ``live_unchanged``
        rejection, so the failure-fingerprint history in ``_postprocess``
        picks it up and the routing/escalation ladder applies to it
        exactly like any other repeated failure.
        """
        thread = s["thread"]
        decl, missing, existing = self._deliverable_paths(s)
        if not decl.get("paths") and decl.get("kind") == "code":
            discovered = sorted(p for p in d.glob("*.py")
                                if not p.name.startswith("test"))
            existing = [str(p) for p in discovered]
            missing = []
            decl = dict(decl, paths=existing)
            out["deliverable"] = decl
        rejections = list(out.get("rejections") or s.get("rejections") or [])
        if missing:
            rejections.append({
                "reason_class": "deliverable_missing", "stage": "implement",
                "round": rnd, "problems": [f"missing: {p}" for p in missing],
                "feedback": normalize_feedback(
                    {"what": "declared deliverables were not produced: "
                             + ", ".join(missing)},
                    "deliverable_missing", "deliverable missing"),
            })
            out["deliverable_missing"] = missing
            out["implement_result"] = "rejected"
        baseline = s.get("deliverable_baseline") or {}
        sizes: list[dict] = []
        total_changed = 0
        for p in existing:
            before_sha = baseline.get(p)
            before_text = None
            if before_sha:
                copy_path = self.run / "baseline" / before_sha
                if copy_path.is_file():
                    before_text = copy_path.read_text(encoding="utf-8",
                                                       errors="replace")
            after_text = Path(p).read_text(encoding="utf-8", errors="replace")
            n = count_changed_lines(before_text, after_text)
            total_changed += n
            sizes.append({"path": p, "changed_lines": n})
        out["change_sizes"] = list(s.get("change_sizes") or []) + sizes
        # Material only: a supplied change plan is still validated
        # structurally, and its problems are logged — but no result here
        # depends on the plan or on total_changed. (Successor to the
        # removed size gate: a fix's scope is bounded by the review
        # findings that sent it back, wired into the implement request
        # by _review_feedback_block.)
        plan_problems = check_change_plan(s.get("change_plan"))
        if plan_problems:
            self.log_event(thread, "implement", "change_plan_problems",
                           round=rnd, problems=plan_problems,
                           changed_lines=total_changed)
        # Unchanged round-trip detection: compare this round's deliverable
        # hashes with the previous implement round's snapshot. Identical
        # outputs after a remand mean the round changed nothing.
        current_hashes = {p: sha256_file(Path(p)) for p in existing}
        out["deliverable_hashes"] = current_hashes
        previous_hashes = s.get("deliverable_hashes") or {}
        if previous_hashes and current_hashes \
                and previous_hashes == current_hashes \
                and out.get("implement_result") != "rejected":
            fp = failure_fingerprint(
                classify_reason("live_unchanged"), ["live_unchanged"])
            detections = list(s.get("unchanged_detections") or []) + [{
                "round": rnd, "fingerprint": fp,
                "reason_class": "live_unchanged",
                "paths": sorted(current_hashes),
            }]
            out["unchanged_detections"] = detections
            rejections.append({
                "reason_class": "live_unchanged", "stage": "implement",
                "round": rnd,
                "problems": ["deliverables unchanged from the previous "
                             "implement round"],
                "fingerprint": fp,
                "feedback": normalize_feedback(
                    {"what": "the implement round produced byte-identical "
                             "deliverables after a remand",
                     "fix": "change the implementation to address the "
                            "findings that sent the work back"},
                    "live_unchanged", "implementation unchanged"),
            })
            out["implement_result"] = "rejected"
        tests_ref = latest(s.get("artifacts") or [], "tests")
        if tests_ref:
            local_test = d / Path(tests_ref["path"]).name
            if local_test.is_file() and sha256_file(local_test) != tests_ref["sha256"]:
                rejections.append({
                    "reason_class": "test_modified", "stage": "implement",
                    "round": rnd,
                    "problems": ["the implement stage modified the tests"],
                    "feedback": normalize_feedback(
                        {"what": "the tests were changed by the implement "
                                 "stage; tests are the design stage's artifact",
                         "fix": "restore the tests and fix the implementation"},
                        "test_modified", "tests modified"),
                })
                out["implement_result"] = "rejected"
        if out.get("implement_result") not in ("rejected", "split_required"):
            out["implement_result"] = "pass"
        artifacts = list(s.get("artifacts") or [])
        for p in existing:
            artifacts.append(ref("code", Path(p)))
        out["artifacts"] = artifacts
        out["rejections"] = rejections
        self.log_event(thread, "implement", "finalize", round=rnd,
                       result=out["implement_result"], missing=missing)
        return out

    def implement(self, s: GState) -> dict:
        thread = s["thread"]
        rnd = int(s.get("impl_round", 0)) + 1
        d, _test_dest = self._make_impl_dir(s, thread, rnd)
        design_ref = latest(s.get("artifacts") or [], "design")
        plan_ref = latest(s.get("artifacts") or [], "plan")
        lesson_block = self._lesson_block(s, "implement")
        hblock, hbegin = self._handoff_begin(s, "implement", rnd, d)
        extra = self._feedback_extra(s) + self._review_feedback_block(s)
        decl = s.get("deliverable") or {}
        decl_paths = [os.path.expanduser(p) for p in decl.get("paths") or []]

        def call_seat(instructions):
            default = (
                "You are the implement-stage seat of a multi-agent "
                "orchestrator.\n"
                f"{lesson_block}"
                f"Working directory: {d}\n"
                f"Inputs: order {self.order_path} / plan "
                f"{(plan_ref or {}).get('path', '')} / design "
                f"{(design_ref or {}).get('path', '')}\n"
                f"{extra}{instructions}\n"
                "Implement the design. The tests written by the design stage "
                "are already in the working directory; make them pass without "
                "modifying them. "
                + (f"Declared deliverable paths (absolute): {decl_paths}. "
                   "Write the implementation to exactly those paths.\n"
                   if decl_paths else
                   "Write the implementation files into the working "
                   "directory.\n")
                + "Create no files other than the deliverables.\n\n"
                f"{hblock}\n"
                "Reply with exactly: DONE implement"
            )
            prompt = self._prompt(
                "implement", default, lessons=lesson_block, work_dir=str(d),
                order_path=str(self.order_path),
                plan_path=(plan_ref or {}).get("path", ""),
                design_path=(design_ref or {}).get("path", ""),
                extra=extra, instructions=instructions, handoff_block=hblock)
            return self._seat_call(thread, "implement", rnd, d, prompt,
                                   self._timeout("implement"))

        stage_out = self._run_stage(s, "implement", rnd, d, call_seat)
        res = stage_out["result"] or {}
        hfin = self._handoff_finish(s, "implement", rnd, d, res,
                                    self._seat_for("implement"))
        out = {
            "stage": "implement",
            "impl_round": rnd,
            "impl_dir": str(d),
            "rejections": list(hfin.get("rejections") or []),
            "cost_log": list(s.get("cost_log") or [])
            + [self._cost_for("implement", res)],
        }
        out.update(hbegin)
        out = self._finalize_implement(s, d, rnd, out, res)
        return self._merge_handoff(out, hfin)

    def implement_package(self, s: GState) -> dict:
        """Run one work package (fanned out by route_design / route_package)."""
        thread = s["thread"]
        pkg = dict(s.get("package") or {})
        pid = pkg.get("id") or "pkg"
        rnd = int(s.get("impl_round", 0)) + 1
        d = self._dir(thread, "implement", rnd) / f"pkg_{pid}"
        d.mkdir(parents=True, exist_ok=True)
        design_ref = latest(s.get("artifacts") or [], "design")
        prompt = (
            "You are the implement-stage seat working on one work package.\n"
            f"Working directory: {d}\n"
            f"Package: {json.dumps(pkg, ensure_ascii=False)}\n"
            + (f"Design document: {design_ref.get('path')}\n"
               if design_ref else "")
            + self._feedback_extra(s) + self._review_feedback_block(s)
            + "Implement exactly this package: write the files listed in "
            "\"paths\" and make the tests listed in \"tests\" pass. Do not "
            "touch other packages' paths.\n"
            "Reply with exactly: DONE implement_package"
        )
        res = self._seat_call(thread, "implement", rnd, d, prompt,
                              self._timeout("implement"))
        problems = [f"package output missing: {p}" for p in pkg.get("paths") or []
                    if not Path(os.path.expanduser(p)).is_file()]
        if not res.get("ok"):
            problems.append(f"seat call failed: {res.get('error')}")
        result = {"id": pid, "ok": not problems, "problems": problems,
                  "round": rnd}
        self.log_event(thread, "implement_package", "done", package=pid,
                       ok=not problems)
        return {
            "stage": "implement_package",
            "package_results": [result],
            "packages_done": [{"id": pid, "ok": not problems}],
            "cost_log": list(s.get("cost_log") or [])
            + [self._cost_for("implement", res)],
        }

    def _package_sends(self, s: GState) -> list:
        packages = list(s.get("work_packages") or [])
        if not packages:
            return []
        done = {p.get("id") for p in s.get("packages_done") or []}
        by_id = {p.get("id"): p for p in packages}
        for wave in package_waves(packages):
            todo = [pid for pid in wave if pid not in done]
            if todo:
                return [Send("implement_package",
                             {**s, "package": by_id[pid]}) for pid in todo]
        return []

    def fast_check(self, s: GState) -> dict:
        thread = s["thread"]
        rnd = int(s.get("impl_round", 0))
        decl, missing, existing = self._deliverable_paths(s)
        rejections = list(s.get("rejections") or [])
        out: dict = {"stage": "fast_check"}
        if missing:
            rejections.append({
                "reason_class": "deliverable_missing", "stage": "fast_check",
                "round": rnd, "problems": [f"missing: {p}" for p in missing],
                "feedback": normalize_feedback({}, "deliverable_missing",
                                               "deliverable missing"),
            })
            out.update({"fast_check_result": "fail", "rejections": rejections,
                        "deliverable_missing": missing})
            return out
        if decl.get("kind") == "document":
            empty = [p for p in existing
                     if Path(p).stat().st_size == 0]
            ok = not empty
            detail = f"empty documents: {empty}" if empty else "documents present"
        else:
            impl_dir = Path(s.get("impl_dir") or self._dir(thread, "implement", rnd))
            test_files = sorted(impl_dir.glob("test_*.py"))
            test_name = test_files[0].name if test_files else ""
            ok, detail = self._run_check_command(impl_dir, test_name)
        if ok:
            out["fast_check_result"] = "pass"
        else:
            rejections.append({
                "reason_class": "fast_check_failed", "stage": "fast_check",
                "round": rnd, "problems": [detail[-500:]],
                "feedback": normalize_feedback(
                    {"what": "the fast check failed",
                     "example_bad": detail[-400:]},
                    "fast_check_failed", "fast check failed"),
            })
            out.update({"fast_check_result": "fail", "rejections": rejections})
        return out

    def acceptance_check(self, s: GState) -> dict:
        """Acceptance stage between fast_check and review (enabled by
        default in the graph; see ``Orchestrator.__init__``).

        Mechanical, not a seat: the design's tests are re-run class by
        class over the deliverable (split-test runner with its own ledger),
        so the verdict does not depend on any stage's self-report. An
        optional configured acceptance command must also pass.
        """
        t0 = now()
        thread = s["thread"]
        rnd = int(s.get("impl_round", 0))
        d = self._dir(thread, "acceptance", rnd)
        d.mkdir(parents=True, exist_ok=True)
        impl_dir = Path(s.get("impl_dir") or self._dir(thread, "implement", rnd))
        test_files = sorted(impl_dir.glob("test_*.py"))
        module = test_files[0].stem if test_files else "test_unit"
        classes = flow.list_test_classes(impl_dir, module=module)
        summary = flow.run_split_tests(
            impl_dir, module=module,
            ledger_path=self.run / "split-journal.jsonl", targets=classes)
        ok = bool(summary.get("ok"))
        cmd_detail = ""
        if self.cfg.acceptance_command:
            saved = self.cfg.fast_check_command
            try:
                self.cfg.fast_check_command = self.cfg.acceptance_command
                cmd_ok, cmd_detail = self._run_check_command(
                    impl_dir, test_files[0].name if test_files else "")
            finally:
                self.cfg.fast_check_command = saved
            ok = ok and cmd_ok
        log_path = d / "acceptance.txt"
        log_path.write_text(json.dumps(summary, indent=2, ensure_ascii=False)
                            + ("\n" + cmd_detail if cmd_detail else "") + "\n",
                            encoding="utf-8")
        log(f"{thread}/acceptance_check: ok={ok} "
            f"executed={summary.get('executed')} failed={summary.get('failed')}")
        out = {"stage": "acceptance_check",
               "acceptance_result": "pass" if ok else "fail",
               "artifacts": list(s.get("artifacts") or [])
               + [ref("acceptance_log", log_path)],
               "cost_log": list(s.get("cost_log") or []) + [
                   self._cost_entry("acceptance_check", "code", now() - t0,
                                    None, "no model call")]}
        if not ok:
            rejections = list(s.get("rejections") or []) + [{
                "reason_class": "acceptance_failed",
                "stage": "acceptance_check", "round": rnd,
                "problems": [f"failed classes: {summary.get('failed')}",
                             cmd_detail[-500:]] if cmd_detail else
                            [f"failed classes: {summary.get('failed')}"],
                "feedback": normalize_feedback(
                    {"what": "the acceptance re-run failed: "
                             f"{summary.get('failed')}"},
                    "acceptance_failed", "acceptance check failed"),
            }]
            out["rejections"] = rejections
        return out

    def review(self, s: GState) -> dict:
        thread = s["thread"]
        rnd = int(s.get("impl_round", 0))
        d = self._dir(thread, "review", rnd)
        d.mkdir(parents=True, exist_ok=True)
        review_path = d / "review.md"
        impl_dir = Path(s.get("impl_dir") or self._dir(thread, "implement", rnd))
        lesson_block = self._lesson_block(s, "review")
        hblock, hbegin = self._handoff_begin(s, "review", rnd, d)
        extra = self._feedback_extra(s)
        references = self._reference_block(s)

        def call_seat(instructions):
            default = (
                "You are the review-stage seat of a multi-agent orchestrator.\n"
                f"{lesson_block}"
                f"Working directory: {d}\n"
                f"Inputs: order {self.order_path} / implementation directory "
                f"{impl_dir}\n"
                f"{references}"
                f"{extra}{instructions}\n"
                f"Review the implementation against the order and the design. "
                f"Write the review to {review_path}, ending with a JSON object "
                "{\"result\": \"pass\"} or {\"result\": \"fail\", "
                "\"reason_class\": \"<one of the fixed reason classes>\", "
                "\"feedback\": {\"what\": \"...\", \"why\": \"...\", "
                "\"fix\": \"...\"}}.\n"
                "If an upstream artifact (the order, the plan, the design, or "
                f"the tests) is itself wrong, instead write a structured "
                f"objection to {d / OBJECTION_FILE}: {{\"target\": "
                "\"order|plan|design|tests\", \"claim\": \"...\", "
                "\"requested_ruling\": \"...\", \"evidence\": [{\"path\": "
                "\"<existing file>\", \"sha256\": \"<64 hex>\"}]}. An objection "
                "without verifiable evidence is ignored.\n\n"
                f"{hblock}\n"
                "Reply with exactly: DONE review"
            )
            prompt = self._prompt(
                "review", default, lessons=lesson_block, work_dir=str(d),
                order_path=str(self.order_path), impl_dir=str(impl_dir),
                target_path=str(review_path), extra=extra,
                instructions=instructions, handoff_block=hblock)
            return self._seat_call(thread, "review", rnd, d, prompt,
                                   self._timeout("review"))

        stage_out = self._run_stage(s, "review", rnd, d, call_seat)
        res = stage_out["result"] or {}
        hfin = self._handoff_finish(s, "review", rnd, d, res,
                                    self._seat_for("review"))
        if not review_path.is_file():
            raise RuntimeError(f"review did not write {review_path}: {res.get('error')}")
        verdict = extract_json(review_path.read_text(encoding="utf-8"))
        result = norm_result((verdict or {}).get("result"))
        rejections = list(hfin.get("rejections") or [])
        objections = list(s.get("objections") or [])
        out = {
            "stage": "review",
            "review_result": result,
            "artifacts": list(s.get("artifacts") or []) + [ref("review", review_path)],
            "cost_log": list(s.get("cost_log") or []) + [self._cost_for("review", res)],
        }
        obj_path = d / OBJECTION_FILE
        if obj_path.is_file():
            try:
                obj = json.loads(obj_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                obj = None
            problems = validate_objection(obj, d) if obj is not None \
                else ["objection unreadable"]
            if problems:
                self.log_event(thread, "review", "objection_invalid",
                               problems=problems)
            else:
                objections.append(obj)
                out["objections"] = objections
                cat = "test_defect" if obj.get("target") == "tests" \
                    else "spec_mismatch"
                out["adjudication"] = {
                    "status": "pending", "trigger": "objection",
                    "category": cat, "objection": obj,
                    "id": "RUL-" + uuid.uuid4().hex[:12],
                }
        if result != "pass" and "adjudication" not in out:
            rc = (verdict or {}).get("reason_class") or "spec_mismatch"
            try:
                classify_reason(rc)
            except ValueError:
                rc = "review_unstructured"
            rejections.append({
                "reason_class": rc, "stage": "review", "round": rnd,
                "problems": [],
                "feedback": normalize_feedback((verdict or {}).get("feedback"),
                                               rc, "review failed"),
            })
            out["rejections"] = rejections
        out.update(hbegin)
        return self._merge_handoff(out, hfin)


    def adjudicate(self, s: GState) -> dict:
        adj = dict(s.get("adjudication") or {})
        aid = adj.get("id") or ("RUL-" + uuid.uuid4().hex[:12])
        payload = {
            "kind": "adjudication",
            "adjudication_id": aid,
            "trigger": adj.get("trigger"),
            "category": adj.get("category"),
            "objection": adj.get("objection"),
            "thread": s.get("thread"),
            "unit_id": s.get("unit_id"),
            "reply_format": f"ADJUDICATE {aid} continue|design|organize|abort",
        }
        while True:
            reply = interrupt(payload)
            decision = parse_adjudication(reply, aid)
            if decision != "invalid":
                break
        resolved = dict(adj, status="resolved", decision=decision, id=aid)
        if isinstance(reply, dict):
            rt = reply.get("ruling_text")
            if isinstance(rt, str):
                resolved["ruling_text"] = rt[:4000]
            if reply.get("category") is not None:
                resolved["category"] = reply.get("category")
            if reply.get("source") is not None:
                resolved["source"] = reply.get("source")
        else:
            resolved["ruling_text"] = str(reply)[:4000]
        log_ = list(s.get("adjudications") or []) + [resolved]
        out = {
            "stage": "adjudicate", "adjudication": resolved,
            "adjudications": log_,
            "escalated_category": "", "same_reason_count": 0,
            "cost_log": list(s.get("cost_log", [])) + [
                self._cost_entry("adjudicate", "code", 0.0, None, "no model call")],
        }
        out.update(ruling_state_update(s, resolved))
        return out

    def approval(self, s: GState) -> dict:
        # No side effects before the interrupt: only build the question.
        unit_dir = Path(s.get("unit_dir") or self.run)
        outbox = s.get("outbox_dir") or str(unit_dir / "outbox")
        aid = s.get("approval_id") or (
            f"APR-{s.get('unit_id')}-{s.get('impl_round')}-{s.get('plan_round')}")
        payload = {
            "kind": "approval",
            "approval_id": aid,
            "thread": s["thread"],
            "unit_id": s["unit_id"],
            "declared_operations": list(
                (s.get("approval_declaration") or {}).get(
                    "approval_operations") or []),
            "what": "external dispatch of the unit's deliverable set "
                    "(simulated; no real external communication)",
            "where": outbox,
            "summary": "final_check has passed. On approval, dispatch writes "
                       "a dispatch record into the outbox; on denial it does "
                       "not run.",
            "reply_format": f"APPROVE {aid} or DENY {aid}",
        }
        reply = interrupt(payload)
        decision = parse_resume(reply, aid, self.cfg)
        return {
            "stage": "approval", "approval_id": aid,
            "approval_decision": decision,
            "approval_reply": str(reply)[:120],
            "cost_log": list(s.get("cost_log", [])) + [
                self._cost_entry("approval", "code", 0.0, None, "no model call")],
        }

    def dispatch(self, s: GState) -> dict:
        thread = s["thread"]
        unit_dir = Path(s.get("unit_dir") or self.run)
        decision = s.get("approval_decision") or "denied"
        final_result = s.get("final_result") or "fail"
        aid = s.get("approval_id") or "unknown"
        outbox = Path(s.get("outbox_dir") or (unit_dir / "outbox"))
        path = None
        digest = None
        refused = ""
        if decision != "approved":
            refused = "not_approved"
        elif final_result != "pass":
            refused = "final_check_not_passed"
        if not refused:
            outbox.mkdir(parents=True, exist_ok=True)
            path = outbox / f"dispatch-{aid}.json"
            body = {
                "unit_id": s["unit_id"], "thread": thread,
                "simulated": True, "decision": "approved",
                "approval_id": aid,
                "what": "external dispatch of the deliverable set (simulated)",
                "where": str(outbox),
                "summary": "final_check passed; dispatch executed by approval",
                "artifacts": s.get("artifacts", []),
                "created_at": time.time(),
            }
            write_json(path, body)
            digest = sha256_file(path)
            log(f"{thread}/dispatch: wrote {path}")
        else:
            log(f"{thread}/dispatch: skipped (decision={decision}, "
                f"refused={refused})")
        out = {"stage": "dispatch"}
        if path is not None:
            out["dispatch_path"] = str(path)
            out["dispatch_sha256"] = digest
        return out

    def final_check(self, s: GState) -> dict:
        """Re-verify the deliverables independently of the producing stages.

        Existence, baseline drift for live code (a file that was supposed to
        change but did not is a failure), and a fresh run of the check
        command. This stage trusts nothing the earlier stages claimed.
        """
        thread = s["thread"]
        rnd = int(s.get("impl_round", 0))
        decl, missing, existing = self._deliverable_paths(s)
        rejections = list(s.get("rejections") or [])
        out: dict = {"stage": "final_check"}
        problems: list[str] = []
        if missing:
            problems += [f"missing: {p}" for p in missing]
            rejections.append({
                "reason_class": "deliverable_missing", "stage": "final_check",
                "round": rnd, "problems": problems,
                "feedback": normalize_feedback({}, "deliverable_missing",
                                               "deliverable missing"),
            })
        baseline = s.get("deliverable_baseline") or {}
        unchanged = [p for p in existing
                     if baseline.get(p) and sha256_file(Path(p)) == baseline[p]]
        if unchanged and is_live_code(decl):
            problems += [f"unchanged live file: {p}" for p in unchanged]
            rejections.append({
                "reason_class": "live_unchanged", "stage": "final_check",
                "round": rnd, "problems": problems,
                "feedback": normalize_feedback(
                    {"what": "live files that should have changed did not: "
                             + ", ".join(unchanged)},
                    "live_unchanged", "live code unchanged"),
            })
        if not problems and decl.get("kind") != "document":
            impl_dir = Path(s.get("impl_dir")
                            or self._dir(thread, "implement", rnd))
            test_files = sorted(impl_dir.glob("test_*.py"))
            ok, detail = self._run_check_command(
                impl_dir, test_files[0].name if test_files else "")
            if not ok:
                problems.append(detail[-500:])
                rejections.append({
                    "reason_class": "tests_failed", "stage": "final_check",
                    "round": rnd, "problems": problems,
                    "feedback": normalize_feedback(
                        {"what": "the final check run failed"},
                        "tests_failed", "final check failed"),
                })
        if problems:
            out.update({"final_result": "fail", "rejections": rejections,
                        "deliverable_missing": missing})
        else:
            out["final_result"] = "pass"
            self._accept_artifacts(s, decl)
        return out

    def _accounting_block(self, s: GState) -> dict:
        """Time accounting for the closure record (integration wiring).

        Builds the event list the accounting module consumes from the
        records this unit actually produced: the stage timeline (start /
        end events for this thread), the state's rejections, and its
        unchanged detections.  When no timeline exists, the per-stage
        cost log stands in as bare completed segments.  The efficiency
        and seat-performance captures are enriched here — the accounting
        module itself knows no unit — with the capture flow's source and
        unit-type fields, so :func:`proposer.extract_findings` can carry
        them into the self-improvement capture at close time.
        """
        thread = s.get("thread")
        events: list[dict] = []
        try:
            for line in self.events_path.read_text(
                    encoding="utf-8").splitlines():
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if rec.get("thread") != thread:
                    continue
                if rec.get("event") not in ("start", "end"):
                    continue
                events.append({"stage": rec.get("stage"),
                               "kind": rec.get("event"),
                               "t": rec.get("t"),
                               "seconds": rec.get("seconds"),
                               "seat": rec.get("seat")})
        except OSError:
            events = []
        if not events:
            for entry in s.get("cost_log") or []:
                if isinstance(entry, dict) and entry.get("stage"):
                    events.append(dict(entry))
        for r in s.get("rejections") or []:
            if isinstance(r, dict) and r.get("stage"):
                events.append({
                    "stage": r.get("stage"), "kind": "rejection",
                    "reason": r.get("reason_class")
                    or r.get("reason_category"),
                    "seat": self.cfg.stage_seat.get(r.get("stage"))})
        for d in s.get("unchanged_detections") or []:
            if isinstance(d, dict):
                events.append({"stage": "implement", "kind": "unchanged"})
        summary = accounting.summarize_time_accounting(events)
        efficiency = accounting.detect_efficiency(summary)
        seat_perf = accounting.summarize_seat_performance(events)
        uid = s.get("unit_id")
        unit_type = s.get("unit_type") or ""
        captures: list[dict] = []
        for cap in (efficiency.get("captures") or []) + \
                (seat_perf.get("captures") or []):
            cap = dict(cap)
            cap["sources"] = [{"unit_id": uid}] if uid else []
            cap["unit_types"] = [unit_type] if unit_type else []
            captures.append(cap)
        residual_items = list(s.get("residual_items")
                              or s.get("deferrals") or [])
        residual_audit = self_improvement.audit_residual_ownership(
            residual_items)
        premise_records = list(s.get("premise_errors") or []) + [
            r for r in (s.get("rejections") or [])
            if isinstance(r, dict) and (r.get("kind") == "premise_error"
                                        or r.get("premise_error"))]
        repair_ticket = self_improvement.build_repair_ticket(
            premise_records, unit=str(uid or ""))
        block = dict(summary)
        block.update({
            "efficiency": efficiency,
            "seat_performance": seat_perf,
            "captures": captures,
            "residual_ownership": residual_audit,
            "repair_ticket": repair_ticket,
        })
        return block

    def close(self, s: GState) -> dict:
        thread = s["thread"]
        unit_dir = Path(s.get("unit_dir") or self.run)
        stage_result = s.get("final_result") or "fail"
        artifacts = list(s.get("artifacts") or [])
        # Item gate: the order's acceptance items, collated item by item
        # against the artifacts/evidence that actually exist, decide the
        # closure result. With no declared items the stage result stands.
        item_gate = evaluate_acceptance_items(
            list(s.get("acceptance_items") or []), artifacts, stage_result)
        closure_result = item_gate["result"] or (
            "pass" if stage_result == "pass" else "fail")
        # Accounting + residual-ownership collation (integration wiring):
        # ownerless residual items keep a passing closure from standing.
        accounting_block = self._accounting_block(s)
        residual_audit = accounting_block["residual_ownership"]
        if not residual_audit["ok"] and closure_result == "pass":
            closure_result = "partial"
        closure = {
            "unit_id": s.get("unit_id"),
            "thread": thread,
            "unit_type": s.get("unit_type"),
            "final_result": closure_result,
            "stage_final_result": stage_result,
            "closure_result": closure_result,
            "acceptance_gate": item_gate,
            "approval_declaration": s.get("approval_declaration") or {},
            "review_result": s.get("review_result"),
            "fast_check_result": s.get("fast_check_result"),
            "acceptance_result": s.get("acceptance_result"),
            "approval_decision": s.get("approval_decision"),
            "dispatch_path": s.get("dispatch_path"),
            "rejections": list(s.get("rejections") or []),
            "objections": list(s.get("objections") or []),
            "adjudications": list(s.get("adjudications") or []),
            "artifacts": artifacts,
            "unchanged_detections": list(s.get("unchanged_detections") or []),
            "cost": summarize_cost(s.get("cost_log") or []),
            "accounting": accounting_block,
            "residual_items": list(s.get("residual_items")
                                    or s.get("deferrals") or []),
            "residual_ownership": residual_audit,
            "repair_ticket": accounting_block["repair_ticket"],
            "closed_at": time.time(),
        }
        # Closure-bundle collation (result / evidence / distillation /
        # judgments) runs *before* the record is written, and a bundle
        # that does not check out downgrades the recorded result instead
        # of letting an unconditional write claim a clean closure.
        distillation = "recorded" if self.improvement else "disabled"
        bundle = check_closure_bundle(closure, distillation=distillation)
        if not bundle["ok"] and closure_result == "pass":
            closure_result = "partial" if item_gate["reached"] \
                or any(_artifact_resolves(r) for r in artifacts) else "fail"
            closure["closure_result"] = closure_result
            closure["final_result"] = closure_result
            bundle = check_closure_bundle(closure, distillation=distillation)
        closure["closure_gate"] = bundle
        closure_path = unit_dir / "closure.json"
        if self.improvement:
            try:
                # close_unit enriches the closure in place (status fields)
                # and writes closure.json exactly once; it returns the same
                # dict, so the result is never embedded into itself.
                live_wiring.close_unit(closure, closure_path)
            except Exception as e:  # noqa: BLE001 - capture must not fail close
                log(f"self-improvement close_unit: error {type(e).__name__}: {e}")
                write_json(closure_path, closure)
            if closure.get("improvement_status") == "error":
                # Distillation itself failed: the bundle no longer checks
                # out, so correct the record (result + gate) rather than
                # leaving the pre-capture verdict on file.
                bundle = check_closure_bundle(closure, distillation="error")
                closure["closure_gate"] = bundle
                if closure["closure_result"] == "pass":
                    closure["closure_result"] = "partial"
                    closure["final_result"] = "partial"
                    closure_result = "partial"
                write_json(closure_path, closure)
        else:
            write_json(closure_path, closure)
        self.log_event(thread, "close", "closed",
                       final_result=closure["final_result"],
                       closure_gate_ok=bundle["ok"])
        return {"stage": "close", "closure": closure,
                "closure_result": closure["closure_result"],
                "final_result": closure["final_result"],
                "cost": closure["cost"]}

    def report(self, s: GState) -> dict:
        thread = s["thread"]
        executed: list[str] = []
        try:
            for line in self.events_path.read_text(encoding="utf-8").splitlines():
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if rec.get("thread") == thread and rec.get("event") == "start":
                    executed.append(rec.get("stage"))
        except OSError:
            pass
        closing_pass = (s.get("final_result") == "pass")
        gate_problems = assert_gate_path(
            executed, closing_pass=closing_pass,
            acceptance_enabled=self.acceptance_stage)
        gate = {"ok": not gate_problems, "problems": gate_problems}
        report = {
            "unit_id": s.get("unit_id"),
            "thread": thread,
            "path": str(self.run / "report.json"),
            "summary": f"unit {s.get('unit_id')}: "
                       f"final_result={s.get('final_result') or 'fail'}, "
                       f"rejections={len(s.get('rejections') or [])}, "
                       f"adjudications={len(s.get('adjudications') or [])}",
            "final_result": s.get("final_result") or "fail",
            "closure_result": (s.get("closure") or {}).get("closure_result"),
            "acceptance_gate": (s.get("closure") or {}).get("acceptance_gate"),
            "closure_gate": (s.get("closure") or {}).get("closure_gate"),
            "accounting": (s.get("closure") or {}).get("accounting"),
            "residual_ownership": (s.get("closure") or {}).get(
                "residual_ownership"),
            "review_result": s.get("review_result"),
            "approval_decision": s.get("approval_decision"),
            "dispatch_path": s.get("dispatch_path"),
            "rejections": len(s.get("rejections") or []),
            "adjudications": len(s.get("adjudications") or []),
            "cost": s.get("cost") or summarize_cost(s.get("cost_log") or []),
            "gate_path": gate,
            "artifacts": list(s.get("artifacts") or []),
        }
        write_json(self.run / "report.json", report)
        lines = [
            f"# Unit report: {report['unit_id']}",
            "",
            f"- final_result: {report['final_result']}",
            f"- review_result: {report['review_result']}",
            f"- approval_decision: {report['approval_decision']}",
            f"- rejections: {report['rejections']}",
            f"- adjudications: {report['adjudications']}",
            f"- gate_path ok: {gate.get('ok')}",
            f"- total seconds: {report['cost']['total']['seconds']:.1f}",
        ]
        (self.run / "report.md").write_text("\n".join(lines) + "\n",
                                            encoding="utf-8")
        return {"stage": "report", "report": report}

    # ---- routing ---------------------------------------------------------------
    @staticmethod
    def _pending_adjudication(s: GState) -> bool:
        adj = s.get("adjudication")
        return isinstance(adj, dict) and adj.get("status") == "pending"

    @staticmethod
    def _fail_next(s: GState, default: str) -> str:
        """Where to send a failed stage: the fingerprint route a stage recorded."""
        return s.get("next_on_fail") or default

    @staticmethod
    def route_organize(s: GState) -> str:
        return "close" if s.get("handoff_result") == "invalid" else "design"

    def route_design(self, s: GState):
        if s.get("handoff_result") == "invalid":
            return "close"
        if s.get("design_result") == "rejected":
            return self._fail_next(s, "design")
        sends = self._package_sends(s)
        if sends:
            return sends
        return "implement"

    def route_package(self, s: GState):
        sends = self._package_sends(s)
        return sends if sends else "fast_check"

    @staticmethod
    def route_implement(s: GState) -> str:
        if Orchestrator._pending_adjudication(s):
            return "adjudicate"
        if s.get("handoff_result") == "invalid":
            return "close"
        if s.get("implement_result") in ("split_required", "rejected"):
            return Orchestrator._fail_next(s, "implement")
        return "fast_check"

    @staticmethod
    def route_review(s: GState) -> str:
        if Orchestrator._pending_adjudication(s):
            return "adjudicate"
        if s.get("handoff_result") == "invalid":
            return "close"
        if (s.get("review_result") or "fail") == "pass":
            return "final_check"
        return Orchestrator._fail_next(s, "implement")

    @staticmethod
    def route_fast_check(s: GState) -> str:
        if Orchestrator._pending_adjudication(s):
            return "adjudicate"
        if (s.get("fast_check_result") or "fail") == "pass":
            return "review"
        return Orchestrator._fail_next(s, "implement")

    @staticmethod
    def route_acceptance(s: GState) -> str:
        if Orchestrator._pending_adjudication(s):
            return "adjudicate"
        if (s.get("acceptance_result") or "fail") == "pass":
            return "review"
        return Orchestrator._fail_next(s, "implement")

    @staticmethod
    def route_adjudicate(s: GState) -> str:
        decision = (s.get("adjudication") or {}).get("decision")
        return {"continue": "implement", "design": "design",
                "organize": "organize", "abort": "close"}.get(decision, "close")

    @staticmethod
    def route_approval(s: GState) -> str:
        return "dispatch" if s.get("approval_decision") == "approved" else "close"

    @staticmethod
    def route_final(s: GState) -> str:
        if Orchestrator._pending_adjudication(s):
            return "adjudicate"
        if (s.get("final_result") or "fail") == "pass":
            return "approval" if s.get("requires_approval") else "close"
        return Orchestrator._fail_next(s, "implement")


def build_graph(orch: Orchestrator):
    """Wire the nodes into the unit graph."""
    g = StateGraph(GState)
    nodes = {
        "intake": orch.intake, "organize": orch.organize,
        "design": orch.design, "implement": orch.implement,
        "implement_package": orch.implement_package,
        "fast_check": orch.fast_check,
        "review": orch.review, "approval": orch.approval,
        "dispatch": orch.dispatch, "final_check": orch.final_check,
        "close": orch.close, "report": orch.report,
        "adjudicate": orch.adjudicate,
    }
    # acceptance_check is in the graph by default; only an explicit
    # acceptance_stage=False on the orchestrator removes it.
    acceptance_enabled = getattr(orch, "acceptance_stage", True)
    if acceptance_enabled:
        nodes["acceptance_check"] = orch.acceptance_check
    for name, fn in nodes.items():
        g.add_node(name, orch._trace(name, fn))
    g.add_edge(START, "intake")
    g.add_edge("intake", "organize")
    g.add_conditional_edges("organize", orch.route_organize,
                            {"design": "design", "close": "close"})
    g.add_conditional_edges(
        "design", orch.route_design,
        {"implement": "implement", "implement_package": "implement_package",
         "design": "design", "organize": "organize", "close": "close"})
    g.add_conditional_edges(
        "implement_package", orch.route_package,
        {"implement_package": "implement_package", "fast_check": "fast_check"})
    g.add_conditional_edges(
        "implement", orch.route_implement,
        {"fast_check": "fast_check", "close": "close",
         "organize": "organize", "implement": "implement",
         "design": "design", "adjudicate": "adjudicate"})
    if acceptance_enabled:
        def fast_route(s):
            r = orch.route_fast_check(s)
            return "acceptance_check" if r == "review" else r
        g.add_conditional_edges(
            "fast_check", fast_route,
            {"review": "review", "acceptance_check": "acceptance_check",
             "implement": "implement", "organize": "organize",
             "design": "design", "adjudicate": "adjudicate"})
        g.add_conditional_edges(
            "acceptance_check", orch.route_acceptance,
            {"review": "review", "implement": "implement",
             "organize": "organize", "design": "design",
             "adjudicate": "adjudicate"})
    else:
        g.add_conditional_edges(
            "fast_check", orch.route_fast_check,
            {"review": "review", "implement": "implement",
             "organize": "organize", "design": "design",
             "adjudicate": "adjudicate"})
    g.add_conditional_edges(
        "review", orch.route_review,
        {"implement": "implement", "final_check": "final_check",
         "organize": "organize", "close": "close",
         "design": "design", "adjudicate": "adjudicate"})
    g.add_conditional_edges(
        "final_check", orch.route_final,
        {"approval": "approval", "close": "close",
         "implement": "implement", "organize": "organize",
         "design": "design", "adjudicate": "adjudicate"})
    g.add_conditional_edges(
        "adjudicate", orch.route_adjudicate,
        {"implement": "implement", "design": "design",
         "organize": "organize", "close": "close"})
    g.add_conditional_edges("approval", orch.route_approval,
                            {"dispatch": "dispatch", "close": "close"})
    g.add_edge("dispatch", "close")
    g.add_edge("close", "report")
    g.add_edge("report", END)
    return g
