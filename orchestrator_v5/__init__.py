"""Orchestrator v5: a thin, deterministic kernel for long-running multi-model work.

It deliberately keeps the durable state small and puts contracts, routing,
budgets, ownership, and stop conditions in code.
"""
from .contracts import freeze_contract, make_contract, validate_contract, verify_contract_hash
from .models import TaskSize, WorkKind
from .runtime import OrchestratorV5, RunOutcome

__all__ = [
    "OrchestratorV5",
    "RunOutcome",
    "TaskSize",
    "WorkKind",
    "freeze_contract",
    "make_contract",
    "validate_contract",
    "verify_contract_hash",
]
