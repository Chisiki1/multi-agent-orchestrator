"""Seat drivers: how the orchestrator talks to the agents in its seats.

A *seat* is a role slot.  What actually sits in it is an adapter:

- :class:`MockSeat` -- in-process scripted seat (examples and tests).
- :class:`CommandSeat` -- any CLI that takes a prompt on stdin and writes
  its answer to stdout.
- :class:`AcpSeatAdapter` -- an external agent process speaking the Agent
  Client Protocol (ACP).  This is the adapter a real deployment uses; the
  per-seat command line, extra arguments and environment come entirely
  from configuration, so no product or machine is baked into the code.

Every call follows the same discipline: own subprocess per call, stderr
to a file, a new process group per seat, an explicit environment
allowlist with a credential denylist on top, and a verbatim transcript of
every protocol message.  One call = initialize -> new session -> one
prompt -> shutdown, and the whole process tree is reaped afterwards.

The timeout defaults in this module (600 s per call, 120 s for ACP
connect/session setup) are initial values: callers pass explicit timeouts
(the graph passes its per-stage configuration), and a deployment tunes
them to its seats.  A call's timeout is a hard cap, not the cutoff by
itself: progress evidence (output, transcript growth, files changing
under the working directory) extends a call up to the cap, and a call
with no evidence for the configured idle interval is cut early.  A seat
may also declare a chain of routes in its configuration; a call advances
to the next route only when a failure is a usage-limit, authentication,
or billing failure, and the per-route outcome is recorded on the result
as ``route_attempts``.
"""
from __future__ import annotations

import asyncio
import dataclasses
import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

from config import RouteConfig, SeatConfig, get_config

def log(msg: str) -> None:
    sys.stderr.write(f"[seat {time.strftime('%H:%M:%S')}] {msg}\n")
    sys.stderr.flush()


# ---------------------------------------------------------------- environment
def build_env(seat: SeatConfig, *, extra: dict | None = None,
              cwd: Path | None = None,
              route_env: dict | None = None) -> dict[str, str]:
    """Build a seat process environment from an allowlist.

    The result contains only: PATH and HOME inherited from the parent
    process, a LANG default, the configured ``seat_env_defaults`` (where a
    deployment puts things like a telemetry opt-out for its seat tools),
    the variables named by the seat's allowlist, the active route's extra
    variables, and explicit per-call extras.  Anything else a deployment
    wants a seat to see — proxy variables included — goes through the
    allowlist.  If a forbidden (credential-shaped) variable would end up
    in the result, that is a configuration error and raises instead of
    leaking the credential to the seat.

    When ``cwd`` is given and git-ceiling pinning is enabled (the
    default), ``GIT_CEILING_DIRECTORIES`` is set to the seat's working
    directory: a seat process that invokes git then never discovers a
    repository above its own working directory.  The pin is applied last
    so it cannot be widened by the allowlist, and it is harmless when the
    working directory is not inside any git tree.  Set
    ``git_ceiling_enabled`` to false in the configuration to disable it.
    """
    cfg = get_config()
    home = Path(os.path.expanduser("~"))
    env = {"PATH": os.environ.get("PATH", ""), "HOME": str(home),
           "LANG": "C.UTF-8"}
    env.update(cfg.seat_env_defaults)
    for key in seat.env_allowlist:
        v = os.environ.get(key)
        if v:
            env[key] = v
    if route_env:
        env.update(route_env)
    if extra:
        env.update(extra)
    if cwd is not None and getattr(cfg, "git_ceiling_enabled", True):
        env["GIT_CEILING_DIRECTORIES"] = str(Path(cwd).resolve())
    forbidden = set(cfg.forbidden_env) | set(seat.env_denylist)
    leaked = sorted(set(env) & forbidden)
    if leaked:
        raise RuntimeError(f"forbidden env for seat {seat.name}: {leaked}")
    return env


def build_argv(seat: SeatConfig) -> list[str]:
    if not seat.command:
        raise ValueError(f"seat {seat.name}: no command configured")
    return [os.path.expanduser(c) for c in seat.command]


# ---------------------------------------------------------------- fallback chain
def routes_for(seat: SeatConfig) -> list[RouteConfig]:
    """The seat's declared route chain (a single default route if none)."""
    return list(seat.routes) or [RouteConfig(name="default")]


