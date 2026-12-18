"""Drafting side of self-improvement: propose lessons and inventory verdicts.

This module is the proposer.  It reads the real records of a unit closure
(rejections, objections, final check, failures), asks a *drafter* for a
draft, checks the draft against the drafting-side gate, connects
duplicates to existing entries (a re-statement of an existing rule
becomes corroboration, and may yield promotion material), and assembles
the proposal bundle that the deterministic acceptor
(:func:`self_improvement.validate`) still accepts or rejects.

Nothing here changes the acceptor rules; the drafting side only produces
candidates and rationale.  A drafter is any callable
``drafter(prompt, context) -> str`` -- a seat call in production, a shell
command via :func:`make_command_drafter`, or a stub in tests.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import time
import unicodedata
from pathlib import Path

import self_improvement
from config import get_config

_OPS = ("keep", "revise", "merge", "retire", "supersede")
_ACTIVE_TIERS = ("candidate", "playbook", "skill")

ATTRIBUTION_KEYS = ("condition_held", "action_followed",
                    "rejection_targets_action")
PROMOTION_BASIS_TYPES = ("recurrence", "verification")
REJECTION_KINDS = ("rejection", "final_check")


def _sha_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha_file(path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _feedback_text(feedback) -> str:
    """Flatten a structured feedback block (what/why/fix/examples) to text."""
    if isinstance(feedback, str):
        return feedback
    if not isinstance(feedback, dict):
        return ""
    parts = []
    for key in ("what", "why", "fix", "example_good", "example_bad"):
        v = feedback.get(key)
        if isinstance(v, str) and v.strip():
            parts.append(f"{key}: {v}")
    return "\n".join(parts)


def extract_findings(closure: dict) -> list[dict]:
    """Extract deterministic findings from a unit closure record.

    Findings are the proposer's evidence base: every rejection, every
    objection, and the final failure (if any), each with a stable id the
    draft must cite.
    """
    if not isinstance(closure, dict):
        return []
    findings: list[dict] = []

    rejections = closure.get("rejections")
    if isinstance(rejections, list):
        for idx, r in enumerate(rejections, 1):
            if not isinstance(r, dict):
                r = {}
            stage = r.get("stage")
            kind = "final_check" if stage == "final_check" else "rejection"
            text = _feedback_text(r.get("feedback"))
            missing = r.get("missing")
            if missing:
                if isinstance(missing, (list, tuple)):
                    missing_txt = ", ".join(str(x) for x in missing)
                else:
                    missing_txt = str(missing)
                text = (text + "\n" if text else "") + f"missing: {missing_txt}"
            findings.append({
                "fid": f"rej-{idx}", "kind": kind, "stage": stage,
                "reason_class": r.get("reason_class"),
                "round": r.get("round"), "text": text,
            })

    objections = closure.get("objections")
    if isinstance(objections, list):
        for idx, o in enumerate(objections, 1):
            if isinstance(o, str):
                text = o
            elif isinstance(o, dict):
                parts: list[str] = []
                for key in ("text", "summary", "what", "why"):
                    v = o.get(key)
                    if isinstance(v, str) and v.strip():
                        parts.append(v)
                for key, v in o.items():
                    if key in ("text", "summary", "what", "why"):
                        continue
                    if isinstance(v, str) and v.strip():
                        parts.append(v)
                text = "\n".join(parts)
            else:
                text = ""
            findings.append({
                "fid": f"obj-{idx}", "kind": "objection", "stage": None,
                "reason_class": None, "round": None, "text": text,
            })

    # Accounting captures (efficiency / seat performance) and a repair
    # ticket, when the closure carries them, enter the same capture flow
    # as findings: the capture log and the drafting evidence base.  The
    # graph's close node enriches captures with sources / unit_types;
    # they are preserved on the finding so a draft can cite them as
    # lesson candidates in the usual rule form.
    accounting_block = closure.get("accounting")
    if isinstance(accounting_block, dict):
        for idx, cap in enumerate(accounting_block.get("captures") or [], 1):
            if not isinstance(cap, dict):
                continue
            text = "\n".join(str(cap.get(k) or "") for k in
                             ("condition", "action", "reason")).strip()
            findings.append({
                "fid": f"acct-{idx}", "kind": cap.get("kind") or "efficiency",
                "stage": None, "reason_class": None, "round": None,
                "text": text, "capture": cap,
            })
    ticket = closure.get("repair_ticket")
    if isinstance(ticket, dict) and ticket.get("status") == "ticketed":
        text = "\n".join(str(ticket.get(k) or "") for k in
                         ("condition", "action", "reason")).strip()
        findings.append({
            "fid": "repair-1", "kind": "repair_work", "stage": None,
            "reason_class": ticket.get("error_class"), "round": None,
            "text": text, "repair_ticket": ticket,
        })

    result = closure.get("result")
    if result in ("fail", "denied"):
        last = None
        if isinstance(rejections, list):
            for r in reversed(rejections):
                if isinstance(r, dict) and r.get("reason_class"):
                    last = r.get("reason_class")
                    break
        text = f"result: {result}"
        if last:
            text += f" (last rejection: {last})"
        findings.append({
            "fid": "result", "kind": "failure", "stage": None,
            "reason_class": last, "round": None, "text": text,
        })

    return findings


def normalize_rule(text) -> str:
    s = unicodedata.normalize("NFKC", str(text if text is not None else ""))
    s = re.sub(r"\s+", "", s)
    s = s.rstrip(".")
    return s.lower()


def rule_key(condition, action) -> tuple[str, str]:
    return (normalize_rule(condition), normalize_rule(action))


def _template_signatures() -> list[dict]:
    """Boilerplate lesson signatures, from configuration.

    A deployment registers the fixed sentences it wants the drafting gate
    to reject; the shipped default is empty.
    """
    return get_config().template_signatures


def _is_template_rule(condition, action) -> bool:
    c = normalize_rule(condition)
    a = normalize_rule(action)
    for sig in _template_signatures():
        if a != normalize_rule(sig.get("action")):
            continue
        cond = sig.get("condition")
        if cond is not None:
            if c == normalize_rule(cond):
                return True
        else:
            suffix = normalize_rule(sig.get("condition_suffix"))
            if suffix and c.endswith(suffix) and len(c) > len(suffix):
                return True
    return False


def is_unbacked_template(entry: dict) -> bool:
    """An active entry that matches a configured boilerplate signature
    and has no closure-grounded source."""
    if not isinstance(entry, dict):
        return False
    if not _is_template_rule(entry.get("condition"), entry.get("action")):
        return False
    for src in entry.get("sources") or []:
        if isinstance(src, dict) and src.get("type") == "closure" \
                and src.get("finding_refs"):
            return False
    return True


def parse_draft(text: str):
    """Extract the draft JSON object from a drafter's reply (fenced or raw)."""
    if not isinstance(text, str) or not text.strip():
        return None
    candidates: list[str] = []
    m = re.search(r"```(?:json)?\s*(.*?)```", text, re.S | re.I)
    if m:
        candidates.append(m.group(1).strip())
    candidates.append(text.strip())
    for cand in candidates:
        try:
            obj = json.loads(cand)
        except (ValueError, TypeError):
            continue
        if isinstance(obj, str):
            try:
                obj = json.loads(obj)
            except (ValueError, TypeError):
                continue
        if isinstance(obj, dict):
            return obj
    return None


