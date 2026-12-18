# Seats and Role Division

A seat is the role of the agent that owns a stage. This document defines how roles are divided, the seat adapter interface, and the handover of handoffs and material requests.

## Principles of role division

- **Divide by strength.** Work that needs speed and structuring, work that needs judgment, and work that needs a fast implementation–verification loop are different in nature. Rather than giving everything to one agent, seats are divided by the nature of the work.
- **What can be done deterministically is not handed to a seat.** Judgments that can be computed deterministically from files and records (counting, collating, validating formats) are all the work of deterministic processing. Only what requires interpreting intent, meaning, and sufficiency becomes a seat's work. This dividing line determines both cost and reproducibility.
- **Proposing and judging are not put in the same seat.** A structure where the side that made something decides its pass as-is makes judgments lenient. Review is owned by a seat in a fresh context, separating the proposing seat from the judging seat.
- **The coordinator sits outside the graph.** Ordering, adjudication of exceptions, collation of artifacts against the actual objects, and reporting are owned by the coordinator outside the graph. The final collation inside the graph is performed by deterministic processing, and the coordinator reports only after matching that result against the actual artifacts.

## The seat roster

| Seat / owner | Work it carries | Boundary (work outside its charge, and who carries it) |
|---|---|---|
| Deterministic processing | Intake, format validation, test execution, collation, aggregation, recording. All counting work | Interpretation of meaning and judgments of sufficiency are carried by the seat owning each stage |
| Organization seat | Fixing the plan (goal, acceptance conditions, constraints), fixing the unit type, broad scans, bundling duplicates, preparation for inventories | Progress management and numerical aggregation are carried by deterministic processing |
| Design seat | Design documents, acceptance tests, artifact declarations, the specification-to-test mapping table. Drafting lessons and preparing judgment materials | Pass judgments are carried by the review seat |
| Implementation seat | Implementing artifacts, running deterministic checks and iterating | A pass is shown by collation evidence against the actual artifacts |
| Review seat | Judgment in a fresh context. Coverage of specification and tests, detection of semantic errors the tests cannot catch | Test execution is carried by the deterministic processing stages |
| Coordinator | Ordering, adjudication of dissent and split judgments, collation of artifacts against the actual objects, final reports, connection to periodic evaluation | Approval is carried by the approver (human) |
| Approver (human) | Approval of external sending, charges, and irreversible operations | Each stage is carried by its own seat |

Depending on the unit type, the seat that produces the artifacts changes. In research-type units, for example, the design seat produces work up to the artifacts, while in ordinary implementation-type units the implementation seat produces them. Which seat produces is decided in the stage plan, but the composition of the gates does not change (see [Graph design](graph-design.en.md)).

## The seat adapter interface

Seats must be replaceable. To that end, the contract between the orchestrator and a seat is fixed as an interface.

What a seat adapter provides:

- **Startup and shutdown**: It can start the seat's agent as a child process, and start, end, and reconnect sessions. Driving uses an agent-driving protocol (for example, a protocol such as ACP that mediates sessions with agents).
- **Passing input**: Stage input is passed by reference to files. The instruction text adds only the quoted request text, the purpose, the canonical sources to consult, materials, constraints, and the arrival conditions. The materials themselves are placed in files and passed by reference.
- **Output format**: Artifacts are placed as files, and references (path and hash) are returned. Handoffs are returned in the prescribed field format.
- **Capability declaration and verification**: What a seat can do (for example, whether it can gather external information) is held in a capability table. A declaration is only an initial value, however; once it is observed that the seat actually did it, it is promoted to "verified". Demotion is done by inventory judgment.

Per-seat startup settings (such as permission modes) are fixed in the orchestrator's configuration file. Changes to startup settings are made only in that configuration file.

For work whose owning seat's capability is unconfirmed, such as gathering external information, the owner is re-decided before the seat is called: either the work is reassigned to a verified seat, or it is raised to the coordinator as a material request. Fixing the owner is completed before the seat is called.

## Handoffs (stage handover)

