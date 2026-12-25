"""WorkContract: the frozen answer to 'what does done mean?'."""
from __future__ import annotations

import copy
import hashlib
import json
import uuid
from typing import Any

from .classification import classify_request
from .models import TaskSize, WorkKind

DEFAULT_BUDGET: dict[str, Any] = {
    "max_wall_seconds": 3600.0,
    "max_tokens": 400_000,
    "max_seat_calls": 40,
    "max_artifact_bytes": 100 * 1024 * 1024,
    "max_rounds": 8,
    "max_issue_attempts": 5,
    "no_progress_limit": 3,
}

VALID_KINDS = {item.value for item in WorkKind}
VALID_SIZES = {item.value for item in TaskSize}


def canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def normalize_budget(raw: dict | None) -> dict:
    budget = dict(DEFAULT_BUDGET)
    if raw:
        for key, value in raw.items():
            if key not in DEFAULT_BUDGET:
                # Unknown budget knobs are rejected by validate_contract; keep
                # them here so the caller can see the error.
                budget[key] = value
            elif isinstance(value, bool) or not isinstance(value, (int, float)):
                budget[key] = value
            else:
                budget[key] = float(value) if key == "max_wall_seconds" else int(value)
    return budget


def normalize_contract(contract: dict) -> dict:
    c = copy.deepcopy(dict(contract or {}))
    for key in ("constraints", "allowed_paths", "approvals_required"):
        value = c.get(key)
        if value is None:
            c[key] = []
        elif isinstance(value, str):
            c[key] = [value]
    criteria = c.get("acceptance_criteria")
    if isinstance(criteria, str):
        c["acceptance_criteria"] = [criteria]
    c["budget"] = normalize_budget(c.get("budget"))
    return c


def validate_contract(contract: dict) -> list[str]:
    problems: list[str] = []
    if not isinstance(contract, dict):
        return ["contract is not an object"]
    for key in ("unit_id", "request_text", "goal"):
        value = contract.get(key)
        if not isinstance(value, str) or not value.strip():
            problems.append(f"{key} must be a non-empty string")
    criteria = contract.get("acceptance_criteria")
    if not isinstance(criteria, list) or not criteria:
        problems.append("acceptance_criteria must be a non-empty list")
    elif any(not isinstance(x, str) or not x.strip() for x in criteria):
        problems.append("every acceptance criterion must be a non-empty string")
    if contract.get("work_kind") not in VALID_KINDS:
        problems.append("work_kind is not one of the five supported templates")
    if contract.get("size") not in VALID_SIZES:
        problems.append("size is not small/normal/large")
    budget = contract.get("budget")
    if not isinstance(budget, dict):
        problems.append("budget must be an object")
    else:
        for key, default in DEFAULT_BUDGET.items():
            value = budget.get(key)
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                problems.append(f"budget.{key} must be a number")
            elif value <= 0:
                problems.append(f"budget.{key} must be positive")
        unknown = set(budget) - set(DEFAULT_BUDGET)
        if unknown:
            problems.append("unknown budget keys: " + ", ".join(sorted(unknown)))
    for key in ("constraints", "allowed_paths", "approvals_required"):
        value = contract.get(key)
        if not isinstance(value, list) or any(not isinstance(x, str) for x in value):
            problems.append(f"{key} must be a list of strings")
    return problems


def freeze_contract(contract: dict) -> tuple[dict, str]:
    """Return a normalized copy and its content hash.

    The hash excludes nothing but volatile fields: the caller freezes the
    contract once at intake.  Any later mutation produces a different hash and
    is rejected by verify_contract_hash.
    """
    normalized = normalize_contract(contract)
    problems = validate_contract(normalized)
    if problems:
        raise ValueError("invalid contract: " + "; ".join(problems))
    digest = sha256_text(canonical_json(normalized))
    return normalized, digest


def verify_contract_hash(contract: dict, expected: str) -> bool:
    try:
        return sha256_text(canonical_json(normalize_contract(contract))) == expected
    except Exception:
        return False


def make_contract(*, unit_id: str | None = None, request_text: str, goal: str,
                  acceptance_criteria: list[str], constraints: list[str] | None = None,
                  allowed_paths: list[str] | None = None, work_kind: str | None = None,
                  size: str | None = None, budget: dict | None = None,
                  approvals_required: list[str] | None = None,
                  extra: dict | None = None) -> tuple[dict, str]:
    """Build and freeze a contract, filling kind/size only when omitted.

    Host-supplied structured values are never silently replaced.  Missing
    required fields raise ValueError; HostGateway turns that into NeedInput.
    """
    unit_id = unit_id or f"unit-{uuid.uuid4().hex[:12]}"
    criteria = list(acceptance_criteria or [])
    if work_kind is None or size is None:
        cls = classify_request(request_text + "\n" + goal, criteria, allowed_paths)
        work_kind = work_kind or cls["work_kind"]
        size = size or cls["size"]
    contract = {
        "unit_id": unit_id,
        "request_text": request_text,
        "goal": goal,
        "acceptance_criteria": criteria,
        "constraints": list(constraints or []),
        "allowed_paths": list(allowed_paths or []),
        "work_kind": work_kind,
        "size": size,
        "budget": normalize_budget(budget),
        "approvals_required": list(approvals_required or []),
    }
    if extra:
        contract["extra"] = dict(extra)
    return freeze_contract(contract)
