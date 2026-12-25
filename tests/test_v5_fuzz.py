"""Deterministic randomized regression for the v5 state machine.

This is not a substitute for real-model evaluation, but it proves that
arbitrary pass/fail/transient-seat sequences terminate in a legal state and do
not escape with uncaught exceptions or blow up the graph state.
"""
from __future__ import annotations

import json
import random
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from orchestrator_v5.recovery import SeatTransientError  # noqa: E402
from orchestrator_v5.runtime import OrchestratorV5  # noqa: E402
from orchestrator_v5.seats import ScriptedSeat  # noqa: E402
from orchestrator_v5.store import ArtifactStore  # noqa: E402


def _plan_text() -> str:
    return json.dumps({
        "summary": "design", "design": "design",
        "packages": [
            {"id": "p1", "paths": ["src/a.py"], "instruction": "a"},
            {"id": "p2", "paths": ["src/b.py"], "instruction": "b"},
        ],
    }, ensure_ascii=False)


def _script(seed: int, fail_prob: float, transient_prob: float):
    rng = random.Random(seed)
    state = {"verifier": 0, "transient_used": False}

    def script(role: str, prompt: str, info: dict):
        if role == "planner":
            if "調査リード" in prompt:
                return "final report"
            if "調査計画" in prompt or '"questions"' in prompt:
                return json.dumps({"summary": "plan", "questions": [
                    {"id": "q1", "text": "A?"}, {"id": "q2", "text": "B?"}]})
            return _plan_text()
        if role == "researcher":
            return "research note"
        if role == "implementer":
            return "impl"
        if role == "verifier":
            state["verifier"] += 1
            if not state["transient_used"] and rng.random() < transient_prob:
                state["transient_used"] = True
                raise SeatTransientError("simulated transient seat error")
            if rng.random() < fail_prob:
                reason = rng.choice(["spec_mismatch", "impl_bug", "tests_failed"])
                return json.dumps({"result": "fail", "findings": [
                    {"reason": reason, "subjects": [rng.choice(["p1", "p2", "main"])]}]})
            return json.dumps({"result": "pass", "findings": []})
        return ""

    return script


class TestRandomizedStateMachine(unittest.TestCase):
    def test_randomized_pass_fail_and_transient_sequences(self):
        for seed in range(40):
            with self.subTest(seed=seed):
                rng = random.Random(seed + 1000)
                kind = rng.choice(["implementation", "investigation"])
                size = rng.choice(["small", "normal"]) if kind == "implementation" else "normal"
                fail_prob = rng.choice([0.25, 0.5, 0.8])
                transient_prob = rng.choice([0.0, 0.25])
                with tempfile.TemporaryDirectory() as td:
                    root = Path(td)
                    seats = ScriptedSeat(_script(seed, fail_prob, transient_prob))
                    orch = OrchestratorV5(root / "state", seats)
                    order = {
                        "request_text": "調査して" if kind == "investigation" else "バグを修正して",
                        "goal": "goal",
                        "acceptance_criteria": ["acceptance"],
                        "work_kind": kind,
                        "size": size,
                        "allowed_paths": ["src/a.py", "src/b.py"],
                        "budget": {"max_rounds": 4, "no_progress_limit": 2},
                    }
                    out = orch.create_unit(order, unit_id=f"fuzz-{seed}")
                    self.assertIn(out.status, {"completed", "interrupted", "paused", "aborted"})
                    state = out.state or {}
                    # every terminal/interrupted state must be JSON-serializable
                    encoded = json.dumps(state, ensure_ascii=False, default=str).encode("utf-8")
                    self.assertLess(len(encoded), 200_000)
                    if out.status == "completed":
                        self.assertEqual((state.get("verification") or {}).get("result"), "pass")
                        self.assertEqual(sum(1 for i in (state.get("issues") or {}).values()
                                             if i.get("status") == "open"), 0)
                        store = ArtifactStore(orch.root / "units" / f"fuzz-{seed}" / "artifacts")
                        for ref in state.get("artifacts", []):
                            self.assertTrue(store.verify(ref), ref)
                    if out.status == "interrupted":
                        self.assertIsInstance(out.interrupt, dict)
                        self.assertIn("options", out.interrupt)
                    if out.status == "paused":
                        self.assertTrue((orch.root / "units" / f"fuzz-{seed}" / "stop_report.json").exists())

    def test_seat_exception_is_normalized_to_paused_not_uncaught(self):
        def always_raises(role, prompt, info):
            raise SeatTransientError("always down")

        with tempfile.TemporaryDirectory() as td:
            orch = OrchestratorV5(Path(td) / "state", ScriptedSeat(always_raises))
            out = orch.create_unit({
                "request_text": "fix", "goal": "g", "acceptance_criteria": ["a"],
                "work_kind": "implementation", "size": "small",
                "allowed_paths": ["src/a.py"],
            }, unit_id="always-down")
            self.assertEqual(out.status, "paused")
            self.assertEqual(out.state.get("stop_reason"), "planner_seat_failed")


if __name__ == "__main__":
    unittest.main()
