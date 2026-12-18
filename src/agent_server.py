"""The ACP agent server: sessions in front of the graph.

One ``session/prompt`` turn does exactly one of these things:

* **Resume a pending stop.** If the session (or, by explicit id handoff, any
  session) is waiting on an approval or adjudication, and the message
  carries that stop's id in the required form, the graph resumes with
  ``Command(resume=...)``. A reply-shaped message whose id matches nothing
  pending is *refused* — it never starts a new unit by accident.
* **Report a running or just-finished unit.** After a process restart, a
  turn first waits for this session's still-running unit (recovering it if
  its owner process died) or reports a background-finished unit the host
  has not seen yet, instead of starting duplicate work.
* **Continue a recovered unit.** If the message is only the host's
  post-restart boilerplate, the resume target is discovered from durable
  records (:mod:`liveness`) and either continued from its checkpoint or
  restarted as a new unit with the original order attached verbatim.
* **Start a new unit.** Otherwise the message is the order: a unit is
  assigned in the current run, its identity is written, and the graph runs.

The session -> thread map is persisted (``session-registry.json`` under the data
directory), so all of this survives a process restart. The graph runs
synchronously inside the turn; ACP hosts call ``turn`` from a worker
thread, and other sessions keep their own entries meanwhile.

The ACP surface itself is a thin adapter (:class:`OrchestratorAgent`) over
:func:`turn`.
"""

from __future__ import annotations

import json
import os
import threading
import time
import uuid
from pathlib import Path

import flow
import interrupts
import liveness
from config import get_config
from graph import describe_outcome, initial_state, needs_approval
from runner import RunContext, resolve_run_dir, run_graph

# Initial default: how long a turn waits for a unit that is still running
# before reporting the wait as timed out. A deployment tunes this to its
# stage timeouts.
WAIT_TIMEOUT = 1200.0


def log(msg: str) -> None:
    import sys
    sys.stderr.write(f"[agent {time.strftime('%H:%M:%S')}] {msg}\n")
    sys.stderr.flush()


# --------------------------------------------------------------------------
# session store
# --------------------------------------------------------------------------

def _data_dir() -> Path:
    cfg = get_config()
    return cfg.base_dir / "agent"


def sessions_path() -> Path:
    env = os.environ.get("ORCHESTRATOR_SESSIONS")
    return Path(env) if env else _data_dir() / "session-registry.json"


def recovery_log_path() -> Path:
    return _data_dir() / "recovery-log.jsonl"


def load_sessions() -> dict:
    p = sessions_path()
    if p.exists():
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("sessions"), dict):
                return data
        except Exception:  # noqa: BLE001
            pass
    return {"sessions": {}}


def save_sessions(data: dict) -> None:
    from graph import write_json
    write_json(sessions_path(), data)


def _run_for_entry(entry: dict | None) -> RunContext | None:
    if not entry:
        return None
    run_dir = entry.get("run_dir")
    if run_dir and (Path(run_dir) / "run.json").exists():
        return RunContext(Path(run_dir))
    return None


def _db_path(run: RunContext | None, unit_dir: Path | None = None) -> Path:
    if run is not None:
        try:
            db = run.load().get("checkpoint_db")
            if db:
                return Path(db)
        except Exception:  # noqa: BLE001
            pass
    if unit_dir is not None:
        return Path(unit_dir) / "checkpoints.sqlite"
    return _data_dir() / "checkpoints.sqlite"


def _checkpoint_pendings(sessions: dict) -> dict:
    """Checkpoint-entity pending records, keyed by session id.

    Each value is :func:`interrupts.checkpoint_pending`'s result for the
    session entry's unit (or None when its checkpoint holds no pending
    interrupt, or cannot be read).  Passing this map to the pending
    finders makes the checkpoint entity — not the session entry's
    display fields — decide what is pending and under which id.
    """
    out: dict = {}
    for sid, e in (sessions or {}).items():
        entity = None
        try:
            if isinstance(e, dict) and e.get("unit_dir") \
                    and e.get("thread_id"):
                db = _db_path(_run_for_entry(e), Path(e["unit_dir"]))
                entity = interrupts.checkpoint_pending(db, e["thread_id"])
        except Exception:  # noqa: BLE001 - unreadable checkpoint = no entity
            entity = None
        out[sid] = entity
    return out


# --------------------------------------------------------------------------
# outcome bookkeeping
# --------------------------------------------------------------------------

