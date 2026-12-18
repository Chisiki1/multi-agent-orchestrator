# Update Policy

The versions of the components depended on (the graph execution framework, checkpoint persistence, the protocols and adapters used to drive seats, the language runtime) are pinned to audited ones. Updates are done manually, only after passing a diff audit.

## Why pinning

- The behavior of agent infrastructure changes with small version differences in dependencies (how interrupts resume, the state storage format, protocol details, and so on). Pinning versions limits the occasions where behavior changes to the points where you yourself apply an update, which makes causes isolable.
- With pinning, behavior changes are limited to "changes you applied yourself", and the population for verification stays closed.

## Discipline

1. **Pin versions.** Dependencies are pinned to exact versions, and version resolution is closed to that specification.
2. **Keep telemetry always off.** External sending of execution data is disabled by default, and that state is pinned. Choose libraries that themselves work offline.
3. **Hold dependencies as stable components.** Only stable components are used as dependencies. From components at early-development versions (such as 0.x), borrow the necessary ideas (such as how contexts are separated) as design patterns, and hold the implementation with stable components.
4. **Choose a driving method that preserves the seat's authentication form.** When changing how a seat is driven, first confirm that the authentication form the seat presumes is preserved. Whether to switch is decided with preservation of the authentication premise as the first condition.

## Diff audit

Before raising the version of an update candidate, its diff against the current version is audited. The viewpoints are at least the following four.

- **Telemetry and external sending**: Has anything newly sent externally been added? Has a default changed toward the "send" side?
- **Access to credentials**: Has the reading range of credentials or tokens widened? Has the storage format changed?
- **Permission expansion**: Have the permissions given to seats or processes, or the range of operations they can perform, widened?
- **Interrupt and state compatibility**: Have the checkpoint storage format or the semantics of interrupts and resume changed? If they have, verify by measurement that saved state can still resume.

Audit results are recorded with the adopt / pass decision and its reasons. When the diff is large, first run an end-to-end verification with a small real task, and switch the default path only after the evidence is in place. The pre-switch path is kept for rollback.

## Update procedure

1. Prepare the candidate version separately from the current pinned configuration, and perform the diff audit.
2. Confirm that the audit found no problems, and obtain approval (the approval line follows the operations side's rules).
3. Perform an end-to-end verification (run one small real unit to completion, including the approval stop and resume, and the firing of closure and self-improvement).
4. Switch the default path with the evidence in hand. If a problem appears, roll back.

## On the versions of seat-side products

The versions of the agent products driven as seats themselves are handled under the same discipline. Automatic updates are stopped, and updates are raised manually after passing a diff audit (including the viewpoints of telemetry, external sending, and reading of authentication files). The possibility of impact on the receiving protocol is absorbed by this diff audit.

## Pinned foundation and the premise conclusion

The currently applied foundation is pinned in `requirements.txt`: the graph execution framework at 1.3.1, its SQLite checkpoint package at 3.1.3, and PyYAML at 6.0.4, on Python 3.12+.

The premise review — whether to keep building on this foundation or replace it — concluded: keep the current foundation, complement it where it falls short, and raise versions only through the diff audit above. The complements are implemented and held in this repository rather than waited for upstream: approval decided by declaration, the per-item closure gate, liveness by measured progress, per-unit configuration isolation, and time accounting. A future version raise is therefore an ordinary update under this policy (candidate prepared separately, diff audited, verified end to end, then switched), not a migration.
