# Changelog

## 1.0.0 (unreleased)

The kernel is replaced with a new, thinner core (`orchestrator_v5/`). The previous implementation under `src/` is removed; mechanisms that existed only there are retired with it rather than carried over. The design documents were rewritten to describe the new kernel.

### Added

- Frozen contracts: an order is normalized and frozen into a contract with a content hash; intake refuses to start when the hash no longer matches, and missing goal or acceptance criteria returns questions instead of starting
- Contract-listed approvals: operations named in the contract's `approvals_required` stop at an approval interrupt after planning and before any work runs; replies are consumed only on an exact identifier match and a typed option, and invalid replies stop the unit safely with a stop report
- Issue ledger: verification findings are keyed by a stable fingerprint; attempt counts are never reset by a partial pass; escalation is deterministic (rework, re-plan, host decision), with no-progress rounds, a round cap, and per-unit budgets as independent stops
- Per-unit budgets (tokens, seat calls, wall time, artifact bytes, rounds) that pause the unit and write `stop_report.json` when exceeded
- Artifact store: state carries IDs, hashes, counters and short references; bodies are stored with SHA-256 references that are re-verified on read, and paths cannot escape the unit directory
- Fixed seat plan: the model for each role is fixed by a validated seat plan; intake classification is deterministic keyword rules (Japanese and English) that select a workflow template, never a model
- Work templates per kind: investigation fans out to parallel research and synthesizes; implementation and review run parallel work packages whose write scopes are validated, with overlapping scopes coalesced before anything runs; small implementations skip the planning step
- Heartbeat-based liveness: every stage writes a heartbeat file; the watchdog judges staleness from the files, never from a running flag alone
- Playbook capture at close: unresolved issues become knowledge candidates at closure; a candidate is inert until a caller explicitly promotes it (the promotion and its reason are recorded, with an evidence reference appended when one is supplied); at most three relevant entries are injected into a later unit's planning
- Per-unit SQLite checkpoints: a unit interrupted in one process resumes in another from the checkpoint alone
- Usage normalization: seat-driver usage vocabularies (for example camelCase `totalTokens`) are normalized at the adapter boundary, and the token total prefers the explicit total — never the total plus its parts
- Offline evaluation harness (`python -m orchestrator_v5 eval`) with five deterministic cases, run as part of the regression gate (`scripts/run_v5_gate.sh` / `.ps1`)

### Changed

- Foundation pinned at LangGraph 1.3.5 and langgraph-checkpoint-sqlite 3.2.0 on Python 3.12+ (from 1.3.1 / 3.1.3); PyYAML is no longer a dependency
- Examples: `examples/config.example.yaml` is replaced by `examples/order.example.json` and `examples/seat_plan.example.json`, both loadable through the real loaders; `examples/minimal_run.py` now runs a full cycle including the approval interrupt and its typed reply; `examples/selftest.py` covers the kernel's deterministic surface including usage normalization
- CI additionally runs the regression gate (test suite + offline evaluation)

### Removed

- The previous kernel under `src/` and the mechanisms that existed only there: the item gate and closure downgrade, approval by declaration, six-verb judgments, time accounting, fallback chains, the acceptance stage, and the line-count material records
- Multi-route seat fallback: the new kernel keeps only transient-error retry; route fallback is a deployment concern outside the kernel (see docs/seats-and-roles.md)

## 0.4.0

### Added

- Item gate for closure: per-item arrival conditions are read from structured places (declaration `items`, an `acceptance_items` fence, or an acceptance heading) and collated against evidence at closure; the gate decides the closure result (pass / partial / fail) and records per-item verdicts and bases
- Approval by declaration: an `approval_declaration` fence in the request declares operations (kind and destination); kinds are normalized by exact-match aliases, approval-required kinds are configurable, and a malformed declaration or unknown kind fails closed
- Review findings wiring: remands to implementation carry the findings, the review document path, and the design document path as one block, with the fix scope limited to those findings; the review stage receives explicit references from the evidence stages
- Unchanged round-trip detection: a round whose artifact hashes match the previous round is recorded, fingerprinted over its normalized subjects, and escalated by the ordinary ladder
- Fallback chains for seats: ordered per-seat routes, advancing only on usage-limit, authentication, or billing failures, never retrying a failed route within a call, with every attempt recorded (`route_attempts`, `route`, `fallback_used`)
- Resume target selection: candidates are decided from identity records and checkpoint state only, scored deterministically, with an `undecided` result on an unbreakable tie; continuation plans include reloading code the unit itself rewrote before closure
- Time accounting (`src/accounting.py`): per-stage durations, remands by reason, rework time and ratio, efficiency self-detection with capture records, and per-seat performance aggregation, all wired into closure records and the capture path
- Responsibility ledger and deferral discipline: deferrals require a reason, an owner, and a processing condition; closure audits that no residual item is ownerless
- Repair ticketing: premise errors accumulate per class and generate a repair ticket over a threshold, entering the capture-to-proposal path
- Six-verb judgments over mechanisms, records, and procedures as well as lessons, with target kinds carried through validation and application
- Git ceiling for seat processes: repository discovery stops at the seat's workspace; documentation recommends placing workspaces outside the main git tree (Issue #2)
- Recovery grace period: a pending approval created within the grace period (300 seconds by default) is excluded from recovery sweeps; pending items are read from the checkpoint entity rather than display fields

