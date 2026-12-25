#!/usr/bin/env bash
# Mandatory regression gate for orchestrator v5.  Run from the repository root.
set -euo pipefail
cd "$(dirname "$0")/.."
python -m compileall -q orchestrator_v5 tests
python -m unittest discover -s tests -v
tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
python -m orchestrator_v5 eval --root "$tmp" --out "$tmp/eval.json" >/dev/null
python - "$tmp/eval.json" <<'PY'
import json, sys
j = json.load(open(sys.argv[1], encoding="utf-8"))
if not j.get("ok"):
    print("evaluation failed", j.get("summary"))
    raise SystemExit(1)
print("v5 gate OK", j.get("summary"))
PY
