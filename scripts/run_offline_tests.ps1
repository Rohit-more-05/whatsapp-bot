<#
.SYNOPSIS
    Execute the complete offline verification and test suite on Windows.
.DESCRIPTION
    Runs offline preflight, pytest, webhook fixture verification, integrated
    scripted E2E simulation, and ngrok dry-run checks without reading .env or
    making any external network calls.
.EXAMPLE
    .\scripts\run_offline_tests.ps1
#>
[CmdletBinding()]
param()

$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $PSScriptRoot
Set-Location $RepoRoot

$VenvPython = Join-Path $RepoRoot ".venv\Scripts\python.exe"
$PythonExe = if (Test-Path $VenvPython) { $VenvPython } else { "python" }

function Invoke-Step {
    param(
        [string]$Label,
        [string[]]$Arguments
    )
    Write-Host ""
    Write-Host "=== $Label ===" -ForegroundColor Cyan
    & $PythonExe @Arguments
    if ($LASTEXITCODE -ne 0) {
        Write-Error "Step failed ($Label) with exit code $LASTEXITCODE."
        exit $LASTEXITCODE
    }
}

Invoke-Step -Label "1/7 Offline Startup Preflight" -Arguments @(
    "-m", "app.preflight", "--mode", "offline", "--no-env-file", "--skip-port-check", "--port", "8000"
)

Invoke-Step -Label "2/7 Full Offline Pytest Suite" -Arguments @(
    "-m", "pytest", "-v"
)

Invoke-Step -Label "3/7 Offline Webhook & Graph API v25.0 Fixture Verification" -Arguments @(
    "scripts\verify_webhook_offline.py"
)

Invoke-Step -Label "4/7 Integrated Offline E2E Simulation (FAQ, Fare, Unavailable Drivers, Confirmation, Duplicate Delivery)" -Arguments @(
    "scripts\simulate_local.py", "--scripted"
)

Invoke-Step -Label "5/7 Dummy Registry & Codebase Scanner Check" -Arguments @(
    "-m", "app.boundaries.scanner", "--mode", "dummy"
)

Invoke-Step -Label "6/7 Telemetry Toggle & Separate Chat Logging Runner Verification" -Arguments @(
    "scripts\run_telemetry.py", "--verify-toggle"
)

Invoke-Step -Label "7/7 Ngrok Startup Dry-Run Verification" -Arguments @(
    "scripts\start_ngrok.py", "--dry-run", "--no-env-file", "--port", "8000"
)

Write-Host ""
Write-Host "ALL OFFLINE ACCEPTANCE CHECKS PASSED." -ForegroundColor Green
exit 0
