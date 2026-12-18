"""Run context and the command-line entry point.

A **run** is a directory that groups units: ``run.json`` at its root is the
central metadata (checkpoint DB location, artifact base, per-unit records),
and each unit gets its own subdirectory with its order file, artifacts,
transcripts and ``unit.json`` identity. :class:`RunContext` owns that
metadata with a lock, assigns unit threads, and merges the per-unit
invocation logs back into ``run.json`` so a run can be audited from one
file.

The CLI at the bottom is the smallest driver: create a run skeleton, run
one unit to completion (or to its approval/adjudication stop), and resume a
stopped unit with a reply. The ACP server in :mod:`agent_server` builds on
the same pieces for interactive hosts.
"""

from __future__ import annotations

import argparse
import copy
import importlib.metadata as md
import json
import os
import sys
import threading
import time
import uuid
from pathlib import Path

import flow
from config import get_config, snapshot_config, use_config
from graph import Orchestrator, build_graph, describe_outcome, initial_state, write_json

CANON = ["intake", "organize", "design", "implement", "review", "final_check",
         "close", "report"]
NODE_MAP = {"approval": "approval", "dispatch": "dispatch", "close": "close",
            "report": "report"}


def log(msg: str) -> None:
    sys.stderr.write(f"[runner {time.strftime('%H:%M:%S')}] {msg}\n")
    sys.stderr.flush()


def collect_versions() -> dict:
    """Versions of the runtime pieces, for the run metadata.

    Deliberately environment-neutral: interpreter and library versions only.
    Hosts that need tool versions can extend the returned dict before
    writing it into run.json.
    """
    v = {"python": sys.version.split()[0]}
    for pkg in ("langgraph", "langgraph-checkpoint-sqlite",
                "agent-client-protocol"):
        try:
            v[pkg.replace("-", "_")] = md.version(pkg)
        except md.PackageNotFoundError:
            v[pkg.replace("-", "_")] = "unknown"
    return v


def resolve_run_dir(data_dir: Path) -> Path | None:
    """The configured current run: ``ORCHESTRATOR_RUN`` env, else the first
    non-empty line of ``<data_dir>/current_run``."""
    env = os.environ.get("ORCHESTRATOR_RUN")
    if env:
        return Path(env).expanduser().resolve()
    f = Path(data_dir) / "current_run"
    if f.exists():
        for line in f.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line:
                return Path(line).expanduser().resolve()
    return None


class RunContext:
    """Owns one run directory's ``run.json`` metadata.

    ``self.lock`` guards only the read-modify-write of this run's
    ``run.json`` inside this process: it is held for the duration of one
    metadata update and never across a unit's execution, so parallel
    units are not serialised by it.  Likewise the graph lock in
    :func:`run_graph` is keyed by checkpoint thread — units on different
    threads run in parallel; only two invocations of the *same* thread
    serialise, because a checkpoint thread's state has a single owner at
    a time.  Nothing here takes a process-wide or production-state lock
    that would block unit processes against each other; external writes
    to production state are a separate concern, handled by the state
    owners themselves.

    ``self.config`` is this run's own deep copy of the configuration.
    Units never work on the process-wide config object: each unit takes
    a further deep copy (see :func:`start_unit` / :func:`run_graph`), so
    a change made inside one unit cannot leak into another unit or back
    into the shared base.
    """

    def __init__(self, run_dir: Path, config=None) -> None:
        self.run = Path(run_dir).resolve()
        self.path = self.run / "run.json"
        self.lock = threading.Lock()
        self.config = copy.deepcopy(config) if config is not None \
            else snapshot_config()

    def unit_config(self):
        """A fresh deep copy of this run's config, owned by one unit."""
        return copy.deepcopy(self.config)

    def load(self) -> dict:
        return json.loads(self.path.read_text(encoding="utf-8"))

    def _save(self, meta: dict) -> None:
        write_json(self.path, meta)

    def ensure_defaults(self) -> dict:
        """Fill the run metadata's fixed fields (idempotent)."""
        with self.lock:
            meta = self.load()
            changed = False
            if not meta.get("run_id"):
                meta["run_id"] = self.run.name
                changed = True
            if not meta.get("checkpoint_db"):
                meta["checkpoint_db"] = str((self.run / "checkpoints.sqlite").resolve())
                changed = True
            if not meta.get("artifact_base"):
                meta["artifact_base"] = str((self.run / "units").resolve())
                changed = True
            nm = meta.setdefault("node_map", {})
            for k, v in NODE_MAP.items():
                if nm.get(k) != v:
                    nm[k] = v
                    changed = True
            canon = meta.setdefault("canonical_nodes", {})
            for k in CANON:
                if canon.get(k) != k:
                    canon[k] = k
                    changed = True
            if not meta.get("versions"):
                meta["versions"] = collect_versions()
                changed = True
            meta.setdefault("units", {})
            (self.run / "units").mkdir(parents=True, exist_ok=True)
            if changed:
                self._save(meta)
            return meta

    def assign_unit(self, unit_id: str | None = None) -> tuple[str, str]:
        """Register a new unit and return ``(unit_id, thread)``.

        Unit ids are caller-chosen (or sequential ``unit-N``); the thread id
        is unique per assignment so checkpoint threads never collide.
        """
        with self.lock:
            meta = self.load()
            units = meta.setdefault("units", {})
            if unit_id is None:
                n = len(units) + 1
                while f"unit-{n}" in units:
                    n += 1
                unit_id = f"unit-{n}"
            thread = f"{unit_id}-{int(time.time())}-{uuid.uuid4().hex[:6]}"
            units.setdefault(unit_id, {}).update(
                {"thread": thread, "unit_id": unit_id})
            self._save(meta)
            return unit_id, thread

    def unit_dir(self, unit_id: str) -> Path:
        return self.run / "units" / unit_id

    def mark(self, unit_id: str, **fields) -> None:
        with self.lock:
            meta = self.load()
            meta.setdefault("units", {}).setdefault(unit_id, {}).update(fields)
            self._save(meta)

    def sync(self) -> None:
        """Merge durable per-unit invocation logs into run.json."""
        with self.lock:
            meta = self.load()
            invs = []
            for unit_id in meta.get("units", {}):
                p = self.unit_dir(unit_id) / "seat-calls.jsonl"
                if not p.exists():
                    continue
                for line in p.read_text(encoding="utf-8",
                                        errors="replace").splitlines():
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    rec = dict(rec)
                    rec["unit"] = unit_id
                    invs.append(rec)
            meta["invocations"] = invs
            self._save(meta)


