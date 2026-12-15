# Graph Design

The core of the orchestrator is a graph that executes work as a chain of **stages** (nodes). This document defines how state is held, how stages are composed, edges and remands, dissent and approval interrupts, and checkpoints and resume.

## Design principles

- **State holds references only.** Artifacts themselves live as files; the state carries only references of the form "path and hash". Keeping artifact contents on the file side keeps checkpoints small and resume fast.
- **Gates and evidence standards are fixed in common across all units.** How a stage is produced (built new / fixed by diff / reused from an accepted result), which seat owns it, the depth of external gathering, and the width of parallelism may be adjusted per unit plan. The composition of the gates, and the level of evidence a pass requires, are fixed in common across all units. A passed closure is put in a form where it can be mechanically collated that it went through every gate.
- **Cutoffs are decided by structure.** Remands carry no fixed count limit. Instead, when the same failure recurs after having been returned to its owner once, the problem is treated as lying upstream rather than in that stage, and is raised one level, eventually reaching adjudication. Convergence is judged by the identity of failures.

## What the state holds

| Item | Contents |
|---|---|
| Unit identifier | An ID that uniquely points to the unit |
| Request text | The original request, kept without paraphrase |
| Goal, acceptance conditions, constraints | The arrival conditions fixed by the organization stage |
| Unit type | A classification such as research / new feature / defect fix / verification / operations / restructuring (validated as an enumerated value) |
| Current stage | The execution position |
| References to artifacts | Paths and hashes. Contents are not stored here |
| Handoff | Per-stage assumptions, rejected alternatives, sticking points, and notes for the next seat (kept in a separate field from artifacts) |
| Remand history | Reason classifications and failure fingerprints (which stage, which shape of failure) |
| Dissent | Structured dissent and its adjudication |
| Cost and elapsed time | Per-seat totals (see [Operations](operations.en.md)) |
| Closure record | Result, collation evidence, and the processing state of self-improvement |

The state is persisted as a checkpoint at each stage. After a restart, execution resumes from the last saved point.

## Stage composition

| Stage | Owner | Input | Output / judgment |
|---|---|---|---|
| Intake | Deterministic processing | Request text | Unit registration, state initialization |
| Organization | Organization seat | Request text | Goal, acceptance conditions, constraints; unit type fixed; stage plan |
| Design | Design seat | Organization artifacts | Design document, acceptance tests, artifact declaration, specification-to-test mapping table |
| Implementation | Implementation seat | Design and tests | Artifacts, change handoff |
| Fast check | Deterministic processing | Artifacts | Syntax, static checks, scope, and handoff format validation (does not include running the acceptance tests) |
| Acceptance check | Deterministic processing | Artifacts and acceptance tests | Acceptance test results. Execution is consolidated into this stage; seats read the logs |
| Coverage collation | Organization seat + deterministic processing | Mapping table | Existence collation of the mapping table (processing) and notes on semantic gaps (organization seat). Done against the design artifacts without adding a stage |
| Review | Review seat (fresh context) | Execution logs, the previous remand's points, a facts-only handoff, the diff, the mapping table | Pass / remand (with reason classification). Its work is judging coverage of specification and tests, and semantic errors the tests cannot catch (test execution belongs to the deterministic stages) |
| Final collation | Deterministic processing | All artifacts | Deterministic collation placed before approval and sending |
| Approval | Approver (human) | Collation result | Approve / deny. Covers external sending, charges, and irreversible operations only |
| Sending | Deterministic processing | Approved artifacts | Sending record. Runs only after final collation and approval |
| Closure | Deterministic processing | The unit's full record | Closure record. Learning capture happens here, synchronously and deterministically; proposals go to a deferred queue (see [Self-improvement](self-improvement.en.md)) |
| Report | Deterministic processing → coordinator | Collation result | Provisional report. What the coordinator has collated against the actual artifacts becomes the final report |

At the design stage, several independent views may be run in parallel as needed. Proposals are produced in independent contexts that do not see each other's conclusions, and are reconciled at an aggregation step. Parallelizable work packages flow in parallel per layer, and locks are subdivided to the thread/session level rather than the whole process.

## Edges and remands

The forward path is Intake → Organization → Design → Implementation → Fast check → Acceptance check → Review → Final collation → (Approval) → Sending → Closure → Report.

A remand goes to the owner of the failure.

| Remand reason classification | Meaning | Main destination |
|---|---|---|
| Mismatch with the specification | The artifact does not match the specification or acceptance conditions | Implementation |
| Error in the tests themselves | The acceptance tests are wrong | Design |
| Implementation defect | A defect in the implementation | Implementation |
| Out-of-scope change | A range that was not requested was changed | Implementation |
| Deficient handoff | Handover information is missing or in the wrong format | The stage that wrote the handoff |