def build_prompt(uid, unit_type, findings, related: dict, rejected_refs) -> str:
    """The drafting prompt: findings, related entries, past rejection
    reasons, and the exact output contract the gate will check."""
    lines: list[str] = []
    lines.append("# Self-improvement drafting request")
    lines.append(f"Unit: {uid} (type: {unit_type})")
    lines.append("")
    lines.append("## Findings from this unit's closure (cite these ids)")
    if findings:
        for f in findings:
            lines.append(f"- [{f.get('fid')}] kind={f.get('kind')} "
                         f"stage={f.get('stage')} "
                         f"reason={f.get('reason_class')}")
            if f.get("text"):
                lines.append(f"  {f['text']}")
    else:
        lines.append("- (none)")
    lines.append("")
    lines.append("## Related existing entries (exactly one action each)")
    if related:
        for i, v in related.items():
            lines.append(f"- [{i}] tier={v.get('tier')} "
                         f"condition: {v.get('condition')} / "
                         f"action: {v.get('action')}")
    else:
        lines.append("- (none)")
    if rejected_refs:
        lines.append("")
        lines.append("## Why previous drafts were rejected (do not repeat)")
        for r in rejected_refs:
            for reason in r.get("reasons") or []:
                lines.append(f"- {reason}")
    lines.append("")
    lines.append("## Output contract")
    lines.append(
        "Reply with one JSON object only:\n"
        '{"new": [{"condition": "...", "action": "...", "reason": "...", '
        '"unit_types": ["..."], "finding_refs": ["rej-1"]}], '
        '"inventory": {"actions": [{"op": "keep|revise|merge|retire|'
        'supersede", "target": "L-...", "rationale": "...", "basis": {}}]}, '
        '"promotions": [{"target": "L-...", "basis": {"type": '
        '"recurrence|verification", "attribution": {"condition_held": '
        '{"finding_refs": ["..."], "note": "..."}, "action_followed": '
        '{"finding_refs": ["..."], "note": "..."}, '
        '"rejection_targets_action": {"finding_refs": ["..."], '
        '"note": "..."}}}]}')
    lines.append(
        "Rules: lessons state reusable conditions and actions (no dates, "
        "ids, paths, or episode wording). Every related entry gets exactly "
        "one inventory action with a rationale. Retirements are never "
        "justified by elapsed time. Promotions need the three-part "
        "attribution above, citing findings.")
    return "\n".join(lines)