def _apply_outcome(entry: dict, outcome: dict) -> dict:
    """Fold a graph outcome into the session entry; return the turn result."""
    entry["running"] = False
    entry["updated"] = time.time()
    if outcome.get("status") == "interrupted":
        entry["pending"] = True
        entry["reported"] = True
        if outcome.get("adjudication"):
            payload = outcome["adjudication"]
            entry["pending_kind"] = "adjudication"
            entry["pending_adjudication_id"] = payload.get("adjudication_id")
            entry["adjudication_payload"] = payload
            entry["pending_approval_id"] = None
            entry["approval_payload"] = None
        else:
            payload = outcome.get("approval") or {}
            entry["pending_kind"] = "approval"
            entry["pending_approval_id"] = payload.get("approval_id")
            entry["approval_payload"] = payload
            entry["pending_adjudication_id"] = None
            entry["adjudication_payload"] = None
        return outcome
    entry["pending"] = False
    entry["pending_kind"] = None
    entry["last_result"] = outcome.get("result")
    entry["approval_decision"] = outcome.get("approval_decision")
    entry["reported"] = True
    return outcome


def _run_and_record(session_id: str, entry: dict, run: RunContext | None,
                    unit_dir: Path, order_path: Path, order_text: str,
                    thread: str, init: dict | None, resume_value=None) -> dict:
    entry["running"] = True
    entry["owner_pid"] = os.getpid()
    entry["thread_id"] = thread
    entry["unit_dir"] = str(unit_dir)
    s0 = load_sessions()
    s0["sessions"][session_id] = entry
    save_sessions(s0)
    db = _db_path(run, unit_dir)
    try:
        out = run_graph(unit_dir, order_path, order_text, thread, init,
                        resume_value=resume_value, db_path=db)
        outcome = describe_outcome(out)
    except Exception as e:  # noqa: BLE001
        outcome = {"status": "error", "error": f"{type(e).__name__}: {e}"}
        entry["last_error"] = outcome["error"]
    result = _apply_outcome(entry, outcome)
    s1 = load_sessions()
    s1["sessions"][session_id] = entry
    save_sessions(s1)
    if run is not None:
        try:
            run.sync()
        except Exception:  # noqa: BLE001
            pass
    return result


# --------------------------------------------------------------------------
# waiting for a running / unreported unit (post-restart turns)
# --------------------------------------------------------------------------

def _wait_running_or_unreported(session_id: str,
                                run: RunContext | None) -> dict | None:
    run_root = run.run if run else None
    liveness.recover_dead_running(load_sessions()["sessions"], run_root,
                                  save_sessions, recovery_log_path())
    sessions = load_sessions()["sessions"]
    entry = sessions.get(session_id)
    if entry and entry.get("running"):
        sid = session_id
        e = entry
        log(f"agent[{session_id}]: wait for running unit thread={e.get('thread_id')}")
        end = time.time() + WAIT_TIMEOUT
        while time.time() < end:
            cur = load_sessions()["sessions"].get(sid)
            if cur is None:
                return {"status": "error", "error": "running unit disappeared"}
            if not cur.get("running"):
                cur["reported"] = True
                all_s = load_sessions()
                all_s["sessions"][session_id] = cur
                save_sessions(all_s)
                return interrupts.outcome_from_entry(cur)
            owner = cur.get("owner_pid")
            if not (owner and liveness.pid_alive(owner)):
                if not (run_root is not None
                        and liveness._under(cur.get("unit_dir"), run_root)):
                    liveness.recover_dead_running(load_sessions()["sessions"],
                                                  run_root, save_sessions,
                                                  recovery_log_path())
                    cur = load_sessions()["sessions"].get(sid)
                    if cur is None:
                        return {"status": "error",
                                "error": "running unit disappeared"}
                    if not cur.get("running"):
                        cur["reported"] = True
                        all_s = load_sessions()
                        all_s["sessions"][session_id] = cur
                        save_sessions(all_s)
                        return interrupts.outcome_from_entry(cur)
            time.sleep(1.0)
        return {"status": "refused",
                "message": f"Timed out waiting for the running unit "
                           f"({int(WAIT_TIMEOUT)}s)."}
    # A unit finished in the background and its result has not been returned
    # to the host yet. Only this session's own entry qualifies — other
    # sessions' results are never hijacked into this turn.
    if entry and not entry.get("running") and not entry.get("recovered") \
            and entry.get("reported") is False \
            and entry.get("last_result") not in ("abandoned", "recovered") \
            and (entry.get("last_result") is not None or entry.get("pending")):
        entry["reported"] = True
        all_s = load_sessions()
        all_s["sessions"][session_id] = entry
        save_sessions(all_s)
        log(f"agent[{session_id}]: report unreported unit "
            f"unit={entry.get('unit_id')}")
        return interrupts.outcome_from_entry(entry)
    return None


