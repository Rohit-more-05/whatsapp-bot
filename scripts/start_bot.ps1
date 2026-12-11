<#
.SYNOPSIS
    Windows-first startup script for Tek Tranzit WhatsApp Cab Booking Bot.
.DESCRIPTION
    Runs preflight checks, starts FastAPI via Uvicorn, and optionally launches
    an ngrok HTTPS tunnel in live mode. Never prints or exposes .env secrets.
.EXAMPLE
    .\scripts\start_bot.ps1 -Mode offline
.EXAMPLE
    .\scripts\start_bot.ps1 -Mode live -WithNgrok
.EXAMPLE
    .\scripts\start_bot.ps1 -Mode live -WithNgrok -NgrokDomain your-subdomain.ngrok-free.app
#>
[CmdletBinding()]
param(
    [ValidateSet("offline", "live")]
    [string]$Mode = "offline",
    [int]$Port = 8000,
    [string]$BindHost = "0.0.0.0",
    [switch]$WithNgrok,
    [string]$NgrokDomain = "",
    [switch]$Reload,
    [switch]$SkipPreflight
)

$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $PSScriptRoot
Set-Location $RepoRoot

$EnvFile = Join-Path $RepoRoot ".env"
$EnvExampleFile = Join-Path $RepoRoot ".env.example"
if (-not (Test-Path $EnvFile)) {
    if (Test-Path $EnvExampleFile) {
        Copy-Item -Path $EnvExampleFile -Destination $EnvFile
        Write-Host ""
        Write-Host "Created a new .env file from .env.example." -ForegroundColor Yellow
        Write-Host "Please open .env, fill in your Meta WhatsApp, Gemini, and ngrok API keys, and run this script again." -ForegroundColor Yellow
        Write-Host "Tip: To test locally without API keys, re-run with -Mode offline." -ForegroundColor Cyan
        exit 0
    }
    else {
        Write-Error "Missing .env and .env.example in $RepoRoot. Cannot bootstrap environment configuration."
        exit 1
    }
}

$VenvPython = Join-Path $RepoRoot ".venv\Scripts\python.exe"
$PythonExe = if (Test-Path $VenvPython) { $VenvPython } else { "python" }

if (-not $SkipPreflight) {
    $PreflightArgs = @("-m", "app.preflight", "--mode", $Mode, "--port", "$Port")
    if ($Mode -eq "offline") {
        $PreflightArgs += "--no-env-file"
    }
    Write-Host "Running startup preflight ($Mode mode)..." -ForegroundColor Cyan
    & $PythonExe @PreflightArgs
    if ($LASTEXITCODE -ne 0) {
        Write-Error "Startup preflight failed. Resolve the reported issues before starting the bot."
        exit $LASTEXITCODE
    }
}

$env:PORT = "$Port"
if ($Mode -eq "offline") {
    $env:CHANNEL_MODE = "simulated"
    $env:PLATFORM_BOUNDARY_MODE = "dummy"
    $env:GOOGLE_SHEETS_SYNC_ENABLED = "false"
    $env:ALLOW_LOCALHOST_ADMIN = "true"
    Write-Host "Starting Tek Tranzit Bot in OFFLINE simulated mode on http://127.0.0.1:$Port ..." -ForegroundColor Green
    Write-Host "  Health     : http://127.0.0.1:$Port/health"
    Write-Host "  Ready      : http://127.0.0.1:$Port/ready"
    Write-Host "  Deep Health: http://127.0.0.1:$Port/health/deep (local loopback / X-Admin-Key)"
    Write-Host "  Web Chat   : http://127.0.0.1:$Port/chat"
    Write-Host "  Docs       : http://127.0.0.1:$Port/docs"
}
else {
    Write-Host "Starting Tek Tranzit Bot in LIVE WhatsApp + Gemini mode on http://127.0.0.1:$Port ..." -ForegroundColor Green
    Write-Host "  Health     : http://127.0.0.1:$Port/health"
    Write-Host "  Ready      : http://127.0.0.1:$Port/ready"
    Write-Host "  Webhook    : http://127.0.0.1:$Port/webhook"
    Write-Host "  Web Chat   : http://127.0.0.1:$Port/chat"
    Write-Host "  Integration: http://127.0.0.1:$Port/integration/events"
    Write-Host "  Note       : Private /api/v1/* and /health/deep routes are shielded (require X-Admin-Key)."
}

$NgrokProcess = $null
if ($WithNgrok) {
    if ($Mode -ne "live") {
        Write-Warning "-WithNgrok is normally used with -Mode live. Proceeding to launch ngrok tunnel for port $Port."
    }
    $NgrokScript = Join-Path $RepoRoot "scripts\start_ngrok.py"
    $NgrokArgs = @($NgrokScript, "--port", "$Port")
    if (-not [string]::IsNullOrWhiteSpace($NgrokDomain)) {
        $NgrokArgs += @("--domain", $NgrokDomain.Trim())
    }
    Write-Host "Launching ngrok tunnel helper in a separate window..." -ForegroundColor Cyan
    $NgrokProcess = Start-Process -FilePath $PythonExe -ArgumentList $NgrokArgs -PassThru
}

$UvicornArgs = @("-m", "uvicorn", "app.main:app", "--host", $BindHost, "--port", "$Port")
if ($Reload) {
    $UvicornArgs += "--reload"
}

try {
    & $PythonExe @UvicornArgs
    exit $LASTEXITCODE
}
finally {
    if ($null -ne $NgrokProcess -and -not $NgrokProcess.HasExited) {
        Write-Host "Stopping ngrok tunnel helper (PID $($NgrokProcess.Id))..." -ForegroundColor Yellow
        Stop-Process -Id $NgrokProcess.Id -ErrorAction SilentlyContinue
    }
}