def _action_list(draft: dict) -> list:
    inv = draft.get("inventory")
    if isinstance(inv, dict):
        inv = inv.get("actions")
    if not isinstance(inv, list):
        return []
    return [a for a in inv if isinstance(a, dict)]


def _is_active(reg: dict, target) -> bool:
    e = reg.get(target)
    return isinstance(e, dict) and e.get("tier") in _ACTIVE_TIERS


def check_attribution(attribution, findings) -> list[str]:
    """Check the three attribution conditions of an explicit promotion.

    Pure: never mutates ``attribution`` or ``findings``.
    """
    if not isinstance(attribution, dict):
        return ["promotion attribution missing"]
    kinds = {f.get("fid"): f.get("kind") for f in findings if isinstance(f, dict)}
    issues: list[str] = []
    for key in ATTRIBUTION_KEYS:
        cond = attribution.get(key)
        bad = (not isinstance(cond, dict)
               or not isinstance(cond.get("finding_refs"), list)
               or not cond.get("finding_refs")
               or not isinstance(cond.get("note"), str)
               or not cond.get("note").strip())
        if bad:
            issues.append(f"promotion attribution lacks {key}")
            continue
        unknown = [r for r in cond["finding_refs"] if r not in kinds]
        if unknown:
            issues.append(
                f"promotion attribution {key} cites unknown findings: {unknown}")
            continue
        if key == "rejection_targets_action":
            if not any(kinds.get(r) in REJECTION_KINDS
                       for r in cond["finding_refs"]):
                issues.append("promotion attribution rejection_targets_action "
                              "must cite a rejection")
    return issues


def check_promotion(promotion, findings, reg) -> list[str]:
    """Check one draft promotion for target, basis type, and attribution."""
    if not isinstance(promotion, dict):
        return ["promotion must be an object"]
    issues: list[str] = []
    target = promotion.get("target")
    if not _is_active(reg, target):
        issues.append(f"promotion target is not an active entry: {target}")
    basis = promotion.get("basis") if isinstance(promotion.get("basis"), dict) else {}
    btype = basis.get("type")
    if btype not in PROMOTION_BASIS_TYPES:
        issues.append(f"promotion basis must be recurrence or verification: {btype}")
    attribution = promotion.get("attribution")
    if attribution is None:
        attribution = basis.get("attribution")
    issues.extend(check_attribution(attribution, findings))
    return issues


