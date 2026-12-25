# Update policy for the foundation

## Premises

- Foundation: LangGraph 1.3.5 (the pip package `langgraph`) and its SQLite checkpoint storage 3.2.0 (`langgraph-checkpoint-sqlite`). The surface the kernel uses is graph compilation and execution (including interrupts and command-based resume), the SQLite checkpointer, and streaming
- Python 3.12 or later
- Versions are pinned in `requirements.txt` and never auto-updated. Telemetry stays off at all times, and the diff audit includes checking that a raise has not turned it back on

## Procedure

1. Gather the primary sources for the difference: release notes and changelogs, the list of breaking changes, dependency changes
2. Audit the difference: does any change touch the code around the foundation (graph wiring, checkpointer construction, interrupt and resume calls)? Changes that touch nothing are recorded as such and are done
3. Run the through-verification: the test suite and the offline evaluation (the regression gate), plus one small real unit run end to end, including the approval stop and resume, closure, and candidate capture in the knowledge layer
4. Decide whether to raise: if the audit shows the foundation's change needs a kernel-side follow-up, either include that change in the same unit or defer the raise itself

## When a premise breaks

If raising a version changes behaviour, or a foundation premise changes (the meaning of interrupts, the checkpoint format, and so on), revert the raise, record the broken premise in this document, and re-plan. The kernel does not stay on an old foundation version for its own convenience; problems are reported to the foundation's side.

## Premise conclusion for 1.0.0

In 1.0.0 the kernel was replaced with a thinner core on the same foundation family, and the foundation versions were raised with it — LangGraph 1.3.1 → 1.3.5 and langgraph-checkpoint-sqlite 3.1.3 → 3.2.0 — as an ordinary update under this policy, through the diff audit and the through-verification. The complement mechanisms the previous kernel carried (approval by declaration, the item gate, time accounting, fallback chains, six-verb judgments) were not carried into the new kernel; they were retired with the old kernel. Future raises are ordinary updates under the procedure above.
