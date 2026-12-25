# Operations

## Liveness

At every stage event, a unit writes `heartbeat.json` (stage, time, round). The watchdog (`watchdog.scan_units`) reads each unit's `status.json` and `heartbeat.json` and reports a unit as stale when its heartbeat is missing or older than the threshold (default 900 seconds). Units that are done, aborted or paused are not counted as stale. When the deployment knows process liveness, it can be added to the judgment (the `alive` callback).

The judgment rests on the files themselves. A "running" display or flag alone is never taken as evidence that a unit is alive.

## Budgets and stop reports

When a unit proceeds to the stop stage, `stop_report.json` is written: unit ID, stage, round, stop reason, status, open issues, budget used, pending decision, artifact references. The main stop reasons:

- `contract_hash_mismatch`: the frozen contract's hash no longer matches
- `budget_exceeded:<dimension>`: a budget dimension (tokens / seat_calls / wall_seconds / artifact_bytes) was exceeded
- `planner_seat_failed` / `synthesis_seat_failed`: the planner or synthesis seat failed
- `invalid_host_decision`: a reply did not pass strict parsing (the pending item stays pending)
- `no_pending_decision`: a resume without a decision found no pending decision

## Reading a unit's state

- CLI: `python -m orchestrator_v5 status --root <state-root> --unit-id <id>` returns a one-screen status (unit ID, stage, status, round, kind of work, size, number of open issues, stop reason, the options that can be chosen next)
- `units/<id>/status.json`: a mirror of the state. `units/<id>/pending-decision.json`: a mirror of the pending decision
- `events.jsonl`: the event log for all units (append-only)
- At close: `units/<id>/artifacts/result.json` holds the result record (unit ID, status, kind of work, size, round, verification result, issue summary)

## Scope of progress visibility

The progress visibility this version of the kernel provides is the state files and the CLI status. There is no push notification channel in the kernel. A deployment that needs notifications connects by watching for the appearance or change of `status.json` and `stop_report.json` (the files are canonical; a notification is a copy of them).

## Idempotency

Idempotency keys for operations with side effects are built deterministically with `idempotency_key(unit_id, action, subject)`. Re-running the same unit, operation and subject yields the same key, which the executing side can use to prevent double execution.
