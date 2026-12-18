# Runs the gates a change must pass (AGENTS.md 3, plan.md 6). Exit code is non-zero on failure.
#
#   ./scripts/check.ps1                 full: everything, coverage >= 90% (milestones only)
#   ./scripts/check.ps1 -Scope round    tests related to the change at any import depth, with a
#                                       coverage report for the changed modules (round acceptance)
#   ./scripts/check.ps1 -Scope task     tests related to the change within one import step, no
#                                       coverage (a builder's commits and delivery)
#
# -Base is the ref the change is measured from (default main). Format, lint and types always run
# on the whole tree: they take seconds. Tests run in parallel; pytest-xdist sizes the worker pool
# from this machine's CPU count ("-n auto"), so nothing is tied to one machine.
param(
    [ValidateSet("task", "round", "full")]
    [string]$Scope = "full",
    [string]$Base = "main"
)
$ErrorActionPreference = "Stop"
Set-Location (Split-Path -Parent $PSScriptRoot)

function Invoke-Step([string]$Name, [scriptblock]$Cmd) {
    Write-Host "==> $Name" -ForegroundColor Cyan
    & $Cmd
    if ($LASTEXITCODE -ne 0) {
        Write-Host "FAILED: $Name" -ForegroundColor Red
        exit $LASTEXITCODE
    }
}

Invoke-Step "format" { uv run ruff format --check . }
Invoke-Step "lint" { uv run ruff check . }
Invoke-Step "types" { uv run pyright }

$pytest = @("-q", "-m", "not live", "-n", "auto")
if ($Scope -eq "full") {
    Invoke-Step "tests (full)" { uv run pytest @pytest --cov --cov-report=term --cov-fail-under=90 }
    Write-Host "All checks passed (full)." -ForegroundColor Green
    exit 0
}

$selected = @(uv run python scripts/select_tests.py --level $Scope --base $Base)
if ($LASTEXITCODE -ne 0) { Write-Host "FAILED: test selection" -ForegroundColor Red; exit 1 }
if ($selected.Count -eq 0) {
    Write-Host "No tests are related to the change since $Base." -ForegroundColor Yellow
    Write-Host "All checks passed ($Scope)." -ForegroundColor Green
    exit 0
}
if ($selected[0] -eq "ALL") {
    Write-Host "The change touches shared configuration; running every test." -ForegroundColor Yellow
    $selected = @()
} else {
    Write-Host "$($selected.Count) related test files since $Base." -ForegroundColor Cyan
}

$cov = @()
if ($Scope -eq "round") {
    $modules = @(uv run python scripts/select_tests.py --cov-dirs --base $Base)
    if ($modules.Count -gt 0) {
        $cov = @("--cov-report=term-missing") + ($modules | ForEach-Object { "--cov=$_" })
    }
}
Invoke-Step "tests ($Scope)" { uv run pytest @pytest @cov @selected }
Write-Host "All checks passed ($Scope)." -ForegroundColor Green