def create_run_skeleton(run_dir: Path, unit_ids: tuple[str, ...] = ()) -> dict:
    """Create a run directory with a complete ``run.json`` (setup mechanism).

    This is the whole of what a separate setup step needs to do: write the
    skeleton with empty per-unit records, then fill the defaults. Returns
    the resulting metadata.
    """
    run = Path(run_dir).resolve()
    run.mkdir(parents=True, exist_ok=True)
    meta_path = run / "run.json"
    if not meta_path.exists():
        write_json(meta_path, {
            "run_id": run.name,
            "units": {uid: {} for uid in unit_ids},
            "outbox_dir": str(run / "outbox"),
        })
    ctx = RunContext(run)
    return ctx.ensure_defaults()


def write_unit_run_json(run: Path, thread: str, requires_approval: bool,
                        db: Path | None = None, extra: dict | None = None) -> None:
    """Refresh a unit directory's own run.json summary after a graph run."""
    run = Path(run)
    meta = {
        "run_id": thread, "unit_id": thread, "thread": thread,
        "checkpoint_db": str((db or (run / "checkpoints.sqlite")).resolve()),
        "node_map": {k: k for k in CANON},
        "artifact_base": str((run / "artifacts").resolve()),
        "requires_approval": requires_approval,
    }
    if extra:
        meta.update(extra)
    write_json(run / "run.json", meta)


# --------------------------------------------------------------------------
# driving one unit
# --------------------------------------------------------------------------

# Keyed by checkpoint thread: invocations of *different* units (different
# threads) never block each other; only the same thread serialises, since
# its checkpoint state has one owner at a time.
_GRAPH_LOCKS = flow.KeyedLocks()


def run_graph(unit_dir: Path, order_path: Path, order_text: str, thread: str,
              init: dict | None, resume_value=None, *,
              db_path: Path | None = None, acceptance_stage: bool = True,
              mock_handler=None, config=None) -> dict:
    """Invoke the graph once for a unit (fresh, continued, or resumed).

    ``init`` is the initial state for a fresh unit; ``resume_value`` resumes
    an interrupt; both ``None`` continues a checkpointed thread. Completed
    stages are not re-run — the checkpointer owns the state.

    The invocation runs under a per-unit deep copy of the configuration
    (``config`` if given, else a snapshot of the effective config),
    installed via :func:`config.use_config`: configuration changes made
    while this unit runs are visible only inside this unit.
    """
    from langgraph.checkpoint.sqlite import SqliteSaver
    from langgraph.types import Command
    unit_dir = Path(unit_dir)
    db = Path(db_path) if db_path else unit_dir / "checkpoints.sqlite"
    cleanup = resume_value is not None or init is None
    unit_cfg = copy.deepcopy(config) if config is not None \
        else snapshot_config()
    with use_config(unit_cfg):
        with _GRAPH_LOCKS.get(thread):
            with SqliteSaver.from_conn_string(str(db)) as saver:
                orch = Orchestrator(unit_dir, Path(order_path), order_text,
                                    cleanup_stale=cleanup,
                                    acceptance_stage=acceptance_stage,
                                    mock_handler=mock_handler)
                graph = build_graph(orch).compile(checkpointer=saver)
                cfg = {"configurable": {"thread_id": thread}}
                if resume_value is not None:
                    out = graph.invoke(Command(resume=resume_value), cfg)
                elif init is not None:
                    out = graph.invoke(init, cfg)
                else:
                    out = graph.invoke(None, cfg)
    write_unit_run_json(unit_dir, thread,
                        bool((init or {}).get("requires_approval")), db)
    return out


