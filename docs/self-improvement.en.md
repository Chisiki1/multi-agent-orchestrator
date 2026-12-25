# Self-improvement loop

## Two layers

The knowledge layer has two parts:

- **Event log**: `events.jsonl` at the state root. Unit starts, stage transitions, stops and closures are recorded append-only; the log is never rewritten.
- **Playbook**: a set of entries in `playbook.json`. Each entry carries a condition, an action, a reason, evidence references, the kinds of work it applies to, and a state (candidate / active / retired).

## Candidate capture at close

At the closing stage of a unit, each still-open issue is deterministically converted into a candidate: the condition is "when this reason recurs in verification of this kind of work", the action is a fixed conservative text — re-check the frozen acceptance criteria and the basis of the independent verification before fixing a finding with the same fingerprint — and the most recent artifact paths (at most three) are attached as evidence references. A candidate with the same (condition, action) pair is never created twice. Capture is done by code and does not depend on any model's self-report.

## Promotion and retirement

A candidate is inert: left alone, it affects no later unit. Promotion to active is an explicit caller action; the promotion reason (the default marker is `recurrence_or_verified`) is recorded, and an evidence reference is appended when one is supplied. An unpromoted candidate is never injected into planning. An entry that is no longer needed is retired with a reason, and retired entries are never selected.

## Injection into planning

At the planning stage, at most three active entries matching the unit's kind of work are selected, formatted, and included in the prompt to the planner seat. The IDs of the injected entries are recorded in the unit's state, so what was injected can be read back afterwards.

## What is deliberately not measured

This kernel keeps no counters about the effect of its knowledge layer. There is no self-reported proof that an entry was applied, and no effect metric. The mechanisms — capture at close, promotion as a recorded caller action, a record of injection — are present, but this repository does not claim they improve the quality of work by any measured amount. Measuring the effect belongs to the operating side, by collating injection against outcomes.
