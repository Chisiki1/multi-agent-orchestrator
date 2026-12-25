# Contributing

日本語版は [CONTRIBUTING.ja.md](CONTRIBUTING.ja.md) にあります。

Issues and pull requests are welcome.

## Scope

- This repository holds the design documents and the kernel implementation (`orchestrator_v5/`). The kernel is deliberately thin: it owns contracts, routing, budgets, ownership and stop conditions. Product-specific behaviour belongs in the seat drivers and deployments that use the kernel, not in the kernel itself.
- The five documents under `docs/` describe the kernel as implemented. A change that alters behaviour should update the matching document in the same change, in both languages (Japanese `docs/*.md`, English `docs/*.en.md`).

## Conventions

- English is the default language for new prose; Japanese editions are kept in correspondence (same heading structure, same claim strength).
- The kernel's approval and decision replies are consumed only when they name the pending item's stable identifier and a typed option; keep that rule in any code or document that touches approvals.
- Seat and model values in the repository (including the defaults in `orchestrator_v5/seat_plan.py`) are illustrative. Do not add deployment-specific values.

## Checks

Run the same checks CI runs, from the repository root:

```bash
pip install -r requirements.txt
python examples/selftest.py
python examples/minimal_run.py
bash scripts/run_v5_gate.sh
```

The gate runs the full test suite and the offline evaluation; both must pass before a change is proposed.
