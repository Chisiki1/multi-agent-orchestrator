"""Liveness, cleanup, and resume discovery.

Three mechanisms live here:

* **Orphan cleanup.** Seat processes are recorded in ``seat-processes.jsonl`` as
  they start (pid + owning process). After a restart, a recorded seat whose
  owner is gone and whose command line still looks like a seat is killed
  with its whole process tree. Seats owned by a live process are never
  touched.
* **Dead-owner recovery.** Session entries marked ``running`` whose owner
  process no longer exists are recovered: the entry is kept (never
  deleted), flagged with an explicit recovery reason, and a recovery record
  is appended to ``recovery-log.jsonl``. A unit under the current run is
  exempt — the run's own resume path owns it.  There is one more exemption:
  an entry whose *checkpoint record* (not its display/session status)
  holds a pending approval or adjudication created within the configured
  grace window is not recovered — the pending record may have been
  created moments before the owner died, and recovering the entry would
  discard it before anyone could answer it.
* **Resume discovery.** After a restart, a host may send nothing but
  boilerplate ("continue where you left off"). The unit to continue is
  found from durable records — the recovery log, the unit identity file
  (``unit.json``), a real (non-boilerplate) order file, and the absence of
  a closure — and the resume decision itself (continue the checkpoint vs.
  start fresh with the original order attached) is made by
  :func:`flow.plan_resume` against a checkpoint probe.

The inputs to every judgment in this module are two: whether the recorded
owner process still exists, and the progress evidence on disk (checkpoint
state, recorded activity, output files). Wall-clock age of a unit or a seat
is not an input.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import signal
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path

import flow
import seats
from config import get_config


def log(msg: str) -> None:
    import sys
    sys.stderr.write(f"[liveness {time.strftime('%H:%M:%S')}] {msg}\n")
    sys.stderr.flush()


def pid_alive(pid) -> bool:
    """True when the pid exists and is not a zombie."""
    if pid is None:
        return False
    try:
        st = Path(f"/proc/{int(pid)}/stat").read_text()
        return st.rsplit(")", 1)[-1].split()[0] != "Z"
    except (OSError, ValueError, IndexError):
        return False


def _owner_real(owner: int) -> bool:
    try:
        st = Path(f"/proc/{owner}/stat").read_text()
        return st.rsplit(")", 1)[-1].split()[0] != "Z"
    except OSError:
        return False


def _seat_markers() -> tuple[str, ...]:
    """Command-line markers that identify seat processes, from config."""
    cfg = get_config()
    markers: list[str] = []
    for seat in cfg.seats.values():
        cmd = seat.command or ()
        if cmd:
            markers.append(Path(cmd[0]).name)
    return tuple(markers)


# --------------------------------------------------------------------------
# pending-record grace (checkpoint record is the source of truth)
# --------------------------------------------------------------------------

def _parse_checkpoint_ts(value) -> float | None:
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    return None


def _checkpoint_pending_age(entry: dict, now: float | None = None) -> float | None:
    """Age (seconds) of a pending approval/adjudication in the checkpoint.

    The judgment is made from the checkpoint record itself — the unit's
    identity file names the checkpoint DB and thread, and the latest
    checkpoint for that thread is inspected for a pending interrupt —
    never from a session entry's display status.  Returns ``None`` when
    there is no pending record (or it cannot be read), else the age of
    the checkpoint that carries it.
    """
    now = time.time() if now is None else now
    unit_dir = entry.get("unit_dir")
    db_path = entry.get("checkpoint_db")
    thread = entry.get("thread_id") or entry.get("thread")
    if unit_dir:
        identity = flow.read_unit_identity(Path(unit_dir))
        if identity:
            db_path = db_path or identity.get("checkpoint_db")
            thread = thread or identity.get("thread")
    if not db_path or not thread or not Path(db_path).exists():
        return None
    # Primary path: read the checkpoint through the checkpointer itself.
    try:
        from langgraph.checkpoint.sqlite import SqliteSaver
        with SqliteSaver.from_conn_string(str(db_path)) as saver:
            tup = saver.get_tuple({"configurable": {"thread_id": thread}})
        if tup is not None:
            checkpoint = tup.checkpoint or {}
            channels = set((checkpoint.get("channel_values") or {}).keys())
            write_channels = {w[1] for w in (tup.pending_writes or [])
                              if isinstance(w, (tuple, list)) and len(w) > 1}
            pending = "__interrupt__" in channels or "__interrupt__" in write_channels
            if pending:
                ts = _parse_checkpoint_ts(checkpoint.get("ts"))
                return None if ts is None else max(0.0, now - ts)
            return None
    except Exception:  # noqa: BLE001 -- fall through to the raw scan
        pass
    # Fallback: scan the stored checkpoint blob for the interrupt marker;
    # the DB file's mtime stands in for the record's creation time.
    try:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            rows = con.execute(
                "SELECT checkpoint FROM checkpoints WHERE thread_id = ?",
                (thread,)).fetchall()
        finally:
            con.close()
    except sqlite3.Error:
        return None
    if any(b"__interrupt__" in (r[0] if isinstance(r[0], bytes)
                                else str(r[0]).encode("utf-8", "replace"))
           for r in rows):
        try:
            return max(0.0, now - Path(db_path).stat().st_mtime)
        except OSError:
            return None
    return None


def _within_pending_grace(entry: dict, grace_seconds: float,
                          now: float | None = None) -> bool:
    """True when the entry's checkpoint holds a pending record young
    enough to be exempt from recovery."""
    if grace_seconds <= 0:
        return False
    age = _checkpoint_pending_age(entry, now)
    return age is not None and age <= grace_seconds


def _grace_seconds(override: float | None) -> float:
    if override is not None:
        return float(override)
    return float(getattr(get_config(), "recovery_pending_grace_seconds",
                         300.0))


def cleanup_stale_seats(pid_log: Path, events_path: Path | None = None,
                        grace_seconds: float | None = None) -> list[int]:
    """Kill recorded seat trees whose owner process is gone.

    Returns the list of killed root pids. A recorded pid is only touched
    when (a) it is still alive, (b) its owner is this process's *dead*
    predecessor — not this process and not any live process — and (c) its
    command line matches a configured seat command, so a recycled pid
    belonging to someone else is never killed.  A seat whose unit's
    checkpoint holds a pending approval/adjudication created within the
    grace window is also left alone (see :func:`_checkpoint_pending_age`).
    Seats owned by a live process are never touched, so this cleanup does
    not block parallel units against each other.
    """
    pid_log = Path(pid_log)
    if not pid_log.exists():
        return []
    grace = _grace_seconds(grace_seconds)
    markers = _seat_markers()
    killed: list[int] = []
    seen: set[int] = set()
    for line in pid_log.read_text(encoding="utf-8").splitlines():
        try:
            rec = json.loads(line)
            pid = int(rec["pid"])
            owner = int(rec.get("owner") or 0)
        except Exception:  # noqa: BLE001
            continue
        if pid in seen or not pid_alive(pid):
            continue
        if owner == os.getpid() or (owner and _owner_real(owner)):
            continue
        seen.add(pid)
        try:
            cmd = Path(f"/proc/{pid}/cmdline").read_bytes() \
                .replace(b"\0", b" ").decode("utf-8", "replace")
        except OSError:
            continue
        if markers and not any(k in cmd for k in markers):
            continue
        if _within_pending_grace({"unit_dir": rec.get("cwd")}, grace):
            log(f"kept stale seat pid={pid}: pending checkpoint record "
                f"within the grace window")
            continue
        victims = seats.process_tree([pid])
        try:
            os.killpg(pid, signal.SIGKILL)
        except OSError:
            pass
        for q in victims:
            if q != pid and pid_alive(q):
                try:
                    os.kill(q, signal.SIGKILL)
                except OSError:
                    pass
        log(f"cleaned stale seat pid={pid}")
        killed.append(pid)
        if events_path is not None:
            rec_out = {"t": time.time(), "pid": os.getpid(),
                       "thread": "recovery", "stage": "cleanup",
                       "event": "stale_seat_cleaned", "killed_pid": pid}
            try:
                with open(events_path, "a", encoding="utf-8") as f:
                    f.write(json.dumps(rec_out, ensure_ascii=False) + "\n")
            except OSError:
                pass
    return killed


# --------------------------------------------------------------------------
# dead-owner recovery of session entries
# --------------------------------------------------------------------------

def _under(path: str | None, root: Path) -> bool:
    if not path:
        return False
    try:
        return Path(path).resolve().is_relative_to(Path(root).resolve())
    except (OSError, ValueError):
        return False


def recover_dead_running(sessions: dict, current_run: Path | None,
                         save_sessions, recovery_log: Path,
                         reason: str = "owner process gone",
                         grace_seconds: float | None = None) -> list[dict]:
    """Recover ``running`` entries whose owner process has disappeared.

    ``sessions`` is the mutable session map; ``save_sessions`` persists it.
    Entries are never deleted: they are flagged ``recovered`` with the
    reason and timestamp, and a recovery record (including the previous
    field values) is appended to ``recovery_log``. Units under
    ``current_run`` are skipped — the run's own resume path owns them.
    Entries whose checkpoint record holds a pending approval/adjudication
    created within the grace window (``grace_seconds``, defaulting to the
    configured ``recovery_pending_grace_seconds``) are also skipped: the
    judgment reads the checkpoint record, not the entry's display status,
    so a pending record created just before the owner died is not
    discarded by the recovery sweep.
    """
    grace = _grace_seconds(grace_seconds)
    changed = []
    for sid, e in list(sessions.items()):
        if not e.get("running"):
            continue
        owner = e.get("owner_pid")
        if owner and pid_alive(owner):
            continue
        if current_run is not None and _under(e.get("unit_dir"), current_run):
            continue
        if _within_pending_grace(e, grace):
            log(f"kept running session {sid}: pending checkpoint record "
                f"within the grace window")
            continue
        prev = {k: e.get(k) for k in
                ("thread_id", "unit_id", "unit_dir", "last_result",
                 "last_error", "pending", "owner_pid")}
        now = time.time()
        e.update({
            "running": False, "pending": False, "recovered": True,
            "recovery_reason": reason,
            "recovered_at": now, "last_result": "recovered",
            "reported": True,
        })
        rec = {"at": now, "session_id": sid, "unit_id": e.get("unit_id"),
               "thread_id": e.get("thread_id"), "unit_dir": e.get("unit_dir"),
               "owner_pid": owner, "reason": reason, "previous": prev}
        try:
            with open(recovery_log, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        except OSError:
            pass
        changed.append({"session_id": sid, "unit_id": e.get("unit_id"),
                        "owner_pid": owner})
    if changed:
        save_sessions({"sessions": sessions})
    return changed


# --------------------------------------------------------------------------
# resume discovery
# --------------------------------------------------------------------------

def is_resume_order(text: str) -> bool:
    """True if this order is only the host's post-restart boilerplate."""
    return flow.is_resume_boilerplate(text)


