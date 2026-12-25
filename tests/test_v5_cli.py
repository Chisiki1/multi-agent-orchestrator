"""Small CLI smoke tests for the offline-verifiable commands."""
from __future__ import annotations

import contextlib
import io
import json
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from orchestrator_v5 import cli  # noqa: E402
from orchestrator_v5.runtime import OrchestratorV5  # noqa: E402
from orchestrator_v5.seats import ScriptedSeat  # noqa: E402


class TestCli(unittest.TestCase):
    def test_eval_command_returns_zero(self):
        with tempfile.TemporaryDirectory() as td:
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = cli.main(["eval", "--root", td])
            self.assertEqual(rc, 0)
            report = json.loads(buf.getvalue())
            self.assertTrue(report["ok"])
            self.assertEqual(report["summary"]["failed"], 0)

    def test_status_command_reads_existing_unit(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "state"
            orch = OrchestratorV5(root, ScriptedSeat({
                "implementer": ["impl"],
                "verifier": [json.dumps({"result": "pass", "findings": []})],
            }))
            out = orch.create_unit({
                "request_text": "fix", "goal": "g", "acceptance_criteria": ["a"],
                "work_kind": "implementation", "size": "small",
                "allowed_paths": ["src/a.py"],
            }, unit_id="cli-unit")
            self.assertEqual(out.status, "completed")
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = cli.main(["status", "--root", str(root), "--unit-id", "cli-unit"])
            self.assertEqual(rc, 0)
            view = json.loads(buf.getvalue())
            self.assertEqual(view["unit_id"], "cli-unit")
            self.assertEqual(view["status"], "done")

    def test_run_command_through_legacy_seat_adapter_contract(self):
        # A fake old ``seat`` module proves the CLI -> LazyLegacy ->
        # LegacySeatAdapter -> SeatResult conversion without real ACP.
        fake = types.ModuleType("seat")

        def run_seat(seat, cwd, prompt, transcript, stderr, perm, *args, **kwargs):
            if "独立した検証者" in prompt:
                return {"text": json.dumps({"result": "pass", "findings": []}),
                        "exit_code": 0, "usage": {"total": 5}}
            return {"text": "impl", "exit_code": 0, "usage": {"total": 3}}

        fake.run_seat = run_seat
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "state"
            order_file = Path(td) / "order.json"
            order_file.write_text(json.dumps({
                "request_text": "fix", "goal": "g", "acceptance_criteria": ["a"],
                "work_kind": "implementation",
                "size": "small", "allowed_paths": ["src/a.py"],
            }), encoding="utf-8")
            buf = io.StringIO()
            with mock.patch.dict(sys.modules, {"seat": fake}), contextlib.redirect_stdout(buf):
                rc = cli.main(["run", "--order", str(order_file), "--root", str(root),
                               "--unit-id", "cli-run-unit"])
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(buf.getvalue())["status"], "completed")
            self.assertTrue((root / "units" / "cli-run-unit" / "checkpoints.sqlite").is_file())


if __name__ == "__main__":
    unittest.main()
