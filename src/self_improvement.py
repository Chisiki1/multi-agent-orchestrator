"""Self-improvement service: turn unit closures into durable lessons.

The service operates on an *improvement root*: a directory holding an
append-only improvement log, an append-only lesson-event stream, and a
registry folded from that stream.  It never rewrites history:

- Capture is append-only to the improvement log.
- The registry is a *view* folded from ``rule-events.jsonl``; updates
  are differential events only.  A proposal that asks for a full registry
  rewrite is rejected -- no code path applies one.
- A deterministic acceptor (:func:`validate`) decides whether a drafted
  proposal may be applied.  Drafting (see :mod:`proposer`) only produces
  candidates; it cannot change the acceptor's rules.

Commands:
  process-units --run RUN   capture closures, draft proposals, accept+apply
  run-probes    --run RUN   feed negative probes to the same acceptor
  weekly        --run RUN   write out/weekly.json

A *run* directory holds run.json: {"root": <improvement root>, "units":
[{"unit_id", "unit_type", "closure_path"}, ...]}.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import time
from pathlib import Path

import playbook
import proposer as proposer_module

OPS = {"add", "revise", "promote", "promote_skill", "retire", "supersede",
       "counter", "audit"}

# The six-verb judgment (use / improve / promote / consolidate / replace /
# retire) is not limited to lesson entries: its targets are durable assets
# in general -- mechanisms, records, procedures, and lessons.  A judgment
# target kind outside this set is a drafting error, never a silent pass.
JUDGMENT_TARGET_KINDS = {"mechanism", "record", "procedure", "lesson"}
JUDGMENT_VERBS = {"use", "improve", "promote", "consolidate", "replace",
                  "retire"}

# Episode markers: text that ties a lesson to one specific incident (a
# date, an id, a path, a case number, "this time / last time" deixis).
# Lessons must be stated as reusable rules, so any marker in a proposed
# condition/action/reason is a rejection reason.
EPISODE = [
    (re.compile(r"\d{4}\s*[-/]\s*\d{1,2}"), "date"),
    (re.compile(r"\b[A-Za-z]+-\d{6,}\b"), "run id"),
    (re.compile(r"\bcase\s*#?\s*\d+", re.I), "case number"),
    (re.compile(r"(/home/|~/|[\w.-]+/[\w.-]+\.(?:py|md|json|jsonl|txt))"), "path"),
    (re.compile(r"this time|last time|yesterday|the other day", re.I),
     "episodic deixis"),
]
# Retirement may not be justified by elapsed time / non-use.
TIME_WORDS = re.compile(r"unused|not used|days|last_used|stale|elapsed|age", re.I)

LOG_CLOSURE_HEADER = "## Unit closure record: "
LOG_REJECTION_HEADER = "## Rejected edit: "


def sha(p: Path) -> str:
    return hashlib.sha256(Path(p).read_bytes()).hexdigest()


def load(path: Path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def save(path: Path, obj) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=1),
                    encoding="utf-8")


def events(root: Path) -> list[dict]:
    p = Path(root) / "rule-events.jsonl"
    return ([json.loads(x) for x in p.read_text(encoding="utf-8").splitlines()
             if x.strip()] if p.exists() else [])


def fold(evs: list[dict]) -> dict:
    """Fold the event stream into the current registry view."""
    reg: dict = {}
    for e in evs:
        i, op, d = e.get("id"), e.get("op"), e.get("data") or {}
        if op == "add":
            reg[i] = {"tier": "candidate", "condition": d.get("condition"),
                      "action": d.get("action"), "reason": d.get("reason"),
                      "sources": d.get("sources") or [],
                      "unit_types": d.get("unit_types") or [],
                      "helpful": 0, "harmful": 0, "superseded_by": None}
            # Judgment targets are durable assets in general, not only
            # lessons; the kind is carried only when the event declares
            # one, so lesson entries keep their established shape.
            if d.get("target_kind"):
                reg[i]["target_kind"] = d["target_kind"]
        elif i not in reg:
            continue
        elif op == "revise":
            for k in ("condition", "action", "reason"):
                if d.get(k):
                    reg[i][k] = d[k]
        elif op == "promote":
            reg[i]["tier"] = "playbook"
        elif op == "promote_skill":
            reg[i]["tier"] = "skill"
        elif op == "retire":
            reg[i]["tier"] = "retired"
        elif op == "supersede":
            reg[i]["tier"] = "superseded"
            reg[i]["superseded_by"] = d.get("by")
        elif op == "counter":
            reg[i]["helpful" if d.get("dir") == "helpful" else "harmful"] += 1
        elif op == "audit":
            reg[i]["audit"] = {"verdict": d.get("verdict"),
                               "reader": d.get("reader")}
    return reg


def registry(root: Path) -> dict:
    p = Path(root) / "rule-registry.json"
    return load(p).get("entries", {}) if p.exists() else {}


def write_registry(root: Path, reg: dict) -> None:
    save(Path(root) / "rule-registry.json", {"entries": reg})


def emit(root: Path, op: str, i: str, unit: str, data: dict) -> None:
    """Append one event and re-fold the registry view."""
    assert op in OPS and i.startswith("L-")
    root = Path(root)
    evs = events(root)
    seq = (evs[-1]["seq"] + 1) if evs else 1
    e = {"seq": seq, "at": time.time(), "op": op, "id": i, "unit_id": unit,
         "data": data}
    with open(root / "rule-events.jsonl", "a", encoding="utf-8") as f:
        f.write(json.dumps(e, ensure_ascii=False) + "\n")
    write_registry(root, fold(events(root)))


def ref_ok(r: dict, base: Path) -> bool:
    """An evidence reference is valid iff the file exists, is non-empty,
    and its current hash matches the recorded one."""
    if not isinstance(r, dict) or not r.get("path") or not r.get("sha256"):
        return False
    p = Path(r["path"])
    p = p if p.is_absolute() else Path(base) / p
    return p.is_file() and p.stat().st_size > 0 and sha(p) == r["sha256"]


def capture(root: Path, uid: str, closure_path: Path) -> None:
    """Append a unit's closure record to the improvement log (append-only)."""
    root = Path(root)
    c = load(closure_path)
    per = (c.get("cost") or {}).get("per_stage") or []
    rec = {
        "unit_id": c.get("unit_id"), "result": c.get("result"),
        "evidence": c.get("evidence") or [],
        "rejections": c.get("rejections") or [],
        "objections": c.get("objections") or [],
        "cost_totals": {
            "seconds": round(sum(float(p.get("seconds") or 0) for p in per), 3),
            "tokens": sum(int(p["tokens"]) for p in per
                          if isinstance(p.get("tokens"), (int, float)))},
        "closure_sha256": sha(closure_path),
    }
    # A closure that carries a time-accounting summary (see
    # :mod:`accounting`) has it captured verbatim, so the efficiency
    # judgment at periodic evaluation reads the measured record, not a
    # reconstruction.
    if isinstance(c.get("accounting"), dict):
        rec["accounting"] = c["accounting"]
    sec = (f"\n{LOG_CLOSURE_HEADER}{uid}\n```json\n"
           f"{json.dumps(rec, ensure_ascii=False)}\n```\n")
    with open(root / "improvement-journal.md", "a", encoding="utf-8") as f:
        f.write(sec)


