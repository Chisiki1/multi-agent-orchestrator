# Operations

This document defines liveness judgment for running units, and how cost and resource measurement are placed.

## Liveness judgment: by measured progress

A seat's liveness is judged by "whether it is progressing". A fixed-seconds cap has two weaknesses: it cuts a progressing seat mid-work, and it delays detection of a stopped seat. The yardstick is placed on measured progress.

- **Progress signals**: Progress is watched through external signals on the side of the work itself — updates to a seat's output, updates to artifact files, changes in a process's resource usage (CPU and the like). Only external signals on the side of the work itself are used as progress signals.
- **Stall judgment**: A stall is declared when no progress signal can be observed for a fixed period. From detection through recovery (rebuilding the seat and re-executing from that stage's checkpoint) is done automatically.
- **Where judgment is placed**: The liveness judgment surface is placed on the side of the work itself. Thresholds take into account delays in summary writing and synchronization of evidence (thresholds allow for synchronization delay, and stall judgment is made on signals from the work itself).
- **Detection certainty is prioritized.** A missed stall detection is a larger operational loss than a false detection. Thresholds are decided toward the side where detection is not missed.

When a session is lost or a seat does not respond, the seat is rebuilt from that stage's checkpoint and the stage is re-executed. Because stage inputs remain in files, rebuilding the seat lets the work continue as it was (see [Graph design](graph-design.en.md)).

## Cost and resource measurement

For each unit, the following are recorded into the state and aggregated at closure. Aggregations are passed as they are to periodic evaluation (weekly and the like).

| Item | Contents |
|---|---|
| Usage per seat | Usage such as token amounts, in the range obtainable per seat |
| Elapsed time | The whole unit, and a breakdown by stage and by seat |
| Remand counts | Counts by reason classification |
| Dissent | Whether dissent was raised, and the adjudication result |
| Resume occurrences | Whether a resume from a checkpoint happened, and from which stage |

The number of concurrently driven seats and the resource amounts (CPU / memory) are measured, and a parallelism level that is not strained is fixed as an operating condition. Whether parallelism is on is made switchable in the wiring configuration, and the resource admission judgment (whether a new seat may be started) is also held on the wiring side.

## Capture events for measuring trends

The following events are recorded into the capture layer as material for measuring trends.

- **Rebuilding**: The same stage started multiple times in "build new" mode. Used as a yardstick of time spent redoing work. Only cases where the stage started multiple times in "build new" mode are counted.
- **Stage reuse**: An accepted artifact was reused and the stage was passed without being called. Measures the proportion of units where reuse is effective.
- **Correspondence between gathering depth and remands**: For units remanded due to misreading an external specification, the external gathering depth (a graded value) at that time is recorded. Review of the depth default is done as an explicit judgment at the periodic inventory.

## The form of reports

- The state of a running unit is read from records on the work side (checkpoints, stage results, closure records). State reports are made by reading the records on the work side.
- A unit's completion is reported only after confirming it with the existence of artifacts and collation evidence. A "processing" display is kept as a rough progress guide; stage completion is confirmed by the existence of artifacts and collation evidence.

## Time accounting and efficiency measurement

Closure records carry a time-accounting block computed mechanically from stage events: per-stage durations (from start/end pairs, preferring an explicit duration where one is recorded), total duration, remand counts in total, by reason, and by stage, fallback and resume counts, unchanged round trips, and rework — the time of segments that began after a remand to that stage — with its ratio of total time.

The same block carries an efficiency self-detection: rework ratio, unchanged round trips, and concentration of time in a single stage are each checked against configurable thresholds, and the verdict (`ok` or `capture`) with its findings (check name, measured value, threshold) is recorded. A `capture` verdict is raised into the self-improvement loop as a capture record, so an inefficient unit generates its own improvement material at closure. Per-seat performance is aggregated in the same pass (see [Seats and role division](seats-and-roles.en.md)).

## Resume signals from a resident executor

Where a resident executor is wired in, resume signals are executed mechanically: the executor checks the recorded conditions for a pending resume (identity record and checkpoint state, as in [Graph design](graph-design.en.md)) and issues the resume signal when they hold. Each signal is issued at most once for a given pending state, so a repeated sweep does not resume the same unit twice. Signals are taken from the records themselves; a display field is never used as the signal for a pending item, and a pending approval created moments ago is protected from recovery sweeps by a grace period (300 seconds by default), so a resume never sweeps away a unit that is simply waiting for its approver.

## Workspaces outside the main tree

Unit workspaces should be placed outside the orchestrator's own git tree. A workspace inside a larger tree inherits that tree's repository discovery, configuration, and ignore rules, which couples the unit's work to the host project in ways that are hard to see from the unit's own records. As a mechanical backstop, seat processes receive a git ceiling set to their workspace (see [Seats and role division](seats-and-roles.en.md)), so discovery stops at the workspace boundary even for a workspace placed inside a tree; placing the workspace outside the tree remains the recommended layout because it removes the coupling rather than only bounding it.
