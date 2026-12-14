# Multi-Agent Orchestrator Design (multi-agent-orchestrator)

A set of design documents for an orchestrator that assigns roles to multiple LLM agents and carries one unit of work through a chain of stages — intake, organization, design, implementation, verification, closure — to completion.

Three ideas sit at the center:

- **Divide by role, connect by structure.** Design, implementation, organization, and judgment are assigned to separate seats (agents). Flow, remands, dissent, and approval between seats are defined as graph structure. Structure, not conversation, decides the next step.
- **Do deterministically whatever can be done deterministically.** Counting, collation, and format validation are implemented as code, not delegated to an LLM. A seat's work is limited to what requires interpreting intent, meaning, and sufficiency.
- **Capture learning at the exit, promote it only with evidence.** Learning is captured when a unit closes, and only corroborated items are distributed to later units. Self-improvement is not an afterthought; it is built in as a condition of closure.

## What this is

- A method for designing multi-agent collaboration as "stages, seats, and edges" on top of a graph execution framework (one that provides state, nodes, conditional edges, and interrupts; e.g. LangGraph).
- Written on the premise that the agent sitting in a seat is replaceable. The design does not depend on a specific model or product. Seats are described by role names (organizing seat, design seat, implementation seat, review seat).
- In addition to the design itself, it covers operational patterns: an update discipline based on version pinning and diff audits, liveness judgment, and cost measurement.

## What this is not

- Not an installation guide for a specific product or service.
- Not a finished, ready-to-run distribution. This publication covers design and patterns; a reference implementation is handled as a separate step.
- Not a record of a specific operating environment. It contains no figures, cases, or proper names from real operations (where an example is needed, it is explicitly marked as fictional).

## Reading order

1. [Graph design](docs/graph-design.md) — state, stages, edges, remands, dissent and approval interrupts, checkpoints and resume. The overall skeleton.
2. [Seats and role division](docs/seats-and-roles.md) — seat assignment, the seat adapter interface, handoffs and material requests.
3. [Self-improvement](docs/self-improvement.md) — how learning is captured, proposed, judged, and distributed, and how the wiring is guaranteed structurally.
4. [Update policy](docs/update-policy.md) — pinning dependencies to audited versions and upgrading manually through diff audits.
5. [Operations](docs/operations.md) — liveness judgment (measured progress) and how cost and resource measurement are placed.

A generalized configuration example is in [examples/config.example.yaml](examples/config.example.yaml).

## Terms

- **Unit**: one bundle of work, handled as a single item from intake to closure.
- **Stage**: a node in the graph; one step of the work.
- **Seat**: the role of the agent responsible for a stage. The agent implementation in a seat can be replaced.
- **Remand**: an edge that returns a rejected artifact to its stage, together with a classification of the reason.
- **Dissent**: an interrupt raised by the implementation side when it judges that a premise has collapsed. No edge lets work proceed until an adjudication returns.
- **Closure**: the closing process of a unit, including results, evidence, and capture of learning.

## License

MIT License (see [LICENSE](LICENSE)).
