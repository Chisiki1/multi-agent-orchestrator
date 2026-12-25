"""Command line entry point for v5."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .evaluation import run_default_suite
from .runtime import OrchestratorV5
from .seat_plan import load_seat_plan
from .seats import LegacySeatAdapter


def _legacy_seats(src_dir: Path, unit_dir: Path, seat_plan_path: str | None):
    plan = load_seat_plan(seat_plan_path)
    return LegacySeatAdapter(src_dir, plan, unit_dir)


def _lazy_legacy(root: Path, src_dir: Path, seat_plan_path: str | None):
    plan = load_seat_plan(seat_plan_path)

    class LazyLegacy:
        def __init__(self):
            self._impl = None

        def call(self, role, prompt, cwd, meta=None):
            if self._impl is None:
                uid = (meta or {}).get("unit_id") or "unit"
                self._impl = LegacySeatAdapter(src_dir, plan, root / "units" / uid)
            return self._impl.call(role, prompt, cwd, meta)

    return LazyLegacy()


def main(argv: list[str] | None = None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass
    ap = argparse.ArgumentParser(prog="orchestrator_v5")
    sub = ap.add_subparsers(dest="cmd", required=True)

    run = sub.add_parser("run", help="create and run one unit from an order JSON")
    run.add_argument("--order", required=True, help="order JSON file")
    run.add_argument("--root", required=True, help="state root (unit directories)")
    run.add_argument("--unit-id")
    run.add_argument("--workdir", help="working directory for seats")
    run.add_argument("--src-dir", help="directory containing the external ACP seat driver module")
    run.add_argument("--seat-plan")

    status = sub.add_parser("status")
    status.add_argument("--root", required=True)
    status.add_argument("--unit-id", required=True)

    resume = sub.add_parser("resume")
    resume.add_argument("--root", required=True)
    resume.add_argument("--unit-id", required=True)
    resume.add_argument("--decision", required=True, help="JSON host decision")
    resume.add_argument("--workdir", help="working directory for seats")
    resume.add_argument("--src-dir", help="directory containing the external ACP seat driver module")
    resume.add_argument("--seat-plan")

    ev = sub.add_parser("eval", help="run the offline evaluation suite")
    ev.add_argument("--root", help="output directory for eval runs")
    ev.add_argument("--out", help="write the JSON report here")

    a = ap.parse_args(argv)
    if a.cmd == "run":
        order = json.loads(Path(a.order).read_text(encoding="utf-8"))
        root = Path(a.root).resolve()
        unit_id = a.unit_id
        src_dir = Path(a.src_dir).resolve() if a.src_dir else Path(__file__).resolve().parents[1] / "src"
        orch = OrchestratorV5(root, _lazy_legacy(root, src_dir, a.seat_plan))
        out = orch.create_unit(order, unit_id=unit_id, workdir=a.workdir)
        print(json.dumps(out.as_dict() if out.status in ("need_input", "interrupted")
                         else orch.outcome_summary(out), ensure_ascii=False, indent=2))
        return 0 if out.status in ("completed", "interrupted") else 2
    if a.cmd == "status":
        orch = OrchestratorV5(Path(a.root).resolve(), seats=None)
        print(json.dumps(orch.status(a.unit_id), ensure_ascii=False, indent=2))
        return 0
    if a.cmd == "resume":
        root = Path(a.root).resolve()
        src_dir = Path(a.src_dir).resolve() if a.src_dir else Path(__file__).resolve().parents[1] / "src"
        orch = OrchestratorV5(root, _lazy_legacy(root, src_dir, a.seat_plan))
        decision = json.loads(a.decision)
        out = orch.resume(a.unit_id, decision, workdir=a.workdir)
        print(json.dumps(orch.outcome_summary(out), ensure_ascii=False, indent=2))
        return 0 if out.status in ("completed", "interrupted") else 2
    if a.cmd == "eval":
        root = Path(a.root).resolve() if a.root else Path.cwd() / "v5-eval-runs"
        report = run_default_suite(root)
        text = json.dumps(report, ensure_ascii=False, indent=2)
        if a.out:
            Path(a.out).write_text(text, encoding="utf-8")
        print(text)
        return 0 if report["ok"] else 1
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