def start_unit(run: RunContext, order_text: str, unit_id: str | None = None,
               *, acceptance_stage: bool = True, mock_handler=None) -> dict:
    """Assign, skeleton, and run a fresh unit inside a run. Returns the
    outcome dict (see :func:`graph.describe_outcome`)."""
    unit_id, thread = run.assign_unit(unit_id)
    unit_dir = run.unit_dir(unit_id)
    unit_dir.mkdir(parents=True, exist_ok=True)
    order_path = unit_dir / "ORDER.md"
    order_path.write_text(order_text, encoding="utf-8")
    from graph import needs_approval
    # This unit's own deep-copied config: nothing it (or the code it
    # drives) changes here can leak into another unit or the run's base.
    unit_cfg = run.unit_config()
    req = needs_approval(order_text, unit_cfg)
    db = Path(run.load().get("checkpoint_db") or (run.run / "checkpoints.sqlite"))
    flow.write_unit_identity(unit_dir, flow.unit_identity(
        thread=thread, checkpoint_db=str(db), order=str(order_path),
        requires_approval=req, created_at=time.time()))
    init = initial_state(unit_dir, order_path, thread, req, unit_id=thread)
    out = run_graph(unit_dir, order_path, order_text, thread, init,
                    db_path=db, acceptance_stage=acceptance_stage,
                    mock_handler=mock_handler, config=unit_cfg)
    run.mark(unit_id, thread=thread)
    run.sync()
    return describe_outcome(out)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Run one orchestrator unit.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p_setup = sub.add_parser("setup", help="create a run skeleton")
    p_setup.add_argument("--run-dir", required=True)
    p_setup.add_argument("--units", default="",
                         help="comma-separated unit ids to pre-create")
    p_run = sub.add_parser("run", help="run one unit from an order file")
    p_run.add_argument("--run-dir", required=True)
    p_run.add_argument("--order", required=True)
    p_run.add_argument("--unit-id", default=None)
    p_run.add_argument("--acceptance-stage",
                       action=argparse.BooleanOptionalAction, default=True,
                       help="run the acceptance stage (default; use "
                            "--no-acceptance-stage for an explicit opt-out)")
    p_res = sub.add_parser("resume", help="resume a stopped unit with a reply")
    p_res.add_argument("--run-dir", required=True)
    p_res.add_argument("--unit-id", required=True)
    p_res.add_argument("--reply", required=True,
                       help="e.g. 'APPROVE APR-...' or a ruling dict as JSON")
    a = ap.parse_args(argv)

    if a.cmd == "setup":
        units = tuple(u.strip() for u in a.units.split(",") if u.strip())
        meta = create_run_skeleton(Path(a.run_dir), units)
        print(json.dumps({k: meta.get(k) for k in
                          ("run_id", "checkpoint_db", "artifact_base",
                           "node_map", "outbox_dir")},
                         ensure_ascii=False, indent=2))
        return 0

    run = RunContext(Path(a.run_dir))
    run.ensure_defaults()
    if a.cmd == "run":
        order_text = Path(a.order).read_text(encoding="utf-8")
        outcome = start_unit(run, order_text, a.unit_id,
                             acceptance_stage=a.acceptance_stage)
        print(json.dumps(outcome, ensure_ascii=False, indent=2, default=str))
        return 0
    # resume
    meta = run.load()
    entry = (meta.get("units") or {}).get(a.unit_id) or {}
    thread = entry.get("thread")
    if not thread:
        print(f"no thread recorded for unit {a.unit_id}", file=sys.stderr)
        return 2
    unit_dir = run.unit_dir(a.unit_id)
    order_path = unit_dir / "ORDER.md"
    order_text = order_path.read_text(encoding="utf-8")
    try:
        reply = json.loads(a.reply)
    except json.JSONDecodeError:
        reply = a.reply
    db = Path(meta.get("checkpoint_db") or (run.run / "checkpoints.sqlite"))
    out = run_graph(unit_dir, order_path, order_text, thread, None,
                    resume_value=reply, db_path=db)
    run.sync()
    print(json.dumps(describe_outcome(out), ensure_ascii=False, indent=2,
                     default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
