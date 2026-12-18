# Self-Improvement

This is the mechanism that converts learning obtained from a unit's work into the performance of later units. Only refined learning survives; learning that holds the work back is demoted, replaced, or retired based on evidence. Firing happens inside the work, judgment happens at closure, and wiring is guaranteed as graph structure.

## Principles

1. **Keep two layers.** The capture layer is complete and append-only, and is never deleted. The distribution layer (the playbook) holds refined lessons only. Accumulation in the capture layer does no harm, but bloat in the distribution layer directly lowers the quality and performance of each seat's context. Only the distribution layer is narrowed.
2. **Place restrictions only on wiring and evidence standards.** Restrictions are placed on who can write where (wiring) and on what level of corroboration promotion and distribution require (evidence). Restrictions are limited to these two points. Capture covers everything; what is narrowed is only "what gets injected into other seats' contexts".
3. **Metabolism is decided by corroboration.** Both promotion and retirement are decided by corroboration (recurrence in another unit, or deterministic verification). Corroboration is the only basis for retirement. On infrastructure that runs irregularly, "has not been used for a long time" would apply to every entry, so the yardstick is placed on corroboration.
4. **Lessons are written in rule form.** They are written as reusable rules of the form "condition → action → reason", and a reference to the source (which unit, which evidence) is mandatory. Only rule-form lessons are placed in the distribution layer. The history is traced through the source references.
5. **Proposing and applying are separated.** Proposals are made by seats, acceptance judgment is made by the deterministic verification side, and adjudication of split judgments and collation against the actual objects are carried by the coordinator.

## Firing points

Self-improvement is wired to every handover point of a unit. Firing is wired to unit events.

| Point | What happens | Who |
|---|---|---|
| When a remand fires | The reason classification and feedback (what, why, how to fix it, an example) are appended to the capture layer immediately | The remanding seat records it; deterministic processing validates the format |
| At stage handover | A handoff (assumptions / rejected alternatives / sticking points / notes for the next seat) is left. The handoff is a stage completion condition | The outgoing seat |
| At stage start | Lessons from the distribution layer relevant to that unit and stage are injected. Items captured in earlier stages of the same unit can also be picked up, marked "provisional" | Deterministic processing |
| At unit closure | An inventory judgment for each related entry (the six verbs below), plus drafting, verification, and application of new lessons | The organization seat prepares the ledger; the design seat drafts and judges; deterministic processing verifies |
| Periodic evaluation (on the substrate side) | The existence, counts, fitness distribution, and entries with negative fitness in the distribution layer are read from the actual objects and collated | The coordinator |

## Acceptance conditions for proposals (preventing form-only proposals)

- **Proposals are accepted on quality; counts are not a condition.** Zero proposals is also a legitimate result if one line of reason is left. Pressure for counts produces filler.
- Proposals and judgments must reference events captured in that unit, and the existence and ownership of the referenced items are collated by deterministic processing. A judgment of "keep" also requires grounds.
- A proposal whose content does not change across units is rejected mechanically. A recurring proposal is recorded as corroboration, but promotion happens only by an explicit judgment.
- "Provisional" lessons injected within the same unit are shown in a separate frame from settled lessons. Fitness counting covers settled lessons only, and what remains in the distribution layer is only what was accepted at closure.
- As a measure against the bias of the proposing seat and the judging side being the same, part of the proposals is sampled and read by another seat. The sampling targets are chosen by deterministic processing, and the reading side sees only the actual captured events, not the proposer's explanations.

## Judgments (the six verbs) and the evidence they require

At the closure inventory, related existing entries and new proposals are judged with one of the following six verbs.

| Judgment | Operation | Evidence required |
|---|---|---|
| Use | Leave it as it is | A reference showing it still holds against this unit's events |
| Improve | Revise the wording or conditions | A counterexample, or an event that grounds improving the rule |
| Promote | Raise it from the candidate layer to the distribution layer | Recurrence in another unit, or evidence of deterministic verification |
| Consolidate | Merge several into one | The bundling of duplicates (closeness of conditions and actions) and the grounds for the side that remains |
| Replace | Replace it with a new rule | The replacement proposal and grounds that the old rule is inferior |
| Retire | Remove it from distribution | Evidence of contradiction, or confirmation at inventory that it was not selected for the unit types it targets. Elapsed time is not a basis |

## Refinement guarantees (mechanisms that keep the distribution layer's quality)