def check_draft(draft, findings, related_ids, reg) -> list[str]:
    """The drafting-side gate.  Stricter than the acceptor where drafting
    has more context (finding citations, template detection, one action
    per related entry, no uniform 'keep' rubber-stamping)."""
    issues: list[str] = []
    if not isinstance(draft, dict):
        return ["draft must be an object"]
    fids = {f.get("fid") for f in findings if isinstance(f, dict)}
    new = draft.get("new")
    if new is None:
        new = []
    if not isinstance(new, list):
        issues.append("new must be a list")
        new = []
    for n in new:
        if not isinstance(n, dict):
            issues.append("new entry must be an object")
            continue
        refs = n.get("finding_refs")
        if not isinstance(refs, list) or not refs:
            issues.append("new entry needs finding_refs")
        else:
            unknown = [r for r in refs if r not in fids]
            if unknown:
                issues.append(f"new entry cites unknown findings: {unknown}")
        if not findings:
            issues.append("new entry without findings")
        if _is_template_rule(n.get("condition"), n.get("action")):
            issues.append("template lesson")

    actions = _action_list(draft)
    related = list(related_ids)
    for rid in related:
        matching = [a for a in actions if a.get("target") == rid]
        if len(matching) != 1:
            issues.append(f"related entry {rid} needs exactly one action "
                          f"(got {len(matching)})")
    seen_targets: dict = {}
    for a in actions:
        target = a.get("target")
        if not _is_active(reg, target):
            issues.append(f"action target is not an active entry: {target}")
        seen_targets[target] = seen_targets.get(target, 0) + 1
        op = a.get("op")
        if op not in _OPS:
            issues.append(f"unknown inventory action: {op}")
            continue
        rationale = a.get("rationale")
        if not normalize_rule(rationale):
            issues.append(f"action for {target} has no rationale")
        if self_improvement.TIME_WORDS.search(json.dumps(a, ensure_ascii=False)):
            issues.append(f"action for {target} uses elapsed-time wording")
        if op == "merge":
            into = a.get("into")
            if not _is_active(reg, into) or into == target:
                issues.append(f"merge into invalid for {target}")
        elif op == "supersede":
            by = a.get("by")
            if not _is_active(reg, by):
                issues.append(f"supersede by invalid for {target}")
        elif op == "retire":
            basis = a.get("basis")
            if not isinstance(basis, dict):
                issues.append(f"retire basis invalid for {target}")
            elif basis.get("type") == "attributed_harm":
                probs = check_attribution(basis.get("attribution"), findings)
                if probs:
                    issues.append(f"retire attribution invalid for {target}: "
                                  + "; ".join(probs))
            elif basis.get("type") not in ("contradiction", "not_selected"):
                issues.append(f"retire basis invalid for {target}")

    for target, count in seen_targets.items():
        if count > 1:
            issues.append(f"duplicate action for entry {target}")

    if len(actions) >= 2 and all(a.get("op") == "keep" for a in actions):
        rationales = {normalize_rule(a.get("rationale")) for a in actions}
        if len(rationales) == 1:
            issues.append("uniform keep")

    promotions = draft.get("promotions")
    if promotions is not None:
        if not isinstance(promotions, list):
            issues.append("promotions must be a list")
        else:
            for p in promotions:
                issues.extend(check_promotion(p, findings, reg))

    return issues


def _closure_ref(closure_path, uid, findings, finding_refs=None) -> dict | None:
    if closure_path is None:
        return None
    path = Path(closure_path)
    try:
        digest = _sha_file(path)
    except OSError:
        return None
    refs = list(finding_refs) if finding_refs is not None \
        else [f.get("fid") for f in findings]
    return {"type": "closure", "path": str(path), "sha256": digest,
            "finding_refs": refs}


def _origin_units(entry: dict) -> set[str]:
    return {s.get("unit_id") for s in entry.get("sources") or []
            if isinstance(s, dict) and s.get("type") == "unit"
            and s.get("unit_id")}


def _different_unit(entry, uid, closure_uids) -> bool:
    origins = _origin_units(entry)
    if not origins:
        return True
    cur = (closure_uids or {}).get(uid, uid)
    return uid not in origins and cur not in {
        (closure_uids or {}).get(o, o) for o in origins}


