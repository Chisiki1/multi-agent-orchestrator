# Multi-Agent Orchestrator (multi-agent-orchestrator)

Design of a multi-agent orchestrator that enforces role division, remands, approval, and self-improvement through mechanical gates rather than conventions

**English** | [日本語](README.ja.md)

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-blue.svg)](https://www.python.org/downloads/)
[![CI](https://github.com/Chisiki1/multi-agent-orchestrator/actions/workflows/ci.yml/badge.svg)](https://github.com/Chisiki1/multi-agent-orchestrator/actions/workflows/ci.yml)

This is a set of design documents and a reference implementation for an orchestrator that assigns roles to multiple LLM agents and carries one unit of work through a chain of stages — intake, organization, design, implementation, verification, closure — to completion.

Three ideas sit at the center:

- **Divide by role, connect by structure.** Design, implementation, organization, and judgment are assigned to separate seats (agents). Flow, remands, dissent, and approval between seats are defined as graph structure. The next step is decided by the structure, not by how the conversation happens to go.
- **Do deterministically whatever can be done deterministically.** Counting, collation, and format validation are implemented as code, not delegated to an LLM. A seat's work is limited to what requires interpreting intent, meaning, and sufficiency.
- **Capture learning at the exit, promote it only with evidence.** Learning is captured when a unit closes, and only corroborated items are distributed to later units. Capture is synchronous and deterministic; drafting proposals goes to a deferred queue, so a seat's response never blocks closure.

## Quickstart

Requires Python 3.12+. The reference implementation runs end to end with mock seats — no external service is required.

Create and activate a virtual environment first:

```bash
python3 -m venv .venv
source .venv/bin/activate       # Windows: .venv\Scripts\activate
pip install -r requirements.txt
python examples/selftest.py     # protocol-level checks
python examples/minimal_run.py  # a full unit cycle with mock seats
```

If your environment has no `python` command, use `python3` instead.

On success, `selftest.py` ends with `SELFTEST OK: all checks passed`, and `minimal_run.py` stops once at the approval interrupt, resumes after approval, and ends with a completed status (`pass`) and the line `OK: full cycle completed under ...`.

`minimal_run.py` writes its artifacts under its work directory: by default a fresh temporary directory (for example `/tmp/orchestrator-minimal-…`, printed in the final line); pass a work directory as the first argument (`python examples/minimal_run.py <work-dir>`) to choose where they go.

## Key Features

- **Item gate for closure**: The aim of a request is converted into per-item arrival conditions, and the closure result (pass / partial / fail) is decided by collating each item against its evidence. A unit closes as a pass only when every item is reached and the closure bundle — result, verification evidence, distillation, and judgments — is complete; a shortfall downgrades the recorded result. (See [Graph design](docs/graph-design.en.md), "Stage composition" and "Edges and remands")
- **Approval by declaration**: Whether approval is required is decided from a machine-readable `approval_declaration` fence in the request that declares operations (kind and destination). Approval-required operations are external sending, charges, deletion, and irreversible changes; a malformed declaration or an unknown operation kind fails closed and requires approval. Replies to approval and adjudication prompts are consumed only when they name the pending item's stable identifier and it matches. (See [Graph design](docs/graph-design.en.md), "Dissent and approval (interrupts)")
- **Remands wired with findings**: A remand returns to its owner with a reason classification and a failure fingerprint. Review findings — what is wrong, why, and how to fix it — travel together with the review document's location and the design document's location into the next implementation request, and the fix scope is those findings. A round trip whose artifacts are byte-identical to the previous round is detected as an unchanged round trip, fingerprinted, and escalated one level at a time. (See [Graph design](docs/graph-design.en.md), "Edges and remands")
- **Self-improvement built in**: Capture, proposal, judgment, and distribution of learning are components inside the unit's closure process. Capture is synchronous and deterministic; proposals go to a deferred queue and are recovered at the next unit's organization stage or by periodic evaluation, so closure completes with deterministic processing alone. Deferrals are accepted only with a reason, an owner, and a processing condition, and closure collates that every residual item has an owner. Repeated premise errors are ticketed as repair work. (See [Self-improvement](docs/self-improvement.en.md))
- **Liveness from measured progress**: A seat call continues while progress evidence — workspace file changes, output growth, seat-side counters — keeps arriving, up to a hard cap; it is cut off only after progress has stopped for the configured idle window. Unit liveness is likewise judged from the records themselves (checkpoints and closure records), and pending items are read from the checkpoint entity, with display fields used only as a progress guide. (See [Operations](docs/operations.en.md), "Liveness judgment: by measured progress")
- **Three-stage fallback chains**: Each seat can declare an ordered chain of routes. A call advances to the next route only on usage-limit, authentication, or billing failures, and a failed route is never retried within the same call; every attempt is recorded with its route, model, and failure category. The standard shape is: primary route, an alternative route (the same model over a different route), then a reserve route (a different model). (See [Seats and role division](docs/seats-and-roles.en.md), "Fallback chains")
- **Resume with target selection and code reload**: The resume target is decided only from the unit's identity record and its checkpoint state. A probe result outside the accepted live states, a probe error, or an unknown state starts the work as new; competing candidates are scored deterministically on identity evidence, and an unbreakable tie resumes nothing and records the conflict. The resume plan reloads code the unit itself rewrote before closure. Recently created pending approval records are protected by a grace period during recovery sweeps. (See [Graph design](docs/graph-design.en.md), "Checkpoints and resume", and [Operations](docs/operations.en.md))
- **Time accounting and efficiency self-detection**: Closure records carry per-stage durations, remand counts by reason, rework time and its ratio, and an automatic efficiency verdict; a verdict of concern is captured into the self-improvement loop as a finding. Per-seat records (assignments, remands received, unchanged round trips, fallbacks) are measured the same way, and a seat whose unchanged round trips repeat is raised as a capture. (See [Operations](docs/operations.en.md), "Cost and resource measurement")
- **Per-unit configuration isolation**: Each unit runs with its own deep-copied configuration, so one unit's changes never leak into another unit or the base configuration. Locks guard only short record read/write sections and per-thread checkpoints, so units run in parallel while writes from outside a unit into production state stay blocked at the wiring level. (See [Seats and role division](docs/seats-and-roles.en.md) and [Operations](docs/operations.en.md))
- **Workspaces outside the main tree**: Seat processes receive a git ceiling set to their own workspace, so repository discovery stops at the workspace boundary. The recommended layout places unit workspaces outside the orchestrator's own git tree. (See [Operations](docs/operations.en.md))
- **Replaceable seats**: A seat is defined by an adapter interface (startup, input/output, capability declaration), and the agent implementation sitting in it can be swapped. The design works with any model or product that satisfies the interface. (See [Seats and role division](docs/seats-and-roles.en.md), "The seat adapter interface")
- **Update discipline**: Dependency versions are pinned to audited ones, and upgrades happen manually, only after a diff audit (telemetry, access to credentials, permissions, compatibility). Telemetry stays off at all times. (See [Update policy](docs/update-policy.en.md), "Discipline" and "Diff audit")

## Overview

Work is handled in **units**, each a single bundle of work. A unit advances through **stages** (nodes of the graph), and each stage is owned by a **seat** — an agent carrying a role. When verification rejects an artifact, a remand edge returns it to the responsible stage; before external sending, charges, or irreversible operations, an approval interrupt halts execution. The final closure is a gate: only a unit whose result, evidence, distillation, and judgments are complete passes through it.

```mermaid
flowchart LR
    A[Intake] --> B[Organization]
    B --> C[Design]
    C --> D[Implementation]
    D --> E[Verification<br/>deterministic checks]
    E --> F[Review]
    F -->|pass| G[Final collation]
    F -->|remand: with reason classification| D
    F -->|error in the tests themselves| C
    G --> H{Approval required?}
    H -->|yes| I[Approval<br/>halted by interrupt]
    I -->|approved| J[Sending]
    H -->|no| K
    J --> K[Closure<br/>gate: result, evidence, distillation, judgments]
    K --> L[Report]
    D -.->|dissent| M[Adjudication<br/>halted by interrupt]
    M -.->|adjudication returns to state| D
```

The design assumes a graph execution framework that provides state, nodes, conditional edges, and interrupts (e.g. LangGraph). Details, including the state transition diagram, are in [Graph design](docs/graph-design.en.md).

## Documents

| Document | What it covers |
|---|---|
| [Graph design](docs/graph-design.en.md) | How state is held, stage composition, edges and remands, dissent and approval interrupts, checkpoints and resume, the state transition diagram |
| [Seats and role division](docs/seats-and-roles.en.md) | How roles are divided, the seat roster, the seat adapter interface, handoffs and material requests, artifact declarations |
| [Self-improvement](docs/self-improvement.en.md) | How learning is captured, proposed, judged (six verbs), and distributed; firing points, metabolism design, wiring completeness |
| [Update policy](docs/update-policy.en.md) | Version pinning, diff audit viewpoints and procedure, the telemetry policy |
| [Operations](docs/operations.en.md) | Liveness judgment (measured progress), cost and resource measurement, the form of reports |
| [Configuration example](examples/config.example.yaml) | A generalized, fictional example showing the overall shape of the configuration |

## Code

The reference implementation lives in `src/` and runs end to end with mock seats — no external service is required:

- `src/config.py` — every environment-specific value (directories, seat commands, vocabularies, the approval-required operation set) as configuration; each unit receives its own copy. Load a configuration file (such as `examples/config.example.yaml`) with `OrchestratorConfig.load(path)` from this module, or pass no path and set the `ORCHESTRATOR_CONFIG` environment variable to the file's path.
- `src/accounting.py` — time accounting, efficiency self-detection, and per-seat performance measurement from stage events (standard library only, no side effects).
- `src/graph.py` — the unit graph: stages, verification, rejection routing, approval/adjudication interrupts, checkpointed resume.
- `src/flow.py` — stage plans, the stage ledger and reuse verification, failure fingerprinting and routing, split tests.
- `src/seats.py` — the seat interface: mock seats, a generic command seat, and an ACP adapter example.
- `src/self_improvement.py`, `src/proposer.py`, `src/live_wiring.py` — the self-improvement loop (capture → propose → validate → apply) and its wiring into unit closure.
- `src/playbook.py` — playbook selection and injection.
- `src/interrupts.py`, `src/liveness.py`, `src/agent_server.py` — the human-stop plumbing, progress-based liveness and recovery, and an ACP agent server.
- `src/runner.py` — run metadata and a small CLI driver.

See the Quickstart above for how to run the examples.

## Status

This repository contains the design documents and the reference implementation, with every environment-specific value separated into configuration.

The applied foundation is pinned in `requirements.txt`: the graph execution framework at version 1.3.1, its SQLite checkpoint package at version 3.1.3, and PyYAML at version 6.0.4, on Python 3.12+. The premise review concluded that the current foundation stays in place and is complemented where it falls short (declaration-based approval, item gates, measured-progress liveness, and accounting are implemented in this repository), with version raises applied only after a diff audit (see [Update policy](docs/update-policy.en.md)). The acceptance-check stage is enabled by default on every launch path, so the gate level is the same however a unit is started.

## Contributing

Contributions are welcome. See [CONTRIBUTING.md](CONTRIBUTING.md) for how to report issues, propose changes, set up a development environment, and run the checks.

## License

MIT License (see [LICENSE](LICENSE)).
