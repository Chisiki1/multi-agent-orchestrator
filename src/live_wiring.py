"""Live wiring: unit closure -> self-improvement processing.

This module connects the orchestrator's unit-closure point to the
self-improvement service (:mod:`self_improvement`).  It never changes the
validation/promotion logic itself; it only

- captures closure findings deterministically and synchronously at
  closure time (no seat is called on the closure path),
- records fitness counters for the lessons the unit actually used,
- defers the (seat-backed) drafting work to a durable queue that a
  separate drain step processes with idempotency per unit,
- isolates failures so a closure never fails because of self-improvement.

Command line:
  python3 live_wiring.py process  --closure PATH [--root DIR] [--unit-type T]
  python3 live_wiring.py drain    [--root DIR]
  python3 live_wiring.py backfill [--units-dir DIR] [--root DIR]
"""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

import playbook
import proposer
import self_improvement
import seats as seats_module
from config import get_config

CAPTURE_EVENTS = "capture-log.jsonl"
QUEUE_FILE = "draft-backlog.jsonl"
IMPROVEMENT_STATUSES = ("processed", "deferred", "error")


def _safe_name(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "_", str(name)) or "unit"


def resolve_root() -> Path:
    """Resolve the improvements root from the environment at call time."""
    explicit = os.environ.get("ORCHESTRATOR_IMPROVEMENTS_ROOT")
    if explicit:
        return Path(explicit)
    pb = os.environ.get("ORCHESTRATOR_PLAYBOOK")
    if pb:
        return Path(pb).parent
    return get_config().base_dir / "improvements"


def find_closures(units_dir) -> list[Path]:
    units_dir = Path(units_dir)
    if not units_dir.is_dir():
        return []
    return sorted(units_dir.glob("*/artifacts/*/closure_v*/closure.json"))


def _read_jsonl(path: Path) -> list[dict]:
    out: list[dict] = []
    try:
        if not path.is_file():
            return out
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                out.append(json.loads(line))
            except Exception:  # noqa: BLE001 - broken lines are skipped
                continue
    except Exception:  # noqa: BLE001
        return out
    return out


