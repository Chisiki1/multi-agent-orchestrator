"""Evaluation harness for the v5 kernel.

The harness uses ScriptedSeat so it runs offline and deterministically.  It is
intended to be the gate for migration: every phase change must keep these
cases green and show the measured effect on rounds / seat calls / tokens /
checkpoint size.
"""
from __future__ import annotations

import json
import sqlite3
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from .runtime import OrchestratorV5
from .seats import ScriptedSeat


@dataclass
class EvalCase:
    name: str
    order: dict
    script: dict[str, list[Any]] | Callable[[str, str, dict], Any]
    expect_status: str
    max_rounds: int | None = None
    max_seat_calls: int | None = None
    note: str = ""
    checks: dict = field(default_factory=dict)


def checkpoint_stats(path: str | Path) -> dict:
    path = Path(path)
    if not path.is_file():
        return {"exists": False, "bytes": 0, "rows": 0}
    try:
        con = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
        try:
            rows = con.execute("select count(*) from checkpoints").fetchone()[0]
        finally:
            con.close()
    except sqlite3.Error:
        rows = 0
    return {"exists": True, "bytes": path.stat().st_size, "rows": rows}


def run_case(case: EvalCase, root: str | Path) -> dict:
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    seats = ScriptedSeat(case.script)
    orch = OrchestratorV5(root / "runs" / case.name, seats)
    t0 = time.perf_counter()
    out = orch.create_unit(case.order, unit_id=case.name)
    elapsed = time.perf_counter() - t0
    state = out.state or {}
    stats = checkpoint_stats(orch.root / "units" / case.name / "checkpoints.sqlite")
    seat_calls = len(seats.calls)
    tokens = int((state.get("budget_used") or {}).get("tokens", 0))
    ok = out.status == case.expect_status
    if case.max_rounds is not None and int(state.get("round", 1)) > case.max_rounds:
        ok = False
    if case.max_seat_calls is not None and seat_calls > case.max_seat_calls:
        ok = False
    return {
        "name": case.name,
        "ok": ok,
        "status": out.status,
        "expect_status": case.expect_status,
        "round": state.get("round", 1),
        "stage": state.get("stage"),
        "seat_calls": seat_calls,
        "tokens": tokens,
        "artifacts": len(state.get("artifacts") or []),
        "checkpoint": stats,
        "elapsed_seconds": round(elapsed, 4),
        "interrupt": out.interrupt,
        "note": case.note,
    }


def _plan_json() -> str:
    return json.dumps({
        "summary": "design",
        "design": "design text",
        "packages": [
            {"id": "p1", "paths": ["src/a.py"], "instruction": "implement a"},
            {"id": "p2", "paths": ["src/b.py"], "instruction": "implement b"},
        ],
    }, ensure_ascii=False)


def default_cases() -> list[EvalCase]:
    small_order = {
        "request_text": "小さなバグを修正して",
        "goal": "fix a small bug",
        "acceptance_criteria": ["the acceptance test passes"],
        "work_kind": "implementation",
        "size": "small",
        "allowed_paths": ["src/a.py"],
    }
    normal_order = {
        "request_text": "通常の機能を実装して",
        "goal": "implement the feature",
        "acceptance_criteria": ["acceptance test passes"],
        "work_kind": "implementation",
        "size": "normal",
        "allowed_paths": ["src/a.py", "src/b.py"],
    }
    research_order = {
        "request_text": "市場について調査して",
        "goal": "市場を明らかにする",
        "acceptance_criteria": ["出典付きで答える"],
        "work_kind": "investigation",
        "size": "normal",
    }
    fail = json.dumps({"result": "fail", "findings": [
        {"reason": "spec_mismatch", "subjects": ["p1"]}]})

    def no_progress(role: str, prompt: str, info: dict) -> Any:
        if role == "verifier":
            return fail
        if role == "planner":
            return json.dumps({
                "summary": "design", "design": "d",
                "packages": [{"id": "p1", "paths": ["src/a.py"], "instruction": "fix"}],
            })
        if role == "implementer":
            return "impl"
        return ""

    return [
        EvalCase(
            name="small_impl_pass",
            order=small_order,
            script={
                "implementer": ["impl"],
                "verifier": [json.dumps({"result": "pass", "findings": []})],
            },
            expect_status="completed",
            max_rounds=1,
            max_seat_calls=2,
            note="small task skips design and uses only implementer+verifier",
        ),
        EvalCase(
            name="normal_impl_pass",
            order=normal_order,
            script={
                "planner": [_plan_json()],
                "implementer": ["impl a", "impl b"],
                "verifier": [json.dumps({"result": "pass", "findings": []})],
            },
            expect_status="completed",
            max_rounds=1,
            max_seat_calls=4,
            note="normal task plans once, runs two independent packages in parallel",
        ),
        EvalCase(
            name="investigation_pass",
            order=research_order,
            script={
                "planner": [
                    json.dumps({"summary": "plan", "questions": [
                        {"id": "q1", "text": "A?"}, {"id": "q2", "text": "B?"}]}),
                    "final report",
                ],
                "researcher": ["note A", "note B"],
                "verifier": [json.dumps({"result": "pass", "findings": []})],
            },
            expect_status="completed",
            max_rounds=1,
            max_seat_calls=5,
            note="investigation uses research fan-out + synthesis + citation verification",
        ),
        EvalCase(
            name="no_progress_interrupt",
            order=small_order,
            script=no_progress,
            expect_status="interrupted",
            max_rounds=4,
            max_seat_calls=7,
            note="three non-progress rounds stop and raise a typed adjudication",
        ),
        EvalCase(
            name="budget_stop",
            order={**small_order, "budget": {"max_tokens": 100}},
            script={"implementer": [{"text": "impl", "usage": {"total": 1000}}]},
            expect_status="paused",
            max_rounds=1,
            max_seat_calls=1,
            note="token budget stops before verification",
        ),
    ]


def run_default_suite(root: str | Path) -> dict:
    results = [run_case(c, root) for c in default_cases()]
    return {
        "ok": all(r["ok"] for r in results),
        "cases": results,
        "summary": {
            "total": len(results),
            "passed": sum(1 for r in results if r["ok"]),
            "failed": sum(1 for r in results if not r["ok"]),
        },
    }
