# Multi-Agent Orchestrator

A thin, deterministic kernel for running long multi-model work units, with frozen contracts, evidence-based verification, and resumable checkpoints.

[日本語版 README](README.ja.md)

![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)
![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-blue.svg)

The unit of work is a single order. The order is frozen into a contract before anything runs; models then work inside that contract as replaceable seats, and a separate verifier judges the artifacts against the frozen acceptance criteria. Progress, budgets, approvals and stops are decided by deterministic code, not by a model's judgment: when a unit stops, it stops with a report that says why, what is still open, and what decision is needed.

Three ideas carry the design:

- **Freeze the order before the work.** The contract (goal, acceptance criteria, allowed paths, budget, operations that need approval) is normalized and hashed at intake. If the hash no longer matches, the unit refuses to start; if the goal or the criteria are missing, intake returns questions instead of starting.
- **Verify against the contract, escalate by the ledger.** A verifier seat judges artifacts against the frozen criteria. Findings are recorded in an issue ledger keyed by a stable fingerprint; attempt counts are never reset by a partial pass, and escalation follows a fixed ladder — rework, re-plan, then a host decision — with budgets, a round cap and no-progress detection as independent stops.
- **Keep the state thin and the artifacts hashed.** The graph state carries identifiers, hashes, counters and short references only. Bodies live in an artifact store and are re-verified by hash, so a unit can be resumed, audited and handed over without trusting anyone's summary of it.

## Quickstart

Python 3.12 or later. From the repository root:

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

# Protocol-level checks (no graph run, no external service)
python examples/selftest.py
# ... ends with: SELFTEST OK: all checks passed

# A full unit cycle with scripted seats, including the approval interrupt
python examples/minimal_run.py
# ... ends with: OK: full cycle completed under ...

# The regression gate: the test suite plus the offline evaluation
bash scripts/run_v5_gate.sh
```

An order is a JSON object (see [examples/order.example.json](examples/order.example.json)); a seat plan is a JSON object too (see [examples/seat_plan.example.json](examples/seat_plan.example.json)). Both are read by the same loaders the kernel itself uses:

```bash
python -m orchestrator_v5 eval --root ./eval-state --out eval.json
python -m orchestrator_v5 status --root ./state --unit-id <unit-id>
# Running a unit needs a seat driver supplied by the deployment
# (a directory containing a `seat` module — see Seats and roles):
python -m orchestrator_v5 run --order order.json --root ./state --src-dir ./driver
```

## Key Features

1. **Frozen contracts.** An order is normalized and frozen into a contract with a content hash. Intake re-verifies the hash before starting, and a missing goal or acceptance criteria produces questions, not a guess. See [Graph and state design](docs/graph-design.en.md#contracts-and-intake).
2. **Approval only where the contract asks.** Operations listed in the contract's `approvals_required` stop at an approval interrupt after planning and before any work runs. A reply is consumed only when its identifier matches the pending item exactly and its value is one of the typed options: a denial closes the unit as aborted with a result record, and an invalid reply (wrong identifier, out-of-set value, free text) is not consumed at all — the unit pauses with a stop report and the item stays pending. See [Graph and state design](docs/graph-design.en.md#interrupts-approval-and-host-decisions).
3. **An issue ledger that does not forget.** Verification findings are keyed by a stable fingerprint of their reason and subjects. A partial pass never resets an issue's attempt count, and the escalation ladder — rework, re-plan, host decision — is deterministic. See [Graph and state design](docs/graph-design.en.md#verification-and-the-issue-ledger).
4. **Independent verification against the frozen criteria.** The verifier judges artifact references (path plus SHA-256) against the contract's acceptance criteria and returns structured findings; an unstructured or failed verifier reply is itself recorded as a finding, never as a pass. See [Graph and state design](docs/graph-design.en.md#verification-and-the-issue-ledger).
5. **Per-unit budgets that stop, not loop.** Tokens, seat calls, wall time, artifact bytes and rounds are bounded per unit. Exceeding any of them pauses the unit and writes `stop_report.json` with the reason, the open issues and the pending decision. See [Operations](docs/operations.en.md#budgets-and-stop-reports).
6. **Thin state, hashed artifacts.** Graph state holds IDs, hashes, counters and short references; bodies are stored as files with SHA-256 references that are re-verified on read, and store paths cannot escape the unit directory. See [Graph and state design](docs/graph-design.en.md#how-state-is-held).
7. **Fixed seats per role.** Each role's model is fixed by a validated seat plan; there is no per-request model router and no model self-selection. Intake classification is a deterministic keyword rule set (Japanese and English) that selects a workflow template — never a model. See [Seats and roles](docs/seats-and-roles.en.md#the-fixed-seat-plan).
8. **Templates per kind of work.** Investigation fans out to parallel research questions and synthesizes the answers; implementation and review run parallel work packages whose declared write scopes are validated first, with overlapping scopes coalesced into a single package before anything runs. Small implementations skip the planning step. See [Graph and state design](docs/graph-design.en.md#stage-composition-and-templates).
9. **Liveness from heartbeat files.** Every stage writes a heartbeat; the watchdog judges a unit stale from the age of its heartbeat file and excludes finished units, never trusting a "running" flag alone. See [Operations](docs/operations.en.md#liveness).
10. **Knowledge captured at the exit, inert until promoted.** At closure, still-open issues become playbook candidates, with the unit's artifact paths attached as evidence references. A candidate affects nothing until a caller explicitly promotes it — the promotion and its recorded reason stay in the entry — and at most three relevant entries are injected into a later unit's planning. The kernel keeps no effect counters and claims no measured learning effect. See [Self-improvement loop](docs/self-improvement.en.md).
11. **Resume across processes.** Each unit has its own SQLite checkpoint file. A unit interrupted in one process — for an approval, a host decision, or a crash — resumes in another process from the checkpoint alone. See [Graph and state design](docs/graph-design.en.md#checkpoints-and-resume).
12. **Usage counted once.** Seat drivers may report usage in their own vocabulary (for example camelCase `totalTokens`); the adapter normalizes it at the boundary, and the token total prefers the explicit total — never the total plus its parts. Regression tests pin both the driver-vocabulary shape and the shape that would double-count. See [Seats and roles](docs/seats-and-roles.en.md#the-seat-interface).

## Overview

```mermaid
flowchart TD
    A["Order (JSON)"] --> B["Intake: freeze the contract<br/>(hash check; missing fields become questions)"]
    B --> C["Plan: packages or research questions<br/>(responsibility record; playbook injection)"]
    C --> D{"Contract lists<br/>approvals_required?"}
    D -- yes --> E["Approval interrupt<br/>(typed reply, exact identifier)"]
    E -- approve --> F["Dispatch"]
    E -- deny --> Y["Close as aborted<br/>(result record)"]
    D -- no --> F
    F --> G["Work packages / research<br/>(parallel; write scopes validated)"]
    G --> H["Verify against the frozen criteria"]
    H -- pass --> I["Close: result record,<br/>knowledge candidates captured"]
    H -- fail --> J["Issue ledger"]
    J --> K{"Escalation ladder"}
    K -- rework --> F
    K -- re-plan --> C
    K -- attempts / rounds / budget / no progress --> L["Host decision interrupt<br/>(continue / design / organize / abort)"]
    L -- continue, design, organize --> F
    L -- abort --> Z
