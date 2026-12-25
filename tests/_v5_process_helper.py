"""Subprocess helper for the checkpoint-across-process test."""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from orchestrator_v5.runtime import OrchestratorV5  # noqa: E402
from orchestrator_v5.seats import ScriptedSeat  # noqa: E402


def script(role: str, prompt: str, info: dict):
    if role == "implementer":
        return "impl"
    if role == "verifier":
        return json.dumps({"result": "pass", "findings": []})
    if role == "planner":
        return json.dumps({"summary": "plan", "design": "d",
                           "packages": [{"id": "p1", "paths": ["src/a.py"],
                                         "instruction": "fix"}]})
    return ""


def main() -> int:
    mode = sys.argv[1]
    root = Path(sys.argv[2])
    if mode == "create":
        orch = OrchestratorV5(root, ScriptedSeat(script))
        out = orch.create_unit({
            "request_text": "承認付きで実装して",
            "goal": "implement with approval",
            "acceptance_criteria": ["test passes"],
            "work_kind": "implementation",
            "size": "small",
            "allowed_paths": ["src/a.py"],
            "approvals_required": ["external_send"],
        }, unit_id="proc-unit")
        print(json.dumps({"status": out.status, "interrupt": out.interrupt},
                         ensure_ascii=False))
        return 0
    if mode == "resume":
        decision = json.loads(sys.argv[3])
        orch = OrchestratorV5(root, ScriptedSeat(script))
        out = orch.resume("proc-unit", decision)
        print(json.dumps({"status": out.status,
                          "state_status": (out.state or {}).get("status"),
                          "artifacts": len((out.state or {}).get("artifacts") or [])},
                         ensure_ascii=False))
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