# --------------------------------------------------------------------------
# the turn
# --------------------------------------------------------------------------

def turn(session_id: str, text: str, run: RunContext | None = None) -> dict:
    """One agent turn. See the module docstring for the decision order."""
    _data_dir().mkdir(parents=True, exist_ok=True)
    sessions = load_sessions()
    entry = sessions["sessions"].get(session_id) or {}
    if run is None:
        run = _run_for_entry(entry)
    if run is None:
        run_dir = resolve_run_dir(_data_dir())
        if run_dir is not None and (run_dir / "run.json").exists():
            run = RunContext(run_dir)
    user_text = interrupts.actual_user_message(
        interrupts.extract_user_text(text))
    tokens = interrupts.reply_tokens(user_text)

    # Recover a pending entry whose payload was never persisted:
    # read the interrupt back out of the checkpoint DB.
    entry_kind = interrupts.pending_kind(entry) if entry else None
    if entry and entry.get("pending") and entry_kind is None:
        db = _db_path(_run_for_entry(entry),
                      Path(entry["unit_dir"]) if entry.get("unit_dir") else None)
        recovered = interrupts.load_pending_interrupt(db, entry.get("thread_id"))
        if isinstance(recovered, dict):
            if recovered.get("kind") == "adjudication":
                entry["pending_kind"] = "adjudication"
                entry["pending_adjudication_id"] = recovered.get("adjudication_id")
                entry["adjudication_payload"] = recovered
            elif recovered.get("kind") == "approval":
                entry["pending_kind"] = "approval"
                entry["pending_approval_id"] = recovered.get("approval_id")
                entry["approval_payload"] = recovered
            entry_kind = interrupts.pending_kind(entry)
            s0 = load_sessions()
            s0["sessions"][session_id] = entry
            save_sessions(s0)

    # Checkpoint entities for every session: from here on the pending
    # finders judge by the checkpoint record, not by display fields.
    cp_map = _checkpoint_pendings(sessions["sessions"])
    own_entity = cp_map.get(session_id)
    if own_entity is not None:
        entry_kind = interrupts.pending_kind(
            entry, own_entity.get("payload") or own_entity)

    chosen_sid, base_entry = None, None
    decision = None
    adjudication_resume = None

    # 1) Adjudication pending on this session's own entry.
    if entry and entry.get("pending") and entry_kind == "adjudication":
        payload = entry.get("adjudication_payload") or {
            "adjudication_id": entry.get("pending_adjudication_id")}
        result = interrupts.parse_adjudication_reply(user_text, payload)
        if result is not None:
            chosen_sid, base_entry = session_id, entry
            adjudication_resume = result
    # 2) Approval token matching this session's own pending approval.
    if base_entry is None and entry and entry.get("pending") \
            and entry_kind == "approval":
        for word, cid in reversed(tokens):
            if str(cid) == str(entry.get("pending_approval_id")):
                chosen_sid, base_entry = session_id, entry
                decision = "approve" if word == "APPROVE" else "deny"
                break
    # 3) Any approval token matching a pending approval under any session.
    if base_entry is None and tokens:
        for word, cid in reversed(tokens):
            sid2, e2 = interrupts.find_pending(
                sessions["sessions"], cid, checkpoint_pendings=cp_map)
            if e2 is not None:
                chosen_sid, base_entry = sid2, e2
                decision = "approve" if word == "APPROVE" else "deny"
                break
    # 4) Adjudication handoff: explicit ADJUDICATE <id> token only.
    if base_entry is None and interrupts.ADJ_TOKEN_RE.search(user_text):
        for m in reversed(list(interrupts.ADJ_TOKEN_RE.finditer(user_text))):
            cid = m.group(1)
            sid2, e2 = interrupts.find_pending_adjudication(
                sessions["sessions"], cid, checkpoint_pendings=cp_map)
            if e2 is None:
                continue
            payload = e2.get("adjudication_payload") or {"adjudication_id": cid}
            result = interrupts.parse_adjudication_reply(user_text, payload)
            if result is not None:
                chosen_sid, base_entry = sid2, e2
                adjudication_resume = result
            break

    if base_entry is not None:
        entry = base_entry
        run = _run_for_entry(entry) or run
        unit_dir = Path(entry["unit_dir"])
        order_path = unit_dir / "ORDER.md"
        order_text = order_path.read_text(encoding="utf-8")
        thread = entry["thread_id"]
        if adjudication_resume is not None:
            resume_value = adjudication_resume
        else:
            resume_value = {"decision": decision,
                            "approval_id": entry.get("pending_approval_id")}
        log(f"agent[{session_id}]: resume kind="
            f"{'adjudication' if adjudication_resume is not None else 'approval'} "
            f"session={chosen_sid}")
        return _run_and_record(session_id, entry, run, unit_dir, order_path,
                               order_text, thread, None,
                               resume_value=resume_value)

    # No pending stop matched. Reply-shaped messages are refused, never
    # silently turned into new units.
    if entry and entry.get("pending") and entry_kind == "adjudication":
        aid = entry.get("pending_adjudication_id") or (
            entry.get("adjudication_payload") or {}).get("adjudication_id")
        return {"status": "refused",
                "message": f"Could not parse the reply for adjudication {aid}. "
                           f"Reply with ADJUDICATE {aid} "
                           "continue|design|organize|abort, or a free-text "
                           "ruling starting with the ruling marker and "
                           f"explicitly naming the adjudication id {aid} "
                           "(a ruling without the id is not consumed)."}
    if tokens or (entry and entry.get("pending")):
        return {"status": "refused",
                "message": "The approval id does not match any pending "
                           "approval, so nothing was resumed. Reply with "
                           "APPROVE <pending id> or DENY <pending id>."}

    # Post-restart: a running or unreported unit owns this turn.
    pending_out = _wait_running_or_unreported(session_id, run)
    if pending_out is not None:
        return pending_out

    # New unit — or the continuation of a recovered one, when the message
    # is only the host's restart boilerplate.
    order_text = user_text or text
    if liveness.is_resume_order(order_text):
        try:
            candidates = liveness.find_resume_candidates(
                session_id, _data_dir() / "units", recovery_log_path())
        except Exception as exc:  # noqa: BLE001
            log(f"agent[{session_id}]: resume target lookup failed: "
                f"{type(exc).__name__}: {exc}")
            candidates = []
        target = candidates[0] if candidates else None
        if candidates:
            # Competing candidates are decided by identity record +
            # checkpoint probe; a tie resumes nothing and starts
            # nothing — the competing plans stay on the log.
            decision_resume = flow.select_resume_target(
                candidates, interrupts.checkpoint_state,
                default_db=str(_db_path(run)))
            if decision_resume.get("action") == "undecided":
                log(f"agent[{session_id}]: resume candidates ambiguous: "
                    f"{decision_resume.get('candidates')}")
                return {"status": "refused",
                        "message": "Several recovered units could be the "
                                   "resume target and the identity records "
                                   "do not decide between them, so nothing "
                                   "was resumed or started."}
            if decision_resume.get("action") == "continue":
                for cand in candidates:
                    if cand["unit_dir"] == decision_resume.get("unit_dir"):
                        target = cand
                        break
            if decision_resume.get("action") == "continue":
                unit_dir = Path(decision_resume["unit_dir"])
                order_path = unit_dir / "ORDER.md"
                orig_text = order_path.read_text(encoding="utf-8")
                cont_entry = dict(entry)
                cont_entry.update({"unit_id": target["unit_id"],
                                   "unit_dir": str(unit_dir)})
                return _run_and_record(
                    session_id, cont_entry, run, unit_dir, order_path,
                    orig_text, decision_resume["thread"], None)
            try:
                order_text = liveness.build_resume_order(order_text, target)
            except ValueError as exc:
                log(f"agent[{session_id}]: resume link failed, "
                    f"keeping template: {exc}")

    if run is None:
        return {"status": "error",
                "error": "no run configured: create a run skeleton and point "
                         "ORCHESTRATOR_RUN (or <data>/current_run) at it"}
    unit_id, thread = run.assign_unit()
    unit_dir = run.unit_dir(unit_id)
    unit_dir.mkdir(parents=True, exist_ok=True)
    order_path = unit_dir / "ORDER.md"
    order_path.write_text(order_text, encoding="utf-8")
    req = needs_approval(order_text, get_config())
    db = _db_path(run, unit_dir)
    flow.write_unit_identity(unit_dir, flow.unit_identity(
        thread=thread, checkpoint_db=str(db), order=str(order_path),
        requires_approval=req, created_at=time.time()))
    new_entry = dict(entry)
    new_entry.update({"unit_id": thread, "run_dir": str(run.run),
                      "recovered": False})
    init = initial_state(unit_dir, order_path, thread, req,
                         unit_id=thread)
    return _run_and_record(session_id, new_entry, run, unit_dir, order_path,
                           order_text, thread, init)


