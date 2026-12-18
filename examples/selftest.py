#!/usr/bin/env python3
"""Self-test for the reference implementation's protocol machinery.

Covers, with mock seats only (no external service):

* the fixed reason vocabulary (unmapped classes raise),
* approval reply parsing (denial wins, ambiguity denies, id mismatch is
  never consent),
* triage fence parsing,
* handoff and objection validation (references must resolve and hash),
* change-plan structure validation (no changed-lines gate) and coverage,
* stage-ledger reuse verification,
* failure routing escalation,
* a full ``agent_server.turn`` cycle: new unit -> approval stop -> a
  wrong-id reply is refused -> the matching APPROVE resumes -> the unit
  completes.

For the graph-level end-to-end run see ``minimal_run.py``.

    python examples/selftest.py
"""

from __future__ import annotations

import hashlib
import json
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from config import OrchestratorConfig, set_config  # noqa: E402

FAILURES: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    print(f"{'PASS' if cond else 'FAIL'}: {name}" + (f" ({detail})" if detail and not cond else ""))
    if not cond:
        FAILURES.append(name)


def sha(p: Path) -> str:
    return hashlib.sha256(Path(p).read_bytes()).hexdigest()


def main() -> int:
    work = Path(tempfile.mkdtemp(prefix="orchestrator-selftest-"))
    cfg = OrchestratorConfig(base_dir=work / "data")
    cfg.fast_check_command = (sys.executable, "-m", "unittest", "{test_module}")
    set_config(cfg)

    import flow
    import graph
    import interrupts
    import seats

    # -- reason vocabulary ---------------------------------------------------
    check("classify_reason maps known class",
          graph.classify_reason("tests_failed") == "impl_bug")
    check("classify_reason declared category wins",
          graph.classify_reason("tests_failed", "spec_mismatch") == "spec_mismatch")
    try:
        graph.classify_reason("no_such_class")
        check("classify_reason unmapped raises", False)
    except ValueError:
        check("classify_reason unmapped raises", True)

    # -- approval parsing ------------------------------------------------------
    check("parse_decision approve", graph.parse_decision("yes, go ahead") == "approved")
    check("parse_decision denial wins",
          graph.parse_decision("yes but no, stop") == "denied")
    check("parse_decision ambiguity denies",
          graph.parse_decision("maybe later") == "denied")
    check("needs_approval free-text send wording alone",
          not graph.needs_approval("please send the summary", cfg))
    check("needs_approval declared external_send",
          graph.needs_approval(
              'do the work\n\n```approval_declaration\n'
              '{"operations": [{"kind": "external_send", '
              '"destination": "requester"}]}\n```\n', cfg))
    check("needs_approval declared internal only",
          not graph.needs_approval(
              'do the work\n\n```approval_declaration\n'
              '{"operations": [{"kind": "internal"}]}\n```\n', cfg))
    check("needs_approval plain order",
          not graph.needs_approval("write a module", cfg))
    check("config approval declaration defaults",
          cfg.approval_required_operations
          == ("external_send", "charge", "delete", "irreversible")
          and cfg.approval_operation_aliases == {}
          and cfg.approval_declaration_fence == "approval_declaration")
    aid = "APR-unit-1-1"
    check("parse_resume matching id",
          graph.parse_resume(f"APPROVE {aid}", aid, cfg) == "approved")
    check("parse_resume mismatched id is invalid",
          graph.parse_resume("APPROVE APR-other-9-9", aid, cfg) == "invalid")
    check("parse_resume dict mismatch is invalid",
          graph.parse_resume({"decision": "approve", "approval_id": "APR-x"},
                             aid, cfg) == "invalid")

    # -- triage ----------------------------------------------------------------
    triage, problems = graph.parse_triage(
        'plan\n```triage\n{"unit_type": "feature", "ambiguity": "high"}\n```\n')
    check("parse_triage valid fence",
          triage["unit_type"] == "feature" and triage["ambiguity"] == "high"
          and not problems)
    _t, problems = graph.parse_triage(
        '```triage\n{"unit_type": "feature", "bogus": 1}\n```')
    check("parse_triage rejects unknown keys", bool(problems))

    # -- handoff validation ------------------------------------------------------
    order = work / "ORDER.md"
    order.write_text("the order", encoding="utf-8")
    good = {
        "assumptions": [{"path": str(order), "sha256": sha(order)}],
        "rejected_alternatives": [{"name": "x"}],
        "sticking_points": {"none": True, "reason": "nothing"},
    }
    check("validate_handoff accepts valid", graph.validate_handoff(good, work) == [])
    bad = json.loads(json.dumps(good))
    bad["assumptions"][0]["sha256"] = "0" * 64
    check("validate_handoff catches sha mismatch",
          any("sha256 mismatch" in p for p in graph.validate_handoff(bad, work)))
    bad2 = json.loads(json.dumps(good))
    bad2["sticking_points"] = {"none": True, "reason": "  "}
    check("validate_handoff catches reason-less none",
          bool(graph.validate_handoff(bad2, work)))
    bad3 = json.loads(json.dumps(good))
    bad3["assumptions"] = []
    check("validate_handoff catches empty list",
          bool(graph.validate_handoff(bad3, work)))

    # -- objection validation ----------------------------------------------------
    obj = {"target": "tests", "claim": "the test contradicts the order",
           "requested_ruling": "send back to design",
           "evidence": [{"path": str(order), "sha256": sha(order)}]}
    check("validate_objection accepts valid",
          graph.validate_objection(obj, work) == [])
    obj_bad = json.loads(json.dumps(obj))
    obj_bad["evidence"][0]["sha256"] = "f" * 64
    check("validate_objection catches evidence mismatch",
          bool(graph.validate_objection(obj_bad, work)))

    # -- change plan / coverage ---------------------------------------------------
    check("change plan absent, small change",
          graph.check_change_plan(None, 10, threshold=100) == [])
    check("change plan absent, large change (no size gate)",
          graph.check_change_plan(None, 500, threshold=100) == [])
    plan = {"steps": [{"summary": "a", "paths": ["/x"]},
                      {"summary": "b", "paths": ["/y"]}]}
    check("change plan accepts two steps",
          graph.check_change_plan(plan, 500, threshold=100) == [])
    check("change plan rejects malformed plan",
          bool(graph.check_change_plan({"steps": []}, 500, threshold=100)))
    test_file = work / "test_unit.py"
    test_file.write_text(
        "import unittest\n\n\nclass T(unittest.TestCase):\n"
        "    def test_a(self):\n        pass\n"
        "    def test_b(self):\n        pass\n", encoding="utf-8")
    cov = graph.check_coverage(
        {"items": [{"spec": "s1", "tests": ["test_a"]}]}, test_file)
    check("coverage ok with unmapped noted",
          cov["status"] == "ok" and "test_b" in cov["unmapped_tests"])
    cov = graph.check_coverage(
        {"items": [{"spec": "s1", "tests": ["test_nope"]}]}, test_file)
    check("coverage catches unknown test", cov["status"] == "invalid")

    # -- stage ledger reuse ---------------------------------------------------------
    ledger = flow.StageLedger(work / "ledger.jsonl")
    artifact = work / "design.md"
    artifact.write_text("design v1", encoding="utf-8")
    ledger.record("key1", unit="u1", thread="t1", stage="design",
                  outputs=[{"path": str(artifact), "sha256": sha(artifact),
                            "role": "design"}])
    ledger.accept([{"path": str(artifact), "sha256": sha(artifact)}], unit="u1")
    accepted, rejected = flow.verify_reuse(
        [{"path": str(artifact), "sha256": sha(artifact), "role": "design"}],
        ledger)
    check("verify_reuse accepts recorded+accepted", len(accepted) == 1)
    old_sha = sha(artifact)
    artifact.write_text("design v2", encoding="utf-8")
    accepted, rejected = flow.verify_reuse(
        [{"path": str(artifact), "sha256": old_sha, "role": "design"}],
        ledger)
    check("verify_reuse rejects tampered file",
          not accepted and rejected and rejected[0]["reason"] == "sha256_mismatch")
    accepted, rejected = flow.verify_reuse(
        [{"path": str(artifact), "sha256": sha(artifact), "role": "design"}],
        ledger)
    check("verify_reuse rejects never-accepted content",
          not accepted and rejected and rejected[0]["reason"] == "not_accepted")

    # -- failure routing ---------------------------------------------------------
    routed = flow.route_failure("impl_bug", ["tests_failed"], history=[])
    check("route_failure first time goes to owner",
          routed["next"] == "implement" and not routed["escalated"])
    fp = flow.failure_fingerprint("impl_bug", ["tests_failed"])
    routed2 = flow.route_failure(
        "impl_bug", ["tests_failed"],
        history=[{"fingerprint": fp, "sent_to": "implement"}])
    check("route_failure same failure escalates one rung",
          routed2["next"] == "design" and routed2["escalated"])

    # -- mock seat round trip -------------------------------------------------------
    def handler(seat_name, cwd, prompt):
        return f"reply:{prompt}"

    res = seats.run_seat("designer", work, "hello", mock_handler=handler)
    check("mock seat round trip", res["ok"] and res["text"] == "reply:hello")

    # -- adjudication reply parsing ---------------------------------------------------
    payload = {"adjudication_id": "RUL-abc123"}
    parsed = interrupts.parse_adjudication_reply(
        "ADJUDICATE RUL-abc123 design", payload)
    check("adjudication token parses",
          parsed is not None and parsed["decision"] == "design")
    check("adjudication wrong id refused",
          interrupts.parse_adjudication_reply(
              "ADJUDICATE RUL-other design", payload) is None)
    check("adjudication free text without id not consumed",
          interrupts.parse_adjudication_reply(
              "Ruling: back to design", payload) is None)
    free = interrupts.parse_adjudication_reply(
        "Ruling: RUL-abc123 back to design", payload)
    check("adjudication free text naming the id parses",
          free is not None and free["decision"] == "design")

    # -- accounting / residual ownership (closure wiring) ----------------------
    import accounting
    import self_improvement
    summary = accounting.summarize_time_accounting([
        {"stage": "implement", "kind": "start", "t": 0.0},
        {"stage": "implement", "kind": "end", "t": 5.0},
        {"stage": "implement", "kind": "rejection", "reason": "impl_bug"},
        {"stage": "implement", "kind": "start", "t": 5.0},
        {"stage": "implement", "kind": "end", "t": 8.0},
    ])
    check("accounting summarises segments and rework",
          summary["total_seconds"] == 8.0
          and summary["rejections"]["total"] == 1
          and summary["rework"]["seconds"] == 3.0)
    audit = self_improvement.audit_residual_ownership(
        [{"owner": "implementer"}, {"reason": "no owner yet"}])
    check("residual ownership audit flags ownerless items",
          audit["unowned_count"] == 1 and not audit["ok"])

    # -- full turn cycle through the agent server --------------------------------------
    import agent_server
    import minimal_run as mr
    from runner import RunContext, create_run_skeleton

    run_dir = work / "run"
    create_run_skeleton(run_dir)
    agent_data = cfg.base_dir / "agent"
    agent_data.mkdir(parents=True, exist_ok=True)
    (agent_data / "current_run").write_text(str(run_dir) + "\n", encoding="utf-8")

    scripted = mr.ScriptedSeats()
    real_run_graph = agent_server.run_graph

    def patched(unit_dir, order_path, order_text, thread, init,
                resume_value=None, **kw):
        return real_run_graph(unit_dir, order_path, order_text, thread, init,
                              resume_value=resume_value,
                              mock_handler=scripted, **kw)

    agent_server.run_graph = patched
    try:
        out1 = agent_server.turn("sess-1", mr.ORDER)
        check("turn starts unit and stops at approval",
              out1.get("status") == "interrupted" and bool(out1.get("approval")),
              str(out1)[:200])
        pending_id = (out1.get("approval") or {}).get("approval_id")
        out2 = agent_server.turn("sess-1", "APPROVE APR-wrong-0-0")
        check("turn refuses a wrong approval id",
              out2.get("status") == "refused", str(out2)[:200])
        out3 = agent_server.turn("sess-1", f"APPROVE {pending_id}")
        check("turn resumes on the matching id and completes",
              out3.get("status") == "completed" and out3.get("result") == "pass",
              str(out3)[:200])
    finally:
        agent_server.run_graph = real_run_graph

    print()
    if FAILURES:
        print(f"SELFTEST FAILED: {len(FAILURES)} check(s): {FAILURES}")
        return 1
    print("SELFTEST OK: all checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