def draft_proposal(uid, unit_type, closure, closure_path, reg, root, drafter,
                   rejected_refs=None, closure_uids=None, run_dir=None) -> dict:
    """Assemble a proposal bundle for one unit closure.

    Flow: extract findings -> ask the drafter -> gate the draft ->
    connect duplicates of existing rules as corroboration (which, for a
    candidate corroborated by a *different* unit, also yields promotion
    material) -> normalize inventory actions (merge becomes supersede,
    missing evidence defaults to the closure itself).
    """
    findings = extract_findings(closure)
    related = self_improvement.related_ids(reg, unit_type)
    closure_sha = None
    if closure_path is not None:
        try:
            closure_sha = _sha_file(closure_path)
        except OSError:
            closure_sha = None
    base = {
        "unit_id": uid,
        "unit_type": unit_type,
        "closure": ({"path": str(closure_path), "sha256": closure_sha}
                    if closure_path is not None else None),
        "findings": findings,
        "new": [],
        "inventory": {"searched": {"method": "registry search by unit type and rule key",
                                   "considered": sorted(related)},
                      "actions": []},
        "promotions": [],
        "promotion_materials": [],
        "rejected_refs": list(rejected_refs or []),
        "draft_status": "empty",
        "draft_issues": [],
    }

    if not findings and not related:
        return base

    if drafter is None:
        base["draft_status"] = "unavailable"
        base["draft_error"] = "no drafter configured"
        return base

    related_map = {i: reg[i] for i in related if i in reg}
    prompt = build_prompt(uid, unit_type, findings, related_map,
                          rejected_refs or [])
    context = {"unit_id": uid, "unit_type": unit_type, "findings": findings,
               "related_ids": related, "closure_path": str(closure_path),
               "run_dir": str(run_dir) if run_dir is not None else None}

    try:
        response = drafter(prompt, context)
    except Exception as e:  # noqa: BLE001 - a failing seat is "unavailable"
        base["draft_status"] = "unavailable"
        base["draft_error"] = f"{type(e).__name__}: {e}"
        return base
    if not isinstance(response, str) or not response.strip():
        base["draft_status"] = "unavailable"
        base["draft_error"] = "empty response"
        return base
    draft = parse_draft(response)
    if draft is None:
        base["draft_status"] = "unavailable"
        base["draft_error"] = "unparseable draft"
        return base

    base["drafted_by"] = {
        "drafter": getattr(drafter, "__name__", type(drafter).__name__),
        "seat": getattr(drafter, "seat", None),
        "prompt_sha256": _sha_bytes(prompt.encode("utf-8")),
    }

    issues = check_draft(draft, findings, related, reg)
    draft_issues = list(issues)

    draft_new = draft.get("new") if isinstance(draft.get("new"), list) else []
    actions = [dict(a) for a in _action_list(draft)]
    action_by_target: dict = {}
    for a in actions:
        action_by_target.setdefault(a.get("target"), a)

    active_keys: dict = {}
    for rid in sorted(reg):
        e = reg[rid]
        if e.get("tier") not in _ACTIVE_TIERS:
            continue
        active_keys.setdefault(rule_key(e.get("condition"), e.get("action")), rid)

    dup_targets: set[str] = set()
    kept: list[dict] = []
    seen_keys: dict = {}
    draft_promotions = (draft.get("promotions")
                        if isinstance(draft.get("promotions"), list) else [])
    promotion_materials: list[dict] = []
    material_targets: set[str] = set()

    for n in draft_new:
        if not isinstance(n, dict):
            continue
        if _is_template_rule(n.get("condition"), n.get("action")):
            continue
        refs = [str(r) for r in (n.get("finding_refs") or [])]
        key = rule_key(n.get("condition"), n.get("action"))
        if key in seen_keys:
            first = kept[seen_keys[key]]
            for r in refs:
                if r not in first["refs"]:
                    first["refs"].append(r)
            continue
        if key in active_keys:
            target = active_keys[key]
            dup_targets.add(target)
            a = action_by_target.get(target)
            op = a.get("op") if a else None
            if op in ("retire", "supersede", "merge"):
                draft_issues.append(f"duplicate conflicts with {op}")
                continue
            corr = {"type": "corroboration", "unit_id": uid,
                    "finding_refs": refs,
                    "evidence": [{"path": str(closure_path),
                                  "sha256": closure_sha}]}
            if op == "revise" and a is not None:
                basis = a.get("basis") if isinstance(a.get("basis"), dict) else {}
                basis["corroboration"] = corr
                a["basis"] = basis
            else:
                rationale = (a.get("rationale") if a is not None else None) or (
                    f"existing records support the rule: "
                    f"{n.get('reason') or ''}").strip()
                if a is not None:
                    a.clear()
                    a.update({"op": "revise", "target": target,
                              "rationale": rationale, "basis": corr})
                else:
                    actions.append({"op": "revise", "target": target,
                                    "rationale": rationale, "basis": corr})
            ent = reg.get(target) or {}
            if (ent.get("tier") == "candidate"
                    and _different_unit(ent, uid, closure_uids)
                    and target not in material_targets):
                material_targets.add(target)
                promotion_materials.append({
                    "target": target,
                    "tier": "candidate",
                    "recurrence": {"type": "recurrence", "units": [uid],
                                   "evidence": [{"path": str(closure_path),
                                                 "sha256": closure_sha}]},
                    "finding_refs": list(refs),
                    "attribution_required": list(ATTRIBUTION_KEYS),
                    "judgment": "pending",
                })
            continue

        seen_keys[key] = len(kept)
        kept.append({"n": n, "refs": refs})

    new_out: list[dict] = []
    for item in kept:
        n = item["n"]
        sources = [{"type": "unit", "unit_id": uid}]
        if closure_path is not None:
            sources.append({"type": "closure", "path": str(closure_path),
                            "sha256": closure_sha,
                            "finding_refs": item["refs"]})
        new_out.append({
            "condition": n.get("condition"),
            "action": n.get("action"),
            "reason": n.get("reason"),
            "unit_types": n.get("unit_types") or [unit_type],
            "sources": sources,
        })

    final_actions: list[dict] = []
    for a in actions:
        op = a.get("op")
        if op == "merge":
            final_actions.append({
                "op": "supersede", "target": a.get("target"),
                "by": a.get("into"),
                "basis": {"type": "merge", "rationale": a.get("rationale")},
            })
            continue
        if op == "retire":
            basis = a.get("basis") if isinstance(a.get("basis"), dict) else {}
            if not basis.get("evidence") and closure_path is not None:
                basis["evidence"] = [{"path": str(closure_path),
                                      "sha256": closure_sha}]
            a["basis"] = basis
        elif op == "revise":
            basis = a.get("basis") if isinstance(a.get("basis"), dict) else {}
            refs = a.get("finding_refs")
            if isinstance(refs, list) and refs and not basis.get("finding_refs"):
                basis["finding_refs"] = refs
            if not basis.get("evidence") and closure_path is not None:
                basis["evidence"] = [{"path": str(closure_path),
                                      "sha256": closure_sha}]
            a["basis"] = basis
        final_actions.append(a)

    explicit_promotions: list[dict] = []
    for p in draft_promotions:
        target = p.get("target") if isinstance(p, dict) else None
        problems = check_promotion(p, findings, reg)
        if problems:
            for reason in problems:
                draft_issues.append(f"promotion dropped for {target}: {reason}")
            continue
        basis = dict(p.get("basis") or {})
        attribution = p.get("attribution")
        if attribution is None:
            attribution = basis.get("attribution")
        basis["attribution"] = attribution
        if not basis.get("evidence"):
            if closure_path is not None:
                basis["evidence"] = [{"path": str(closure_path),
                                      "sha256": closure_sha}]
        if basis.get("type") == "recurrence" and not basis.get("units"):
            basis["units"] = [uid]
        explicit_promotions.append({"target": target, "basis": basis,
                                    "judgment": "explicit"})

    base["new"] = new_out
    base["inventory"] = {
        "searched": {"method": "registry search by unit type and rule key",
                     "considered": sorted(set(related) | dup_targets)},
        "actions": final_actions}
    base["promotions"] = explicit_promotions
    base["promotion_materials"] = promotion_materials
    base["draft_status"] = "drafted"
    base["draft_issues"] = draft_issues
    return base


