"""The v5 LangGraph kernel.

The graph only carries small refs/counters.  Seats are called through the
runtime's fixed SeatRuntime; all routing, budgets, stop conditions and
ownership stay in code.
"""
from __future__ import annotations

import hashlib
import json
import operator
import re
from typing import Annotated, Any, TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.types import Send, interrupt

from . import budget, ledger
from .contracts import verify_contract_hash
from .host import HostGateway
from .models import TaskSize, WorkKind, role_for_work_kind
from .recovery import write_stop_report
from .responsibility import build_responsibility


class V5State(TypedDict, total=False):
    unit_id: str
    thread_id: str
    request_text: str
    contract: dict
    contract_hash: str
    work_kind: str
    task_size: str
    stage: str
    round: int
    artifacts: list
    package_results: Annotated[list, operator.add]
    research_results: Annotated[list, operator.add]
    issues: dict
    budget_limits: dict
    budget_used: dict
    started_at: float
    status: str
    stop_reason: str
    verification: dict
    result: dict
    work_packages: list
    research_questions: list
    plan: dict
    plan_ref: dict
    report_ref: dict
    injected_lesson_ids: list
    force_plan: bool
    next_stage: str
    pending_decision: dict
    decision: dict
    host_decisions: list
    approvals_granted: bool
    no_progress_rounds: int
    open_issue_count: int


def extract_json(text: str) -> dict | None:
    """Find the first JSON object in a seat reply (tolerates code fences)."""
    if not isinstance(text, str):
        return None
    stripped = text.strip()
    try:
        obj = json.loads(stripped)
        return obj if isinstance(obj, dict) else None
    except ValueError:
        pass
    for m in re.finditer(r"```(?:json)?\s*(.*?)```", stripped, re.S | re.I):
        try:
            obj = json.loads(m.group(1).strip())
            if isinstance(obj, dict):
                return obj
        except ValueError:
            pass
    idx = stripped.find("{")
    while idx != -1:
        try:
            obj, _end = json.JSONDecoder().raw_decode(stripped[idx:])
            if isinstance(obj, dict):
                return obj
        except ValueError:
            pass
        idx = stripped.find("{", idx + 1)
    return None


def _short_issues(issues: dict | None) -> str:
    rows = ledger.open_issues(issues or {})
    if not rows:
        return ""
    out = ["## 未解決の issue"]
    for row in rows[:5]:
        subjects = ", ".join(str(x) for x in (row.get("subjects") or [])[:3])
        out.append(f"- {row.get('reason')} (attempts={row.get('attempts')}, {subjects})")
    return "\n".join(out) + "\n"


def _normalize_packages(obj: dict, contract: dict) -> list[dict]:
    raw = obj.get("packages") if isinstance(obj, dict) else None
    out: list[dict] = []
    if isinstance(raw, list):
        for i, item in enumerate(raw):
            if not isinstance(item, dict):
                continue
            pid = str(item.get("id") or f"p{i + 1}")
            paths = item.get("paths") or []
            if isinstance(paths, str):
                paths = [paths]
            paths = [str(p) for p in paths if isinstance(p, str) and p.strip()]
            out.append({
                "id": pid,
                "paths": paths,
                "instruction": str(item.get("instruction") or item.get("what") or contract.get("goal") or ""),
            })
    if not out:
        out = [{
            "id": "main",
            "paths": list(contract.get("allowed_paths") or []),
            "instruction": str(contract.get("goal") or ""),
        }]
    # Never allow overlapping write sets to run in parallel.  If a planner
    # returned overlap, coalesce the work into one safe package.
    seen: dict[str, str] = {}
    overlap = False
    for p in out:
        for path in p["paths"]:
            if path in seen and seen[path] != p["id"]:
                overlap = True
            seen[path] = p["id"]
    if overlap:
        all_paths: list[str] = []
        for p in out:
            for path in p["paths"]:
                if path not in all_paths:
                    all_paths.append(path)
        out = [{
            "id": "main",
            "paths": all_paths,
            "instruction": "\n".join(p["instruction"] for p in out),
        }]
    return out