def _read_recovery_latest(recovery_log: Path, session_id: str) -> dict[str, float]:
    latest: dict[str, float] = {}
    try:
        with open(recovery_log, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(obj, dict):
                    continue
                if obj.get("session_id") != session_id:
                    continue
                uid = obj.get("unit_id")
                if not isinstance(uid, str):
                    continue
                try:
                    at = float(obj.get("at"))
                except (TypeError, ValueError):
                    at = 0.0
                if uid not in latest or at > latest[uid]:
                    latest[uid] = at
    except OSError:
        return {}
    return latest


def find_resume_candidates(session_id: str, units_root: Path,
                           recovery_log: Path,
                           current_unit: str | None = None) -> list[dict]:
    """All recovered, unclosed units that still hold a real order.

    A unit qualifies when it was recovered for this session, its directory
    holds a ``unit.json`` identity and an order file whose content is a real
    order (not resume boilerplate), and no closure exists yet.  Returned
    most recently recovered first.  When several candidates compete, the
    caller decides between them with
    :func:`flow.select_resume_target` (identity record + checkpoint
    probe); this function only enumerates them.
    """
    recovered = _read_recovery_latest(Path(recovery_log), session_id)
    if not recovered:
        return []
    found: list[tuple[float, dict]] = []
    try:
        entries = list(Path(units_root).iterdir())
    except OSError:
        return []
    for d in entries:
        if not d.is_dir():
            continue
        identity = flow.read_unit_identity(d)
        if not identity:
            continue
        uid = identity.get("unit_id") or identity.get("thread") or d.name
        if current_unit is not None and uid == current_unit:
            continue
        if uid not in recovered:
            continue
        order_path = Path(identity.get("order") or (d / "ORDER.md"))
        try:
            raw = order_path.read_bytes()
            text = raw.decode("utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        if is_resume_order(text):
            continue
        if (d / "closure.json").exists() or any(d.glob("artifacts/*/closure.json")):
            continue
        ts = recovered[uid]
        found.append((ts, {
            "unit_id": uid,
            "unit_dir": str(d),
            "thread": identity.get("thread"),
            "checkpoint_db": identity.get("checkpoint_db"),
            "order_path": str(order_path),
            "order_sha256": hashlib.sha256(raw).hexdigest(),
        }))
    found.sort(key=lambda pair: pair[0], reverse=True)
    return [cand for _ts, cand in found]


def find_resume_target(session_id: str, units_root: Path,
                       recovery_log: Path,
                       current_unit: str | None = None) -> dict | None:
    """The single most recently recovered qualifying unit, if any.

    Kept for callers with a single-target path; callers that can face
    competing candidates should use :func:`find_resume_candidates` plus
    :func:`flow.select_resume_target` instead.
    """
    candidates = find_resume_candidates(session_id, units_root,
                                        recovery_log, current_unit)
    return candidates[0] if candidates else None


def build_resume_order(resume_text: str, target: dict) -> str:
    """Attach the original order to a resume boilerplate, preserving its bytes.

    The order file's sha256 is re-checked first: if the order changed since
    recovery, resuming against it would silently change the unit's mandate,
    so this raises instead.
    """
    order_path = Path(target["order_path"])
    raw = order_path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != target["order_sha256"]:
        raise ValueError(f"order changed since recovery: {order_path}")
    body = flow.original_order_body(raw.decode("utf-8"))
    return (
        f"resumed_unit: {target['unit_id']}\n"
        f"source_order_path: {target['order_path']}\n"
        f"source_order_sha256: {target['order_sha256']}\n"
        f"\n"
        f"{(resume_text or '').strip()}\n"
        f"\n"
        f"---\n"
        f"# Original order of the resumed unit ({target['unit_id']})\n"
        f"\n"
        f"{body}"
    )
