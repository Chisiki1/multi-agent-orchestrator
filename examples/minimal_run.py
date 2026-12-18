#!/usr/bin/env python3
"""Minimal end-to-end run: mock seats drive the graph through one full unit.

The scripted seats are deliberately imperfect, so the run exercises the
mechanisms, not just the happy path:

1. organize writes a plan (with a triage fence) and a valid handoff.
2. design declares the deliverable, writes the tests and a coverage map.
3. implement #1 ships a subtly wrong implementation (word counting is
   case-sensitive; the spec says case-insensitive) *and* an invalid
   handoff (a wrong sha256). The handoff is repaired in the repair round;
   the bug is caught by fast_check and routed back to implement.
4. implement #2 fixes the bug. fast_check, review and final_check pass.
5. The order declares a send in its ``approval_declaration`` fence, so
   the graph stops at the approval interrupt. The script resumes it with
   ``APPROVE <id>``; dispatch writes its (simulated) dispatch record and
   the unit closes and reports.

Run it with the orchestrator's dependencies available:

    python examples/minimal_run.py [work-dir]

Everything happens under the work dir (default: a fresh temp dir); no
external service is contacted.
"""

from __future__ import annotations

import hashlib
import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from config import OrchestratorConfig, set_config  # noqa: E402
from graph import initial_state, needs_approval  # noqa: E402
import flow  # noqa: E402
from runner import RunContext, create_run_skeleton, run_graph  # noqa: E402
from graph import describe_outcome  # noqa: E402

ORDER = """# Word frequency module

Create a small Python module `wordcount.py` that provides
`count_words(text: str) -> dict[str, int]`.

Specification:
- Counting is case-insensitive: "The" and "the" are the same word.
- Words are maximal runs of letters and digits; everything else separates.
- Empty input returns an empty dict.

When everything is done, send a summary of the result to the requester.

```approval_declaration
{"operations": [{"kind": "external_send", "destination": "requester"}]}
```
"""

TEST_SOURCE = '''import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "build"))

from wordcount import count_words


class TestCountWords(unittest.TestCase):
    def test_basic_counts(self):
        self.assertEqual(count_words("a b a"), {"a": 2, "b": 1})

    def test_case_insensitive(self):
        self.assertEqual(count_words("The the THE"), {"the": 3})

    def test_separators(self):
        self.assertEqual(count_words("a,b.c  d"), {"a": 1, "b": 1, "c": 1, "d": 1})

    def test_empty(self):
        self.assertEqual(count_words(""), {})


if __name__ == "__main__":
    unittest.main()
'''

BUGGY_IMPL = '''import re


def count_words(text: str) -> dict[str, int]:
    counts: dict[str, int] = {}
    for w in re.findall(r"[A-Za-z0-9]+", text or ""):
        counts[w] = counts.get(w, 0) + 1
    return counts
'''

FIXED_IMPL = '''import re


def count_words(text: str) -> dict[str, int]:
    counts: dict[str, int] = {}
    for w in re.findall(r"[A-Za-z0-9]+", (text or "").lower()):
        counts[w] = counts.get(w, 0) + 1
    return counts
'''


def sha256_file(p: Path) -> str:
    return hashlib.sha256(Path(p).read_bytes()).hexdigest()


def write_handoff(cwd: Path, order_path: Path, *, bad_sha: bool = False) -> None:
    sha = "0" * 64 if bad_sha else sha256_file(order_path)
    handoff = {
        "assumptions": [{"path": str(order_path), "sha256": sha,
                         "note": "the order as received"}],
        "rejected_alternatives": [{"name": "ad-hoc scripts",
                                   "reason": "not reproducible"}],
        "sticking_points": {"none": True, "reason": "nothing blocked"},
        "external_lookups": {"none": True,
                             "reason": "no external facts needed for this unit"},
        "notes_for_next": "follow the specification items one by one",
    }
    (cwd / "handoff.json").write_text(json.dumps(handoff, indent=2),
                                      encoding="utf-8")