- **Promotion happens by corroboration only.** The only things treated as evidence are recurrence in another unit or evidence of deterministic verification.
- **Fitness signals are kept as triggers only.** Each lesson in the distribution layer receives back the results of the units it was injected into (success, remand, failure), held as an "exposure and outcome" record. Fitness signals are held as correlation records; causal judgment is done by attributed judgment. Negative fitness is only a trigger for listing an entry in the inventory ledger, and demotion happens only by attributed judgment. Attribution counts only when three points are all present: (1) the lesson's condition held in that unit, (2) a trace that the seat followed the lesson's action remains in the record, and (3) the remand reason points at that action. Judgment materials are only records where the three attribution points are all present.
- **Injection is selective.** Targets are only those in the distribution layer that match the unit type and stage.
- **Duplicates are rejected at addition time** (judged by identity of condition and action). Near lessons are made into one through bundling by the organization seat → a consolidation judgment (replacement) by the design seat.
- **Rejected proposals are kept in a buffer.** This is to prevent the same proposal from being repeated.
- **The first destination of a lesson is a deterministic check.** For a promoted lesson, the first conversion destination is a deterministic check (a test or verification code). The conversion is included in the proposal, implemented by the implementation seat, and passed through the usual gates.

## Metabolism design

Metabolism is carried by structure. In environments where units are infrequent, accumulated usage counts are a weak yardstick for selection, so the per-closure inventory is the main path.

- **The per-closure inventory is the main firing point of metabolism.** At unit closure, together with new proposals, an "inventory of related existing entries" (presenting candidates for consolidation, revision, and retirement) is mandatory. The closure conditions include both new proposals and the inventory of related entries. Periodic evaluation carries the recovery of omissions and auditing.
- **The condition for promotion is corroboration.** A candidate rises to the distribution layer only when it satisfies one of: (a) it recurred in another unit, (b) it was corroborated by verification (a test, a probe, a measurement). A one-off insight stays in the candidate layer.
- **The firing conditions for retirement** are any of: it contradicted new evidence / it was replaced by a more refined entry / it was confirmed at inventory that it was not selected for the unit types it is distributed to.

## Wiring completeness (guaranteeing the wiring by structure)

Self-improvement firing is made certain by guaranteeing the wiring by structure. The conditions are:

- **Firing is placed inside the functions of the graph's stages.** The firing path is closed within the graph, and firing is integral with stage execution.
- **Capture and proposal are separated.** Capture is done deterministically and synchronously inside closure. Proposals by seats go into a deferred queue and are recovered later. Closure completes with deterministic processing alone. The deferred queue is a durable store (append-only, with references to the closure record, the unit, and reasons), recovery is done non-blockingly at the start of organization of the next unit, and the remainder is recovered by periodic evaluation. The recovery firing points are the start of organization of the next unit and periodic evaluation.
- **Every closure record carries a processing state.** The self-improvement processing state (processed / deferred / error) is a mandatory item of the closure record, together with the count of deferred items and whether negative fitness is present.
- **Units with zero captures are made observable.** A unit that had remands or failures but zero captures is recorded as a defect of the loop itself and raised to periodic evaluation. This way, missing wiring surfaces as an observable defect.
- **One end-to-end gate in the production configuration is placed.** One real unit is run in the same configuration as production, showing that events accumulate in the production registry at closure. It is run with every change that touches the loop. In addition, one canary (a test proposal) is placed to confirm that a boilerplate-only proposal is rejected.
- **Mandatory handoffs are made effective on the production driving path.** Stages verify the references they are given back (existence and hash). The handoff's place is a separate field of the state and the closure record.

## Eliminating waste

- Firing is done only by unit event-driven firing and the existing periodic evaluation.
- Captures are append-only events, and the registry is held as their fold. Updates are made with add-and-revise diffs only (full rewrites would collapse the accumulation).
- The inventory's targets are narrowed to "related entries" (drawn by unit type).
- Measurement capture events (for example: occurrences of rebuilding the same stage, reuse of accepted artifacts, the correspondence between external gathering depth and remand reasons) are recorded only as material for measuring trends at periodic evaluation.

## Deferrals, repair work, and the scope of judgment

- **Deferral discipline.** A deferred item is accepted only when it carries all three of a reason, an owner, and the condition under which it will be processed; a registration missing any of them is rejected with the missing fields named. At closure, residual and deferred items are audited against a responsibility ledger: closure collates that the count of ownerless items is zero, and a unit with ownerless residuals is downgraded rather than closed as a pass.
- **Repair work for premise errors.** Premise errors (failures on the infrastructure side, marked as such in the records) are accumulated per error class. When one class exceeds the configured threshold, a repair ticket is generated and enters the same capture-to-proposal path as other findings; generating the ticket is deterministic processing, and launching the repair work itself is the caller's responsibility.
- **Scope of the six-verb judgments.** Judgment targets are not limited to lesson entries. Mechanisms, records, procedures, and lessons are all valid targets, each judgment naming its verb, target kind, target, and grounds; entries may declare their target kind and keep it through validation and application.
- **Retired paths.** Two earlier paths are retired. Direct writes to the registry are retired in favour of the successor path through the acceptance ledger (capture events are appended, validated, and folded into the registry). Self-reported parallelism records are retired in favour of the successor of measured records (parallelism and rework are computed from stage events by the accounting described in [Operations](operations.en.md)).