def seat_for_route(seat: SeatConfig, route: RouteConfig) -> SeatConfig:
    """The seat as seen by one route: route fields override, rest inherits."""
    if not route.command and not route.name:
        return seat
    return dataclasses.replace(
        seat, command=list(route.command) or list(seat.command), routes=[])


def failure_category(result: dict) -> str | None:
    """Classify a failed call's failure for the fallback chain.

    Returns one of the configured fallback categories (by default
    ``usage_limit`` / ``authentication`` / ``billing``) when the failure
    text matches that category's markers, else ``None``.  Only a non-None
    category advances a call to the next route; every other failure —
    including progress/hard timeouts — stays on the route where it failed.
    """
    if result.get("ok"):
        return None
    cfg = get_config()
    haystack = "\n".join(str(result.get(k) or "")
                         for k in ("error", "text")).lower()
    if not haystack.strip():
        return None
    for category, markers in (getattr(cfg, "fallback_markers", {}) or {}).items():
        if any(str(m).lower() in haystack for m in markers):
            return category
    return None


def _record_attempt(attempts: list[dict], route: RouteConfig,
                    result: dict) -> str | None:
    category = failure_category(result)
    attempts.append({"route": route.name, "model": route.model or None,
                     "ok": bool(result.get("ok")),
                     "failure_category": category,
                     "error": result.get("error")})
    result["route"] = route.name
    result["route_attempts"] = attempts
    result["fallback_used"] = len(attempts) > 1
    return category


# ---------------------------------------------------------------- progress evidence
def _idle_timeout_for(seat: SeatConfig) -> float:
    if seat.idle_timeout_seconds is not None:
        return float(seat.idle_timeout_seconds)
    return float(getattr(get_config(), "seat_idle_timeout_seconds", 300.0))


def _poll_interval() -> float:
    raw = float(getattr(get_config(), "seat_progress_poll_seconds", 1.0))
    return min(max(raw, 0.05), 5.0)


def _progress_snapshot(cwd: Path, watched: tuple[Path, ...] = (),
                       extra_counts: tuple[int, ...] = ()) -> tuple:
    """A comparable snapshot of progress evidence.

    Covers files under the seat's working directory (count, total size,
    newest mtime) plus the size/mtime of explicitly watched files (stdout
    captures, stderr logs, transcripts) and caller-supplied counters
    (e.g. streamed reply chunks).  Any change between two snapshots is
    progress; the snapshot's exact values are never interpreted.
    """
    count = 0
    total = 0
    latest = 0
    try:
        for root, _dirs, files in os.walk(cwd):
            for name in files:
                try:
                    st = os.stat(Path(root) / name)
                except OSError:
                    continue
                count += 1
                total += st.st_size
                latest = max(latest, st.st_mtime_ns)
    except OSError:
        pass
    watched_state = []
    for p in watched:
        try:
            st = Path(p).stat()
            watched_state.append((st.st_size, st.st_mtime_ns))
        except OSError:
            watched_state.append(None)
    return (count, total, latest, tuple(watched_state), tuple(extra_counts))


# ---------------------------------------------------------------- process tree
def pid_alive(pid: int) -> bool:
    return Path(f"/proc/{pid}").exists()


def process_tree(roots: list[int]) -> list[int]:
    """All pids in the process trees rooted at ``roots`` (via /proc)."""
    pm: dict[int, int] = {}
    for d in os.listdir("/proc"):
        if not d.isdigit():
            continue
        try:
            st = Path(f"/proc/{d}/stat").read_text()
        except OSError:
            continue
        rest = st.rsplit(")", 1)[-1].split()
        try:
            pm[int(d)] = int(rest[1])
        except (IndexError, ValueError):
            continue
    kids: dict[int, list[int]] = {}
    for p, pp in pm.items():
        kids.setdefault(pp, []).append(p)
    out: set[int] = set()
    stack = list(roots)
    while stack:
        p = stack.pop()
        if p in out:
            continue
        out.add(p)
        stack.extend(kids.get(p, []))
    return sorted(out)


def _signal(pid: int, sig: int, group: bool) -> None:
    try:
        os.killpg(pid, sig) if group else os.kill(pid, sig)
    except OSError:
        pass