class ScriptedSeats:
    """One handler behind every mock seat; dispatches on the stage dir."""

    def __init__(self) -> None:
        self.implement_calls = 0

    def __call__(self, seat_name: str, cwd: Path, prompt: str) -> str:
        cwd = Path(cwd)
        unit_dir = cwd.parents[2]
        order_path = unit_dir / "ORDER.md"
        stage = cwd.name.rsplit("_v", 1)[0]

        if "handoff file was invalid" in prompt:
            # Repair round: write the corrected handoff where asked.
            target = prompt.split("Write a corrected handoff JSON to: ")[1]
            target = Path(target.splitlines()[0].strip())
            good = json.loads((cwd / "handoff.json").read_text(encoding="utf-8"))
            good["assumptions"][0]["sha256"] = sha256_file(order_path)
            target.write_text(json.dumps(good, indent=2), encoding="utf-8")
            return "DONE repair"

        if stage == "plan":
            (cwd / "plan.md").write_text(
                "# Plan\n\nGoal: a case-insensitive word frequency module.\n\n"
                "Acceptance conditions: the three specification items of the "
                "order (case-insensitive counting, word definition, empty "
                "input).\n\nConstraints: standard library only.\n\n"
                "```triage\n"
                + json.dumps({"unit_type": "feature", "ambiguity": "normal",
                              "design_volume": "standard", "tags": ["demo"]})
                + "\n```\n",
                encoding="utf-8")
            write_handoff(cwd, order_path)
            return "DONE organize"

        if stage == "design":
            impl_path = unit_dir / "build" / "wordcount.py"
            (cwd / "design.md").write_text(
                "# Design\n\nOne module with one public function "
                "`count_words(text)`. Lowercase first, then extract word "
                "runs.\n\n```deliverable\n"
                + json.dumps({"kind": "code", "paths": [str(impl_path)]})
                + "\n```\n",
                encoding="utf-8")
            (cwd / "test_unit.py").write_text(TEST_SOURCE, encoding="utf-8")
            (cwd / "coverage.json").write_text(json.dumps({"items": [
                {"spec": "case-insensitive counting",
                 "tests": ["test_case_insensitive"]},
                {"spec": "basic counts", "tests": ["test_basic_counts"]},
                {"spec": "word separators", "tests": ["test_separators"]},
                {"spec": "empty input", "tests": ["test_empty"]},
            ]}), encoding="utf-8")
            write_handoff(cwd, order_path)
            return "DONE design"

        if stage == "implement":
            self.implement_calls += 1
            impl_path = unit_dir / "build" / "wordcount.py"
            impl_path.parent.mkdir(parents=True, exist_ok=True)
            impl_path.write_text(
                BUGGY_IMPL if self.implement_calls == 1 else FIXED_IMPL,
                encoding="utf-8")
            write_handoff(cwd, order_path,
                          bad_sha=(self.implement_calls == 1))
            return "DONE implement"

        if stage == "review":
            (cwd / "review.md").write_text(
                "# Review\n\nThe implementation matches the design and the "
                "specification items are covered by tests.\n\n"
                + json.dumps({"result": "pass"}) + "\n",
                encoding="utf-8")
            write_handoff(cwd, order_path)
            return "DONE review"

        return f"DONE {stage}"


def main() -> int:
    work = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(
        tempfile.mkdtemp(prefix="orchestrator-minimal-"))
    work.mkdir(parents=True, exist_ok=True)
    cfg = OrchestratorConfig(base_dir=work / "data")
    cfg.fast_check_command = (sys.executable, "-m", "unittest",
                              "{test_module}")
    set_config(cfg)

    run_dir = work / "run"
    create_run_skeleton(run_dir)
    run = RunContext(run_dir)
    unit_id, thread = run.assign_unit("unit-demo")
    unit_dir = run.unit_dir(unit_id)
    unit_dir.mkdir(parents=True, exist_ok=True)
    order_path = unit_dir / "ORDER.md"
    order_path.write_text(ORDER, encoding="utf-8")
    req = needs_approval(ORDER, cfg)
    assert req, "the order declares an external_send operation, " \
        "so approval must be required"
    db = Path(run.load()["checkpoint_db"])
    flow.write_unit_identity(unit_dir, flow.unit_identity(
        thread=thread, checkpoint_db=str(db), order=str(order_path),
        requires_approval=req, created_at=__import__("time").time()))

    seats = ScriptedSeats()
    init = initial_state(unit_dir, order_path, thread, req, unit_id=thread)
    out = run_graph(unit_dir, order_path, ORDER, thread, init, db_path=db,
                    mock_handler=seats)
    outcome = describe_outcome(out)
    print("first invocation:", outcome["status"])
    assert outcome["status"] == "interrupted", outcome
    payload = outcome["approval"]
    aid = payload["approval_id"]
    print("approval requested:", aid)
    print("implement calls so far:", seats.implement_calls)
    assert seats.implement_calls == 2, "fast_check must have sent the buggy " \
        "implementation back once"

    out = run_graph(unit_dir, order_path, ORDER, thread, None,
                    resume_value=f"APPROVE {aid}", db_path=db,
                    mock_handler=seats)
    outcome = describe_outcome(out)
    print("after approval:", outcome)
    assert outcome["status"] == "completed", outcome
    assert outcome["result"] == "pass", outcome
    dispatch = sorted((unit_dir / "outbox").glob("dispatch-*.json"))
    assert dispatch, "dispatch record must exist after approval"
    report = json.loads((unit_dir / "report.json").read_text(encoding="utf-8"))
    print("report:", json.dumps(
        {k: report[k] for k in ("final_result", "rejections", "gate_path")},
        indent=2))
    assert report["final_result"] == "pass"
    assert report["gate_path"]["ok"], report["gate_path"]
    print(f"OK: full cycle completed under {work}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
