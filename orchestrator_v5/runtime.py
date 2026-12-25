"""Runtime entry points for the v5 kernel.

The runtime owns one SQLite checkpointer per unit (not one shared file for
every unit) and exposes start / resume / status operations to the host gateway
or CLI.
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.types import Command

from . import budget
from .graph import build_v5_graph
from .host import HostGateway, IntakeResult
from .knowledge import KnowledgeManager
from .models import SeatResult
from .recovery import Heartbeat, RetryPolicy, retry_call
from .seat_plan import load_seat_plan
from .store import ArtifactStore


@dataclass
class RunOutcome:
    status: str
    unit_id: str | None = None
    state: dict | None = None
    interrupt: Any = None
    questions: list = field(default_factory=list)
    errors: list = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "status": self.status,
            "unit_id": self.unit_id,
            "state": self.state,
            "interrupt": self.interrupt,
            "questions": self.questions,
            "errors": self.errors,
        }


class UnitContext:
    """Per-unit collaborators used by graph node closures."""

    def __init__(self, owner: "OrchestratorV5", unit_id: str,
                 workdir: str | Path | None = None):
        self.owner = owner
        self.unit_id = unit_id
        self.unit_dir = owner.root / "units" / unit_id
        self.unit_dir.mkdir(parents=True, exist_ok=True)
        self.store = ArtifactStore(self.unit_dir / "artifacts")
        self.workdir = Path(workdir).resolve() if workdir else self.unit_dir / "workspace"
        self.workdir.mkdir(parents=True, exist_ok=True)
        self.seats = owner.seats
        self.knowledge = owner.knowledge
        self.events = owner.knowledge.events
        self.heartbeat = Heartbeat(self.unit_dir)
        self.clock = owner.clock

    def budget_exceeded(self, state: dict) -> list[str]:
        return budget.exceeded(state.get("budget_limits") or {},
                               state.get("budget_used") or {},
                               float(state.get("started_at") or self.clock()),
                               self.clock())

    def call_seat(self, role: str, prompt: str, cwd, meta: dict | None = None):
        """Call a fixed seat, retrying only classified-transient failures.

        A permanently failing seat becomes a normalized SeatResult(ok=False)
        rather than escaping the graph as an uncaught exception.  That lets
        the planner/verifier path stop or raise a typed decision instead of
        leaving a half-written checkpoint.
        """
        try:
            return retry_call(
                lambda: self.seats.call(role, prompt, cwd, meta),
                RetryPolicy(max_attempts=2, base_seconds=0.05, max_seconds=0.2),
            )
        except Exception as exc:  # noqa: BLE001 - seat failure is data, not a crash
            try:
                self.events.append("seat_error", unit_id=self.unit_id, role=role,
                                   error=f"{type(exc).__name__}: {exc}")
            except Exception:
                pass
            return SeatResult(text="", ok=False, meta={"error": f"{type(exc).__name__}: {exc}"},
                              exit_code=1)


class OrchestratorV5:
    def __init__(self, root: str | Path, seats, *,
                 seat_plan: dict | None = None,
                 clock=time.time):
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.seats = seats
        self.seat_plan = seat_plan or load_seat_plan()
        self.clock = clock
        self.knowledge = KnowledgeManager(self.root)
        self.gateway = HostGateway()

    # ---- helpers ---------------------------------------------------------
    def _db_path(self, unit_id: str) -> Path:
        return self.root / "units" / unit_id / "checkpoints.sqlite"

    def _write_status(self, ctx: UnitContext, state: dict) -> None:
        try:
            view = self.gateway.status_view(state)
            (ctx.unit_dir / "status.json").write_text(
                json.dumps(view, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass

    @staticmethod
    def _interrupt_value(result: dict):
        raw = result.get("__interrupt__") if isinstance(result, dict) else None
        if not raw:
            return None
        first = raw[0] if isinstance(raw, (list, tuple)) and raw else raw
        return getattr(first, "value", first)

    # ---- public API ------------------------------------------------------
    def create_unit(self, order: dict, *, unit_id: str | None = None,
                    workdir: str | Path | None = None) -> RunOutcome:
        intake: IntakeResult = self.gateway.submit(order, unit_id=unit_id)
        if not intake.ok:
            return RunOutcome(status="need_input", questions=intake.questions,
                              errors=intake.errors)
        assert intake.contract is not None and intake.contract_hash is not None
        contract = intake.contract
        uid = str(contract["unit_id"])
        ctx = UnitContext(self, uid, workdir=workdir)
        ctx.store.write_json("contract.json", contract, kind="contract")
        initial = {
            "unit_id": uid,
            "thread_id": uid,
            "request_text": contract.get("request_text", ""),
            "contract": contract,
            "contract_hash": intake.contract_hash,
            "work_kind": contract.get("work_kind"),
            "task_size": contract.get("size"),
            "stage": "intake",
            "round": 1,
            "artifacts": [],
            "package_results": [],
            "research_results": [],
            "issues": {},
            "budget_limits": contract.get("budget") or {},
            "budget_used": budget.zero_usage(),
            "started_at": self.clock(),
            "status": "running",
            "injected_lesson_ids": [],
            "force_plan": False,
            "approvals_granted": False,
            "no_progress_rounds": 0,
            "open_issue_count": 0,
        }
        (ctx.unit_dir / "unit.json").write_text(
            json.dumps({"unit_id": uid, "thread_id": uid,
                        "checkpoint_db": str(self._db_path(uid)),
                        "contract_hash": intake.contract_hash,
                        "created_at": self.clock()}, ensure_ascii=False, indent=2),
            encoding="utf-8")
        return self._invoke(ctx, initial, resume=None)

    def _invoke(self, ctx: UnitContext, initial: dict | None,
                resume: Any = None) -> RunOutcome:
        cfg = {"configurable": {"thread_id": ctx.unit_id}}
        with SqliteSaver.from_conn_string(str(self._db_path(ctx.unit_id))) as saver:
            g = build_v5_graph(ctx).compile(checkpointer=saver)
            if resume is not None:
                out = g.invoke(Command(resume=resume), cfg)
            elif initial is not None:
                out = g.invoke(initial, cfg)
            else:
                out = g.invoke(None, cfg)
        if not isinstance(out, dict):
            out = dict(out or {})
        interrupt = self._interrupt_value(out)
        if interrupt is not None:
            state = {k: v for k, v in out.items() if k != "__interrupt__"}
            self._write_status(ctx, state)
            try:
                (ctx.unit_dir / "pending-decision.json").write_text(
                    json.dumps(interrupt, ensure_ascii=False, indent=2), encoding="utf-8")
            except Exception:
                pass
            return RunOutcome(status="interrupted", unit_id=ctx.unit_id,
                              state=state, interrupt=interrupt)
        state = {k: v for k, v in out.items() if k != "__interrupt__"}
        self._write_status(ctx, state)
        final = state.get("status") or "done"
        status = "completed" if final == "done" else final
        return RunOutcome(status=status, unit_id=ctx.unit_id, state=state)

    def resume(self, unit_id: str, decision: dict, *,
               workdir: str | Path | None = None) -> RunOutcome:
        ctx = UnitContext(self, unit_id, workdir=workdir)
        return self._invoke(ctx, None, resume=decision)

    def resume_without_decision(self, unit_id: str, *,
                                workdir: str | Path | None = None) -> RunOutcome:
        """Resume a crashed graph from its checkpoint without an interrupt reply."""
        ctx = UnitContext(self, unit_id, workdir=workdir)
        return self._invoke(ctx, None, resume=None)

    def get_state(self, unit_id: str) -> dict:
        cfg = {"configurable": {"thread_id": unit_id}}
        with SqliteSaver.from_conn_string(str(self._db_path(unit_id))) as saver:
            ctx = UnitContext(self, unit_id)
            g = build_v5_graph(ctx).compile(checkpointer=saver)
            snapshot = g.get_state(cfg)
            values = dict(snapshot.values or {})
            values["__next__"] = list(snapshot.next or ())
            return values

    def status(self, unit_id: str) -> dict:
        state = self.get_state(unit_id)
        return self.gateway.status_view(state)

    @staticmethod
    def outcome_summary(outcome: RunOutcome) -> dict:
        if outcome.state:
            return {
                "status": outcome.status,
                "unit_id": outcome.unit_id,
                "round": outcome.state.get("round"),
                "stage": outcome.state.get("stage"),
                "verification": (outcome.state.get("verification") or {}).get("result"),
                "issues": outcome.state.get("issues") or {},
                "stop_reason": outcome.state.get("stop_reason"),
                "artifacts": len(outcome.state.get("artifacts") or []),
            }
        return outcome.as_dict()
