# Changelog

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