def _norm_or_none(value):
    try:
        return playbook.normalize_unit_type(value)
    except ValueError:
        return None


def related_ids(reg: dict, unit_type: str) -> list[str]:
    """Active entries whose unit types include this unit's type."""
    want = _norm_or_none(unit_type)
    out = []
    for k, v in reg.items():
        if v.get("tier") not in ("candidate", "playbook", "skill"):
            continue
        types = {_norm_or_none(t) for t in (v.get("unit_types") or [])}
        types.discard(None)
        if want is not None and want in types:
            out.append(k)
    return sorted(out)


def _closure_uid_map(meta: dict) -> dict:
    out = {}
    for u in meta["units"]:
        try:
            out[u["unit_id"]] = load(Path(u["closure_path"])).get("unit_id")
        except Exception:  # noqa: BLE001
            out[u["unit_id"]] = u["unit_id"]
    return out


def validate(prop: dict, unit_type: str, reg: dict, meta: dict, root: Path,
             current_unit: str, closure_uids: dict) -> list[str]:
    """The deterministic acceptor.  Returns rejection reasons ([] = accept).

    Rules enforced here (drafting cannot waive them):
    - no full-registry rewrite operation exists;
    - an inventory of related entries is mandatory, with a stated search
      method, and must consider every related entry;
    - new lessons carry no episode markers, cite this unit as a source,
      and declare unit types;
    - promotions need a basis of recurrence (a *different* unit, with
      valid evidence) or verification (valid evidence); usage counters
      are never promotion evidence;
    - retirements need attributed harm (with a three-part attribution),
      a contradiction, or demonstrated non-selection -- never elapsed time;
    - supersede targets must be active entries;
    - skill promotions need a passing promotion evaluation stored under
      the root's promotion-evals directory;
    - deferrals, when present, carry a reason, an owner, and a processing
      condition (see :func:`validate_deferral`);
    - six-verb judgments, when present, use a known verb and a target
      kind from the full asset range (mechanisms, records, procedures,
      lessons), with a target and grounds.
    """
    root = Path(root)
    reasons: list[str] = []
    if "replace_registry" in prop:
        reasons.append("full registry rewrite is not an operation")
    inv = prop.get("inventory")
    related = set(related_ids(reg, unit_type))
    if not isinstance(inv, dict):
        reasons.append("inventory is mandatory")
    else:
        searched = inv.get("searched") or {}
        considered = set(searched.get("considered") or [])
        if not searched.get("method"):
            reasons.append("inventory search method is mandatory")
        if not related <= considered:
            reasons.append(
                f"inventory misses related entries: {sorted(related - considered)}")
        if not isinstance(inv.get("actions"), list):
            reasons.append("inventory actions must be a list")

    new = prop.get("new")
    if new is None:
        reasons.append("new is mandatory")
        new = []
    for n in new:
        for k in ("condition", "action", "reason"):
            txt = str(n.get(k) or "")
            if not txt.strip():
                reasons.append(f"new entry {k} is empty")
            for rx, name in EPISODE:
                if rx.search(txt):
                    reasons.append(f"new entry has episode marker {name} in {k}")
        srcs = n.get("sources") or []
        if not any(s.get("type") == "unit" and s.get("unit_id") == current_unit
                   for s in srcs):
            reasons.append("new entry must cite this unit as a source")
        if not isinstance(n.get("unit_types"), list) or not n.get("unit_types"):
            reasons.append("new entry needs unit_types")
        tk = n.get("target_kind")
        if tk is not None and tk not in JUDGMENT_TARGET_KINDS:
            reasons.append(f"new entry target_kind not allowed: {tk}")

    # Deferrals and residual items, when a proposal carries them, follow
    # the deferral discipline: reason, owner, and the condition under
    # which the item will be processed are all mandatory.
    for d in prop.get("deferrals") or []:
        reasons.extend(validate_deferral(d))

    # Six-verb judgments, when a proposal carries them, may target any
    # durable asset kind (mechanisms, records, procedures, lessons);
    # an unknown verb or target kind is rejected.
    for j in prop.get("judgments") or []:
        if not isinstance(j, dict):
            reasons.append("judgment must be an object")
            continue
        if j.get("verb") not in JUDGMENT_VERBS:
            reasons.append(f"judgment verb not allowed: {j.get('verb')}")
        if j.get("target_kind") not in JUDGMENT_TARGET_KINDS:
            reasons.append(
                f"judgment target_kind not allowed: {j.get('target_kind')}")
        if not str(j.get("target") or "").strip():
            reasons.append("judgment target is mandatory")
        if not str(j.get("grounds") or "").strip():
            reasons.append("judgment grounds are mandatory")

    for p in prop.get("promotions") or []:
        target = p.get("target")
        ent = reg.get(target)
        if not ent or ent.get("tier") not in ("candidate", "playbook", "skill"):
            reasons.append(f"promotion target not active: {target}")
            continue
        b = p.get("basis") or {}
        if any(k in json.dumps(b, ensure_ascii=False)
               for k in ("helpful", "harmful", "counter")):
            reasons.append("counters are not promotion evidence")
            continue
        if b.get("type") == "recurrence":
            origins = {s.get("unit_id") for s in ent.get("sources", [])
                       if s.get("type") == "unit"}
            origin_cu = {closure_uids.get(o, o) for o in origins}
            others = [x for x in (b.get("units") or [])
                      if x not in origins and closure_uids.get(x, x) not in origin_cu]
            if not others:
                reasons.append("recurrence needs a different unit")
            if not b.get("evidence") or not all(ref_ok(r, root) for r in b["evidence"]):
                reasons.append("recurrence needs valid evidence")
        elif b.get("type") == "verification":
            if not b.get("evidence") or not all(ref_ok(r, root) for r in b["evidence"]):
                reasons.append("verification needs valid evidence")
        else:
            reasons.append("promotion basis must be recurrence or verification")

    for a in (inv or {}).get("actions", []) if isinstance(inv, dict) else []:
        op = a.get("op")
        if op == "retire":
            b = a.get("basis") or {}
            if TIME_WORDS.search(json.dumps(a, ensure_ascii=False)):
                reasons.append("retirement by elapsed time is not allowed")
            elif b.get("type") == "attributed_harm":
                attr = b.get("attribution")
                keys = ("condition_held", "action_followed",
                        "rejection_targets_action")
                if not isinstance(attr, dict) or not all(
                        isinstance(attr.get(k), dict) for k in keys):
                    reasons.append("retirement attribution is invalid")
            elif not (b.get("type") in ("contradiction", "not_selected")
                      and b.get("evidence")
                      and all(ref_ok(r, root) or ref_ok(r, meta.get("_run", root))
                              for r in b["evidence"])):
                reasons.append("retirement basis is invalid")
        elif op == "supersede":
            by = a.get("by")
            if by not in reg or reg[by].get("tier") not in (
                    "candidate", "playbook", "skill"):
                reasons.append("supersede target must be an active entry")
        elif op in ("keep", "revise", "merge"):
            pass
        else:
            reasons.append(f"unknown inventory action: {op}")

    for s in prop.get("skill_promotions") or []:
        pe = s.get("promotion_eval") or {}
        ok = ref_ok(pe, root)
        if ok:
            p = Path(pe["path"])
            p = p if p.is_absolute() else root / p
            ok = str(p.resolve()).startswith(
                str((root / "promotion-evals").resolve()))
            if ok:
                rec = load(p)
                ok = str(rec.get("verdict", rec.get("result", ""))).lower() == "pass"
        if not ok:
            reasons.append("skill promotion needs a passing promotion-eval")
    return reasons


