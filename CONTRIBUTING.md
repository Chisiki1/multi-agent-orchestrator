# Contributing

Thank you for considering a contribution. This repository publishes the design documents and the reference implementation of a multi-agent orchestrator. Contributions of every kind are welcome: issue reports, design discussion, documentation fixes, and code changes.

Japanese: [CONTRIBUTING.ja.md](CONTRIBUTING.ja.md)

## Reporting issues

Open an issue with the following, as far as you can provide them:

- What you expected to happen, and what happened instead
- The steps that reproduce the problem (for the reference implementation, the smallest example that shows it)
- Your environment: Python version, operating system, and the version of this repository
- For design documents: the document name, the section, and the passage you found unclear or incorrect

## Proposing changes

- For a large change, open an issue first and let the direction be settled before writing code.
- Keep each pull request focused on one topic. Separate unrelated changes into separate pull requests.
- Describe in the pull request what you changed and why, and note how you verified it.
- The design documents are the specification and the reference implementation in `src/` follows them. If a change alters behavior described in the documents, update the documents in the same pull request.

## Development setup

Requires Python 3.12+.

```bash
git clone <repository-url>
cd multi-agent-orchestrator
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

## Running the checks

The same checks that CI runs:

```bash
python examples/selftest.py     # protocol-level checks
python examples/minimal_run.py  # a full unit cycle with mock seats
```

Both run with mock seats and need no external service. A change is ready to propose when both pass.

## Repository conventions

- **Documentation is bilingual.** Documents are maintained in English and Japanese in parallel (for example `docs/graph-design.en.md` and `docs/graph-design.md`), with the same heading structure in both. When you change one, change the other so the sections stay in correspondence.
- **Environment-specific values belong in configuration.** Values that differ by environment (directories, seat commands, vocabularies, markers) go in `src/config.py` or the configuration example, never hard-coded into the mechanism.
- **Keep contributions generalized.** Do not include real personal names, email addresses, internal identifiers, the configuration or operational records of a specific deployment, or measured values from a specific environment. Examples must be fictional and marked as such.
- **Versions of dependencies stay pinned and audited.** Follow the update policy in [docs/update-policy.en.md](docs/update-policy.en.md) when proposing a dependency change.

- **Requests that need approval carry a declaration.** Add an `approval_declaration` fence to the request text declaring each operation's kind and destination; approval is judged from that declaration alone. When replying to an approval or adjudication prompt, include the pending item's identifier exactly as shown — replies without it are not consumed.

## License

By contributing, you agree that your contributions are licensed under the MIT License, the same license as this repository.
