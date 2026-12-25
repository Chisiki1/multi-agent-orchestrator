"""Protocol-level checks for the v5 kernel's deterministic surface.

These checks exercise the parts that do not need a graph run: contract
freezing, the host gateway, host-decision strictness, the issue ledger,
budgets, the seat plan, the artifact store, usage normalization, and the
playbook.  Run from the repository root:

    python examples/selftest.py

Ends with ``SELFTEST OK: all checks passed`` on success.
"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from orchestrator_v5 import ledger  # noqa: E402
from orchestrator_v5.budget import exceeded  # noqa: E402
from orchestrator_v5.classification import classify_work_kind  # noqa: E402
from orchestrator_v5.contracts import make_contract, verify_contract_hash  # noqa: E402
from orchestrator_v5.host import HostGateway  # noqa: E402
from orchestrator_v5.knowledge import Playbook  # noqa: E402
from orchestrator_v5.models import SeatResult, normalize_usage  # noqa: E402
from orchestrator_v5.seat_plan import load_seat_plan  # noqa: E402
from orchestrator_v5.store import ArtifactStore  # noqa: E402

CHECKS = []


def check(name):
    def deco(fn):
        CHECKS.append((name, fn))
        return fn
    return deco


@check("contract is frozen and mutation breaks the hash")
def _():
    contract, digest = make_contract(
        request_text="fix the bug", goal="fix", acceptance_criteria=["tests pass"])
    assert verify_contract_hash(contract, digest)
    mutated = dict(contract)
    mutated["goal"] = "something else"
    assert not verify_contract_hash(mutated, digest)


@check("gateway asks for missing goal / acceptance criteria instead of starting")
def _():
    result = HostGateway().submit({"request_text": "do something"})
    assert not result.ok
    fields = {q["field"] for q in result.questions}
    assert "goal" in fields and "acceptance_criteria" in fields


@check("host decisions are consumed only on exact id and allowed value")
def _():
    gw = HostGateway()
    assert gw.parse_decision({"id": "D1", "decision": "continue"}, "D1") is not None
    assert gw.parse_decision({"id": "D2", "decision": "continue"}, "D1") is None
    assert gw.parse_decision({"id": "D1", "decision": "bogus"}, "D1") is None
    assert gw.parse_decision({"id": "D1", "decision": "continue"}, "D1",
                             allowed=("abort",)) is None
    assert gw.parse_decision("continue", "D1") is None


@check("issue attempts are never reset by a partial pass and escalate in order")
def _():
    issues = {}
    for rnd in (1, 2, 3, 4, 5):
        issues, _fp, rec = ledger.record_failure(issues, "spec_mismatch", ["p1"], rnd)
    assert rec["attempts"] == 5
    assert ledger.escalation_target(1) == "work"
    assert ledger.escalation_target(2) == "plan"
    assert ledger.escalation_target(5) == "host_decision"
    assert ledger.unresolved_count(issues) == 1


@check("budget excess is detected per dimension")
def _():
    over = exceeded({"max_tokens": 100, "max_seat_calls": 2,
                     "max_artifact_bytes": 10, "max_wall_seconds": 5},
                    {"tokens": 101, "seat_calls": 1, "artifact_bytes": 0},
                    started_at=0, now=1)
    assert over == ["tokens"]


@check("seat plan is fixed and covers every role")
def _():
    plan = load_seat_plan()
    assert set(plan) == {"planner", "implementer", "verifier", "researcher", "distiller"}


@check("classification selects templates deterministically (both languages)")
def _():
    assert classify_work_kind("市場について調査して") == "investigation"
    assert classify_work_kind("please investigate the market") == "investigation"
    assert classify_work_kind("バグを修正して") == "implementation"
    assert classify_work_kind("コードをレビューして") == "review"


@check("artifact store verifies hashes and refuses paths that escape the unit root")
def _():
    with tempfile.TemporaryDirectory() as td:
        store = ArtifactStore(Path(td))
        ref = store.write_json("nested/a.json", {"x": 1})
        assert store.read_json(ref) == {"x": 1}
        assert store.verify(ref)
        Path(ref["path"]).write_text("tampered", encoding="utf-8")
        assert not store.verify(ref)
        try:
            store.write_text("../escape.txt", "bad")
        except ValueError:
            pass
        else:
            raise AssertionError("escape was not refused")


@check("driver usage vocabularies are normalized and the total is counted once")
def _():
    raw = {"totalTokens": 1000, "inputTokens": 900, "outputTokens": 100}
    assert normalize_usage(raw) == {"total": 1000, "input": 900, "output": 100}
    assert SeatResult(usage=dict(raw)).total_tokens() == 1000
    assert SeatResult(usage={"total": 5}).total_tokens() == 5
    assert SeatResult(usage={"input": 3, "output": 2}).total_tokens() == 5


@check("playbook: candidates are inert until promoted, and retire removes them")
def _():
    with tempfile.TemporaryDirectory() as td:
        pb = Playbook(Path(td) / "playbook.json")
        entry = pb.add_candidate(condition="c", action="a", reason="r",
                                 evidence_refs=["e"], work_kinds=["implementation"])
        assert pb.active() == []
        assert pb.promote(entry["id"], evidence_ref="e2")
        assert len(pb.select("implementation")) == 1
        assert pb.select("review") == []
        assert pb.retire(entry["id"], "obsolete")
        assert pb.select("implementation") == []


def main() -> int:
    failed = 0
    for name, fn in CHECKS:
        try:
            fn()
        except Exception as exc:  # noqa: BLE001 - report and continue
            failed += 1
            print(f"FAIL: {name}: {type(exc).__name__}: {exc}")
        else:
            print(f"ok: {name}")
    if failed:
        print(f"SELFTEST FAILED: {failed} of {len(CHECKS)} checks failed")
        return 1
    print("SELFTEST OK: all checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