# --------------------------------------------------------------------------
# startup recovery
# --------------------------------------------------------------------------

def auto_resume(run: RunContext | None, startup_ids: list[str]) -> None:
    """On process start: recover dead owners, then resume interrupted units
    of the current run in background threads (units waiting on a human stop
    are left alone — their next turn resumes them)."""
    liveness.recover_dead_running(load_sessions()["sessions"],
                                  run.run if run else None,
                                  save_sessions, recovery_log_path())
    if run is None:
        return
    sessions = load_sessions()["sessions"]
    for sid in startup_ids:
        e = sessions.get(sid)
        if not e or e.get("pending") or not e.get("thread_id"):
            continue
        unit_dir = Path(e.get("unit_dir") or "")
        if not unit_dir.is_dir() or not liveness._under(str(unit_dir), run.run):
            continue
        state = interrupts.checkpoint_state(_db_path(run, unit_dir),
                                            e["thread_id"])
        if state != "interrupted":
            continue

        def _resume(sid=sid, e=e, unit_dir=unit_dir):
            order_path = unit_dir / "ORDER.md"
            try:
                order_text = order_path.read_text(encoding="utf-8")
            except OSError:
                return
            entry = dict(e)
            _run_and_record(sid, entry, run, unit_dir, order_path,
                            order_text, e["thread_id"], None)

        threading.Thread(target=_resume, daemon=True,
                         name=f"auto-resume-{sid}").start()


