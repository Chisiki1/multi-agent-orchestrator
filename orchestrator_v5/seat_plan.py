"""Fixed role -> model assignment.

There is deliberately no per-request model router.  The seat plan is selected
once from configuration and validated before a run.  Changing a model means
editing this plan (and re-running the evaluation suite), not asking a model at
runtime to pick its own model.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

from .models import Role, SeatProfile

# Illustrative values only: a deployment supplies its own seat plan as a
# JSON file (see examples/seat_plan.example.json) through the
# ORCH_V5_SEAT_PLAN environment variable or the --seat-plan CLI option.
DEFAULT_SEAT_PLAN: dict[str, dict] = {
    Role.PLANNER.value: {
        "seat": "agent-cli-planner",
        "model": "example-model-planner",
        "reasoning_effort": "high",
        "timeout_seconds": 900,
    },
    Role.IMPLEMENTER.value: {
        "seat": "agent-cli-implementer",
        "model": "example-model-implementer",
        "reasoning_effort": "high",
        "timeout_seconds": 900,
    },
    Role.VERIFIER.value: {
        "seat": "agent-cli-verifier",
        "model": "example-model-verifier",
        "reasoning_effort": "high",
        "timeout_seconds": 900,
    },
    Role.RESEARCHER.value: {
        "seat": "agent-cli-researcher",
        "model": "example-model-researcher",
        "reasoning_effort": "medium",
        "timeout_seconds": 600,
    },
    Role.DISTILLER.value: {
        "seat": "agent-cli-distiller",
        "model": "example-model-distiller",
        "reasoning_effort": "low",
        "timeout_seconds": 300,
    },
}

REQUIRED_ROLES = tuple(role.value for role in Role)


def load_seat_plan(path: str | os.PathLike | None = None) -> dict[str, SeatProfile]:
    if path is None:
        path = os.environ.get("ORCH_V5_SEAT_PLAN")
    raw = DEFAULT_SEAT_PLAN
    if path:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("seat plan must be an object")
    out: dict[str, SeatProfile] = {}
    for role in REQUIRED_ROLES:
        item = raw.get(role)
        if not isinstance(item, dict):
            raise ValueError(f"seat plan is missing role {role}")
        out[role] = SeatProfile(
            role=role,
            seat=str(item["seat"]),
            model=str(item["model"]),
            reasoning_effort=str(item.get("reasoning_effort", "high")),
            timeout_seconds=int(item.get("timeout_seconds", 900)),
        )
    return out