def _sha_file(path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


# ---------------------------------------------------------------- draft queue
def _processed_entry_ids(root: Path) -> set[str]:
    ids: set[str] = set()
    for e in _read_jsonl(root / QUEUE_FILE):
        if e.get("op") == "attempt" and e.get("result") == "processed":
            ids.add(e.get("entry_id"))
    return ids


def _pending(root: Path) -> list[dict]:
    done = _processed_entry_ids(root)
    return [e for e in _read_jsonl(root / QUEUE_FILE)
            if e.get("op") == "enqueue" and e.get("entry_id") not in done]


def _already_processed(root: Path, uid: str) -> bool:
    done = _processed_entry_ids(root)
    for e in _read_jsonl(root / QUEUE_FILE):
        if (e.get("op") == "enqueue" and e.get("unit_id") == uid
                and e.get("entry_id") in done):
            return True
    wiring = root / "improvement-wiring.jsonl"
    if wiring.is_file():
        for line in wiring.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                r = json.loads(line)
            except Exception:  # noqa: BLE001
                continue
            if r.get("unit_id") == uid and r.get("status") == "processed":
                return True
    return False


def _append_wiring(root: Path, rec: dict) -> None:
    try:
        root.mkdir(parents=True, exist_ok=True)
        with open(root / "improvement-wiring.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception as e:  # noqa: BLE001 - logging must never escape
        try:
            print(f"live_wiring: wiring log write failed: "
                  f"{type(e).__name__}: {e}", file=sys.stderr)
        except Exception:  # noqa: BLE001
            pass


# ---------------------------------------------------------------- unit typing
def _injected_unit_type(path: Path):
    try:
        rec = json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return None
    v = rec.get("unit_type")
    return v if isinstance(v, str) and v else None


def _order_text(unit_dir: Path) -> str:
    try:
        meta = json.loads((unit_dir / "unit.json").read_text(encoding="utf-8"))
        order = meta.get("order")
        if order:
            p = Path(order)
            if not p.is_absolute():
                p = unit_dir / p
            return p.read_text(encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass
    try:
        return (unit_dir / "ORDER.md").read_text(encoding="utf-8")
    except Exception:  # noqa: BLE001
        return ""


def _infer_unit_type(unit_dir: Path):
    try:
        return playbook.infer_unit_type(_order_text(unit_dir))
    except Exception:  # noqa: BLE001
        return None


def _unit_type_for(closure_path: Path) -> str:
    # Fallback chain: the unit's recorded type, the environment override,
    # inference from the order text, and finally the first configured
    # unit type.
    fallback = get_config().unit_types[0]
    try:
        unit_dir = Path(closure_path).parents[3]
    except Exception:  # noqa: BLE001
        return os.environ.get("ORCHESTRATOR_UNIT_TYPE") or fallback
    injected = unit_dir / "injected_rules.json"
    return (_injected_unit_type(injected)
            or os.environ.get("ORCHESTRATOR_UNIT_TYPE")
            or _infer_unit_type(unit_dir) or fallback)


# ---------------------------------------------------------------- drafters
def _command_drafter(command: str):
    return proposer.make_command_drafter(command)


def _seat_drafter(name: str):
    def drafter(prompt: str, context: dict) -> str:
        run_dir = context.get("run_dir")
        if run_dir:
            d = Path(run_dir)
        else:
            d = Path(context.get("closure_path") or ".").parent
        d.mkdir(parents=True, exist_ok=True)
        res = seats_module.run_seat(
            name,
            cwd=d,
            prompt=prompt,
            transcript=d / "drafter-transcript.jsonl",
            stderr_path=d / "drafter-stderr.log",
            perm_path=d / "drafter-permissions.jsonl",
        )
        if isinstance(res, dict):
            text = res.get("text")
            if isinstance(text, str) and text.strip():
                return text
        return ""
    drafter.seat = name
    return drafter


def resolve_drafter(root):
    """Resolve the drafting seat from the environment at call time.

    ``ORCHESTRATOR_IMPROVEMENT_DRAFTER`` accepts ``off``, ``cmd:<command>``
    or ``seat:<seat name>``.  Unset means no drafter (drafting defers).
    """
    value = os.environ.get("ORCHESTRATOR_IMPROVEMENT_DRAFTER")
    if value:
        value = value.strip()
        if value == "off":
            return None
        if value.startswith("cmd:"):
            return _command_drafter(value[4:])
        if value.startswith("seat:"):
            return _seat_drafter(value[5:])
        return None
    return None


# ---------------------------------------------------------------- fitness
def _record_fitness(root: Path, closure: dict, closure_path: Path,
                    body_sha256: str | None = None) -> list[str]:
    """Emit counters for distributed lessons; return harmful lesson IDs."""
    try:
        uid = closure.get("unit_id")
        try:
            ip = Path(closure_path).parents[3] / "injected_rules.json"
        except Exception:  # noqa: BLE001
            return []
        if not ip.is_file():
            return []
        rec = json.loads(ip.read_text(encoding="utf-8"))
        if rec.get("unit_id") != uid:
            return []
        selected = rec.get("selected_entries") or []
        if not isinstance(selected, list):
            return []
        result = closure.get("result")
        rejections = closure.get("rejections") or []
        classes = [r.get("reason_class") for r in rejections
                   if isinstance(r, dict) and r.get("reason_class")]
        data = {
            "dir": "helpful" if result == "pass" else "harmful",
            "result": result,
            "rejections": len(rejections),
            "rejection_classes": classes,
            "evidence": [{"path": str(closure_path),
                          "sha256": _sha_file(Path(closure_path))}],
        }
        reg = self_improvement.registry(root)
        harmful: list[str] = []
        seen: set[str] = set()
        for ent in selected:
            if not isinstance(ent, dict):
                continue
            eid = ent.get("id")
            if not isinstance(eid, str) or not eid.startswith("L-"):
                continue
            if eid in seen or eid not in reg:
                continue
            if ent.get("tier") not in ("playbook", "skill"):
                continue
            seen.add(eid)
            self_improvement.emit(root, "counter", eid, uid, data)
            if data["dir"] == "harmful":
                harmful.append(eid)
        return harmful
    except Exception:  # noqa: BLE001 - fitness must never stop a closure
        return []


def detect_loop_defect(closure: dict, capture_events: int) -> bool:
    """A failed/rejected unit with zero captured events is a loop defect:
    the self-improvement loop silently did not turn for that unit."""
    try:
        rejections = closure.get("rejections") or []
        result = closure.get("result")
        return (len(rejections) > 0 or result != "pass") and capture_events == 0
    except Exception:  # noqa: BLE001
        return False


# ---------------------------------------------------------------- rejection capture
def capture_rejection(unit_id: str, rejection: dict, root=None) -> dict:
    """Capture one rejection *immediately* when it happens (phase
    "immediate"), so provisional lessons are available to later stages of
    the same unit.  Never raises."""
    root_path = Path(root) if root else resolve_root()
    try:
        root_path.mkdir(parents=True, exist_ok=True)
        text = proposer._feedback_text((rejection or {}).get("feedback"))
        ev = {
            "unit_id": unit_id, "phase": "immediate",
            "fid": None, "kind": "rejection",
            "stage": (rejection or {}).get("stage"),
            "reason_class": (rejection or {}).get("reason_class"),
            "reason_category": (rejection or {}).get("reason_category"),
            "text": text, "closure_path": None, "t": time.time(),
        }
        with open(root_path / CAPTURE_EVENTS, "a", encoding="utf-8") as f:
            f.write(json.dumps(ev, ensure_ascii=False) + "\n")
        return {"ok": True, "error": None}
    except (KeyboardInterrupt, SystemExit):
        raise
    except BaseException as e:  # noqa: BLE001
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}


def provisional_lessons(unit_id: str, root=None) -> list[dict]:
    """This unit's immediately-captured rejections, shaped for
    :func:`playbook.provisional_block`."""
    root_path = Path(root) if root else resolve_root()
    return [e for e in _read_jsonl(root_path / CAPTURE_EVENTS)
            if e.get("unit_id") == unit_id and e.get("phase") == "immediate"]


# ---------------------------------------------------------------- closure capture
def capture_closure(closure: dict, closure_path, root=None) -> dict:
    """Deterministic, synchronous capture.  Never calls a seat or drafter.

    Idempotent per unit: a second capture for the same unit returns the
    existing event count instead of duplicating events.
    """
    cp = Path(closure_path)
    root_path = Path(root) if root else resolve_root()
    result = {"ok": False, "capture_events": 0, "fitness_alert": False,
              "fitness_alert_ids": [], "error": None}
    lock_fh = None
    try:
        root_path.mkdir(parents=True, exist_ok=True)
        lock_fh = open(root_path / ".improvement.lock", "a+")
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        uid = closure.get("unit_id")
        if not isinstance(uid, str) or not uid:
            raise ValueError("closure has no unit_id")
        existing = [e for e in _read_jsonl(root_path / CAPTURE_EVENTS)
                    if e.get("unit_id") == uid and e.get("phase") != "immediate"]
        if existing:
            result.update(ok=True, capture_events=len(existing))
            return result

        findings = proposer.extract_findings(closure)
        body_sha = hashlib.sha256(
            json.dumps(closure, sort_keys=True, ensure_ascii=False)
            .encode("utf-8")).hexdigest()
        t = time.time()
        evs = [{
            "unit_id": uid, "phase": "closure",
            "fid": f.get("fid"), "kind": f.get("kind"),
            "stage": f.get("stage"), "reason_class": f.get("reason_class"),
            "text": f.get("text"), "closure_path": str(cp), "t": t,
        } for f in findings]
        with open(root_path / CAPTURE_EVENTS, "a", encoding="utf-8") as f:
            for ev in evs:
                f.write(json.dumps(ev, ensure_ascii=False) + "\n")

        rec = {
            "unit_id": uid, "result": closure.get("result"),
            "findings": len(findings), "closure_body_sha256": body_sha,
            "closure_path": str(cp),
        }
        sec = (f"\n{self_improvement.LOG_CLOSURE_HEADER}{uid}\n```json\n"
               f"{json.dumps(rec, ensure_ascii=False)}\n```\n")
        with open(root_path / "improvement-journal.md", "a", encoding="utf-8") as f:
            f.write(sec)

        harmful = _record_fitness(root_path, closure, cp, body_sha)
        result.update(ok=True, capture_events=len(evs),
                      fitness_alert=len(harmful) > 0,
                      fitness_alert_ids=harmful)
        return result
    except (KeyboardInterrupt, SystemExit):
        raise
    except BaseException as e:  # noqa: BLE001 - failures must not escape
        result["ok"] = False
        result["capture_events"] = 0
        result["fitness_alert"] = False
        result["fitness_alert_ids"] = []
        result["error"] = f"{type(e).__name__}: {e}"
        return result
    finally:
        if lock_fh is not None:
            try:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
            except Exception:  # noqa: BLE001
                pass
            try:
                lock_fh.close()
            except Exception:  # noqa: BLE001
                pass


# ---------------------------------------------------------------- queue admin
def pending_drafts(root=None) -> list[dict]:
    root_path = Path(root) if root else resolve_root()
    return _pending(root_path)


def enqueue_draft(unit_id: str, closure_path, reason: str, root=None) -> dict:
    root_path = Path(root) if root else resolve_root()
    root_path.mkdir(parents=True, exist_ok=True)
    lock_fh = open(root_path / ".improvement.lock", "a+")
    try:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        pending = _pending(root_path)
        for e in pending:
            if e.get("unit_id") == unit_id:
                return e
        cp = Path(closure_path).resolve()
        try:
            sha = _sha_file(cp)
        except OSError:
            sha = None
        rec = {
            "op": "enqueue", "entry_id": "Q-" + uuid.uuid4().hex[:12],
            "unit_id": unit_id, "closure_path": str(cp),
            "closure_sha256": sha, "reason": reason, "t": time.time(),
        }
        with open(root_path / QUEUE_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        return rec
    finally:
        try:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
        except Exception:  # noqa: BLE001
            pass
        lock_fh.close()


def _append_attempt(root: Path, entry: dict, result: str, detail: str) -> None:
    rec = {"op": "attempt", "entry_id": entry.get("entry_id"),
           "unit_id": entry.get("unit_id"), "result": result,
           "detail": detail, "t": time.time()}
    with open(root / QUEUE_FILE, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def _prepare_draft_rerun(run_dir: Path, uid: str) -> None:
    pp = run_dir / "out" / uid / "proposals.json"
    try:
        if pp.is_file():
            prop = json.loads(pp.read_text(encoding="utf-8"))
            if prop.get("draft_status") == "unavailable":
                pp.unlink()
    except Exception:  # noqa: BLE001
        try:
            pp.unlink()
        except Exception:  # noqa: BLE001
            pass


def _run_units(uid: str, closure_path: Path, root: Path,
               drafter=None, capture: bool = True) -> Path:
    try:
        unit_dir = Path(closure_path).parents[3]
    except Exception:  # noqa: BLE001
        unit_dir = Path(closure_path).parent
    injected = unit_dir / "injected_rules.json"
    ut = _unit_type_for(closure_path)
    run_dir = root / "improvement-runs" / _safe_name(uid)
    run_dir.mkdir(parents=True, exist_ok=True)
    meta = {
        "root": str(root), "source": "live-wiring",
        "units": [{"unit_id": uid, "unit_type": ut,
                   "closure_path": str(closure_path),
                   "injected_path": str(injected)}],
    }
    (run_dir / "run.json").write_text(
        json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8")
    with contextlib.redirect_stdout(sys.stderr):
        self_improvement.process_units(run_dir, drafter=drafter,
                                       do_capture=capture)
    return run_dir


def drain_queue(root=None, drafter=None, limit=None) -> dict:
    """Process pending draft-queue entries.  Non-blocking: if another
    drain holds the lock, reports busy instead of waiting."""
    root_path = Path(root) if root else resolve_root()
    result = {"busy": False, "processed": [], "deferred": [], "errors": [],
              "remaining": 0}
    lock_fh = None
    try:
        root_path.mkdir(parents=True, exist_ok=True)
        lock_fh = open(root_path / ".improvement.lock", "a+")
        try:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            result["busy"] = True
            result["remaining"] = len(_pending(root_path))
            return result

        if drafter is None:
            drafter = resolve_drafter(root_path)
        entries = _pending(root_path)
        if limit is not None:
            entries = entries[:max(0, int(limit))]
        for entry in entries:
            uid = entry.get("unit_id")
            cp = Path(entry.get("closure_path") or "")
            try:
                if not cp.is_file():
                    raise FileNotFoundError(f"closure missing: {cp}")
                if entry.get("closure_sha256") \
                        and _sha_file(cp) != entry["closure_sha256"]:
                    raise ValueError("closure sha256 mismatch")
                run_dir = root_path / "improvement-runs" / _safe_name(uid)
                _prepare_draft_rerun(run_dir, uid)
                _run_units(uid, cp, root_path, drafter=drafter, capture=False)
                decision = json.loads(
                    (run_dir / "out" / uid / "decision.json")
                    .read_text(encoding="utf-8"))
                if decision.get("deferred"):
                    _append_attempt(root_path, entry, "deferred",
                                    str(decision.get("reasons") or "deferred"))
                    result["deferred"].append(uid)
                else:
                    _append_attempt(root_path, entry, "processed", "")
                    result["processed"].append(uid)
            except Exception as e:  # noqa: BLE001
                _append_attempt(root_path, entry, "error",
                                f"{type(e).__name__}: {e}")
                result["errors"].append(
                    {"unit_id": uid, "error": f"{type(e).__name__}: {e}"})
        result["remaining"] = len(_pending(root_path))
        return result
    except (KeyboardInterrupt, SystemExit):
        raise
    except BaseException as e:  # noqa: BLE001
        result["errors"].append({"unit_id": None,
                                 "error": f"{type(e).__name__}: {e}"})
        return result
    finally:
        if lock_fh is not None:
            try:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
            except Exception:  # noqa: BLE001
                pass
            try:
                lock_fh.close()
            except Exception:  # noqa: BLE001
                pass


def kick_drain(root=None) -> dict:
    """Start a background drain process if any drafts are pending."""
    try:
        root_path = Path(root) if root else resolve_root()
        try:
            self_improvement.write_spot_check_ledger(root_path)
        except Exception as e:  # noqa: BLE001 - ledger is best-effort
            print(f"live_wiring: spot-check ledger failed: "
                  f"{type(e).__name__}: {e}", file=sys.stderr)
        pending = _pending(root_path)
        if not pending:
            return {"started": False, "pid": None, "pending": 0}
        root_path.mkdir(parents=True, exist_ok=True)
        log_path = root_path / "drain.log"
        with open(log_path, "ab") as lf:
            proc = subprocess.Popen(
                [sys.executable, str(Path(__file__).resolve()), "drain",
                 "--root", str(root_path)],
                start_new_session=True, stdin=subprocess.DEVNULL,
                stdout=lf, stderr=lf)
        return {"started": True, "pid": proc.pid, "pending": len(pending)}
    except (KeyboardInterrupt, SystemExit):
        raise
    except BaseException as e:  # noqa: BLE001
        return {"started": False, "pid": None,
                "error": f"{type(e).__name__}: {e}"}


# ---------------------------------------------------------------- close entry point
def _write_closure(path: Path, closure: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".tmp.{os.getpid()}")
    tmp.write_text(json.dumps(closure, ensure_ascii=False, indent=2),
                   encoding="utf-8")
    os.replace(tmp, path)


def close_unit(closure: dict, closure_path, root=None, enabled=True) -> dict:
    """Single entry point for closure.  Writes closure.json exactly once,
    with the self-improvement status fields filled in:

    - capture runs synchronously (findings + fitness);
    - when the unit produced findings or has related lessons, drafting is
      deferred to the durable queue (status "deferred"); otherwise the
      unit is processed inline (status "processed");
    - any failure is recorded as status "error" on the closure itself --
      the closure still lands.
    """
    cp = Path(closure_path)
    root_path = Path(root) if root else resolve_root()
    cp.parent.mkdir(parents=True, exist_ok=True)
    closure["deferred_count"] = 0
    closure["fitness_alert"] = False
    closure["fitness_alert_ids"] = []
    closure["capture_events"] = 0
    if not enabled:
        closure["improvement_status"] = "deferred"
        closure["improvement_reason"] = "disabled"
        closure["loop_defect"] = detect_loop_defect(closure, 0)
        _write_closure(cp, closure)
        return closure
    cap = capture_closure(closure, cp, root=root_path)
    closure["capture_events"] = int(cap.get("capture_events") or 0)
    if not cap.get("ok"):
        closure["improvement_status"] = "error"
        closure["improvement_error"] = cap.get("error") or "capture failed"
        closure["fitness_alert"] = False
        closure["fitness_alert_ids"] = []
        closure["loop_defect"] = detect_loop_defect(
            closure, closure["capture_events"])
        _write_closure(cp, closure)
        return closure
    closure["fitness_alert"] = bool(cap.get("fitness_alert"))
    closure["fitness_alert_ids"] = list(cap.get("fitness_alert_ids") or [])
    closure["loop_defect"] = detect_loop_defect(
        closure, closure["capture_events"])
    uid = closure.get("unit_id")
    try:
        findings = proposer.extract_findings(closure)
        ut = _unit_type_for(cp)
        related = self_improvement.related_ids(
            self_improvement.registry(root_path), ut)
        if not findings and not related:
            _run_units(uid, cp, root_path, drafter=None, capture=False)
            closure["improvement_status"] = "processed"
            closure["deferred_count"] = 0
            _write_closure(cp, closure)
            return closure
        root_path.mkdir(parents=True, exist_ok=True)
        lock_fh = open(root_path / ".improvement.lock", "a+")
        try:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
            pending = _pending(root_path)
            existing = next((e for e in pending if e.get("unit_id") == uid),
                            None)
            if existing:
                entry_id = existing.get("entry_id")
                deferred_count = len(pending)
            else:
                entry_id = "Q-" + uuid.uuid4().hex[:12]
                deferred_count = len(pending) + 1
            reason = "findings" if findings else "related_lessons"
            closure["improvement_status"] = "deferred"
            closure["improvement_reason"] = reason
            closure["draft_queue_entry"] = entry_id
            closure["deferred_count"] = deferred_count
            _write_closure(cp, closure)
            if not existing:
                rec = {"op": "enqueue", "entry_id": entry_id, "unit_id": uid,
                       "closure_path": str(cp.resolve()),
                       "closure_sha256": _sha_file(cp),
                       "reason": reason, "t": time.time()}
                with open(root_path / QUEUE_FILE, "a", encoding="utf-8") as f:
                    f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        finally:
            try:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
            except Exception:  # noqa: BLE001
                pass
            lock_fh.close()
        return closure
    except (KeyboardInterrupt, SystemExit):
        raise
    except BaseException as e:  # noqa: BLE001 - never fail the closure
        closure["improvement_status"] = "error"
        closure["improvement_error"] = f"{type(e).__name__}: {e}"
        closure["loop_defect"] = detect_loop_defect(
            closure, closure["capture_events"])
        _write_closure(cp, closure)
        return closure


# ---------------------------------------------------------------- self-check / gate
def template_self_check() -> dict:
    """Synthetic end-to-end check of the drafting gate.

    Builds a synthetic unit closure in a fresh temporary root, runs a
    drafting pass whose only draft is a boilerplate template sentence
    (from configuration), and verifies the gate flags the sentence and
    keeps it out of the registry.  Never writes to the production root.
    A deployment that registers no template signature has nothing to
    check and gets ``ok: False`` with that reason.
    """
    sigs = get_config().template_signatures
    if not sigs:
        return {"ok": False,
                "issues": ["no template signature configured; "
                           "self-check cannot run"]}
    issues: list[str] = []
    unit_type = "smoke"
    unit_id = "selfcheck-unit"
    tmp = Path(tempfile.mkdtemp(prefix="selfcheck-"))
    try:
        sig = sigs[0]
        condition = sig.get("condition")
        if condition is None:
            condition = unit_type + sig.get("condition_suffix", "")
        draft = {
            "new": [{"condition": condition, "action": sig["action"],
                     "reason": "self-check", "unit_types": [unit_type],
                     "finding_refs": ["finding-1", "finding-2"]}],
            "inventory": {"searched": {"method": "self-check",
                                       "considered": []},
                          "actions": []},
            "promotions": [],
        }

        def drafter(prompt, context):
            return json.dumps(draft, ensure_ascii=False)
        drafter.seat = "self-check"
        closure = {"unit_id": unit_id, "result": "fail",
                   "rejections": [
                       {"reason_class": "impl_bug", "stage": "implement",
                        "feedback": {"what": "synthetic defect one",
                                     "why": "self-check fixture",
                                     "fix": "none"}},
                       {"reason_class": "spec_mismatch", "stage": "review",
                        "feedback": {"what": "synthetic defect two",
                                     "why": "self-check fixture",
                                     "fix": "none"}}]}
        cp = tmp / "closure.json"
        cp.write_text(json.dumps(closure, ensure_ascii=False), encoding="utf-8")
        prop = proposer.draft_proposal(unit_id, unit_type, closure, cp,
                                       {}, tmp, drafter)
        draft_issues = prop.get("draft_issues") or []
        if not any("template lesson" in str(i) for i in draft_issues):
            issues.append("template sentence was not flagged")
        accepted = False
        if prop.get("new"):
            reasons = self_improvement.validate(
                prop, unit_type, {}, {"_run": str(tmp)}, tmp, unit_id, {})
            accepted = not reasons
        if accepted:
            issues.append("template sentence was accepted into the registry")
        return {"ok": not issues, "issues": issues}
    except (KeyboardInterrupt, SystemExit):
        raise
    except BaseException as e:  # noqa: BLE001 - self-check must report, not raise
        return {"ok": False,
                "issues": [f"self-check error: {type(e).__name__}: {e}"]}
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def through_gate(unit_dir, root=None) -> dict:
    """Whole-unit gate over one real unit's production artifacts: closure
    exists, self-improvement status is recorded, capture actually
    happened, deferred work is actually queued."""
    root_path = Path(root) if root else resolve_root()
    ud = Path(unit_dir)
    checks: list[dict] = []

    def add(name: str, ok: bool, detail: str = "") -> None:
        checks.append({"name": name, "ok": bool(ok), "detail": detail})

    closures = sorted(ud.glob("artifacts/*/closure_v*/closure.json"))
    closure = {}
    if closures:
        try:
            closure = json.loads(closures[0].read_text(encoding="utf-8"))
        except Exception as e:  # noqa: BLE001
            closure = {}
            add("closure_exists", False, f"unreadable closure: {e}")
        else:
            add("closure_exists", True, str(closures[0]))
    else:
        add("closure_exists", False, "no closure.json")
    uid = closure.get("unit_id")
    rejections = closure.get("rejections") or []
    result = closure.get("result")
    status = closure.get("improvement_status")
    add("improvement_status", status in IMPROVEMENT_STATUSES, str(status))
    evs = _read_jsonl(root_path / CAPTURE_EVENTS)
    mine = [e for e in evs if e.get("unit_id") == uid]
    closure_evs = [e for e in mine if e.get("phase") != "immediate"]
    immediate = [e for e in mine if e.get("phase") == "immediate"]
    cap_ok = True
    if rejections or result != "pass":
        cap_ok = bool(closure_evs)
    add("capture_recorded", cap_ok, f"{len(closure_evs)} closure events")
    imm_ok = len(immediate) >= len(rejections) if rejections else True
    add("immediate_capture", imm_ok,
        f"{len(immediate)} immediate / {len(rejections)} rejections")
    if status == "deferred":
        queued = [e for e in _read_jsonl(root_path / QUEUE_FILE)
                  if e.get("op") == "enqueue" and e.get("unit_id") == uid]
        add("deferred_queued", bool(queued), f"{len(queued)} enqueue")
    add("loop_defect_absent", not closure.get("loop_defect"),
        str(closure.get("loop_defect")))
    return {"ok": all(c["ok"] for c in checks), "checks": checks,
            "unit_id": uid}


def process_closure(closure_path, root=None, unit_type: str | None = None,
                    drafter=None) -> dict:
    """Process one closure file end to end (capture already done by the
    caller): draft + validate + apply via a single-unit run."""
    cp = Path(closure_path)
    root_path = Path(root) if root else resolve_root()
    closure = json.loads(cp.read_text(encoding="utf-8"))
    uid = closure.get("unit_id")
    if _already_processed(root_path, uid):
        return {"unit_id": uid, "status": "processed", "skipped": True}
    run_dir = _run_units(uid, cp, root_path, drafter=drafter, capture=False)
    decision_path = run_dir / "out" / uid / "decision.json"
    decision = {}
    if decision_path.is_file():
        decision = json.loads(decision_path.read_text(encoding="utf-8"))
    status = "deferred" if decision.get("deferred") else "processed"
    _append_wiring(root_path, {"unit_id": uid, "status": status,
                               "t": time.time()})
    return {"unit_id": uid, "status": status, "decision": decision}


def backfill(units_dir, root=None, drafter=None) -> dict:
    """Find every closure under a units directory that has not been
    processed yet and process it.  Safe to re-run (idempotent)."""
    root_path = Path(root) if root else resolve_root()
    out = {"processed": [], "skipped": [], "errors": []}
    for cp in find_closures(units_dir):
        try:
            closure = json.loads(cp.read_text(encoding="utf-8"))
            uid = closure.get("unit_id")
            if not uid or _already_processed(root_path, uid):
                out["skipped"].append(str(cp))
                continue
            capture_closure(closure, cp, root=root_path)
            res = process_closure(cp, root=root_path, drafter=drafter)
            out["processed"].append(res)
        except Exception as e:  # noqa: BLE001
            out["errors"].append({"closure": str(cp),
                                  "error": f"{type(e).__name__}: {e}"})
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="command", required=True)
    p = sub.add_parser("process")
    p.add_argument("--closure", required=True)
    p.add_argument("--root")
    p.add_argument("--unit-type")
    p = sub.add_parser("drain")
    p.add_argument("--root")
    p = sub.add_parser("backfill")
    p.add_argument("--units-dir", required=True)
    p.add_argument("--root")
    a = ap.parse_args(argv)
    root = Path(a.root) if getattr(a, "root", None) else None
    if a.command == "process":
        cp = Path(a.closure)
        closure = json.loads(cp.read_text(encoding="utf-8"))
        capture_closure(closure, cp, root=root)
        out = process_closure(cp, root=root, unit_type=a.unit_type)
        print(json.dumps(out, ensure_ascii=False))
        return 0
    if a.command == "drain":
        out = drain_queue(root=root)
        print(json.dumps(out, ensure_ascii=False))
        return 0
    if a.command == "backfill":
        out = backfill(a.units_dir, root=root)
        print(json.dumps(out, ensure_ascii=False))
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