# --------------------------------------------------------------------------
# ACP surface (thin adapter over turn)
# --------------------------------------------------------------------------

class OrchestratorAgent:
    """ACP agent whose prompts drive :func:`turn`. Requires the
    ``agent-client-protocol`` package; import is deferred to construction
    so the rest of this module stays usable without it."""

    def __init__(self, run: RunContext | None = None) -> None:
        from acp.schema import (  # noqa: F401  (fail fast with a clear error)
            AgentCapabilities, InitializeResponse, NewSessionResponse,
            PromptResponse,
        )
        self.run = run
        self._sessions: dict[str, str] = {}

    async def initialize(self, protocol_version, **kwargs):
        from acp.schema import AgentCapabilities, InitializeResponse
        return InitializeResponse(
            protocol_version=protocol_version,
            agent_capabilities=AgentCapabilities(load_session=True),
            agent_info={"name": "multi-agent-orchestrator", "version": "0.1.0"},
        )

    async def new_session(self, cwd, **kwargs):
        from acp.schema import NewSessionResponse
        sid = uuid.uuid4().hex
        self._sessions[sid] = str(cwd)
        return NewSessionResponse(session_id=sid)

    async def load_session(self, session_id, cwd, **kwargs):
        from acp.schema import LoadSessionResponse
        self._sessions[session_id] = str(cwd)
        return LoadSessionResponse()

    async def resume_session(self, session_id, cwd, **kwargs):
        from acp.schema import ResumeSessionResponse
        self._sessions[session_id] = str(cwd)
        return ResumeSessionResponse()

    async def prompt(self, session_id, prompt, **kwargs):
        import asyncio
        from acp.schema import AgentMessageChunk, PromptResponse, TextContentBlock
        text = interrupts.extract_text(prompt)
        outcome = await asyncio.to_thread(turn, session_id, text, self.run)
        message = interrupts.format_done(outcome)
        await self.session_update(
            session_id,
            AgentMessageChunk(content=TextContentBlock(type="text",
                                                       text=message)))
        return PromptResponse(stop_reason="end_turn")

    async def session_update(self, session_id, update):  # pragma: no cover
        # The ACP runtime injects the real notification channel when the
        # agent is served via run_agent; this fallback is a no-op so the
        # class can also be driven directly in tests.
        return None


def main() -> None:
    import asyncio
    from acp import run_agent
    run_dir = resolve_run_dir(_data_dir())
    run = None
    if run_dir is not None and (run_dir / "run.json").exists():
        run = RunContext(run_dir)
        run.ensure_defaults()
    auto_resume(run, list(load_sessions()["sessions"].keys()))
    asyncio.run(run_agent(OrchestratorAgent(run)))


if __name__ == "__main__":
    main()
