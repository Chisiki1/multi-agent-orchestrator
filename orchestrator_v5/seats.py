"""Seat runtimes: a tiny protocol, a scripted runtime for tests, and an adapter
for an external ACP seat driver."""
from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any, Callable, Protocol

from .models import SeatResult, normalize_usage


class SeatRuntime(Protocol):
    def call(self, role: str, prompt: str, cwd: Path, meta: dict | None = None) -> SeatResult: ...


class ScriptedSeat:
    """Deterministic seat runtime for tests and the evaluation harness."""

    def __init__(self, responses: dict[str, list[Any]] | Callable[[str, str, dict], Any]):
        self._responses = responses if callable(responses) else {
            k: list(v) for k, v in responses.items()
        }
        self.calls: list[dict] = []

    @staticmethod
    def _coerce(item: Any) -> SeatResult:
        if isinstance(item, SeatResult):
            return item
        if isinstance(item, str):
            return SeatResult(text=item)
        if isinstance(item, dict):
            return SeatResult(
                text=str(item.get("text", "")),
                ok=bool(item.get("ok", True)),
                usage=dict(item.get("usage") or {}),
                meta=dict(item.get("meta") or {}),
                exit_code=item.get("exit_code", 0),
            )
        raise TypeError(f"unsupported scripted seat response: {type(item).__name__}")

    def call(self, role: str, prompt: str, cwd: Path, meta: dict | None = None) -> SeatResult:
        info = {"role": role, "prompt": prompt, "cwd": str(cwd), "meta": dict(meta or {})}
        self.calls.append(info)
        if callable(self._responses):
            return self._coerce(self._responses(role, prompt, info["meta"]))
        queue = self._responses.get(role)
        if not queue:
            raise RuntimeError(f"ScriptedSeat has no response left for role={role}")
        return self._coerce(queue.pop(0))


class LegacySeatAdapter:
    """Call an external ACP seat driver in a deployment.

    The driver is a Python module named ``seat`` exposing
    ``run_seat(seat, cwd, prompt, transcript, stderr, permissions_log, ...)``
    and returning a mapping with ``text``, ``exit_code`` and ``usage`` keys.
    This adapter intentionally imports that module lazily so unit tests do
    not need ACP/Unix-only modules.  The v5 kernel never depends on the
    driver's own graph or state schema.
    """

    def __init__(self, src_dir: str | os.PathLike, seat_plan: dict,
                 unit_dir: str | os.PathLike, route: str = "default"):
        self.src_dir = Path(src_dir).resolve()
        self.seat_plan = seat_plan
        self.unit_dir = Path(unit_dir)
        self.route = route
        self._n = 0

    def call(self, role: str, prompt: str, cwd: Path, meta: dict | None = None) -> SeatResult:
        src = str(self.src_dir)
        if src not in sys.path:
            sys.path.insert(0, src)
        import seat  # type: ignore

        profile = self.seat_plan[role]
        self._n += 1
        tag = f"{role}_{self._n}"
        transcript = self.unit_dir / "transcripts" / f"{tag}.jsonl"
        stderr = self.unit_dir / "transcripts" / f"{tag}.stderr.log"
        transcript.parent.mkdir(parents=True, exist_ok=True)
        res = seat.run_seat(
            profile.seat, Path(cwd), prompt, transcript, stderr,
            self.unit_dir / "permissions.jsonl",
            pid_log=self.unit_dir / "seat-pids.jsonl",
            evidence_path=transcript.with_suffix(".liveness.jsonl"),
            route=self.route,
        )
        return SeatResult(
            text=str(res.get("text") or ""),
            ok=res.get("exit_code") in (0, None) and not res.get("timed_out")
            and not res.get("stalled"),
            usage=normalize_usage(res.get("usage")),
            meta=dict(res),
            exit_code=res.get("exit_code"),
        )
