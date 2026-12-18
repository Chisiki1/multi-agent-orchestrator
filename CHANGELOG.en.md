# Changelog

## 0.4.0 (unreleased)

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