### Changed

- Approval judgment: from keyword matching over free prose to the declaration described above. The configuration keys `approval_markers` is superseded by `approval_required_operations`, `approval_operation_aliases`, and `approval_declaration_fence`; configuration files still carrying the old key load without error, but the key no longer has any effect — declare operations in the request instead
- Approval and adjudication replies: a reply is consumed only when it explicitly names the pending item's stable identifier and it matches; identifier-free replies (including free-form adjudication) leave the item pending
- Seat cutoff: from a fixed-seconds cap to measured progress — a call continues while progress evidence arrives, up to a hard cap, and is cut only after the configured idle window with no progress
- Acceptance check: enabled by default on every launch path, including the CLI (`--no-acceptance-stage` opts out explicitly), so the gate level no longer depends on how a unit is started
- Closure downgrade: a unit whose closure bundle is incomplete, or that has ownerless residuals, is recorded as partial/fail instead of a pass

### Removed

- The change-size (line count) gate: exceeding a line threshold no longer remands a unit or requires a change plan (Issue #1). Change sizes are still measured and recorded as material, and a supplied plan is still structurally validated, but its absence or size never blocks progress; the fix scope of a remand is set by the review findings instead
- The configuration keys `approval_markers` and `diff_split_threshold` (see Changed above)
- Direct writes to the self-improvement registry (retired in favour of the acceptance-ledger path) and self-reported parallelism records (retired in favour of measured records from stage events)

## 0.3.1

- Fixed the state transition diagram and the flowcharts to match the implemented flow (approved: via sending to closure; denied: closure without sending, then report; no approval required: sending is skipped to closure)
- Rewrote the configuration example (examples/config.example.yaml) using only the keys the loader actually reads
- Pinned requirements.txt to measured versions (langgraph==1.3.1, langgraph-checkpoint-sqlite==3.1.3, and added the previously undeclared PyYAML==6.0.4)
- Added requirements-dev.txt (pytest==9.2.0, used by the default fast check)

## 0.3.0

- English is now the default: README.md is the English edition and the Japanese edition moved to README.ja.md. README.en.md was removed
- Added English editions of the five design documents (docs/*.en.md), with heading structures kept in correspondence between English and Japanese
- README: added badges, a quickstart, and a link to Contributing
- Added CI (GitHub Actions: runs the self-test and the minimal end-to-end example)
- Added CONTRIBUTING.md / CONTRIBUTING.ja.md and CHANGELOG.en.md
- Added langgraph-checkpoint-sqlite to requirements.txt (for the checkpoint persistence the reference implementation uses, so the quickstart and CI pass with this file alone)

## 0.2.0

- Added the reference implementation: from the actual orchestrator implementation (about 10,200 lines) as the population, 12 modules generalized with the mechanisms preserved are included in `src/`. Every environment-specific value is separated into configuration, and seats are an interface plus mock implementations
- Added examples: `examples/selftest.py` (protocol-level checks) and `examples/minimal_run.py` (a full unit cycle with mock seats)
- Rewrote the README (English and Japanese) in the standard OSS structure: one-line pitch, six key features, overview, document index, code section
- Rewrote the negative-form definitions in the five design documents as ordinary explanatory text (content unchanged)

## 0.1.0

First edition. The design and operating patterns of a multi-agent orchestrator, newly written as a set of documents.

- README (English and Japanese): positioning, reading order, terminology
- docs/graph-design.md: state, stages, edges, remands, dissent and approval interrupts, checkpoints and resume, the state transition diagram
- docs/seats-and-roles.md: role division, the seat adapter interface, handoffs and material requests, artifact declarations
- docs/self-improvement.md: firing points, acceptance conditions for proposals, evidence-based judgments (six verbs), metabolism, wiring completeness
- docs/update-policy.md: version pinning, diff audits, telemetry always off
- docs/operations.md: liveness judgment (measured progress), cost and resource measurement
- examples/config.example.yaml: a generalized configuration example