# ---------------------------------------------------------------- mock seat
class MockSeat:
    """Scripted in-process seat.

    ``handler`` receives (seat_name, cwd, prompt) and returns the seat's
    reply text (it may create files under cwd, exactly like a real seat).
    Used by the examples and by tests of the graph itself.
    """

    def __init__(self, handler):
        self.handler = handler
        self.calls: list[dict] = []

    def call(self, seat_name: str, cwd: Path, prompt: str, **kwargs) -> dict:
        t0 = time.time()
        cwd = Path(cwd)
        cwd.mkdir(parents=True, exist_ok=True)
        self.calls.append({"seat": seat_name, "cwd": str(cwd), "prompt": prompt})
        try:
            text = self.handler(seat_name, cwd, prompt)
            return {"seat": seat_name, "ok": True, "text": text or "",
                    "usage": None, "seconds": time.time() - t0,
                    "error": None, "session_id": "mock",
                    "route": "default", "fallback_used": False,
                    "route_attempts": [{"route": "default", "model": None,
                                        "ok": True, "failure_category": None,
                                        "error": None}]}
        except Exception as e:  # noqa: BLE001
            err = f"{type(e).__name__}: {e}"
            return {"seat": seat_name, "ok": False, "text": "",
                    "usage": None, "seconds": time.time() - t0,
                    "error": err, "session_id": None,
                    "route": "default", "fallback_used": False,
                    "route_attempts": [{"route": "default", "model": None,
                                        "ok": False, "failure_category": None,
                                        "error": err}]}


# ---------------------------------------------------------------- command seat
class CommandSeat:
    """Drive any CLI: prompt on stdin, reply on stdout.

    The cutoff is progress-based, not a fixed number of seconds alone:
    while progress evidence (stdout bytes, stderr growth, files changing
    under the working directory) keeps arriving, the call may run up to
    ``timeout`` — the hard cap, kept as the safety bound.  When evidence
    has been absent for the seat's idle timeout, the call is cut early.
    Calls walk the seat's fallback route chain (see :func:`routes_for`).
    """

    def _call_once(self, seat: SeatConfig, route: RouteConfig, cwd: Path,
                   prompt: str, *, timeout: float,
                   stderr_path: Path | None) -> dict:
        route_seat = seat_for_route(seat, route)
        argv = build_argv(route_seat)
        env = build_env(route_seat, cwd=cwd, route_env=route.env)
        cwd.mkdir(parents=True, exist_ok=True)
        idle_timeout = _idle_timeout_for(seat)
        poll = _poll_interval()
        t0 = time.time()
        result = {"seat": seat.name, "ok": False, "text": "", "usage": None,
                  "seconds": 0.0, "error": None, "session_id": None}
        err_f = open(stderr_path, "wb") if stderr_path else None
        try:
            p = subprocess.Popen(
                argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=err_f if err_f is not None else subprocess.DEVNULL,
                text=True, cwd=str(cwd), env=env, start_new_session=True)
            chunks: list[str] = []

            def _read_stdout() -> None:
                try:
                    for chunk in iter(lambda: p.stdout.read(4096), ""):
                        chunks.append(chunk)
                except (OSError, ValueError):
                    pass

            def _write_stdin() -> None:
                try:
                    p.stdin.write(prompt)
                    p.stdin.close()
                except (OSError, ValueError):
                    pass

            reader = threading.Thread(target=_read_stdout, daemon=True)
            writer = threading.Thread(target=_write_stdin, daemon=True)
            reader.start()
            writer.start()
            watched = (Path(stderr_path),) if stderr_path else ()
            last_snap = _progress_snapshot(cwd, watched, (len(chunks),))
            last_progress = time.time()
            cut: str | None = None
            while p.poll() is None:
                time.sleep(poll)
                now = time.time()
                snap = _progress_snapshot(cwd, watched, (len(chunks),))
                if snap != last_snap:
                    last_snap = snap
                    last_progress = now
                if now - t0 >= timeout:
                    cut = f"hard timeout after {timeout:.0f}s"
                    break
                if idle_timeout > 0 and now - last_progress >= idle_timeout:
                    cut = (f"idle timeout: no progress evidence for "
                           f"{idle_timeout:.0f}s")
                    break
            if cut is not None:
                _signal(p.pid, signal.SIGKILL, group=True)
                try:
                    p.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    pass
                result["error"] = f"TimeoutError: {cut}"
            reader.join(timeout=5)
            result["text"] = "".join(chunks)
            if cut is None:
                result["ok"] = p.returncode == 0
            result["exit_code"] = p.returncode
        except Exception as e:  # noqa: BLE001
            result["error"] = f"{type(e).__name__}: {e}"
        finally:
            if err_f is not None:
                try:
                    err_f.close()
                except Exception:  # noqa: BLE001
                    pass
        result["seconds"] = time.time() - t0
        return result

    def call(self, seat: SeatConfig, cwd: Path, prompt: str, *,
             timeout: float = 600.0, stderr_path: Path | None = None) -> dict:
        cwd = Path(cwd)
        attempts: list[dict] = []
        tried: set[str] = set()
        result: dict = {}
        for route in routes_for(seat):
            if route.name in tried:  # a failed route is never retried
                continue
            tried.add(route.name)
            result = self._call_once(seat, route, cwd, prompt,
                                     timeout=timeout, stderr_path=stderr_path)
            category = _record_attempt(attempts, route, result)
            if result.get("ok") or category is None:
                break
            log(f"{seat.name}: route {route.name} failed ({category}); "
                f"advancing to the next route")
        return result


