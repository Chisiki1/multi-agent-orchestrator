"""Regression tests for the v5 thin kernel.

Run from the repository root:
    python -m unittest discover -s tests -v
"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from orchestrator_v5 import budget, ledger  # noqa: E402
from orchestrator_v5.classification import classify_work_kind  # noqa: E402
from orchestrator_v5.contracts import (make_contract, validate_contract,  # noqa: E402
                                       verify_contract_hash)
from orchestrator_v5.evaluation import checkpoint_stats, run_default_suite  # noqa: E402
from orchestrator_v5.graph import _normalize_packages  # noqa: E402
from orchestrator_v5.host import HostGateway  # noqa: E402
from orchestrator_v5.knowledge import Playbook  # noqa: E402
from orchestrator_v5.models import SeatResult, normalize_usage  # noqa: E402
from orchestrator_v5.recovery import (Heartbeat, RetryPolicy, SeatTransientError,  # noqa: E402
                                      retry_call)
from orchestrator_v5.runtime import OrchestratorV5  # noqa: E402
from orchestrator_v5.seat_plan import load_seat_plan  # noqa: E402
from orchestrator_v5.seats import ScriptedSeat  # noqa: E402
from orchestrator_v5.watchdog import scan_units, stale_units  # noqa: E402
from orchestrator_v5.store import ArtifactStore  # noqa: E402


def _order(**over):
    order = {
        "request_text": "小さなバグを修正して",
        "goal": "fix the bug",
        "acceptance_criteria": ["the acceptance test passes"],
        "work_kind": "implementation",
        "size": "small",
        "allowed_paths": ["src/a.py"],
    }
    order.update(over)
    return order


def _pass() -> str:
    return json.dumps({"result": "pass", "findings": []})


def _fail(reason="spec_mismatch", subject="p1") -> str:
    return json.dumps({"result": "fail", "findings": [
        {"reason": reason, "subjects": [subject]}]})


def _plan(packages=None) -> str:
    if packages is None:
        packages = [{"id": "p1", "paths": ["src/a.py"], "instruction": "fix"}]
    return json.dumps({"summary": "design", "design": "design",
                       "packages": packages}, ensure_ascii=False)


class TestContractsAndGateway(unittest.TestCase):
    def test_need_input_when_required_fields_missing(self):
        result = HostGateway().submit({"request_text": "何かして"})
        self.assertFalse(result.ok)
        fields = {q["field"] for q in result.questions}
        self.assertIn("goal", fields)
        self.assertIn("acceptance_criteria", fields)

    def test_freeze_hash_detects_mutation(self):
        contract, digest = make_contract(
            request_text="バグを修正", goal="fix", acceptance_criteria=["test passes"])
        self.assertTrue(verify_contract_hash(contract, digest))
        mutated = dict(contract)
        mutated["goal"] = "something else"
        self.assertFalse(verify_contract_hash(mutated, digest))
        self.assertTrue(validate_contract(contract) == [])

    def test_work_kind_templates(self):
        self.assertEqual(classify_work_kind("市場について調査して"), "investigation")
        self.assertEqual(classify_work_kind("バグを修正して"), "implementation")
        self.assertEqual(classify_work_kind("コードをレビューして"), "review")
        self.assertEqual(classify_work_kind("本番へデプロイする"), "operation")
        self.assertEqual(classify_work_kind("レポートを書いて"), "document")

    def test_fixed_seat_plan_has_all_roles(self):
        plan = load_seat_plan()
        self.assertEqual(set(plan), {"planner", "implementer", "verifier",
                                     "researcher", "distiller"})


class TestStoreAndValidation(unittest.TestCase):
    def test_artifact_store_roundtrip_and_verify(self):
        with tempfile.TemporaryDirectory() as td:
            store = ArtifactStore(Path(td))
            ref = store.write_json("nested/a.json", {"x": 1})
            self.assertEqual(store.read_json(ref), {"x": 1})
            self.assertTrue(store.verify(ref))
            Path(ref["path"]).write_text("tampered", encoding="utf-8")
            self.assertFalse(store.verify(ref))
            with self.assertRaises(ValueError):
                store.write_text("../escape.txt", "bad")

    def test_contract_rejects_invalid_values(self):
        with self.assertRaises(ValueError):
            make_contract(request_text="x", goal="g", acceptance_criteria=[],
                          work_kind="implementation", size="small")
        with self.assertRaises(ValueError):
            make_contract(request_text="x", goal="g", acceptance_criteria=["a"],
                          work_kind="bogus", size="small")
        contract, digest = make_contract(request_text="x", goal="g",
                                         acceptance_criteria="a",
                                         work_kind="implementation", size="small")
        self.assertEqual(contract["acceptance_criteria"], ["a"])
        self.assertTrue(verify_contract_hash(contract, digest))

    def test_host_decision_is_strict(self):
        gw = HostGateway()
        self.assertIsNotNone(gw.parse_decision(
            {"id": "D1", "decision": "continue"}, "D1"))
        self.assertIsNone(gw.parse_decision(
            {"id": "D2", "decision": "continue"}, "D1"))
        self.assertIsNone(gw.parse_decision(
            {"id": "D1", "decision": "bogus"}, "D1"))
        self.assertIsNone(gw.parse_decision(
            {"id": "D1", "decision": "continue"}, "D1", allowed=("abort",)))

    def test_classification_size_hints(self):
        from orchestrator_v5.classification import classify_size
        self.assertEqual(classify_size("軽微なタイポを直す"), "small")
        self.assertEqual(classify_size("大規模なリファクタ"), "large")


class TestLedgerBudgetRecovery(unittest.TestCase):
    def test_issue_attempts_never_reset_by_partial_success(self):
        issues, fp, rec = ledger.record_failure({}, "spec_mismatch", ["p1"], 1)
        self.assertEqual(rec["attempts"], 1)
        self.assertEqual(ledger.escalation_target(1), "work")
        issues, fp2, rec = ledger.record_failure(issues, "spec_mismatch", ["p1"], 2)
        self.assertEqual(fp, fp2)
        self.assertEqual(rec["attempts"], 2)
        self.assertEqual(ledger.escalation_target(2), "plan")
        issues, _, rec = ledger.record_failure(issues, "spec_mismatch", ["p1"], 3)
        self.assertEqual(rec["attempts"], 3)
        issues, _, rec = ledger.record_failure(issues, "spec_mismatch", ["p1"], 4)
        self.assertEqual(rec["attempts"], 4)
        issues, _, rec = ledger.record_failure(issues, "spec_mismatch", ["p1"], 5)
        self.assertEqual(rec["attempts"], 5)
        self.assertEqual(ledger.escalation_target(5), "host_decision")
        self.assertEqual(ledger.summary(issues)["open"], 1)

    def test_budget_exceeded(self):
        over = budget.exceeded({"max_tokens": 100, "max_seat_calls": 2,
                                "max_artifact_bytes": 10, "max_wall_seconds": 5},
                               {"tokens": 101, "seat_calls": 1, "artifact_bytes": 0},
                               started_at=0, now=1)
        self.assertEqual(over, ["tokens"])
        over2 = budget.exceeded({"max_tokens": 100, "max_seat_calls": 2,
                                 "max_artifact_bytes": 10, "max_wall_seconds": 5},
                                {"tokens": 1, "seat_calls": 3, "artifact_bytes": 20},
                                started_at=0, now=10)
        self.assertEqual(set(over2), {"seat_calls", "artifact_bytes", "wall_seconds"})

    def test_ledger_resolution_and_knowledge_retire(self):
        issues, fp, rec = ledger.record_failure({}, "x", ["a"], 1)
        issues = ledger.resolve(issues, fp)
        self.assertEqual(ledger.summary(issues)["resolved"], 1)
        with tempfile.TemporaryDirectory() as td:
            pb = Playbook(Path(td) / "pb.json")
            e = pb.add_candidate(condition="c", action="a", reason="r",
                                 evidence_refs=["x"], work_kinds=["implementation"])
            self.assertTrue(pb.promote(e["id"]))
            self.assertEqual(len(pb.select("implementation")), 1)
            self.assertEqual(pb.select("review"), [])
            self.assertTrue(pb.retire(e["id"], "obsolete"))
            self.assertEqual(pb.select("implementation"), [])

    def test_retry_only_transient(self):
        calls = []

        def flaky():
            calls.append(1)
            if len(calls) < 2:
                raise SeatTransientError("temporary")
            return "ok"

        self.assertEqual(retry_call(flaky, RetryPolicy(max_attempts=3), sleep=lambda _: None), "ok")
        with self.assertRaises(ValueError):
            retry_call(lambda: (_ for _ in ()).throw(ValueError("bad")), sleep=lambda _: None)

    def test_heartbeat_stale(self):
        with tempfile.TemporaryDirectory() as td:
            hb = Heartbeat(td)
            hb.write("plan", now=100)
            self.assertFalse(hb.stale(stale_seconds=900, now=500))
            self.assertTrue(hb.stale(stale_seconds=900, now=1100))


class TestRuntime(unittest.TestCase):
    def _orch(self, responses, root=None):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        seats = ScriptedSeat(responses)
        orch = OrchestratorV5(Path(self.tmp.name) / "state", seats)
        return orch, seats

    def test_small_impl_pass_and_thin_state(self):
        orch, seats = self._orch({"implementer": ["impl"], "verifier": [_pass()]})
        out = orch.create_unit(_order(), unit_id="small-pass")
        self.assertEqual(out.status, "completed")
        self.assertEqual([c["role"] for c in seats.calls], ["implementer", "verifier"])
        state = out.state or {}
        self.assertEqual(state.get("round"), 1)
        self.assertNotIn("handoff", state)
        self.assertNotIn("handoffs", state)
        self.assertNotIn("plan_problems", state)
        # refs verify and the per-unit checkpoint is small
        for ref in state.get("artifacts", []):
            self.assertTrue(orch.root.joinpath("units", "small-pass", "artifacts").exists())
        stats = checkpoint_stats(orch.root / "units" / "small-pass" / "checkpoints.sqlite")
        self.assertTrue(stats["exists"])
        self.assertLess(stats["bytes"], 200_000)
        self.assertFalse((orch.root / "checkpoints.sqlite").exists())

    def test_investigation_template(self):
        orch, seats = self._orch({
            "planner": [json.dumps({"summary": "plan", "questions": [
                {"id": "q1", "text": "A?"}, {"id": "q2", "text": "B?"}]}), "final report"],
            "researcher": ["note A", "note B"],
            "verifier": [_pass()],
        })
        out = orch.create_unit(_order(request_text="市場について調査して",
                                       goal="市場を明らかにする",
                                       acceptance_criteria=["出典付きで答える"],
                                       work_kind="investigation", size="normal"),
                               unit_id="research-pass")
        self.assertEqual(out.status, "completed")
        roles = [c["role"] for c in seats.calls]
        self.assertEqual(roles[0], "planner")
        self.assertEqual(roles.count("researcher"), 2)
        self.assertEqual(roles[-1], "verifier")
        rels = {a.get("relative_path") for a in (out.state or {}).get("artifacts", [])}
        self.assertTrue(any(p and p.startswith("research/") for p in rels))
        self.assertTrue(any(p and p.startswith("reports/") for p in rels))

    def test_normal_impl_parallel_packages(self):
        orch, seats = self._orch({
            "planner": [_plan([
                {"id": "p1", "paths": ["src/a.py"], "instruction": "a"},
                {"id": "p2", "paths": ["src/b.py"], "instruction": "b"},
            ])],
            "implementer": ["impl a", "impl b"],
            "verifier": [_pass()],
        })
        out = orch.create_unit(_order(size="normal",
                                       allowed_paths=["src/a.py", "src/b.py"]),
                               unit_id="normal-pass")
        self.assertEqual(out.status, "completed")
        state = out.state or {}
        self.assertEqual(len(state.get("work_packages", [])), 2)
        self.assertEqual(len([r for r in state.get("package_results", [])
                              if r.get("round") == 1]), 2)
        self.assertEqual([c["role"] for c in seats.calls].count("implementer"), 2)

    def test_overlapping_packages_are_coalesced(self):
        contract = {"goal": "g", "allowed_paths": []}
        pkgs = _normalize_packages({"packages": [
            {"id": "p1", "paths": ["src/a.py"], "instruction": "a"},
            {"id": "p2", "paths": ["src/a.py"], "instruction": "b"},
        ]}, contract)
        self.assertEqual(len(pkgs), 1)
        self.assertEqual(pkgs[0]["paths"], ["src/a.py"])

    def test_no_progress_stops_and_interrupts(self):
        def script(role, prompt, meta):
            if role == "verifier":
                return _fail()
            if role == "planner":
                return _plan()
            if role == "implementer":
                return "impl"
            return ""

        orch, seats = self._orch(script)
        out = orch.create_unit(_order(), unit_id="no-progress")
        self.assertEqual(out.status, "interrupted")
        self.assertIsNotNone(out.interrupt)
        self.assertEqual(out.interrupt["kind"], "adjudication")
        self.assertEqual(out.interrupt["facts"]["attempts"], 3)
        state = out.state or {}
        self.assertEqual(state.get("round"), 4)
        self.assertEqual(ledger.summary(state.get("issues"))["open"], 1)

    def test_resume_continue_resets_attempt_and_completes(self):
        verifier_calls = {"n": 0}

        def script(role, prompt, meta):
            if role == "verifier":
                verifier_calls["n"] += 1
                return _pass() if verifier_calls["n"] >= 4 else _fail()
            if role == "planner":
                return _plan()
            if role == "implementer":
                return "impl"
            return ""

        orch, seats = self._orch(script)
        out = orch.create_unit(_order(), unit_id="resume-continue")
        self.assertEqual(out.status, "interrupted")
        did = out.interrupt["id"]
        out2 = orch.resume("resume-continue", {"id": did, "decision": "continue"})
        self.assertEqual(out2.status, "completed")
        state = out2.state or {}
        self.assertEqual(state.get("host_decisions", [])[0]["decision"], "continue")
        self.assertEqual(ledger.summary(state.get("issues"))["open"], 0)
        self.assertEqual(ledger.summary(state.get("issues"))["resolved"], 1)

    def test_invalid_host_decision_does_not_loop(self):
        def script(role, prompt, meta):
            if role == "verifier":
                return _fail()
            if role == "planner":
                return _plan()
            if role == "implementer":
                return "impl"
            return ""

        orch, seats = self._orch(script)
        out = orch.create_unit(_order(), unit_id="invalid-decision")
        self.assertEqual(out.status, "interrupted")
        out2 = orch.resume("invalid-decision", {"id": "wrong", "decision": "abort"})
        self.assertEqual(out2.status, "paused")
        self.assertEqual(out2.state.get("stop_reason"), "invalid_host_decision")
        self.assertTrue((orch.root / "units" / "invalid-decision" / "stop_report.json").exists())

    def test_budget_stop(self):
        orch, seats = self._orch({"implementer": [{"text": "impl", "usage": {"total": 1000}}]})
        out = orch.create_unit(_order(budget={"max_tokens": 100}), unit_id="budget-stop")
        self.assertEqual(out.status, "paused")
        self.assertEqual(out.state.get("stop_reason"), "budget_exceeded:tokens")
        self.assertTrue((orch.root / "units" / "budget-stop" / "stop_report.json").exists())
        self.assertEqual([c["role"] for c in seats.calls], ["implementer"])

    def test_playbook_injection_and_promotion(self):
        with tempfile.TemporaryDirectory() as td:
            pb = Playbook(Path(td) / "playbook.json")
            e = pb.add_candidate(condition="implementation の検証で spec_mismatch が再発したとき",
                                 action="check contract first", reason="r",
                                 evidence_refs=["e"], work_kinds=["implementation"])
            self.assertEqual(pb.active(), [])
            self.assertTrue(pb.promote(e["id"]))
            self.assertEqual(len(pb.active()), 1)
            orch = OrchestratorV5(Path(td) / "state",
                                  ScriptedSeat({"implementer": ["impl"], "verifier": [_pass()]}))
            orch.knowledge.playbook.entries = list(pb.entries)
            orch.knowledge.playbook.save()
            out = orch.create_unit(_order(), unit_id="with-lesson")
            self.assertEqual(out.status, "completed")
            self.assertIn(e["id"], out.state.get("injected_lesson_ids", []))

    def test_responsibility_and_artifact_refs(self):
        orch, seats = self._orch({"implementer": ["impl"], "verifier": [_pass()]})
        out = orch.create_unit(_order(), unit_id="resp")
        self.assertEqual(out.status, "completed")
        resp = json.loads((orch.root / "units" / "resp" / "responsibility.json").read_text(encoding="utf-8"))
        self.assertEqual(resp["path_owners"]["src/a.py"], "main")
        self.assertEqual(resp["packages"]["main"]["owner"], "implementer")
        store = ArtifactStore(orch.root / "units" / "resp" / "artifacts")
        for ref in (out.state or {}).get("artifacts", []):
            self.assertTrue(store.verify(ref), ref)

    def test_transient_seat_error_is_retried(self):
        state = {"n": 0}

        def script(role, prompt, meta):
            if role == "implementer":
                state["n"] += 1
                if state["n"] == 1:
                    raise SeatTransientError("temporary")
                return "impl"
            if role == "verifier":
                return _pass()
            return ""

        orch, seats = self._orch(script)
        out = orch.create_unit(_order(), unit_id="transient")
        self.assertEqual(out.status, "completed")
        self.assertEqual(state["n"], 2)

    def test_approval_gate_requires_typed_host_decision(self):
        orch, seats = self._orch({"implementer": ["impl"], "verifier": [_pass()]})
        out = orch.create_unit(_order(approvals_required=["external_send"]), unit_id="approval")
        self.assertEqual(out.status, "interrupted")
        self.assertEqual(out.interrupt["kind"], "approval")
        self.assertEqual(out.interrupt["options"], ["approve", "deny"])
        out2 = orch.resume("approval", {"id": out.interrupt["id"], "decision": "approve"})
        self.assertEqual(out2.status, "completed")
        self.assertEqual((out2.state or {}).get("host_decisions", [])[0]["decision"], "approve")

    def test_approval_deny_aborts_without_seat_call(self):
        orch, seats = self._orch({"implementer": ["impl"], "verifier": [_pass()]})
        out = orch.create_unit(_order(approvals_required=["external_send"]), unit_id="approval-deny")
        self.assertEqual(out.status, "interrupted")
        out2 = orch.resume("approval-deny", {"id": out.interrupt["id"], "decision": "deny"})
        self.assertEqual(out2.status, "aborted")
        self.assertEqual(seats.calls, [])

    def test_watchdog_finds_stale_units(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            udir = root / "units" / "stale-unit"
            udir.mkdir(parents=True)
            (udir / "status.json").write_text(json.dumps({"status": "running", "stage": "verify"}), encoding="utf-8")
            hb = Heartbeat(udir)
            hb.write("verify", now=100)
            found = scan_units(root, now=2000, stale_seconds=900)
            self.assertTrue(found[0]["stale"])
            self.assertEqual([u["unit_id"] for u in stale_units(root, now=2000, stale_seconds=900)],
                             ["stale-unit"])
            (udir / "status.json").write_text(json.dumps({"status": "done"}), encoding="utf-8")
            self.assertEqual(stale_units(root, now=2000, stale_seconds=900), [])

    def test_evaluation_suite(self):
        with tempfile.TemporaryDirectory() as td:
            report = run_default_suite(Path(td))
        self.assertTrue(report["ok"], report)
        self.assertEqual(report["summary"]["failed"], 0)


class UsageNormalizationTests(unittest.TestCase):
    """An ACP seat driver may write camelCase usage keys; the budget
    counter must never count the total twice."""

    DRIVER_SHAPE = {"inputTokens": 120, "outputTokens": 880,
                    "cachedReadTokens": 7000, "cachedWriteTokens": 1000,
                    "totalTokens": 9000}

    def test_total_tokens_prefers_camelcase_total(self):
        self.assertEqual(SeatResult(usage=dict(self.DRIVER_SHAPE)).total_tokens(), 9000)

    def test_total_tokens_reproduction_shape(self):
        usage = {"totalTokens": 1000, "inputTokens": 900, "outputTokens": 100}
        self.assertEqual(SeatResult(usage=usage).total_tokens(), 1000)

    def test_total_tokens_fallback_sum_excludes_totals(self):
        usage = {"total_tokens": 40, "input": 25, "output": 15}
        self.assertEqual(SeatResult(usage=usage).total_tokens(), 40)
        usage = {"inputTokens": 900, "outputTokens": 100}
        self.assertEqual(SeatResult(usage=usage).total_tokens(), 1000)

    def test_normalize_usage_maps_driver_keys(self):
        self.assertEqual(
            normalize_usage(self.DRIVER_SHAPE),
            {"input": 120, "output": 880, "cache_read": 7000,
             "cache_write": 1000, "total": 9000})
        self.assertEqual(normalize_usage(None), {})


if __name__ == "__main__":
    unittest.main()
