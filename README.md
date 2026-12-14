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
- **Capture learning at the exit, promote it only with evidence.** Learning is captured when a unit closes, and only corroborated items are distributed to later units. Self-improvement is built in as a condition of closure.

## Quickstart

Requires Python 3.12+. The reference implementation runs end to end with mock seats — no external service is required.

```bash
pip install -r requirements.txt
python examples/selftest.py     # protocol-level checks
python examples/minimal_run.py  # a full unit cycle with mock seats
```

## Key Features

- **The closure gate**: A unit closes only when its result, verification evidence, distillation (captured learning), and judgments are all in place. If anything is missing, mechanical collation rejects the closure and the unit stays open. Compliance is decided by the structure of the gate, not by each seat's attentiveness. (See [Graph design](docs/graph-design.en.md), "Stage composition", and [Self-improvement](docs/self-improvement.en.md), "Firing points" and "Wiring completeness")
- **Remands and dissent as wiring**: Remands between seats, dissent from the implementation seat, and stops for approval are defined as graph edges and interrupts. A remand returns to its owner with a reason classification and a failure fingerprint; when dissent is raised, execution halts until an adjudication returns. (See [Graph design](docs/graph-design.en.md), "Edges and remands" and "Dissent and approval (interrupts)")
- **Self-improvement built in**: Capture, proposal, judgment, and distribution of learning are components inside the unit's closure process. Capture fires automatically at remands and stage handoffs, and judgment runs as a mandatory inventory at closure — the loop does not depend on operational effort bolted on afterwards. (See [Self-improvement](docs/self-improvement.en.md), "Firing points" and "Wiring completeness")
- **Liveness from two inputs**: Whether a seat or a unit is dead is judged from two inputs: whether its recorded owner process still exists, and whether progress evidence — checkpoint updates, output, file changes — is still being left behind. A seat or unit whose evidence has stopped is recovered and resumed from its checkpoint. (See [Operations](docs/operations.en.md), "Liveness judgment: by measured progress")
- **Replaceable seats**: A seat is defined by an adapter interface (startup, input/output, capability declaration), and the agent implementation sitting in it can be swapped. The design does not depend on a specific model or product. (See [Seats and role division](docs/seats-and-roles.en.md), "The seat adapter interface")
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
    H -->|no| J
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

- `src/config.py` — every environment-specific value (directories, seat commands, vocabularies, approval markers) as configuration.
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

## Contributing

Contributions are welcome. See [CONTRIBUTING.md](CONTRIBUTING.md) for how to report issues, propose changes, set up a development environment, and run the checks.

## License

MIT License (see [LICENSE](LICENSE)).
