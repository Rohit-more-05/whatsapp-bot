"""Secret-safe Windows-first startup preflight checks for the Tek Tranzit bot.

Run offline without reading ``.env``:
    python -m app.preflight --mode offline --no-env-file

Run live readiness validation (reads boolean credential presence only, never prints values):
    python -m app.preflight --mode live
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import shutil
import socket
import sys
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Literal

from app.boundaries.scanner import scan_dummy_components
from app.config import Settings, load_settings

CheckStatus = Literal["pass", "warn", "fail"]
PreflightMode = Literal["offline", "live", "auto"]

CORE_PACKAGES: tuple[tuple[str, str], ...] = (
    ("fastapi", "fastapi"),
    ("uvicorn", "uvicorn"),
    ("pydantic", "pydantic"),
    ("pydantic_settings", "pydantic-settings"),
    ("httpx", "httpx"),
    ("google.genai", "google-genai"),
    ("pyngrok", "pyngrok"),
)

SHEETS_PACKAGES: tuple[tuple[str, str], ...] = (
    ("googleapiclient", "google-api-python-client"),
    ("google.oauth2", "google-auth"),
)


@dataclass
class PreflightCheck:
    """Single preflight check outcome."""

    name: str
    status: CheckStatus
    message: str
    remediation: str = ""


@dataclass
class PreflightReport:
    """Aggregated preflight validation report."""

    mode: Literal["offline", "live"]
    ok: bool
    checks: list[PreflightCheck] = field(default_factory=list)
    config_summary: dict[str, Any] = field(default_factory=dict)

    @property
    def failed_count(self) -> int:
        return sum(1 for c in self.checks if c.status == "fail")

    @property
    def warning_count(self) -> int:
        return sum(1 for c in self.checks if c.status == "warn")

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "ok": self.ok,
            "failed_count": self.failed_count,
            "warning_count": self.warning_count,
            "checks": [asdict(c) for c in self.checks],
            "config_summary": self.config_summary,
        }


def _default_package_checker(module_name: str) -> bool:
    return importlib.util.find_spec(module_name) is not None


def _default_port_checker(host: str, port: int) -> bool:
    """Return True if ``host:port`` is currently available to bind."""
    bind_host = "127.0.0.1" if host in {"0.0.0.0", "::", ""} else host
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind((bind_host, port))
            return True
        except OSError:
            return False


def _default_ngrok_checker() -> str | None:
    """Return path to ngrok binary if discoverable, or 'pyngrok' if pyngrok is installed."""
    binary = shutil.which("ngrok")
    if binary:
        return binary
    if importlib.util.find_spec("pyngrok") is not None:
        return "pyngrok"
    return None


def _resolve_mode(mode: PreflightMode, settings: Settings) -> Literal["offline", "live"]:
    if mode in {"offline", "live"}:
        return mode
    if settings.platform_boundary_mode == "live" or settings.channel_mode == "whatsapp":
        return "live"
    return "offline"


def run_preflight(
    settings: Settings,
    *,
    mode: PreflightMode = "auto",
    check_port: bool = True,
    env_file_path: Path | None = None,
    package_checker: Callable[[str], bool] | None = None,
    port_checker: Callable[[str, int], bool] | None = None,
    ngrok_checker: Callable[[], str | None] | None = None,
) -> PreflightReport:
    """Execute Windows-first startup preflight checks without exposing any secrets."""
    resolved_mode = _resolve_mode(mode, settings)
    pkg_check = package_checker or _default_package_checker
    is_port_free = port_checker or _default_port_checker
    find_ngrok = ngrok_checker or _default_ngrok_checker

    checks: list[PreflightCheck] = []

    # 1. Python runtime version
    py_ver = sys.version_info
    if (py_ver.major, py_ver.minor) >= (3, 11):
        checks.append(
            PreflightCheck(
                name="python_version",
                status="pass",
                message=f"Python {py_ver.major}.{py_ver.minor}.{py_ver.micro} satisfies >=3.11.",
            )
        )
    else:
        checks.append(
            PreflightCheck(
                name="python_version",
                status="fail",
                message=f"Python {py_ver.major}.{py_ver.minor}.{py_ver.micro} is below 3.11.",
                remediation="Install Python 3.11+ on Windows and recreate .venv.",
            )
        )

    # 2. Core Python dependencies
    missing_core = [pkg for mod, pkg in CORE_PACKAGES if not pkg_check(mod)]
    if not missing_core:
        checks.append(
            PreflightCheck(
                name="python_dependencies",
                status="pass",
                message="All required core Python packages are installed.",
            )
        )
    else:
        checks.append(
            PreflightCheck(
                name="python_dependencies",
                status="fail",
                message=f"Missing required packages: {', '.join(missing_core)}.",
                remediation="Run: pip install -r requirements.txt",
            )
        )

    # 3. Optional Google Sheets dependencies when enabled
    if settings.google_sheets_sync_enabled:
        missing_sheets = [pkg for mod, pkg in SHEETS_PACKAGES if not pkg_check(mod)]
        if missing_sheets:
            checks.append(
                PreflightCheck(
                    name="google_sheets_dependencies",
                    status="fail",
                    message=f"Google Sheets sync enabled but packages missing: {', '.join(missing_sheets)}.",
                    remediation="Run: pip install -r requirements.txt (or set GOOGLE_SHEETS_SYNC_ENABLED=false).",
                )
            )
        else:
            checks.append(
                PreflightCheck(
                    name="google_sheets_dependencies",
                    status="pass",
                    message="Optional Google Sheets client packages are installed.",
                )
            )

    # 4. Data directory and CSV files
    csv_paths = {
        "fares.csv": settings.fares_csv_path,
        "drivers.csv": settings.drivers_csv_path,
        "faq.csv": settings.faq_csv_path,
        "bookings.csv": settings.bookings_csv_path,
    }
    missing_csv = [name for name, path in csv_paths.items() if not path.exists()]
    if not missing_csv:
        checks.append(
            PreflightCheck(
                name="csv_data_files",
                status="pass",
                message=f"All 4 CSV datasets are present in '{settings.data_dir}'.",
            )
        )
    elif settings.auto_seed_csv:
        checks.append(
            PreflightCheck(
                name="csv_data_files",
                status="warn",
                message=(
                    f"Missing CSV files ({', '.join(missing_csv)}) in '{settings.data_dir}', "
                    "but AUTO_SEED_CSV=true will seed them on startup."
                ),
                remediation="Run: python -m app.data.seed (optional; auto-seeded on boot).",
            )
        )
    else:
        checks.append(
            PreflightCheck(
                name="csv_data_files",
                status="fail",
                message=f"Missing CSV files ({', '.join(missing_csv)}) and AUTO_SEED_CSV=false.",
                remediation="Run: python -m app.data.seed or set AUTO_SEED_CSV=true.",
            )
        )

    # 5. SQLite state directory readiness
    sqlite_parent = settings.sqlite_db_path.parent
    if sqlite_parent.exists():
        if os.access(sqlite_parent, os.W_OK):
            checks.append(
                PreflightCheck(
                    name="sqlite_storage",
                    status="pass",
                    message=f"SQLite parent directory '{sqlite_parent}' is writable.",
                )
            )
        else:
            checks.append(
                PreflightCheck(
                    name="sqlite_storage",
                    status="fail",
                    message=f"SQLite parent directory '{sqlite_parent}' is not writable.",
                    remediation="Grant write permission or point SQLITE_DB_PATH to a writable folder.",
                )
            )
    else:
        checks.append(
            PreflightCheck(
                name="sqlite_storage",
                status="pass",
                message=f"SQLite parent directory '{sqlite_parent}' will be created on startup.",
            )
        )

    # 6. Mode & boundary coherence
    if resolved_mode == "offline":
        if settings.channel_mode == "simulated" and settings.platform_boundary_mode == "dummy":
            checks.append(
                PreflightCheck(
                    name="boundary_mode",
                    status="pass",
                    message="Offline isolation active (CHANNEL_MODE=simulated, PLATFORM_BOUNDARY_MODE=dummy).",
                )
            )
        else:
            checks.append(
                PreflightCheck(
                    name="boundary_mode",
                    status="warn",
                    message=(
                        f"Running offline preflight while CHANNEL_MODE={settings.channel_mode} "
                        f"and PLATFORM_BOUNDARY_MODE={settings.platform_boundary_mode}."
                    ),
                    remediation="Set CHANNEL_MODE=simulated and PLATFORM_BOUNDARY_MODE=dummy for offline runs.",
                )
            )
    else:
        if env_file_path is not None and not env_file_path.exists():
            checks.append(
                PreflightCheck(
                    name="env_file",
                    status="warn",
                    message=f"Environment file '{env_file_path.name}' not found; relying on process environment.",
                    remediation="Copy .env.example to .env and fill in live credentials locally.",
                )
            )

        if settings.channel_mode == "whatsapp" and settings.platform_boundary_mode == "live":
            checks.append(
                PreflightCheck(
                    name="boundary_mode",
                    status="pass",
                    message="Live WhatsApp mode active (CHANNEL_MODE=whatsapp, PLATFORM_BOUNDARY_MODE=live).",
                )
            )
        else:
            checks.append(
                PreflightCheck(
                    name="boundary_mode",
                    status="fail",
                    message=(
                        "Live mode requires CHANNEL_MODE=whatsapp and PLATFORM_BOUNDARY_MODE=live "
                        f"(got channel_mode={settings.channel_mode}, "
                        f"platform_boundary_mode={settings.platform_boundary_mode})."
                    ),
                    remediation="Set CHANNEL_MODE=whatsapp and PLATFORM_BOUNDARY_MODE=live in .env.",
                )
            )

        # Boolean-only credential checks (never read or display raw secret strings)
        creds = settings.redacted_summary()["credentials_present"]
        required_live_keys = (
            ("wa_token", "WA_TOKEN"),
            ("wa_phone_number_id", "WA_PHONE_NUMBER_ID"),
            ("wa_verify_token", "WA_VERIFY_TOKEN"),
            ("gemini_api_key", "GEMINI_API_KEY"),
        )
        missing_live = [env_key for field_key, env_key in required_live_keys if not creds[field_key]]
        if not missing_live:
            checks.append(
                PreflightCheck(
                    name="live_credentials",
                    status="pass",
                    message="All required Meta WhatsApp and Gemini credentials are present.",
                )
            )
        else:
            checks.append(
                PreflightCheck(
                    name="live_credentials",
                    status="fail",
                    message=f"Missing required live credentials: {', '.join(missing_live)}.",
                    remediation="Populate the missing keys in your local .env file (never commit .env).",
                )
            )

        if creds["wa_app_secret"]:
            checks.append(
                PreflightCheck(
                    name="webhook_signature_secret",
                    status="pass",
                    message="WA_APP_SECRET is configured for X-Hub-Signature-256 verification.",
                )
            )
        else:
            checks.append(
                PreflightCheck(
                    name="webhook_signature_secret",
                    status="warn",
                    message="WA_APP_SECRET is not set; X-Hub-Signature-256 verification will be skipped.",
                    remediation="Set WA_APP_SECRET from Meta App Settings -> Basic for webhook security.",
                )
            )

        # ngrok availability and authtoken presence
        ngrok_source = find_ngrok()
        if ngrok_source:
            checks.append(
                PreflightCheck(
                    name="ngrok_runtime",
                    status="pass",
                    message=f"ngrok tunneling available via '{ngrok_source}'.",
                )
            )
        else:
            checks.append(
                PreflightCheck(
                    name="ngrok_runtime",
                    status="fail",
                    message="Neither ngrok CLI nor pyngrok was found on PATH / Python environment.",
                    remediation="Run: pip install pyngrok (or install ngrok for Windows).",
                )
            )

        if creds["ngrok_authtoken"]:
            checks.append(
                PreflightCheck(
                    name="ngrok_authtoken",
                    status="pass",
                    message="NGROK_AUTHTOKEN is present.",
                )
            )
        else:
            checks.append(
                PreflightCheck(
                    name="ngrok_authtoken",
                    status="warn",
                    message="NGROK_AUTHTOKEN is not set; ngrok may reject tunnels unless already configured via CLI.",
                    remediation="Set NGROK_AUTHTOKEN in .env or run: ngrok config add-authtoken <token>.",
                )
            )

        # Optional Google Sheets live configuration check
        if settings.google_sheets_sync_enabled:
            creds_file = settings.google_sheets_credentials_file.strip()
            has_sheet_id = settings.has_sheets_configuration
            has_creds_file = bool(creds_file and Path(creds_file).exists())
            if has_sheet_id and has_creds_file:
                checks.append(
                    PreflightCheck(
                        name="google_sheets_config",
                        status="pass",
                        message="Google Sheets spreadsheet ID and credentials file are configured.",
                    )
                )
            else:
                checks.append(
                    PreflightCheck(
                        name="google_sheets_config",
                        status="fail",
                        message="Google Sheets sync is enabled but spreadsheet ID or credentials file is missing.",
                        remediation="Set GOOGLE_SHEETS_SPREADSHEET_ID and a valid GOOGLE_SHEETS_CREDENTIALS_FILE, or disable sync.",
                    )
                )

        # Admin route shielding & integration auth readiness checks
        if settings.effective_shield_admin_routes:
            if settings.has_admin_api_key:
                checks.append(
                    PreflightCheck(
                        name="admin_route_shielding",
                        status="pass",
                        message="Private administrative routes are shielded with ADMIN_API_KEY.",
                    )
                )
            else:
                checks.append(
                    PreflightCheck(
                        name="admin_route_shielding",
                        status="warn",
                        message=(
                            "Private administrative routes are fail-closed shielded, but ADMIN_API_KEY "
                            "is not set (all /api/v1/* and /health/deep requests will return 403)."
                        ),
                        remediation="Set ADMIN_API_KEY in .env to access shielded admin/diagnostic endpoints.",
                    )
                )
        else:
            checks.append(
                PreflightCheck(
                    name="admin_route_shielding",
                    status="warn",
                    message="SHIELD_ADMIN_ROUTES is disabled in live mode.",
                    remediation="Set SHIELD_ADMIN_ROUTES=true and configure ADMIN_API_KEY before exposing via ngrok.",
                )
            )

        if settings.has_integration_auth:
            checks.append(
                PreflightCheck(
                    name="integration_auth",
                    status="pass",
                    message="POST /integration/events authentication credentials are configured.",
                )
            )
        else:
            checks.append(
                PreflightCheck(
                    name="integration_auth",
                    status="warn",
                    message="Neither INTEGRATION_API_KEY nor INTEGRATION_WEBHOOK_SECRET is set (POST /integration/events will fail closed).",
                    remediation="Set INTEGRATION_API_KEY and/or INTEGRATION_WEBHOOK_SECRET in .env to enable authenticated integration events.",
                )
            )

    # 7. Dummy component scanner check (§8)
    scan_report = scan_dummy_components(mode="live" if resolved_mode == "live" else "dummy")
    if scan_report.ok_for_current_mode:
        checks.append(
            PreflightCheck(
                name="dummy_scanner",
                status="pass",
                message=(
                    f"Scanned {scan_report.scanned_files} source files "
                    f"(unregistered={scan_report.unregistered_count}, "
                    f"live_violations={scan_report.live_violations_count})."
                ),
            )
        )
    else:
        checks.append(
            PreflightCheck(
                name="dummy_scanner",
                status="fail",
                message=(
                    f"Dummy scanner reported unregistered={scan_report.unregistered_count}, "
                    f"live_violations={scan_report.live_violations_count} in {resolved_mode} mode."
                ),
                remediation="Run: python -m app.boundaries.scanner --strict-live to inspect findings.",
            )
        )

    # 8. Port availability check
    if check_port:
        if is_port_free(settings.host, settings.port):
            checks.append(
                PreflightCheck(
                    name="port_availability",
                    status="pass",
                    message=f"Local TCP port {settings.port} is available.",
                )
            )
        else:
            checks.append(
                PreflightCheck(
                    name="port_availability",
                    status="warn",
                    message=f"Local TCP port {settings.port} is currently in use.",
                    remediation=(
                        f"Stop the process using port {settings.port} or start with a different PORT."
                    ),
                )
            )

    ok = all(c.status != "fail" for c in checks)
    return PreflightReport(
        mode=resolved_mode,
        ok=ok,
        checks=checks,
        config_summary=settings.redacted_summary(),
    )


def format_report_text(report: PreflightReport) -> str:
    """Format a human-readable Windows terminal summary of preflight results."""
    lines = [
        f"Tek Tranzit Startup Preflight ({report.mode.upper()} mode)",
        "=" * 56,
    ]
    badge = {"pass": "[PASS]", "warn": "[WARN]", "fail": "[FAIL]"}
    for item in report.checks:
        lines.append(f"{badge[item.status]} {item.name}: {item.message}")
        if item.remediation and item.status != "pass":
            lines.append(f"       -> {item.remediation}")
    lines.append("-" * 56)
    summary_status = "READY" if report.ok else "BLOCKED"
    lines.append(
        f"Result: {summary_status} (failures={report.failed_count}, warnings={report.warning_count})"
    )
    return "\n".join(lines)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run secret-safe startup preflight checks for Tek Tranzit."
    )
    parser.add_argument(
        "--mode",
        choices=("offline", "live", "auto"),
        default="auto",
        help="Validation mode: offline (simulated/dummy), live (WhatsApp + Gemini + ngrok), or auto.",
    )
    parser.add_argument(
        "--env-file",
        default=".env",
        help="Path to env file to load (default: .env). Ignored when --no-env-file is passed.",
    )
    parser.add_argument(
        "--no-env-file",
        action="store_true",
        help="Do not read any .env file (recommended for offline checks and CI).",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=None,
        help="Override port to check.",
    )
    parser.add_argument(
        "--skip-port-check",
        action="store_true",
        help="Skip local TCP port bind check.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit JSON output instead of human-readable text.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    env_path = None if args.no_env_file else Path(args.env_file)
    overrides: dict[str, Any] = {}
    if args.port is not None:
        overrides["port"] = args.port
    if args.mode == "offline" and args.no_env_file:
        overrides.setdefault("channel_mode", "simulated")
        overrides.setdefault("platform_boundary_mode", "dummy")

    settings = load_settings(env_file=env_path, **overrides)
    report = run_preflight(
        settings,
        mode=args.mode,
        check_port=not args.skip_port_check,
        env_file_path=env_path,
    )

    if args.json:
        print(json.dumps(report.to_dict(), indent=2))
    else:
        print(format_report_text(report))
    return 0 if report.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