Escalation rules:

- A remand is returned to its owner with a **failure fingerprint** (which stage, which reason classification).
- If the same fingerprint recurs after having been returned to its owner once (that is, no progress), it is raised one level: to design as a design problem, to organization as a planning problem, and so on.
- When it reaches adjudication, it is interrupted as "awaiting adjudication" and raised to the coordinator. Escalation advances using the identity of failure fingerprints as its yardstick.

The review receives the previous remand's points (as the starting point for judging whether they were fixed). What is passed is limited to facts. The only thing treated as evidence is the collation result against the actual artifacts.

In addition, before implementation starts, there is a step that runs the acceptance tests against the pre-change state and confirms they fail. A test suite that passes entirely is returned to design as tests that cannot detect specification errors. A specification item covered only by tests that look at structure alone is likewise returned to design (each item needs at least one test that checks behavior).

When the artifact declaration and the collation against the actual artifacts disagree, the case is treated as a remand. If a reasoned dissent has been raised by the declaring side, it goes to design; otherwise it goes to implementation.

```mermaid
flowchart LR
    A[Intake] --> B[Organization]
    B --> C[Design]
    C --> D[Implementation]
    D --> E[Fast check]
    E --> F[Acceptance check]
    F --> G[Review]
    G -->|pass| H[Final collation]
    G -->|remand: with reason classification| D
    G -->|error in the tests themselves| C
    H --> I{Approval required?}
    I -->|yes| J[Approval<br/>halted by interrupt]
    J -->|approved| K[Sending]
    I -->|no| L
    K --> L[Closure]
    L --> M[Report]
    D -.->|dissent| N[Adjudication<br/>halted by interrupt]
    N -.->|adjudication returns to state| D
```

## Dissent and approval (interrupts)

### Dissent

When the implementation seat judges that something "cannot be solved" or "a premise has collapsed", returning a structured dissent is part of the stage's contract. Dissent is handled as an interrupt, and implementation resumes only after the adjudication returns to the state. Adjudication is performed by the coordinator, who raises it to the approver as needed.

### Approval

An approval stage is placed immediately before external sending, charges, and irreversible operations, and the graph is halted using the graph execution's interrupt mechanism.

- Approval is performed by the approver (human) only. The coordinator relays questions and performs collation.
- Because the halt is saved in a checkpoint, execution can resume from the same point days later, or after a process restart.
- Implementation note: a stage containing an interrupt is re-executed from the beginning of that stage on resume. Therefore, in the approval stage, no processing with side effects is placed before the interrupt.

## State transition diagram

```mermaid
stateDiagram-v2
    [*] --> Intake
    Intake --> Organization
    Organization --> Design
    Design --> Implementation
    Implementation --> Verifying: fast check and acceptance check
    Verifying --> Review
    Review --> Implementation: remand (implementation-caused)
    Review --> Design: remand (design- or test-caused)
    Review --> FinalCollation: pass
    Implementation --> AwaitingAdjudication: dissent
    AwaitingAdjudication --> Implementation: adjudication applied
    FinalCollation --> AwaitingApproval: approval-required operation present
    FinalCollation --> Closure: no approval required
    AwaitingApproval --> Sending: approved
    AwaitingApproval --> Closure: denied (nothing is sent)
    Sending --> Closure
    Closure --> Report
    Report --> [*]
```

## Checkpoints and resume

- The state is checkpoint-saved at each stage. If the process or the execution environment goes down, incomplete units are picked up from their checkpoints after restart and resumed from the stage following the last completed one.
- Resume defaults to continuing the checkpoint of the original execution thread. Only when that is not usable is the work re-established as a new unit, with the reason recorded.
- If a seat's session is lost, the seat is rebuilt from that stage's checkpoint and the stage is re-executed. Because stage inputs remain in files, rebuilding the seat lets the work continue as it was.
- When resuming a diff-based design, the latest design of the resume source is copied as the seed, and the seat edits it. The proportion of editing is recorded, so it can later be judged whether the work was rebuilt from scratch or advanced by diff.

## Reuse of stage results

Artifacts of accepted stages can be registered in a ledger under a key (unit type, stage, input identity) and reused by later units. The reuse judgment is a three-point collation: the artifact exists, its hash matches, and it has been accepted. Reuse happens only when all three points are in place; otherwise the stage is executed. A stage passed by reuse leaves a record that it was reused, so the proportion of work where reuse is effective can be measured (see [Operations](operations.en.md)).