def make_command_drafter(command: str):
    """A drafter that pipes the prompt to a shell command's stdin."""
    def drafter(prompt, context):
        proc = subprocess.run(command, shell=True, input=prompt,
                              capture_output=True, text=True)
        if proc.returncode != 0:
            raise RuntimeError(f"drafter command failed: {proc.returncode}")
        return proc.stdout
    return drafter


def retire_unbacked_templates(root, dry_run=False) -> dict:
    """Registry hygiene: retire (or supersede) active entries that match
    a configured boilerplate signature and have no closure-grounded
    source.  A grounded entry with the same rule key takes over via
    supersede.  The retirement itself goes through the same acceptor as
    any proposal."""
    root = Path(root)
    evs = self_improvement.events(root)
    reg = self_improvement.fold(evs)
    active = {i: v for i, v in reg.items() if v.get("tier") in _ACTIVE_TIERS}
    targets = sorted(i for i, v in active.items() if is_unbacked_template(v))
    untouched = sorted(i for i, v in active.items() if i not in targets)

    if not targets:
        return {"targets": [], "retired": [], "superseded": [],
                "untouched": untouched, "report": None, "accepted": True,
                "reasons": []}

    grounded: dict = {}
    for i, v in active.items():
        if is_unbacked_template(v):
            continue
        has_closure = any(
            isinstance(s, dict) and s.get("type") == "closure"
            and s.get("finding_refs") for s in v.get("sources") or [])
        if has_closure:
            grounded.setdefault(rule_key(v.get("condition"), v.get("action")), i)

    dispositions = {}
    for t in targets:
        v = active[t]
        key = rule_key(v.get("condition"), v.get("action"))
        dispositions[t] = grounded.get(key)

    if dry_run:
        return {"targets": targets,
                "retired": [t for t, by in dispositions.items() if by is None],
                "superseded": [t for t, by in dispositions.items()
                               if by is not None],
                "untouched": untouched, "report": None, "accepted": True,
                "reasons": []}

    stamp = time.strftime("%Y%m%d-%H%M%S") + f"-{int(time.time() * 1000) % 1000:03d}"
    unit = f"template-prune-{stamp}"
    run_dir = root / "improvement-runs" / unit
    run_dir.mkdir(parents=True, exist_ok=True)
    report_path = run_dir / "report.json"
    report = {
        "unit": unit,
        "rule": "matches a configured boilerplate signature and has no "
                "closure source with finding_refs",
        "targets": [{
            "id": t, "tier": active[t].get("tier"),
            "disposition": "supersede" if dispositions[t] else "retire",
            "by": dispositions[t],
            "origin_unit": (sorted(_origin_units(active[t])) or [None])[0],
        } for t in targets],
        "untouched": untouched,
    }
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=1),
                           encoding="utf-8")
    report_sha = _sha_file(report_path)
    report_ref = {"path": str(report_path), "sha256": report_sha}
    rationale = ("matches a configured boilerplate signature and is not "
                 "grounded in any unit closure")

    actions: list[dict] = []
    for t in targets:
        by = dispositions[t]
        if by:
            actions.append({"op": "supersede", "target": t, "by": by,
                            "basis": {"type": "merge", "rationale": rationale,
                                      "evidence": [report_ref]}})
        else:
            actions.append({"op": "retire", "target": t,
                            "rationale": rationale,
                            "basis": {"type": "contradiction",
                                      "rationale": rationale,
                                      "evidence": [report_ref]}})

    prop = {
        "unit_id": unit,
        "unit_type": "_maintenance",
        "closure": None,
        "findings": [],
        "new": [],
        "inventory": {"searched": {"method": "boilerplate-signature scan",
                                   "considered": sorted(active)},
                      "actions": actions},
        "promotions": [],
        "rejected_refs": [],
    }
    meta = {"_run": str(run_dir)}
    reasons = self_improvement.validate(prop, "_maintenance", reg, meta, root, unit, {})
    retired = [t for t in targets if not dispositions[t]]
    superseded = [t for t in targets if dispositions[t]]
    result = {"targets": targets, "retired": retired,
              "superseded": superseded, "untouched": untouched,
              "report": str(report_path)}
    if reasons:
        result.update({"accepted": False, "reasons": reasons})
        return result
    self_improvement.apply(prop, unit, root)
    result.update({"accepted": True, "reasons": []})
    return result


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="command", required=True)
    p = sub.add_parser("prune-templates")
    p.add_argument("--root", required=True)
    p.add_argument("--dry-run", action="store_true")
    try:
        a = ap.parse_args(argv)
    except SystemExit as e:
        return int(e.code) if isinstance(e.code, int) else 2
    if a.command == "prune-templates":
        out = retire_unbacked_templates(Path(a.root), dry_run=a.dry_run)
        print(json.dumps(out, ensure_ascii=False))
        return 0 if out.get("accepted") else 1
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