```

## Documents

| Document | Contents |
| --- | --- |
| [Graph and state design](docs/graph-design.en.md) ([日本語](docs/graph-design.md)) | How state is held, contracts and intake, stage composition and templates, verification and the issue ledger, interrupts, budgets, checkpoints and resume, the state transition diagram |
| [Seats and roles](docs/seats-and-roles.en.md) ([日本語](docs/seats-and-roles.md)) | The five roles, the fixed seat plan, classification as template selection, the seat interface and usage normalization, the scripted seat, the external-driver adapter, the scope of route fallback |
| [Self-improvement loop](docs/self-improvement.en.md) ([日本語](docs/self-improvement.md)) | The two layers (event log and playbook), candidate capture at close, promotion and retirement, injection into planning, what is deliberately not measured |
| [Update policy](docs/update-policy.en.md) ([日本語](docs/update-policy.md)) | Pinning the foundation's versions, the diff audit before a raise, telemetry always off, the premise check when versions move |
| [Operations](docs/operations.en.md) ([日本語](docs/operations.md)) | Liveness from heartbeat files, budgets and stop reports, reading a unit's state, the scope of progress visibility, idempotency |

## Code

The kernel is the `orchestrator_v5` package (19 modules, about 2,600 lines). The load-bearing modules:

- `graph.py` — the stage graph: intake, plan, approval gate, dispatch, work/research, join, verify, host decision, close, stop
- `contracts.py` — contract freezing and hash verification; budget key validation
- `ledger.py` — the issue ledger: fingerprints, attempt counts, the escalation ladder
- `host.py` — the host gateway: order validation and strict decision parsing
- `store.py` — the artifact store: SHA-256 references, verification, path containment
- `seat_plan.py` / `seats.py` — the fixed seat plan and the seat runtimes (scripted seat, external-driver adapter, usage normalization in `models.py`)
- `runtime.py` — per-unit checkpoints, start / resume / status, transient-error retry
- `watchdog.py` / `knowledge.py` / `evaluation.py` — heartbeat liveness, the playbook, the offline evaluation harness

`tests/` holds the test suite (38 tests) and `scripts/run_v5_gate.sh` runs the suite plus the offline evaluation (5 cases) as one gate.

## Status

- Verified scope: the test suite and the offline evaluation run without any external service and pass as shipped (`bash scripts/run_v5_gate.sh`). The foundation is pinned in `requirements.txt`: LangGraph 1.3.5 and langgraph-checkpoint-sqlite 3.2.0 on Python 3.12+.
- Driving real agent products requires a seat driver supplied by the deployment (a module named `seat` with the interface described in [Seats and roles](docs/seats-and-roles.en.md#adapter-for-an-external-acp-seat-driver)); the kernel ships the adapter and the scripted seat used by the tests and the evaluation.
- Stated plainly, this version does not include: a multi-route seat fallback chain (only transient-error retry is built in), an operations-window or chat integration, or a push notification channel — progress is visible through the state files and the CLI status. This repository states no comparative benchmark numbers; its reproducible gate is the test suite and the offline evaluation.

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md).

## License

MIT — see [LICENSE](LICENSE).