# ---------------------------------------------------------------- ACP seat
class _Transcript:
    """Verbatim JSONL transcript of protocol messages (both directions)."""

    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._f = open(path, "w", encoding="utf-8")

    def observer(self, event) -> None:
        from acp.connection import StreamDirection
        d = "out" if event.direction == StreamDirection.OUTGOING else "in"
        self._f.write(json.dumps({"dir": d, "t": time.time(),
                                  "msg": event.message}, ensure_ascii=False) + "\n")
        self._f.flush()

    def close(self) -> None:
        try:
            self._f.close()
        except Exception:  # noqa: BLE001
            pass


class _PermissionClient:
    """ACP client callbacks: collect the reply text, log every permission
    request, and answer allow-once (falling back to allow-always, then the
    first option, then deny).  Every decision is written to a permission
    log so an operator can audit what was auto-approved."""

    def __init__(self, perm_path: Path) -> None:
        self.chunks: list[str] = []
        self.tool_events: list[tuple] = []
        self._perm = open(perm_path, "a", encoding="utf-8")

    async def request_permission(self, session_id, tool_call, options, **kwargs):
        from acp.schema import (AllowedOutcome, DeniedOutcome,
                                RequestPermissionResponse)

        def od(o):
            if isinstance(o, dict):
                return {"optionId": o.get("optionId"), "kind": o.get("kind")}
            return {"optionId": getattr(o, "option_id", None),
                    "kind": getattr(o, "kind", None)}
        opts = [od(o) for o in (options or [])]
        chosen = next((o for o in opts if o["kind"] == "allow_once"), None) \
            or next((o for o in opts if o["kind"] == "allow_always"), None) \
            or (opts[0] if opts else None)
        self._perm.write(json.dumps({
            "t": time.time(), "session_id": session_id,
            "tool_call_id": getattr(tool_call, "tool_call_id", None),
            "title": getattr(tool_call, "title", None),
            "raw_input": getattr(tool_call, "raw_input", None),
            "options": opts, "decision": chosen,
        }, ensure_ascii=False) + "\n")
        self._perm.flush()
        if chosen is None:
            return RequestPermissionResponse(outcome=DeniedOutcome())
        return RequestPermissionResponse(
            outcome=AllowedOutcome(option_id=chosen["optionId"]))

    async def session_update(self, session_id, update, **kwargs):
        kind = getattr(update, "session_update", None)
        if kind == "agent_message_chunk":
            c = getattr(update, "content", None)
            t = getattr(c, "text", None) if c is not None else None
            if t:
                self.chunks.append(t)
        elif kind in ("tool_call", "tool_call_update"):
            self.tool_events.append((kind, getattr(update, "status", None),
                                     getattr(update, "title", None)))
        return None

    def close(self) -> None:
        try:
            self._perm.close()
        except Exception:  # noqa: BLE001
            pass


