"""A full unit cycle with scripted seats — no external service required.

Runs one small implementation unit whose contract lists an operation in
``approvals_required``.  The run stops once at the approval interrupt;
the script then answers with the typed decision ``approve`` (with the
pending item's exact identifier) and the unit completes.

    python examples/minimal_run.py [work-dir]

Artifacts are written under the work directory (a fresh temporary
directory by default).  Ends with ``OK: full cycle completed under ...``.
"""
from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from orchestrator_v5.runtime import OrchestratorV5  # noqa: E402
from orchestrator_v5.seats import ScriptedSeat  # noqa: E402
from orchestrator_v5.store import ArtifactStore  # noqa: E402


def main() -> int:
    if len(sys.argv) > 1:
        work = Path(sys.argv[1])
        work.mkdir(parents=True, exist_ok=True)
    else:
        work = Path(tempfile.mkdtemp(prefix="orchestrator-minimal-"))
    root = work / "state"

    seats = ScriptedSeat({
        "implementer": ["implemented the change"],
        "verifier": [json.dumps({"result": "pass", "findings": []})],
    })
    orch = OrchestratorV5(root, seats)

    order = {
        "request_text": "Fix the greeting message and announce the change",
        "goal": "fix the greeting and announce it",
        "acceptance_criteria": ["the greeting test passes"],
        "work_kind": "implementation",
        "size": "small",
        "allowed_paths": ["src/greeting.py"],
        "approvals_required": ["external_send"],
    }
    out = orch.create_unit(order, unit_id="minimal-unit")
    print(f"first run: status={out.status}")
    if out.status != "interrupted" or (out.interrupt or {}).get("kind") != "approval":
        print("FAIL: the run did not stop at the approval interrupt")
        return 1
    pending = out.interrupt
    print(f"stopped at approval interrupt: id={pending['id']} options={pending['options']}")

    out2 = orch.resume("minimal-unit", {"id": pending["id"], "decision": "approve"})
    print(f"after approval: status={out2.status}")
    if out2.status != "completed":
        print("FAIL: the unit did not complete after approval")
        return 1

    state = out2.state or {}
    store = ArtifactStore(root / "units" / "minimal-unit" / "artifacts")
    refs = state.get("artifacts") or []
    for ref in refs:
        assert store.verify(ref), ref
    print(f"artifacts: {len(refs)} written and hash-verified")
    print(f"OK: full cycle completed under {work}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
