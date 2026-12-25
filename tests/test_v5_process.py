"""Prove checkpoint persistence across real process boundaries."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HELPER = Path(__file__).resolve().parent / "_v5_process_helper.py"


class TestProcessBoundaryResume(unittest.TestCase):
    def test_interrupt_in_one_process_resume_in_another(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "state"
            env = os.environ.copy()
            env["PYTHONIOENCODING"] = "utf-8"
            # Helper inserts the repository root; keep caller PYTHONPATH (for deps).
            p1 = subprocess.run(
                [sys.executable, str(HELPER), "create", str(root)],
                capture_output=True, text=True, encoding="utf-8",
                env=env, timeout=120,
            )
            self.assertEqual(p1.returncode, 0, p1.stderr[-2000:])
            first = json.loads(p1.stdout.strip().splitlines()[-1])
            self.assertEqual(first["status"], "interrupted")
            self.assertEqual(first["interrupt"]["kind"], "approval")
            # The first process is gone.  The state must still be on disk.
            self.assertTrue((root / "units" / "proc-unit" / "checkpoints.sqlite").is_file())
            decision = {"id": first["interrupt"]["id"], "decision": "approve"}
            p2 = subprocess.run(
                [sys.executable, str(HELPER), "resume", str(root), json.dumps(decision)],
                capture_output=True, text=True, encoding="utf-8",
                env=env, timeout=120,
            )
            self.assertEqual(p2.returncode, 0, p2.stderr[-2000:])
            second = json.loads(p2.stdout.strip().splitlines()[-1])
            self.assertEqual(second["status"], "completed")
            self.assertEqual(second["state_status"], "done")


if __name__ == "__main__":
    unittest.main()