class AcpSeatAdapter:
    """Drive an ACP-speaking agent process for one call.

    Requires the ``agent-client-protocol`` package; the import is deferred
    so the rest of this module (and the mock/command seats) works without
    it.
    """

    async def _await_prompt(self, conn, session_id: str, prompt: str, *,
                            seat: SeatConfig, cwd: Path, client,
                            watched: tuple[Path, ...], started: float,
                            timeout: float):
        """Await one ACP prompt with a progress-based cutoff.

        Progress evidence — streamed reply chunks, tool events, transcript
        / stderr growth, files changing under the working directory —
        extends the call up to the hard ``timeout``; when evidence has
        been absent for the seat's idle timeout the prompt is cancelled.
        """
        idle_timeout = _idle_timeout_for(seat)
        poll = _poll_interval()
        task = asyncio.ensure_future(
            conn.prompt(session_id, [{"type": "text", "text": prompt}]))
        last_snap = _progress_snapshot(
            cwd, watched, (len(client.chunks), len(client.tool_events)))
        last_progress = time.time()
        try:
            while not task.done():
                await asyncio.wait({task}, timeout=poll)
                now = time.time()
                snap = _progress_snapshot(
                    cwd, watched,
                    (len(client.chunks), len(client.tool_events)))
                if snap != last_snap:
                    last_snap = snap
                    last_progress = now
                if now - started >= timeout:
                    task.cancel()
                    raise TimeoutError(
                        f"hard timeout after {timeout:.0f}s")
                if idle_timeout > 0 and now - last_progress >= idle_timeout:
                    task.cancel()
                    raise TimeoutError(
                        f"idle timeout: no progress evidence for "
                        f"{idle_timeout:.0f}s")
            return task.result()
        except asyncio.CancelledError:
            task.cancel()
            raise

    async def _run_once_async(self, seat: SeatConfig, route: RouteConfig,
                              cwd: Path, prompt: str,
                              transcript: Path, stderr_path: Path,
                              perm_path: Path, timeout: float,
                              pid_log: Path | None = None) -> dict:
        from acp import PROTOCOL_VERSION, connect_to_agent
        from acp.schema import (ClientCapabilities, Implementation)

        route_seat = seat_for_route(seat, route)
        env = build_env(route_seat, cwd=cwd, route_env=route.env)
        argv = build_argv(route_seat)
        stderr_path.parent.mkdir(parents=True, exist_ok=True)
        cwd.mkdir(parents=True, exist_ok=True)
        stderr_f = open(stderr_path, "wb")
        t0 = time.time()
        proc = await asyncio.create_subprocess_exec(
            *argv, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=stderr_f, cwd=str(cwd), env=env, start_new_session=True)
        if pid_log is not None:
            try:
                with open(pid_log, "a", encoding="utf-8") as f:
                    f.write(json.dumps({"pid": proc.pid, "seat": seat.name,
                                        "owner": os.getpid(), "cwd": str(cwd),
                                        "t": time.time()}) + "\n")
                    f.flush()
                    os.fsync(f.fileno())
            except OSError:
                pass
        tw = _Transcript(transcript)
        client = _PermissionClient(perm_path)
        result = {"seat": seat.name, "root_pid": proc.pid, "session_id": None,
                  "text": "", "usage": None, "seconds": 0.0, "ok": False,
                  "error": None}
        try:
            conn = connect_to_agent(client, proc.stdin, proc.stdout,
                                    observers=[tw.observer],
                                    use_unstable_protocol=True)
            await asyncio.wait_for(
                conn.initialize(
                    PROTOCOL_VERSION,
                    client_capabilities=ClientCapabilities(fs=None, terminal=None),
                    client_info=Implementation(
                        name="multi-agent-orchestrator",
                        title="Multi-Agent Orchestrator", version="0.1")),
                timeout=120)
            sess = await asyncio.wait_for(
                conn.new_session(cwd=str(cwd), mcp_servers=[]), timeout=120)
            result["session_id"] = getattr(sess, "session_id", None)
            resp = await self._await_prompt(
                conn, result["session_id"], prompt, seat=seat, cwd=cwd,
                client=client,
                watched=(transcript, stderr_path, perm_path),
                started=t0, timeout=timeout)
            usage = getattr(resp, "usage", None)
            if usage is not None:
                try:
                    result["usage"] = usage.model_dump(
                        mode="json", by_alias=True, exclude_none=True)
                except Exception:  # noqa: BLE001
                    result["usage"] = None
            result["ok"] = True
            try:
                await asyncio.wait_for(conn.close(), timeout=10)
            except Exception:  # noqa: BLE001
                pass
        except Exception as e:  # noqa: BLE001
            result["error"] = f"{type(e).__name__}: {e}"
            log(f"{seat.name}: call failed: {result['error']}")
        finally:
            result["text"] = "".join(client.chunks)
            result["seconds"] = time.time() - t0
            targets = [p for p in process_tree([proc.pid]) if pid_alive(p)] \
                if pid_alive(proc.pid) else []
            _signal(proc.pid, signal.SIGTERM, group=True)
            for p in targets:
                _signal(p, signal.SIGTERM, group=False)
            try:
                await asyncio.wait_for(proc.wait(), timeout=5)
            except asyncio.TimeoutError:
                pass
            for p in process_tree([proc.pid]) if pid_alive(proc.pid) else []:
                if pid_alive(p):
                    _signal(p, signal.SIGKILL, group=False)
            _signal(proc.pid, signal.SIGKILL, group=True)
            for p in targets:
                if pid_alive(p):
                    _signal(p, signal.SIGKILL, group=False)
            try:
                await asyncio.wait_for(proc.wait(), timeout=3)
            except asyncio.TimeoutError:
                pass
            tw.close()
            client.close()
            try:
                stderr_f.close()
            except Exception:  # noqa: BLE001
                pass
            result["exit_code"] = proc.returncode
        return result

    async def _run_async(self, seat: SeatConfig, cwd: Path, prompt: str,
                         transcript: Path, stderr_path: Path,
                         perm_path: Path, timeout: float,
                         pid_log: Path | None = None) -> dict:
        """Walk the seat's fallback route chain, one attempt per route."""
        attempts: list[dict] = []
        tried: set[str] = set()
        result: dict = {}
        for route in routes_for(seat):
            if route.name in tried:  # a failed route is never retried
                continue
            tried.add(route.name)
            result = await self._run_once_async(
                seat, route, cwd, prompt, transcript, stderr_path, perm_path,
                timeout, pid_log)
            category = _record_attempt(attempts, route, result)
            if result.get("ok") or category is None:
                break
            log(f"{seat.name}: route {route.name} failed ({category}); "
                f"advancing to the next route")
        return result

    def call(self, seat: SeatConfig, cwd: Path, prompt: str, *,
             transcript: Path, stderr_path: Path, perm_path: Path,
             timeout: float = 600.0, pid_log: Path | None = None) -> dict:
        return asyncio.run(self._run_async(
            seat, cwd, prompt, transcript, stderr_path, perm_path, timeout,
            pid_log))


def run_seat(seat_name: str, cwd: Path, prompt: str, *,
             transcript: Path | None = None, stderr_path: Path | None = None,
             perm_path: Path | None = None, timeout: float = 600.0,
             pid_log: Path | None = None, mock_handler=None) -> dict:
    """Dispatch one seat call through the adapter for the seat's kind."""
    cfg = get_config()
    seat = cfg.seat(seat_name)
    cwd = Path(cwd)
    if seat.kind == "mock":
        if mock_handler is None:
            raise ValueError(f"seat {seat_name} is a mock seat but no "
                             "mock_handler was provided")
        return MockSeat(mock_handler).call(seat_name, cwd, prompt)
    if seat.kind == "command":
        return CommandSeat().call(seat, cwd, prompt, timeout=timeout,
                                  stderr_path=stderr_path)
    if seat.kind == "acp":
        base = cwd / ".seat-work"
        return AcpSeatAdapter().call(
            seat, cwd, prompt,
            transcript=transcript or (base / "transcript.jsonl"),
            stderr_path=stderr_path or (base / "stderr.log"),
            perm_path=perm_path or (base / "permission-log.jsonl"),
            timeout=timeout, pid_log=pid_log)
    raise ValueError(f"unknown seat kind: {seat.kind!r}")