Each stage leaves a handoff in addition to its artifacts. Submitting the handoff is part of the stage's completion conditions.

Handoff fields:

- **Assumptions**: Assumptions this stage made, and assumptions it inherited
- **Rejected alternatives**: Options considered and not adopted, and why
- **Sticking points**: Points that could not be solved, points where judgment was reserved
- **Notes for the next seat**: Mistakes the next stage is likely to make, points to check
- **Material requests**: Requests for materials needed for the next stage (below)

How they are verified:

- Checks look not at style but at whether there are references to concrete objects (paths, hashes, test names, names of rejected options).
- A stage starts only after verifying that the references in the handoff it received exist and their hashes match.
- "None" is accepted as a legitimate value, provided it comes with a reason. A blank field and "none (with reason)" are treated as different things.

The input passed to the review is limited to the execution logs, the previous remand's points, a facts-only handoff, the diff, and the coverage mapping table. By narrowing the input to factual records, the review judges independently of the producing side's explanations.

## Material requests and handover

When it turns out during a stage that materials are insufficient, the shortage is raised as a named material request.

- A request states explicitly what is needed, in what form, and why. The supplying side answers with the actual objects.
- Requests are collected at stage boundaries, in a form where supplying them lets the work resume. A material shortage is handled inside the unit as a request-and-supply round trip.
- Supplied materials are managed separately from artifacts, and only artifacts are enumerated in declarations.

## Artifact declarations

Artifacts are fixed by declaration.

- The ordering side enumerates "what is to be delivered" in the form of a declaration.
- The design stage takes over the declaration and fixes it together with the specification-to-test mapping table.
- Only declared artifacts are used for pass/fail judgment. Only declared files count as artifacts; if a declared item is missing or unchanged, the case is treated as a remand (following the remand rules in [Graph design](graph-design.en.md)).

## Fallback chains

A seat may declare an ordered chain of routes (`routes` in the seat configuration; each route has a name and may override the command, environment, and model, inheriting the seat's values where blank). With no routes declared, a seat runs on its single default route exactly as before.

Both the command seat and the ACP seat walk the chain under one rule set:

- A call advances to the next route only when the failure category is usage limit, authentication, or billing. The category is decided by matching the failure text against configurable markers grouped into those three categories. Any other failure — an ordinary error, a no-progress cutoff, a hard cap — ends the call on that route.
- A route that has failed is never retried within the same call.
- Every attempt is recorded on the result: `route_attempts` (route name, model, success, failure category, error), the final `route`, and whether a fallback was used (`fallback_used`).

The standard three-stage shape is: the primary route, an alternative route (the same model reached over a different route, for example a different access path), then a reserve route (a different model). Only the first stage's failure category decides whether the chain advances; the chain expresses an availability policy, and quality judgments stay with the review stage.

## Per-seat performance records

At closure, stage events are aggregated per seat (keyed by seat, or by stage where an event carries no seat): assignments completed, time spent, remands received, unchanged round trips, fallbacks, and resumes. A seat whose unchanged round trips exceed the configured threshold is treated as a seat whose capability is not being brought to bear, and one capture record per such seat is raised into the self-improvement loop (see [Self-improvement](self-improvement.en.md) and [Operations](operations.en.md)).

## Configuration isolation and git ceiling

Configuration is isolated per unit: the process-wide defaults are base values, each run holds its own deep copy, and each unit receives a further deep copy, so a change made inside one unit is visible neither to other units nor to the base configuration. Context-scoped overrides are provided for threaded and asynchronous execution contexts.

Seat processes are started with a git ceiling set to the seat's workspace (`GIT_CEILING_DIRECTORIES`), applied after any allowlist so it can only narrow discovery, never widen it. Repository discovery therefore stops at the workspace boundary even when the workspace sits inside a larger tree — and the recommended layout keeps workspaces outside the orchestrator's own tree entirely (see [Operations](operations.en.md)). The ceiling can be disabled in configuration for environments that manage discovery themselves.
