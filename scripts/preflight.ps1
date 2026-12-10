<#
.SYNOPSIS
    Run secret-safe Windows startup preflight checks for Tek Tranzit Bot.
.EXAMPLE
    .\scripts\preflight.ps1 -Mode offline -NoEnvFile
.EXAMPLE
    .\scripts\preflight.ps1 -Mode live
#>
[CmdletBinding()]
param(
    [ValidateSet("offline", "live", "auto")]
    [string]$Mode = "offline",
    [switch]$NoEnvFile,
    [switch]$SkipPortCheck,
    [switch]$Json,
    [int]$Port = 0
)

$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $PSScriptRoot
Set-Location $RepoRoot

$VenvPython = Join-Path $RepoRoot ".venv\Scripts\python.exe"
$PythonExe = if (Test-Path $VenvPython) { $VenvPython } else { "python" }

$PyArgs = @("-m", "app.preflight", "--mode", $Mode)
if ($NoEnvFile) { $PyArgs += "--no-env-file" }
if ($SkipPortCheck) { $PyArgs += "--skip-port-check" }
if ($Json) { $PyArgs += "--json" }
if ($Port -gt 0) { $PyArgs += @("--port", "$Port") }

& $PythonExe @PyArgs
exit $LASTEXITCODE