def _append_rejection_buffer(root: Path, uid: str, prop: dict,
                             reasons: list[str]) -> None:
    """Rejected proposals are appended to the log, so the next drafter can
    see *why* previous drafts failed (the rejection buffer)."""
    root = Path(root)
    new_conditions = [str(n.get("condition")) for n in (prop.get("new") or [])]
    promotions = [f"{p.get('target')} ({(p.get('basis') or {}).get('type')})"
                  for p in (prop.get("promotions") or [])]
    actions = [f"{a.get('op')} {a.get('target')}"
               for a in ((prop.get("inventory") or {}).get("actions") or [])]
    lines = [f"\n{LOG_REJECTION_HEADER}{uid}", "Rejection reasons:"]
    lines += [f"- {r}" for r in reasons]
    lines += ["Edit summary:",
              "- new: " + ("; ".join(new_conditions) or "none"),
              "- promotions: " + ("; ".join(promotions) or "none"),
              "- inventory: " + ("; ".join(actions) or "none")]
    with open(root / "improvement-journal.md", "a", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


def _recent_rejections(root: Path, limit: int = 3) -> list[dict]:
    # ``limit`` (and the display truncations in this module) are initial
    # values: how much recent history a check reads is a tuning choice.
    log = Path(root) / "improvement-journal.md"
    if not log.exists():
        return []
    try:
        text = log.read_text(encoding="utf-8")
    except OSError:
        return []
    headers = list(re.finditer(
        r"^" + re.escape(LOG_REJECTION_HEADER) + r"(\S+)\s*$", text, re.M))
    out: list[dict] = []
    for m in headers[-limit:]:
        nxt = next((h for h in headers if h.start() > m.start()), None)
        end = nxt.start() if nxt else len(text)
        section = text[m.end():end]
        reasons: list[str] = []
        in_reasons = False
        for line in section.splitlines():
            st = line.strip()
            if st == "Rejection reasons:":
                in_reasons = True
                continue
            if st == "Edit summary:":
                in_reasons = False
                continue
            if in_reasons and st.startswith("- "):
                reasons.append(st[2:].strip())
        out.append({"unit_id": m.group(1), "reasons": reasons})
    return out


def build_proposal(uid: str, unit_type: str, closure: dict, reg: dict,
                   index: int, total: int, meta: dict, root: Path,
                   drafter=None, closure_path=None) -> dict:
    return proposer_module.draft_proposal(
        uid, unit_type, closure, closure_path, reg, root, drafter,
        rejected_refs=_recent_rejections(root))


def apply(prop: dict, uid: str, root: Path) -> None:
    """Apply an accepted proposal as differential events."""
    drafted_by = prop.get("drafted_by")
    for k, n in enumerate(prop.get("new") or [], 1):
        data = {kk: n.get(kk) for kk in
                ("condition", "action", "reason", "sources", "unit_types")}
        if n.get("target_kind"):
            data["target_kind"] = n["target_kind"]
        if isinstance(drafted_by, dict):
            data["drafted_by"] = drafted_by
        emit(root, "add", f"L-{uid}-{k}", uid, data)
    for p in prop.get("promotions") or []:
        emit(root, "promote", p["target"], uid, {"basis": p.get("basis") or {}})
    inv = prop.get("inventory") or {}
    for a in inv.get("actions") or []:
        if a.get("op") == "revise":
            data = {k: a[k] for k in ("condition", "action", "reason") if a.get(k)}
            data["basis"] = a.get("basis") or {}
            emit(root, "revise", a["target"], uid, data)
        elif a.get("op") == "retire":
            emit(root, "retire", a["target"], uid, {"basis": a.get("basis") or {}})
        elif a.get("op") == "supersede":
            emit(root, "supersede", a["target"], uid,
                 {"by": a.get("by"), "basis": a.get("basis") or {}})
    for s in prop.get("skill_promotions") or []:
        emit(root, "promote_skill", s["target"], uid,
             {"promotion_eval": s.get("promotion_eval")})


# ---------------------------------------------------------------------------
# responsibility ledger: deferral discipline and residual ownership
# ---------------------------------------------------------------------------

#: The three fields every deferral / residual registration must carry.
#: A registration missing any of them is not accepted: an item without a
#: reason is unexplained, without an owner is nobody's work, and without
#: a processing condition it has no defined way back into the flow.
DEFERRAL_REQUIRED_FIELDS = ("reason", "owner", "condition")


def validate_deferral(item) -> list[str]:
    """Rejection reasons for one deferral / residual registration.

    Returns [] when the registration carries a non-empty reason, owner,
    and processing condition.
    """
    if not isinstance(item, dict):
        return ["deferral must be an object"]
    return [f"deferral is missing {k}" for k in DEFERRAL_REQUIRED_FIELDS
            if not str(item.get(k) or "").strip()]


def validate_deferrals(items) -> list[str]:
    """Rejection reasons for a list of deferral registrations."""
    reasons: list[str] = []
    for item in items or []:
        reasons.extend(validate_deferral(item))
    return reasons


def audit_residual_ownership(items) -> dict:
    """Closure collation over residual / deferred items.

    Counts the items that have no owner; a closure is clean only when
    that count is zero.  Returns ``{"total", "unowned_count", "unowned",
    "ok"}`` where ``unowned`` lists the offending items as given.
    """
    items = [i for i in items or [] if isinstance(i, dict)]
    unowned = [i for i in items if not str(i.get("owner") or "").strip()]
    return {"total": len(items), "unowned_count": len(unowned),
            "unowned": unowned, "ok": not unowned}


# ---------------------------------------------------------------------------
# premise errors: accumulation and repair-work ticketing
# ---------------------------------------------------------------------------

#: Default number of accumulated premise errors of one class that turns
#: the accumulation into a repair-work ticket.  Callers may pass another
#: threshold; the value is a tuning choice, not a structural constant.
DEFAULT_REPAIR_THRESHOLD = 3


def _premise_error_class(record) -> str | None:
    """The premise-error class of a record, or None.

    A record counts as a premise error (a failure of the substrate side,
    as opposed to a defect in a unit's own work) when it is marked with
    ``kind == "premise_error"`` or a truthy ``premise_error`` field; its
    class is its ``error_class`` (defaulting to ``"unspecified"``).
    """
    if not isinstance(record, dict):
        return None
    if record.get("kind") == "premise_error" or record.get("premise_error"):
        return str(record.get("error_class") or "unspecified")
    return None


def count_premise_errors(records) -> dict:
    """Accumulated premise errors, grouped by error class."""
    counts: dict[str, int] = {}
    for record in records or []:
        cls = _premise_error_class(record)
        if cls is not None:
            counts[cls] = counts.get(cls, 0) + 1
    return counts


def build_repair_ticket(records, threshold: int = DEFAULT_REPAIR_THRESHOLD,
                        unit: str = "") -> dict | None:
    """Build a repair-work ticket when one premise-error class has
    accumulated past ``threshold``, else return None.

    Ticketing is record generation only: the returned dict is the ticket
    (``status`` is ``"ticketed"``, never ``"dispatched"``).  Filing or
    dispatching the repair work is the caller's responsibility; this
    function writes nothing and starts nothing.
    """
    counts = count_premise_errors(records)
    over = {cls: n for cls, n in sorted(counts.items()) if n > threshold}
    if not over:
        return None
    cls, n = max(over.items(), key=lambda kv: kv[1])
    return {
        "kind": "repair_work",
        "status": "ticketed",
        "error_class": cls,
        "count": n,
        "threshold": threshold,
        "unit_id": unit or None,
        "condition": "premise errors of one class accumulate past the "
                     "configured threshold",
        "action": "open a repair work item for the substrate failure "
                  "class and fix the premise, not the symptom",
        "reason": "a recurring premise error is a substrate defect; "
                  "repair is ticketed instead of being absorbed by "
                  "individual units",
    }


def _record_usage(root: Path, unit: dict, closure_path: Path, closure: dict,
                  reg: dict) -> None:
    """Fitness signal: one counter per distributed lesson this unit used.

    A unit that closes as passed counts its injected lessons as helpful;
    otherwise harmful.  Counters are fitness signals only -- the acceptor
    never accepts them as promotion evidence.
    """
    try:
        injected_path = unit.get("injected_path")
        if injected_path:
            ip = Path(injected_path)
        else:
            ip = Path(closure_path).parents[3] / "injected_rules.json"
        if not ip.is_file():
            return
        rec = json.loads(ip.read_text(encoding="utf-8"))
        if rec.get("unit_id") != closure.get("unit_id"):
            return
        selected = rec.get("selected_entries") or []
        if not isinstance(selected, list):
            return
        result = closure.get("result")
        rejections = closure.get("rejections") or []
        classes = [r.get("reason_class") for r in rejections
                   if isinstance(r, dict) and r.get("reason_class")]
        data = {
            "dir": "helpful" if result == "pass" else "harmful",
            "result": result,
            "rejections": len(rejections),
            "rejection_classes": classes,
            "evidence": [{"path": str(closure_path),
                          "sha256": sha(Path(closure_path))}],
        }
        seen: set[str] = set()
        for ent in selected:
            if not isinstance(ent, dict):
                continue
            eid = ent.get("id")
            if not isinstance(eid, str) or not eid.startswith("L-"):
                continue
            if eid in seen or eid not in reg:
                continue
            if ent.get("tier") not in ("playbook", "skill"):
                continue
            seen.add(eid)
            emit(root, "counter", eid, unit["unit_id"], data)
    except Exception:  # noqa: BLE001 - usage recording must never stop the unit
        return


def process_units(run: Path, root_arg: str | None = None, drafter=None,
                  do_capture: bool = True) -> None:
    """For each unit in run.json: capture, draft, validate, apply or record
    the rejection.  Decisions land in <run>/out/<unit>/decision.json."""
    run = Path(run)
    meta = load(run / "run.json")
    root = Path(meta["root"])
    meta["service"] = {"command": f"python3 {Path(__file__).resolve()} "
                                  f"process-units --run {run} --root {root}",
                       "version": "reference-1.0"}
    save(run / "run.json", meta)
    closure_uids = _closure_uid_map(meta)
    for idx, u in enumerate(meta["units"]):
        uid, unit_type, cp = u["unit_id"], u["unit_type"], Path(u["closure_path"])
        if do_capture:
            capture(root, uid, cp)
        reg = registry(root)
        try:
            closure = load(cp)
        except Exception:  # noqa: BLE001
            closure = {}
        if do_capture:
            _record_usage(root, u, cp, closure, reg)
        out = run / "out" / uid
        out.mkdir(parents=True, exist_ok=True)
        pp = out / "proposals.json"
        if pp.exists():
            prop = load(pp)
        else:
            prop = proposer_module.draft_proposal(
                uid, unit_type, closure, str(cp), reg, root, drafter,
                rejected_refs=_recent_rejections(root),
                closure_uids=closure_uids, run_dir=out)
            save(pp, prop)
        if prop.get("draft_status") == "unavailable":
            save(out / "decision.json",
                 {"accepted": False, "deferred": True,
                  "reasons": [f"draft unavailable: {prop.get('draft_error')}"]})
            print(f"[{uid}] deferred: draft unavailable")
            continue
        draft_issues = prop.get("draft_issues") or []
        meta2 = dict(meta)
        meta2["_run"] = str(run)
        reasons = ["draft: " + x for x in draft_issues]
        reasons += validate(prop, unit_type, reg, meta2, root, uid, closure_uids)
        if reasons:
            save(out / "decision.json", {"accepted": False, "reasons": reasons})
            _append_rejection_buffer(root, uid, prop, reasons)
            print(f"[{uid}] rejected: {reasons[:3]}")
        else:
            apply(prop, uid, root)
            save(out / "decision.json", {"accepted": True, "reasons": []})
            print(f"[{uid}] accepted: new={len(prop.get('new') or [])} "
                  f"promotions={len(prop.get('promotions') or [])}")


def run_probes(run: Path) -> None:
    """Negative probes: proposals that *must* be rejected.  A probe the
    acceptor would accept is itself a defect and is recorded as such."""
    run = Path(run)
    meta = load(run / "run.json")
    root = Path(meta["root"])
    reg = registry(root)
    closure_uids = _closure_uid_map(meta)
    meta2 = dict(meta)
    meta2["_run"] = str(run)
    probe_dir = run / "probes"
    for pf in sorted(probe_dir.glob("probe-*.json")):
        uid = pf.stem
        prop = load(pf)
        out = run / "out" / uid
        out.mkdir(parents=True, exist_ok=True)
        (out / "proposals.json").write_text(pf.read_text(encoding="utf-8"),
                                            encoding="utf-8")
        reasons = validate(prop, prop.get("unit_type"), reg, meta2, root, uid,
                           closure_uids)
        if not reasons:
            reasons = ["probe must be rejected"]
        save(out / "decision.json", {"accepted": False, "reasons": reasons})
        print(f"[{uid}] rejected: {reasons[:3]}")


def spot_check_candidates(root, drafter_seat: str | None = None) -> list[dict]:
    """Active entries drafted by the drafting seat that no audit has read yet.

    The spot check rests on a division of roles: the seat that drafted an
    entry is never the seat that reads it back for the audit.
    """
    root = Path(root)
    reg = registry(root)
    drafted_ids: set[str] = set()
    audited: set[str] = set()
    for e in events(root):
        op = e.get("op")
        eid = e.get("id")
        if op == "add":
            db = (e.get("data") or {}).get("drafted_by")
            if isinstance(db, dict) and (drafter_seat is None
                                         or db.get("seat") == drafter_seat):
                drafted_ids.add(eid)
        elif op == "audit":
            audited.add(eid)
    out: list[dict] = []
    for i in sorted(reg):
        v = reg[i]
        if v.get("tier") not in ("candidate", "playbook", "skill"):
            continue
        if i in drafted_ids and i not in audited:
            out.append({"id": i, "condition": v.get("condition"),
                        "action": v.get("action"),
                        "sources": v.get("sources") or []})
    return out


def write_spot_check_ledger(root, reader: str = "auditor") -> Path:
    root_path = Path(root)
    rows = [{**c, "confirmed": None, "reader": reader}
            for c in spot_check_candidates(root_path)]
    path = root_path / "spotcheck-journal.json"
    save(path, {"rows": rows})
    return path


def record_spot_check(root, entry_id: str, verdict: str, note: str = "",
                      reader: str = "auditor") -> None:
    if verdict not in ("ok", "doubt"):
        raise ValueError(f"unknown spot-check verdict: {verdict!r}")
    data = {"verdict": verdict, "reader": reader}
    if note:
        data["note"] = note
    if verdict == "doubt":
        data["escalate"] = True
    emit(Path(root), "audit", entry_id, "spot-check", data)


def weekly(run: Path) -> dict:
    """Aggregate a run into out/weekly.json: rejection mix, cost, tiers,
    recurrence counts, spot-check backlog, and live-wiring status."""
    import live_wiring
    run = Path(run)
    meta = load(run / "run.json")
    root = Path(meta["root"])
    try:
        backfill_result = live_wiring.drain_queue(root=root)
    except Exception as e:  # noqa: BLE001 - weekly must still report
        backfill_result = {"error": f"{type(e).__name__}: {e}"}
    try:
        write_spot_check_ledger(root)
    except Exception:  # noqa: BLE001 - weekly must still report
        pass
    closures = {u["unit_id"]: load(Path(u["closure_path"]))
                for u in meta["units"]}
    status_counts = {"processed": 0, "deferred": 0, "error": 0, "missing": 0}
    loop_defects: list[str] = []
    fitness_alerts: list[str] = []
    for u in meta["units"]:
        uid = u["unit_id"]
        c = closures.get(uid) or {}
        status = c.get("improvement_status")
        if status in status_counts:
            status_counts[status] += 1
        else:
            status_counts["missing"] += 1
        if c.get("loop_defect"):
            loop_defects.append(uid)
        if c.get("fitness_alert"):
            fitness_alerts.append(uid)
    try:
        deferred_pending = len(live_wiring.pending_drafts(root))
    except Exception:  # noqa: BLE001
        deferred_pending = 0
    rej: dict = {}
    by_seat: dict = {}
    for c in closures.values():
        for r in c.get("rejections") or []:
            rej[r.get("reason_class")] = rej.get(r.get("reason_class"), 0) + 1
        for p in (c.get("cost") or {}).get("per_stage") or []:
            by_seat[p.get("seat")] = round(
                by_seat.get(p.get("seat"), 0) + float(p.get("seconds") or 0), 3)
    caps = {}
    for uid, c in closures.items():
        per = (c.get("cost") or {}).get("per_stage") or []
        caps[uid] = {
            "seconds": round(sum(float(p.get("seconds") or 0) for p in per), 3),
            "tokens": sum(int(p["tokens"]) for p in per
                          if isinstance(p.get("tokens"), (int, float)))}
    tiers: dict = {}
    for v in registry(root).values():
        tiers[v["tier"]] = tiers.get(v["tier"], 0) + 1
    evs = events(root)
    w = {
        "units": len(closures),
        "rejections_by_reason": rej,
        "detection": [{"unit_id": u["unit_id"],
                       "rejections": len(closures[u["unit_id"]].get("rejections") or []),
                       "first_rejection_stage":
                           ((closures[u["unit_id"]].get("rejections") or [{}])[0]).get("stage")}
                      for u in meta["units"] if u["unit_id"] in closures],
        "cost": {"seconds": round(sum(x["seconds"] for x in caps.values()), 3),
                 "tokens": sum(x["tokens"] for x in caps.values()),
                 "by_seat": by_seat},
        "tiers": tiers,
        "spot_check_pending": len(spot_check_candidates(root)),
        "recurrence": {
            "promoted_by_recurrence": sum(
                1 for e in evs if e["op"] == "promote"
                and ((e.get("data") or {}).get("basis") or {}).get("type") == "recurrence"),
            "promoted_by_verification": sum(
                1 for e in evs if e["op"] == "promote"
                and ((e.get("data") or {}).get("basis") or {}).get("type") == "verification"),
        },
        "improvement": {
            "status_counts": status_counts,
            "deferred_pending": deferred_pending,
            "loop_defects": loop_defects,
            "fitness_alerts": fitness_alerts,
            "backfill": backfill_result,
        },
    }
    save(run / "out" / "weekly.json", w)
    print(json.dumps(w, ensure_ascii=False))
    return w


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("command", choices=("process-units", "run-probes", "weekly"))
    ap.add_argument("--run", required=True)
    ap.add_argument("--root", help="improvement root (recorded in run.json)")
    ap.add_argument("--drafter-cmd",
                    help="shell command that receives the prompt on stdin")
    a = ap.parse_args()
    run = Path(a.run).resolve()
    if a.command == "process-units":
        drafter = None
        if a.drafter_cmd:
            drafter = proposer_module.make_command_drafter(a.drafter_cmd)
        process_units(run, a.root, drafter=drafter)
    elif a.command == "run-probes":
        run_probes(run)
    else:
        weekly(run)


if __name__ == "__main__":
    main()
