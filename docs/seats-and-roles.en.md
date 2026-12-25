# Seats and roles

## Roles

Seats are divided by role:

| Role | Work |
| --- | --- |
| planner | Produces the plan document, the work packages and the responsibility record (write scopes) |
| implementer | Executes work packages and writes artifacts |
| verifier | Judges artifacts against the frozen acceptance criteria |
| researcher | Answers research questions |
| distiller | Synthesizes research answers |

Work-package execution maps to a role by kind (implementation to the implementer, review to the verifier, operation and document to the implementer). Planning, verification, research and synthesis are always carried by their own role's seat.

## The fixed seat plan

The model for each role is fixed by the seat plan. The seat plan is JSON, with `seat`, `model`, `reasoning_effort` and `timeout_seconds` for every role. It is validated at load: a missing role, an unknown role, or a wrong type is rejected. The plan can be replaced through the `ORCH_V5_SEAT_PLAN` environment variable or the `--seat-plan` CLI option.

There is no per-request model router, and no model chooses its own model. The defaults shipped in this repository (the `DEFAULT_SEAT_PLAN` in `seat_plan.py` and `examples/seat_plan.example.json`) are illustrative values showing the shape; a deployment supplies its own seat plan.

## Classification selects templates, not models

Intake classification is a deterministic keyword rule set over the request text (Japanese and English) that chooses `work_kind` (investigation / implementation / review / operation / document) and `size` (small / normal / large). What it selects is the stage template only — never a model. When the host supplies the values in structured form, they are validated and used as given, and classification does not run.

## The seat interface

A seat runtime is a small interface: `call(role, prompt, cwd, meta)` returns a `SeatResult` (`text`, `ok`, `usage`, `meta`, `exit_code`). The usage vocabulary is fixed on the kernel side (`total`, `input`, `output`, `cache_read`, `cache_write`).

A seat driver may report usage in its own vocabulary (for example camelCase `totalTokens`, `inputTokens`, `outputTokens`). The adapter normalizes it into the kernel's vocabulary at the boundary (`normalize_usage`). The token total uses the explicit total when one is present, and otherwise sums the parts — with the total keys excluded from that sum. The total and its parts are never counted twice; regression tests pin both the driver-vocabulary shape and the shape that would double-count.

## ScriptedSeat

`ScriptedSeat` is a deterministic seat that returns prepared responses per role, in order. The tests and the offline evaluation run on this seat and need no external service. Usage can also be declared per response.

## Adapter for an external ACP seat driver

To drive real agent products, `LegacySeatAdapter` calls a driver supplied by the deployment. The driver is a Python module named `seat` exposing `run_seat(seat, cwd, prompt, transcript, stderr, permissions_log, ...)` and returning a mapping with `text`, `exit_code` and `usage`. The adapter writes, per seat call, a transcript, a stderr log, a permissions log, a PID log and a liveness evidence file, and normalizes usage at the boundary. The route label passed to the driver is a constructor argument (default `default`). The driver module is imported lazily, so the kernel's tests run without it.

## On route fallback

This kernel does not contain a multi-route seat fallback chain. The only built-in retry is for transient errors (`recovery.py` classifies errors as `transient` / `seat_failure` / `environment` / `invariant` / `unknown` and retries only `transient`; the runtime's default retry policy allows 2 attempts). A deployment that needs route switching holds it outside the adapter. This is a stated scope, not an excuse for a gap: whether fallback is needed, and in what shape, differs per deployment, so the kernel deliberately ships without a generic chain.