def _normalize_questions(obj: dict, contract: dict) -> list[dict]:
    raw = obj.get("questions") if isinstance(obj, dict) else None
    out = []
    if isinstance(raw, list):
        for i, item in enumerate(raw):
            if isinstance(item, str):
                out.append({"id": f"q{i + 1}", "text": item})
            elif isinstance(item, dict):
                out.append({"id": str(item.get("id") or f"q{i + 1}"),
                            "text": str(item.get("text") or item.get("question") or "")})
    out = [q for q in out if q["text"].strip()]
    if not out:
        out = [{"id": "q1", "text": str(contract.get("goal") or contract.get("request_text") or "調査")}]
    return out


def _stable_decision_id(unit_id: str, round_no: int, fingerprint: str) -> str:
    raw = f"{unit_id}:{round_no}:{fingerprint}".encode("utf-8")
    return "DEC-" + hashlib.sha256(raw).hexdigest()[:12]


def build_v5_graph(rt):
    """Build the uncompiled v5 graph around runtime ``rt``."""
    g = StateGraph(V5State)

    def emit(state: dict, event: str, **fields: Any) -> None:
        try:
            rt.events.append(event, unit_id=state.get("unit_id"),
                             stage=state.get("stage"), round=state.get("round"), **fields)
        except Exception:
            pass
        try:
            rt.heartbeat.write(str(state.get("stage") or "unit"),
                               extra={"round": state.get("round")},
                               now=rt.clock())
        except Exception:
            pass

    def usage_after(state: dict, res) -> dict:
        tokens = res.total_tokens() if hasattr(res, "total_tokens") else 0
        return budget.add_usage(state.get("budget_used"), tokens=tokens, seat_calls=1)

    def intake(state: V5State) -> dict:
        if not verify_contract_hash(state.get("contract") or {},
                                    state.get("contract_hash") or ""):
            emit(state, "contract_hash_mismatch")
            return {"stage": "intake", "status": "paused",
                    "stop_reason": "contract_hash_mismatch"}
        emit(state, "intake", contract_hash=state.get("contract_hash"))
        return {"stage": "intake"}

    def plan(state: V5State) -> dict:
        w = str(state.get("work_kind") or WorkKind.IMPLEMENTATION.value)
        rnd = int(state.get("round", 1))
        contract = state.get("contract") or {}
        size = str(state.get("task_size") or TaskSize.NORMAL.value)
        entries, lesson_block = rt.knowledge.inject_for(w, limit=3)
        lesson_ids = [e["id"] for e in entries]
        base = {
            "stage": "plan",
            "injected_lesson_ids": lesson_ids,
        }
        if w == WorkKind.INVESTIGATION.value:
            prompt = (
                "あなたは調査計画の担当です。凍結した契約の目的・範囲・受け入れ条件を変えず、"
                "独立したサブ質問に分けてください。出力は JSON のみ。\n"
                '形式: {"summary":"...", "questions":[{"id":"q1","text":"..."}]}\n\n'
                + lesson_block
                + "## 凍結した契約\n" + json.dumps(contract, ensure_ascii=False, indent=2)
                + "\n"
            )
            res = rt.call_seat("planner", prompt, rt.workdir,
                                {"unit_id": state.get("unit_id"), "stage": "plan", "round": rnd})
            usage = usage_after(state, res)
            if not res.ok:
                emit(state, "planner_failed", ok=False)
                return {**base, "status": "paused", "stop_reason": "planner_seat_failed",
                        "budget_used": usage}
            obj = extract_json(res.text) or {}
            questions = _normalize_questions(obj, contract)
            ref = rt.store.write_json(
                f"plans/plan_r{rnd}.json",
                {"summary": obj.get("summary", ""), "questions": questions},
                kind="plan",
                meta={"round": rnd, "work_kind": w},
            )
            (rt.unit_dir / "responsibility.json").write_text(
                json.dumps(build_responsibility(contract, questions=questions,
                                                work_kind=w), ensure_ascii=False, indent=2),
                encoding="utf-8")
            emit(state, "plan_written", ref=ref, questions=len(questions), tokens=res.total_tokens())
            return {**base, "plan": {"summary": obj.get("summary", ""), "questions": questions},
                    "plan_ref": ref, "research_questions": questions,
                    "budget_used": usage, "force_plan": False}
        # implementation / review / operation / document share the package path
        if size == TaskSize.SMALL.value and not state.get("force_plan"):
            packages = _normalize_packages({}, contract)
            (rt.unit_dir / "responsibility.json").write_text(
                json.dumps(build_responsibility(contract, packages=packages, work_kind=w),
                           ensure_ascii=False, indent=2), encoding="utf-8")
            emit(state, "small_plan", packages=len(packages))
            return {**base, "work_packages": packages,
                    "plan": {"summary": "small: direct package", "packages": packages},
                    "force_plan": False}
        prompt = (
            "あなたは設計・計画の担当です。凍結した契約の受け入れ条件を増やさず、"
            "互いに書き込み範囲が重ならない work package に分けてください。"
            "必要な設計本文は design に、実装指示は packages[].instruction に書いてください。"
            "出力は JSON のみ。\n"
            '形式: {"summary":"...", "design":"...", '
            '"packages":[{"id":"p1","paths":["..."],"instruction":"..."}]}\n\n'
            + lesson_block
            + "## 凍結した契約\n" + json.dumps(contract, ensure_ascii=False, indent=2)
            + "\n"
        )
        res = rt.call_seat("planner", prompt, rt.workdir,
                            {"unit_id": state.get("unit_id"), "stage": "plan", "round": rnd})
        usage = usage_after(state, res)
        if not res.ok:
            emit(state, "planner_failed", ok=False)
            return {**base, "status": "paused", "stop_reason": "planner_seat_failed",
                    "budget_used": usage}
        obj = extract_json(res.text) or {}
        packages = _normalize_packages(obj, contract)
        plan_obj = {"summary": obj.get("summary", ""), "packages": packages,
                    "design": str(obj.get("design") or "")}
        ref = rt.store.write_json(f"plans/plan_r{rnd}.json", plan_obj,
                                  kind="plan", meta={"round": rnd, "work_kind": w})
        if plan_obj["design"].strip():
            rt.store.write_text(f"designs/design_r{rnd}.md", plan_obj["design"],
                                kind="design", meta={"round": rnd})
        (rt.unit_dir / "responsibility.json").write_text(
            json.dumps(build_responsibility(contract, packages=packages, work_kind=w),
                       ensure_ascii=False, indent=2), encoding="utf-8")
        emit(state, "plan_written", ref=ref, packages=len(packages), tokens=res.total_tokens())
        return {**base, "plan": {"summary": plan_obj["summary"], "packages": packages},
                "plan_ref": ref, "work_packages": packages,
                "budget_used": usage, "force_plan": False}

    def dispatch(state: V5State) -> dict:
        return {"stage": "dispatch"}

    def work_package(payload: V5State) -> dict:
        # Send payload is deliberately minimal: no full graph state.
        unit_id = payload.get("unit_id")
        package = payload.get("package") or {}
        rnd = int(payload.get("round", 1))
        w = str(payload.get("work_kind") or WorkKind.IMPLEMENTATION.value)
        contract = payload.get("contract") or {}
        role = role_for_work_kind(w)
        prompt = (
            "あなたは作業担当です。次の package だけを実行し、凍結した契約の範囲外を変更しないでください。\n"
            f"package id: {package.get('id')}\n"
            f"書き込み可能範囲: {', '.join(package.get('paths') or []) or '(契約の allowed_paths に従う)'}\n"
            f"指示: {package.get('instruction')}\n\n"
            "## 凍結した契約\n" + json.dumps(contract, ensure_ascii=False, indent=2) + "\n\n"
            + str(payload.get("issue_context") or "")
        )
        res = rt.call_seat(role, prompt, rt.workdir,
                            {"unit_id": unit_id, "stage": "work_package", "round": rnd,
                             "package": package.get("id")})
        pid = str(package.get("id") or "main")
        ref = rt.store.write_text(
            f"work/r{rnd}/{pid}.md", res.text or "",
            kind="work", meta={"round": rnd, "package": pid, "ok": res.ok},
        )
        try:
            rt.events.append("work_package_done", unit_id=unit_id, stage="work_package",
                             round=rnd, package=pid, ok=res.ok,
                             tokens=res.total_tokens())
        except Exception:
            pass
        return {"package_results": [{
            "id": pid, "ok": res.ok, "ref": ref, "round": rnd,
            "tokens": res.total_tokens(), "usage": dict(res.usage or {}),
        }]}

    def research_question(payload: V5State) -> dict:
        unit_id = payload.get("unit_id")
        q = payload.get("question") or {}
        rnd = int(payload.get("round", 1))
        contract = payload.get("contract") or {}
        prompt = (
            "あなたは調査担当です。次のサブ質問だけを調べ、事実・出典・取得時刻・未確認を分けて書いてください。"
            "凍結した契約の範囲外の調査はしないでください。\n"
            f"question id: {q.get('id')}\n"
            f"question: {q.get('text')}\n\n"
            "## 凍結した契約\n" + json.dumps(contract, ensure_ascii=False, indent=2) + "\n"
        )
        res = rt.call_seat("researcher", prompt, rt.workdir,
                            {"unit_id": unit_id, "stage": "research_question",
                             "round": rnd, "question": q.get("id")})
        qid = str(q.get("id") or "q1")
        ref = rt.store.write_text(
            f"research/r{rnd}/{qid}.md", res.text or "",
            kind="research", meta={"round": rnd, "question": qid, "ok": res.ok},
        )
        try:
            rt.events.append("research_done", unit_id=unit_id, stage="research_question",
                             round=rnd, question=qid, ok=res.ok, tokens=res.total_tokens())
        except Exception:
            pass
        return {"research_results": [{
            "id": qid, "ok": res.ok, "ref": ref, "round": rnd,
            "tokens": res.total_tokens(), "usage": dict(res.usage or {}),
        }]}

    def package_join(state: V5State) -> dict:
        rnd = int(state.get("round", 1))
        results = [r for r in (state.get("package_results") or [])
                   if isinstance(r, dict) and r.get("round") == rnd]
        latest: dict[str, dict] = {}
        for r in results:
            latest[str(r.get("id"))] = r
        new_refs = [r.get("ref") for r in latest.values() if isinstance(r.get("ref"), dict)]
        usage = dict(state.get("budget_used") or {})
        for r in latest.values():
            usage = budget.add_usage(usage, tokens=int(r.get("tokens") or 0), seat_calls=1)
        arts = list(state.get("artifacts") or [])
        known = {a.get("path") for a in arts if isinstance(a, dict)}
        for a in new_refs:
            if a.get("path") not in known:
                arts.append(a)
        emit(state, "package_join", packages=len(latest), artifacts=len(arts))
        return {"stage": "package_join", "artifacts": arts,
                "budget_used": usage, "next_stage": "verify"}

    def synthesize(state: V5State) -> dict:
        rnd = int(state.get("round", 1))
        results = [r for r in (state.get("research_results") or [])
                   if isinstance(r, dict) and r.get("round") == rnd]
        refs = [r.get("ref") for r in results if isinstance(r.get("ref"), dict)]
        usage = dict(state.get("budget_used") or {})
        for r in results:
            usage = budget.add_usage(usage, tokens=int(r.get("tokens") or 0), seat_calls=1)
        notes = "\n".join(f"- {r['path']} sha256={r['sha256']}" for r in refs)
        prompt = (
            "あなたは調査リードです。次の調査ノートを統合し、契約の質問ごとに回答・出典・"
            "反証・未確認を分けたレポートを書いてください。\n\n"
            "## 凍結した契約\n" + json.dumps(state.get("contract") or {}, ensure_ascii=False, indent=2)
            + "\n\n## 調査ノート\n" + (notes or "(なし)") + "\n"
        )
        res = rt.call_seat("planner", prompt, rt.workdir,
                            {"unit_id": state.get("unit_id"), "stage": "synthesize", "round": rnd})
        usage = budget.add_usage(usage, tokens=res.total_tokens(), seat_calls=1)
        if not res.ok:
            emit(state, "synthesize_failed")
            return {"stage": "synthesize", "status": "paused",
                    "stop_reason": "synthesis_seat_failed", "budget_used": usage}
        ref = rt.store.write_text(f"reports/report_r{rnd}.md", res.text or "",
                                  kind="report", meta={"round": rnd})
        arts = list(state.get("artifacts") or [])
        known = {a.get("path") for a in arts if isinstance(a, dict)}
        for note_ref in refs:
            if note_ref.get("path") not in known:
                arts.append(note_ref)
        arts.append(ref)
        emit(state, "synthesized", ref=ref, tokens=res.total_tokens())
        return {"stage": "synthesize", "report_ref": ref, "artifacts": arts,
                "budget_used": usage}

    def verify(state: V5State) -> dict:
        rnd = int(state.get("round", 1))
        contract = state.get("contract") or {}
        arts = state.get("artifacts") or []
        art_lines = "\n".join(f"- {a.get('path')} sha256={a.get('sha256')}" for a in arts
                              if isinstance(a, dict))
        prompt = (
            "あなたは独立した検証者です。凍結した契約の受け入れ条件だけを根拠に判定してください。"
            "実装者・設計者の主張を読まず、成果物と契約を突き合わせてください。"
            "出力は JSON のみ。\n"
            '形式: {"result":"pass|fail","findings":[{"reason":"...", "subjects":["..."]}]}\n\n'
            "## 凍結した契約\n" + json.dumps(contract, ensure_ascii=False, indent=2) + "\n\n"
            "## 成果物\n" + (art_lines or "(なし)") + "\n"
        )
        res = rt.call_seat("verifier", prompt, rt.workdir,
                            {"unit_id": state.get("unit_id"), "stage": "verify", "round": rnd})
        usage = budget.add_usage(state.get("budget_used"), tokens=res.total_tokens(), seat_calls=1)
        obj = extract_json(res.text or "") if res.ok else None
        if not isinstance(obj, dict):
            obj = {"result": "fail", "findings": [{
                "reason": "verifier_seat_failed" if not res.ok else "unstructured_verification",
                "subjects": ["verifier"]}]}
        vref = rt.store.write_json(f"verifications/verify_r{rnd}.json", obj,
                                   kind="verification", meta={"round": rnd})
        arts2 = list(arts) + [vref]
        if obj.get("result") == "pass":
            issues = dict(state.get("issues") or {})
            for fp, rec in list(issues.items()):
                if isinstance(rec, dict) and rec.get("status") == "open":
                    rec = dict(rec)
                    rec["status"] = "resolved"
                    issues[fp] = rec
            emit(state, "verification_passed", round=rnd)
            return {"stage": "verify", "verification": {"result": "pass", "ref": vref},
                    "artifacts": arts2, "budget_used": usage, "issues": issues}
        findings = obj.get("findings") if isinstance(obj.get("findings"), list) else []
        if not findings:
            findings = [{"reason": "verification_failed", "subjects": ["verification"]}]
        issues = dict(state.get("issues") or {})
        primary = None
        for f in findings:
            if not isinstance(f, dict):
                f = {"reason": str(f), "subjects": ["verification"]}
            reason = str(f.get("reason") or "verification_failed")[:120]
            subjects = f.get("subjects") or f.get("subject") or []
            if isinstance(subjects, str):
                subjects = [subjects]
            issues, fp, rec = ledger.record_failure(issues, reason, list(subjects),
                                                    rnd, owner="implement")
            if primary is None or rec["attempts"] > primary["attempts"]:
                primary = rec
        primary = primary or {"fingerprint": "", "attempts": 1, "reason": "verification_failed"}
        limits = state.get("budget_limits") or {}
        max_attempts = int(limits.get("max_issue_attempts", 5))
        target = ledger.escalation_target(int(primary["attempts"]), max_attempts=max_attempts)
        open_count = ledger.unresolved_count(issues)
        prev_count = int(state.get("open_issue_count", 0) or 0)
        no_progress = int(state.get("no_progress_rounds", 0) or 0)
        no_progress = no_progress + 1 if open_count >= prev_count else 0
        if no_progress >= int(limits.get("no_progress_limit", 3)):
            target = "host_decision"
        if rnd >= int(limits.get("max_rounds", 8)):
            target = "host_decision"
        pending = None
        if target == "host_decision":
            did = _stable_decision_id(str(state.get("unit_id") or "unit"),
                                      rnd, str(primary.get("fingerprint") or ""))
            pending = {
                "kind": "adjudication",
                "id": did,
                "reason": f"同じ検証失敗が {primary.get('attempts')} 回続いたため停止します",
                "options": ["continue", "design", "organize", "abort"],
                "facts": {
                    "fingerprint": primary.get("fingerprint"),
                    "reason": primary.get("reason"),
                    "attempts": primary.get("attempts"),
                    "round": rnd,
                    "open_issues": open_count,
                },
            }
        emit(state, "verification_failed", round=rnd, target=target,
             attempts=primary.get("attempts"), open_issues=open_count)
        return {"stage": "verify", "verification": {"result": "fail", "ref": vref},
                "artifacts": arts2, "issues": issues, "round": rnd + 1,
                "next_stage": target, "budget_used": usage,
                "no_progress_rounds": no_progress, "open_issue_count": open_count,
                "pending_decision": pending,
                "force_plan": bool(target == "plan")}

    def approval_gate(state: V5State) -> dict:
        contract = state.get("contract") or {}
        required = list(contract.get("approvals_required") or [])
        if not required or state.get("approvals_granted"):
            return {"stage": "approval_gate", "approvals_granted": bool(state.get("approvals_granted"))}
        aid = "APV-" + hashlib.sha256(
            f"{state.get('unit_id')}:{state.get('contract_hash')}".encode("utf-8")
        ).hexdigest()[:12]
        payload = {
            "kind": "approval",
            "id": aid,
            "reason": "契約で承認が必要とされた操作を実行します",
            "options": ["approve", "deny"],
            "facts": {"approvals_required": required},
        }
        reply = interrupt(payload)
        decision = HostGateway.parse_decision(reply, aid, allowed=("approve", "deny"))
        if decision is None:
            emit(state, "invalid_host_decision")
            return {"stage": "approval_gate", "status": "paused",
                    "stop_reason": "invalid_host_decision", "pending_decision": payload}
        status = "running" if decision.decision == "approve" else "aborted"
        emit(state, "approval_decision", decision=decision.decision, id=decision.id)
        return {"stage": "approval_gate", "decision": decision.as_dict(),
                "approvals_granted": decision.decision == "approve",
                "status": status,
                "host_decisions": list(state.get("host_decisions") or []) + [decision.as_dict()]}

    def host_decision(state: V5State) -> dict:
        pending = state.get("pending_decision") or {}
        if not pending:
            return {"stage": "host_decision", "status": "paused",
                    "stop_reason": "no_pending_decision"}
        reply = interrupt(pending)
        decision = HostGateway.parse_decision(
            reply, str(pending.get("id")), allowed=tuple(pending.get("options") or ()))
        if decision is None:
            emit(state, "invalid_host_decision")
            return {"stage": "host_decision", "status": "paused",
                    "stop_reason": "invalid_host_decision",
                    "pending_decision": pending}
        issues = dict(state.get("issues") or {})
        facts = pending.get("facts") or {}
        fp = facts.get("fingerprint")
        if decision.decision in ("continue", "design", "organize") and fp in issues:
            rec = dict(issues[fp])
            rec["attempts"] = 1
            issues[fp] = rec
        status = "aborted" if decision.decision in ("abort", "deny") else "running"
        emit(state, "host_decision", decision=decision.decision, id=decision.id)
        return {"stage": "host_decision", "decision": decision.as_dict(),
                "pending_decision": None, "issues": issues,
                "status": status,
                "force_plan": decision.decision in ("design", "organize"),
                "host_decisions": list(state.get("host_decisions") or []) + [decision.as_dict()]}

    def close(state: V5State) -> dict:
        status = state.get("status")
        if status not in ("aborted", "paused"):
            status = "done"
        result = {
            "unit_id": state.get("unit_id"),
            "status": status,
            "work_kind": state.get("work_kind"),
            "size": state.get("task_size"),
            "round": state.get("round", 1),
            "verification": state.get("verification"),
            "issues": ledger.summary(state.get("issues") or {}),
        }
        ref = rt.store.write_json("result.json", result, kind="result")
        arts = list(state.get("artifacts") or []) + [ref]
        try:
            rt.knowledge.close_unit({**state, "status": status}, arts)
        except Exception:
            pass
        emit(state, "closed", status=status)
        return {"stage": "close", "status": status, "result": result,
                "artifacts": arts}

    def stop(state: V5State) -> dict:
        reason = state.get("stop_reason") or "budget_or_stop_condition"
        if not state.get("stop_reason"):
            over = rt.budget_exceeded(state)
            if over:
                reason = "budget_exceeded:" + ",".join(over)
        new = dict(state)
        new["status"] = "paused"
        new["stop_reason"] = reason
        try:
            write_stop_report(rt.unit_dir, new)
        except Exception:
            pass
        emit(state, "stopped", reason=reason)
        return {"stage": "stop", "status": "paused", "stop_reason": reason}

    def route_after_intake(state: V5State):
        return "stop" if state.get("status") == "paused" else "plan"

    def route_after_plan(state: V5State):
        if state.get("status") == "paused" or rt.budget_exceeded(state):
            return "stop"
        return "approval_gate"

    def route_after_approval(state: V5State):
        if state.get("status") == "paused":
            return "stop"
        if state.get("status") == "aborted":
            return "close"
        return "dispatch"

    def route_dispatch(state: V5State):
        if state.get("status") == "paused" or rt.budget_exceeded(state):
            return "stop"
        w = str(state.get("work_kind") or WorkKind.IMPLEMENTATION.value)
        contract = state.get("contract") or {}
        if w == WorkKind.INVESTIGATION.value:
            qs = list(state.get("research_questions") or [])
            if not qs:
                return "synthesize"
            return [Send("research_question", {
                "unit_id": state.get("unit_id"), "contract": contract,
                "contract_hash": state.get("contract_hash"),
                "question": q, "round": state.get("round", 1),
                "injected_lesson_ids": state.get("injected_lesson_ids") or [],
            }) for q in qs]
        packages = list(state.get("work_packages") or [])
        if not packages:
            return "stop"
        issue_context = _short_issues(state.get("issues") or {})
        return [Send("work_package", {
            "unit_id": state.get("unit_id"), "contract": contract,
            "contract_hash": state.get("contract_hash"),
            "work_kind": w, "task_size": state.get("task_size"),
            "package": p, "round": state.get("round", 1),
            "issue_context": issue_context,
            "injected_lesson_ids": state.get("injected_lesson_ids") or [],
        }) for p in packages]

    def route_after_join(state: V5State):
        if state.get("status") == "paused" or rt.budget_exceeded(state):
            return "stop"
        return "verify"

    def route_after_synthesize(state: V5State):
        if state.get("status") == "paused" or rt.budget_exceeded(state):
            return "stop"
        return "verify"

    def route_after_verify(state: V5State):
        if state.get("status") == "paused" or rt.budget_exceeded(state):
            return "stop"
        if (state.get("verification") or {}).get("result") == "pass":
            return "close"
        target = state.get("next_stage") or "plan"
        return {"work": "dispatch", "plan": "plan",
                "host_decision": "host_decision", "stop": "stop"}.get(target, "stop")

    def route_after_host_decision(state: V5State):
        if state.get("status") == "paused":
            return "stop"
        if state.get("status") == "aborted":
            return "close"
        dec = (state.get("decision") or {}).get("decision")
        if dec in ("continue", "approve"):
            return "dispatch"
        if dec in ("design", "organize"):
            return "plan"
        if dec in ("abort", "deny"):
            return "close"
        return "stop"

    g.add_node("intake", intake)
    g.add_node("plan", plan)
    g.add_node("approval_gate", approval_gate)
    g.add_node("dispatch", dispatch)
    g.add_node("work_package", work_package)
    g.add_node("package_join", package_join)
    g.add_node("research_question", research_question)
    g.add_node("synthesize", synthesize)
    g.add_node("verify", verify)
    g.add_node("host_decision", host_decision)
    g.add_node("close", close)
    g.add_node("stop", stop)

    g.add_edge(START, "intake")
    g.add_conditional_edges("intake", route_after_intake,
                            {"plan": "plan", "stop": "stop"})
    g.add_conditional_edges("plan", route_after_plan,
                            {"approval_gate": "approval_gate", "stop": "stop"})
    g.add_conditional_edges("approval_gate", route_after_approval,
                            {"dispatch": "dispatch", "close": "close", "stop": "stop"})
    g.add_conditional_edges("dispatch", route_dispatch,
                            {"work_package": "work_package",
                             "research_question": "research_question",
                             "synthesize": "synthesize", "stop": "stop"})
    g.add_edge("work_package", "package_join")
    g.add_edge("research_question", "synthesize")
    g.add_conditional_edges("package_join", route_after_join,
                            {"verify": "verify", "stop": "stop"})
    g.add_conditional_edges("synthesize", route_after_synthesize,
                            {"verify": "verify", "stop": "stop"})
    g.add_conditional_edges("verify", route_after_verify,
                            {"close": "close", "plan": "plan", "dispatch": "dispatch",
                             "host_decision": "host_decision", "stop": "stop"})
    g.add_conditional_edges("host_decision", route_after_host_decision,
                            {"plan": "plan", "dispatch": "dispatch",
                             "close": "close", "stop": "stop"})
    g.add_edge("close", END)
    g.add_edge("stop", END)
    return g
