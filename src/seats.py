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
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

from config import SeatConfig, get_config

# Environment keys always carried over when present (proxy settings are
# deployment-specific but harmless to forward explicitly).
_PROXY_KEYS = ("HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "ALL_PROXY",
               "http_proxy", "https_proxy", "no_proxy", "all_proxy")


def log(msg: str) -> None:
    sys.stderr.write(f"[seat {time.strftime('%H:%M:%S')}] {msg}\n")
    sys.stderr.flush()


# ---------------------------------------------------------------- environment
def build_env(seat: SeatConfig, *, extra: dict | None = None) -> dict[str, str]:
    """Build a seat process environment from an allowlist.

    Only PATH/HOME/LANG, the seat's configured allowlist, proxy variables,
    and explicit extras are passed.  If a forbidden (credential-shaped)
    variable would end up in the result, that is a configuration error and
    raises instead of leaking the credential to the seat.
    """
    cfg = get_config()
    home = Path(os.path.expanduser("~"))
    path = os.pathsep.join([str(home / ".local" / "bin"),
                            os.path.dirname(shutil.which("node") or "/usr/bin/node"),
                            "/usr/local/bin", "/usr/bin", "/bin"])
    env = {"PATH": path, "HOME": str(home), "LANG": "C.UTF-8",
           "DISABLE_TELEMETRY": "1", "DO_NOT_TRACK": "1"}
    for key in seat.env_allowlist:
        v = os.environ.get(key)
        if v:
            env[key] = v
    for key in _PROXY_KEYS:
        v = os.environ.get(key)
        if v:
            env[key] = v
    if extra:
        env.update(extra)
    forbidden = set(cfg.forbidden_env) | set(seat.env_denylist)
    leaked = sorted(set(env) & forbidden)
    if leaked:
        raise RuntimeError(f"forbidden env for seat {seat.name}: {leaked}")
    return env


def build_argv(seat: SeatConfig) -> list[str]:
    if not seat.command:
        raise ValueError(f"seat {seat.name}: no command configured")
    return [os.path.expanduser(c) for c in seat.command]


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
                    "error": None, "session_id": "mock"}
        except Exception as e:  # noqa: BLE001
            return {"seat": seat_name, "ok": False, "text": "",
                    "usage": None, "seconds": time.time() - t0,
                    "error": f"{type(e).__name__}: {e}", "session_id": None}


# ---------------------------------------------------------------- command seat
class CommandSeat:
    """Drive any CLI: prompt on stdin, reply on stdout."""

    def call(self, seat: SeatConfig, cwd: Path, prompt: str, *,
             timeout: float = 600.0, stderr_path: Path | None = None) -> dict:
        argv = build_argv(seat)
        env = build_env(seat)
        cwd = Path(cwd)
        cwd.mkdir(parents=True, exist_ok=True)
        t0 = time.time()
        result = {"seat": seat.name, "ok": False, "text": "", "usage": None,
                  "seconds": 0.0, "error": None, "session_id": None}
        try:
            with open(stderr_path, "wb") if stderr_path else subprocess.DEVNULL as err:
                p = subprocess.run(argv, input=prompt, capture_output=False,
                                   stdout=subprocess.PIPE, stderr=err,
                                   text=True, cwd=str(cwd), env=env,
                                   timeout=timeout, start_new_session=True)
            result["text"] = p.stdout or ""
            result["ok"] = p.returncode == 0
            result["exit_code"] = p.returncode
        except Exception as e:  # noqa: BLE001
            result["error"] = f"{type(e).__name__}: {e}"
        result["seconds"] = time.time() - t0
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

    async def _run_async(self, seat: SeatConfig, cwd: Path, prompt: str,
                         transcript: Path, stderr_path: Path,
                         perm_path: Path, timeout: float,
                         pid_log: Path | None = None) -> dict:
        from acp import PROTOCOL_VERSION, connect_to_agent
        from acp.schema import (ClientCapabilities, Implementation)

        env = build_env(seat)
        argv = build_argv(seat)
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
            resp = await asyncio.wait_for(
                conn.prompt(result["session_id"],
                            [{"type": "text", "text": prompt}]),
                timeout=timeout)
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
        base = cwd / ".seat-io"
        return AcpSeatAdapter().call(
            seat, cwd, prompt,
            transcript=transcript or (base / "transcript.jsonl"),
            stderr_path=stderr_path or (base / "stderr.log"),
            perm_path=perm_path or (base / "permissions.jsonl"),
            timeout=timeout, pid_log=pid_log)
    raise ValueError(f"unknown seat kind: {seat.kind!r}")
