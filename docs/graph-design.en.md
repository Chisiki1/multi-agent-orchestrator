# Graph and state design

## How state is held

The graph state (`V5State`) carries only identifiers, hashes, counters and short references. Bodies — plans, artifacts, verification results — live as files in the artifact store, and the state holds their references (path, SHA-256, byte count, kind). References are re-verified by hash whenever they are read back, so nothing has to trust a summary of the state. Store paths are contained inside the unit's directory; a path that escapes it is refused.

Each unit has its own place: under `units/<unit-id>/` sit the checkpoints, the artifacts, the working directory, `status.json` (a mirror of the state), `pending-decision.json` (a mirror of the pending decision), `stop_report.json` (on stop) and `result.json` (on close). At the state root, `events.jsonl` is an append-only event log for all units.

## Contracts and intake

An order is a JSON object: `unit_id` (optional), `request_text`, `goal`, `acceptance_criteria`, `constraints`, `allowed_paths`, `work_kind`, `size`, `budget`, `approvals_required`.

Intake normalizes the order and freezes it as a contract. Freezing means rendering the contract as canonical JSON and taking its SHA-256. The hash is re-verified before the unit starts; on a mismatch the unit pauses with the reason `contract_hash_mismatch`. An order missing `goal` or `acceptance_criteria` never starts: intake returns questions for the missing fields (`NeedInput`).

`work_kind` and `size` are used as given when the host supplies them as validated structured values, and otherwise chosen by the deterministic classification (see [Seats and roles](seats-and-roles.en.md#classification-selects-templates-not-models)). The `budget` keys are a fixed set (`max_tokens`, `max_seat_calls`, `max_wall_seconds`, `max_artifact_bytes`, `max_rounds`, `max_issue_attempts`, `no_progress_limit`); unknown keys are rejected.

## Stage composition and templates

The stage sequence is a template chosen by the kind of work:

- Investigation: plan → research questions (parallel) → synthesize → verify
- Implementation, review, operation, document: plan → work packages (parallel) → verify
- A small implementation skips the planning stage and builds a single work package directly from the contract

The planning stage writes the plan document and `responsibility.json` (each work package's write scope and the paths its artifacts may touch). Work packages are normalized, and packages whose declared write scopes overlap are coalesced into one before anything runs — a deterministic guard against parallel writes colliding. On rounds after a failed verification, planning receives the previous plan and the open issues as material.

## Verification and the issue ledger

The verifier seat receives only the artifact references and the frozen acceptance criteria, and returns structured JSON (`result` plus a list of `findings`, each with a reason and subjects). If the verifier's reply is not structured, or the seat itself fails, that is recorded as a finding in its own right (`unstructured_verification` / `verifier_seat_failed`) — never as a pass.

Findings are recorded in the issue ledger. An issue's key is a fingerprint (SHA-256) of its reason and its sorted subjects: the same finding raised again increments the same issue's attempt count instead of creating a new issue. A passing round resolves every open issue, but the attempt history stays in the record; a partial pass never resets an attempt count.

Escalation is a deterministic ladder. At 1 attempt the issue goes back to rework (dispatch); at 2 or more attempts below the cap it goes back to re-planning; at the cap (default `max_issue_attempts=5`) it goes to a host decision. Independently, consecutive rounds in which the number of open issues does not decrease (default `no_progress_limit=3`), the round cap (default `max_rounds=8`), and any budget excess each lead to a host decision or a stop.

## Interrupts: approval and host decisions

There are two kinds of interrupt:

- **Approval.** When the contract's `approvals_required` is non-empty, the unit stops after planning and before any work runs. The pending item has a stable identifier (`APV-` plus a hash of the unit and the contract hash) and two options, `approve` / `deny`. A denial closes the unit as aborted, with a result record (`result.json`).
- **Host decision.** Reached at the top of the escalation ladder, on no-progress rounds, or at the round cap. The options are `continue`, `design`, `organize` and `abort`, presented with the identifier and reason of the issue that triggered the decision. `abort` closes the unit as aborted; the other options return to work, with the triggering issue's attempt count restarted at 1 — an explicit act of the host, distinct from any reset by a partial pass, which never happens.

Both replies pass through strict parsing (`parse_decision`): the reply must be a mapping, its identifier must equal the pending item's exactly, the decision value must be in the typed option set, and a note must be a string. If any of these fails, the reply is not consumed; the unit pauses with the reason `invalid_host_decision` and the pending item stays pending.

## Budgets and stops

The budget is built from the contract's `budget` and is checked at every routing decision. If any dimension (tokens, seat calls, wall time, artifact bytes) is exceeded, the unit proceeds to the stop stage. The stop stage writes `stop_report.json` — unit, stage, round, stop reason, open issues, budget used, pending decision, artifact references — and leaves the unit paused. Stop reasons are coded: `contract_hash_mismatch`, `budget_exceeded:<dimension>`, `planner_seat_failed`, `synthesis_seat_failed`, `invalid_host_decision`, `no_pending_decision`, and others.

## Checkpoints and resume

Each unit has its own SQLite checkpoint file (`units/<unit-id>/checkpoints.sqlite`), with the unit ID as the thread ID. There are two resume paths: `resume` with a decision for an interrupt, and `resume_without_decision` for recovery after a crash. Checkpoints are valid across processes: a unit interrupted in one process can be resumed in another from the checkpoint alone. The pending decision is read from the checkpoint state; `pending-decision.json` is a mirror for the host to read.

## State transition diagram

```mermaid
stateDiagram-v2
    [*] --> intake
    intake --> plan: contract frozen
    intake --> stop: hash mismatch
    plan --> approval_gate: plan and responsibility record
    plan --> stop: planner seat failed / budget exceeded
    approval_gate --> dispatch: approved, or no approval required
    approval_gate --> close: denied (closed as aborted)
    approval_gate --> stop: invalid reply
    dispatch --> work_package: implementation and review kinds
    dispatch --> research_question: investigation kind
    work_package --> package_join
    research_question --> synthesize
    package_join --> verify
    synthesize --> verify
    synthesize --> stop: synthesis seat failed
    verify --> close: pass
    verify --> dispatch: issues, rework
    verify --> plan: issues, re-plan
    verify --> host_decision: top of ladder / no progress / round cap
    host_decision --> dispatch: continue, design, organize
    host_decision --> close: abort
    host_decision --> stop: invalid reply
    close --> [*]
    stop --> [*]
```
