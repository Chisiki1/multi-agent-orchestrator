# Mandatory regression gate for orchestrator v5 (Windows developer shell).
$ErrorActionPreference = 'Continue'
Set-Location (Split-Path $PSScriptRoot -Parent)
$py = if ($env:PYTHON) { $env:PYTHON } else { 'python' }
& $py -m compileall -q orchestrator_v5 tests
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
& $py -m unittest discover -s tests -v
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
$tmp = Join-Path $env:TEMP ('v5-gate-' + [guid]::NewGuid().ToString('N'))
& $py -m orchestrator_v5 eval --root $tmp --out (Join-Path $tmp 'eval.json') | Out-Null
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
& $py -c "import json,sys; j=json.load(open(sys.argv[1],encoding='utf-8')); print('v5 gate OK',j['summary']); raise SystemExit(0 if j.get('ok') else 1)" (Join-Path $tmp 'eval.json')
exit $LASTEXITCODE
