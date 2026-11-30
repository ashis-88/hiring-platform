# Pre-commit gate: lint, format check, type check and the full test suite. Stops at the first failure.
$ErrorActionPreference = "Stop"
$venv = Join-Path $PSScriptRoot "..\.venv\Scripts"
& "$venv\ruff.exe" check .; if ($LASTEXITCODE -ne 0) { exit 1 }
& "$venv\ruff.exe" format --check .; if ($LASTEXITCODE -ne 0) { exit 1 }
& "$venv\mypy.exe"; if ($LASTEXITCODE -ne 0) { exit 1 }
& "$venv\python.exe" -m pytest -q -p no:cacheprovider @args; if ($LASTEXITCODE -ne 0) { exit 1 }
