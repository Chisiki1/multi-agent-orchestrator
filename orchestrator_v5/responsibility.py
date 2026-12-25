"""Ownership map: every package/path has exactly one owner.

The file is written at plan time.  The kernel refuses overlapping write paths
(by coalescing packages), and close requires unresolved issues to be visible.
"""
from __future__ import annotations

from typing import Any


def build_responsibility(contract: dict, packages: list[dict] | None = None,
                         questions: list[dict] | None = None,
                         work_kind: str = "implementation") -> dict:
    if work_kind == "investigation":
        return {
            "unit_id": contract.get("unit_id"),
            "work_kind": work_kind,
            "questions": {str(q.get("id")): {"owner": "researcher"}
                          for q in (questions or [])},
            "packages": {},
            "path_owners": {},
            "decision_owner": "deterministic_kernel",
            "verification_owner": "verifier",
            "external_action_owner": "host_gateway",
        }
    packages = packages or []
    pkg_map: dict[str, dict] = {}
    path_owners: dict[str, str] = {}
    for p in packages:
        pid = str(p.get("id"))
        paths = [str(x) for x in (p.get("paths") or [])]
        pkg_map[pid] = {"owner": "implementer", "paths": paths}
        for path in paths:
            path_owners[path] = pid
    return {
        "unit_id": contract.get("unit_id"),
        "work_kind": work_kind,
        "packages": pkg_map,
        "path_owners": path_owners,
        "questions": {},
        "decision_owner": "deterministic_kernel",
        "verification_owner": "verifier",
        "external_action_owner": "host_gateway",
    }
