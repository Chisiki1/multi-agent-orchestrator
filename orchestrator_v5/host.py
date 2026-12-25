"""The narrow boundary between a (possibly weak) host model and the kernel."""
from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Any

from .contracts import make_contract, validate_contract
from .models import HostDecision

DECISIONS = ("approve", "deny", "continue", "design", "organize", "abort")


@dataclass
class IntakeResult:
    ok: bool
    contract: dict | None = None
    contract_hash: str | None = None
    questions: list[dict] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "ok": self.ok,
            "contract": self.contract,
            "contract_hash": self.contract_hash,
            "questions": self.questions,
            "errors": self.errors,
        }


def _question(field: str, text: str) -> dict:
    return {"field": field, "question": text}


class HostGateway:
    """Validate host orders and host decisions.

    The host is allowed to supply human intent and approvals.  It is not
    allowed to choose stages, stop conditions, model ids, or owners.
    """

    def submit(self, order: dict, *, unit_id: str | None = None) -> IntakeResult:
        if not isinstance(order, dict):
            return IntakeResult(ok=False, errors=["order must be a JSON object"])
        request_text = order.get("request_text", order.get("request"))
        goal = order.get("goal")
        criteria = order.get("acceptance_criteria")
        questions: list[dict] = []
        if not isinstance(request_text, str) or not request_text.strip():
            questions.append(_question("request_text", "元の依頼文をそのまま教えてください"))
        if not isinstance(goal, str) or not goal.strip():
            questions.append(_question("goal", "この依頼で何を達成したら完了か教えてください"))
        if not isinstance(criteria, list) or not criteria:
            questions.append(_question("acceptance_criteria", "完了を判定する条件を1つ以上教えてください"))
        elif any(not isinstance(x, str) or not x.strip() for x in criteria):
            questions.append(_question("acceptance_criteria", "受け入れ条件は空でない文字列にしてください"))
        if questions:
            return IntakeResult(ok=False, questions=questions)
        try:
            contract, digest = make_contract(
                unit_id=unit_id or f"unit-{uuid.uuid4().hex[:12]}",
                request_text=request_text,
                goal=goal,
                acceptance_criteria=list(criteria),
                constraints=order.get("constraints") or [],
                allowed_paths=order.get("allowed_paths") or [],
                work_kind=order.get("work_kind"),
                size=order.get("size"),
                budget=order.get("budget"),
                approvals_required=order.get("approvals_required") or [],
                extra=order.get("extra"),
            )
        except ValueError as exc:
            return IntakeResult(ok=False, errors=[str(exc)])
        problems = validate_contract(contract)
        if problems:
            return IntakeResult(ok=False, errors=problems)
        return IntakeResult(ok=True, contract=contract, contract_hash=digest)

    @staticmethod
    def parse_decision(reply: Any, pending_id: str,
                       allowed: tuple[str, ...] | None = None) -> HostDecision | None:
        if not isinstance(reply, dict):
            return None
        rid = reply.get("id")
        decision = reply.get("decision")
        if not isinstance(rid, str) or rid != pending_id:
            return None
        if not isinstance(decision, str) or decision not in DECISIONS:
            return None
        if allowed is not None and decision not in allowed:
            return None
        note = reply.get("note")
        if note is not None and not isinstance(note, str):
            return None
        return HostDecision(id=rid, decision=decision, note=note or "")

    @staticmethod
    def decision_payload(*, kind: str, reason: str, options: list[str],
                         facts: dict | None = None) -> dict:
        return {
            "kind": kind,
            "id": f"DEC-{uuid.uuid4().hex[:12]}",
            "reason": reason,
            "options": list(options),
            "facts": dict(facts or {}),
        }

    @staticmethod
    def status_view(state: dict) -> dict:
        """A one-screen status object safe to show to the host."""
        issues = state.get("issues") or {}
        open_issues = [v for v in issues.values() if isinstance(v, dict)
                       and v.get("status") == "open"]
        return {
            "unit_id": state.get("unit_id"),
            "stage": state.get("stage"),
            "status": state.get("status", "running"),
            "round": state.get("round", 1),
            "work_kind": state.get("work_kind"),
            "size": state.get("task_size"),
            "open_issues": len(open_issues),
            "stop_reason": state.get("stop_reason"),
            "next": (state.get("pending_decision") or {}).get("options") or [],
        }
