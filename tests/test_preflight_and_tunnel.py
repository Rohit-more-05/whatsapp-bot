"""Offline tests for startup preflight, ngrok tunnel helper, and local simulation script.

All tests pass ``env_file=None`` and inject doubles so the real ``.env`` file is never
inspected and no live external network or ngrok tunnel is ever opened.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.config import load_settings
from app.preflight import format_report_text, run_preflight
from app.preflight import main as preflight_main
from app.tunnel import (
    build_dry_run_plan,
    build_webhook_callback_url,
    start_ngrok_tunnel,
    stop_ngrok_tunnel,
)
from scripts.simulate_local import run_scripted_simulation
from scripts.start_ngrok import main as start_ngrok_main


class _FakeNgrokProvider:
    def __init__(self, public_url: str = "http://tek-tranzit-demo.ngrok-free.app") -> None:
        self.public_url = public_url
        self.tokens_set: list[str] = []
        self.connect_calls: list[tuple[int, str, bool]] = []
        self.disconnected: list[str] = []
        self.killed = False

    def set_auth_token(self, token: str) -> None:
        self.tokens_set.append(token)

    def connect(self, addr: int, proto: str = "http", bind_tls: bool = True) -> SimpleNamespace:
        self.connect_calls.append((addr, proto, bind_tls))
        return SimpleNamespace(public_url=self.public_url)

    def disconnect(self, public_url: str) -> None:
        self.disconnected.append(public_url)

    def kill(self) -> None:
        self.killed = True


def test_preflight_offline_mode_passes_and_detects_missing_deps(tmp_path: Path) -> None:
    settings = load_settings(
        env_file=None,
        data_dir=tmp_path / "data",
        sqlite_db_path=tmp_path / "state" / "state.db",
        auto_seed_csv=True,
        channel_mode="simulated",
        platform_boundary_mode="dummy",
    )

    ok_report = run_preflight(
        settings,
        mode="offline",
        check_port=True,
        package_checker=lambda _: True,
        port_checker=lambda _h, _p: True,
    )
    assert ok_report.mode == "offline"
    assert ok_report.ok is True
    assert ok_report.failed_count == 0
    rendered = format_report_text(ok_report)
    assert "OFFLINE mode" in rendered
    assert "Result: READY" in rendered

    missing_pkg_report = run_preflight(
        settings,
        mode="offline",
        check_port=False,
        package_checker=lambda mod: mod != "fastapi",
    )
    assert missing_pkg_report.ok is False
    assert missing_pkg_report.failed_count == 1
    assert any(
        c.name == "python_dependencies" and c.status == "fail" for c in missing_pkg_report.checks
    )

    no_seed_settings = load_settings(
        env_file=None,
        data_dir=tmp_path / "empty_data",
        sqlite_db_path=tmp_path / "state" / "state.db",
        auto_seed_csv=False,
    )
    missing_csv_report = run_preflight(
        no_seed_settings,
        mode="offline",
        check_port=False,
        package_checker=lambda _: True,
    )
    assert missing_csv_report.ok is False
    assert any(
        c.name == "csv_data_files" and c.status == "fail" for c in missing_csv_report.checks
    )


def test_preflight_live_mode_validates_credentials_without_leaking_secrets(tmp_path: Path) -> None:
    wa_secret = "never-leak-live-wa-token"
    verify_secret = "never-leak-live-verify-token"
    app_secret = "never-leak-live-app-secret"
    gemini_secret = "never-leak-live-gemini-key"
    ngrok_secret = "never-leak-live-ngrok-token"

    # Missing live credentials should fail cleanly
    missing_settings = load_settings(
        env_file=None,
        data_dir=tmp_path / "data",
        sqlite_db_path=tmp_path / "state" / "live.db",
        channel_mode="whatsapp",
        platform_boundary_mode="live",
    )
    fail_report = run_preflight(
        missing_settings,
        mode="live",
        check_port=False,
        package_checker=lambda _: True,
        ngrok_checker=lambda: None,
    )
    assert fail_report.ok is False
    fail_names = {c.name for c in fail_report.checks if c.status == "fail"}
    assert {"live_credentials", "ngrok_runtime"} <= fail_names

    # Full live credentials pass and never leak any secret string in text or JSON
    live_settings = load_settings(
        env_file=None,
        data_dir=tmp_path / "data",
        sqlite_db_path=tmp_path / "state" / "live.db",
        channel_mode="whatsapp",
        platform_boundary_mode="live",
        wa_token=wa_secret,
        wa_phone_number_id="123456789012345",
        wa_verify_token=verify_secret,
        wa_app_secret=app_secret,
        gemini_api_key=gemini_secret,
        ngrok_authtoken=ngrok_secret,
    )
    pass_report = run_preflight(
        live_settings,
        mode="live",
        check_port=True,
        package_checker=lambda _: True,
        port_checker=lambda _h, _p: True,
        ngrok_checker=lambda: "C:\\ngrok\\ngrok.exe",
    )
    assert pass_report.ok is True
    assert pass_report.failed_count == 0

    serialized = json.dumps(pass_report.to_dict()) + "\n" + format_report_text(pass_report)
    for secret in (wa_secret, verify_secret, app_secret, gemini_secret, ngrok_secret):
        assert secret not in serialized


def test_ngrok_tunnel_dry_run_and_offline_provider_lifecycle(tmp_path: Path) -> None:
    secret_token = "never-leak-ngrok-authtoken"
    settings = load_settings(
        env_file=None,
        port=8015,
        data_dir=tmp_path / "data",
        sqlite_db_path=tmp_path / "state.db",
        ngrok_authtoken=secret_token,
    )

    dry_plan = build_dry_run_plan(settings)
    assert dry_plan.dry_run is True
    assert dry_plan.port == 8015
    assert dry_plan.local_url == "http://127.0.0.1:8015"
    assert dry_plan.webhook_callback_url.endswith("/webhook")
    assert dry_plan.authtoken_configured is True
    assert secret_token not in json.dumps(dry_plan.to_dict())

    provider = _FakeNgrokProvider(public_url="http://tek-tranzit-demo.ngrok-free.app/")
    active_plan = start_ngrok_tunnel(settings, provider=provider)
    assert active_plan.dry_run is False
    assert active_plan.public_url == "https://tek-tranzit-demo.ngrok-free.app/"
    assert active_plan.webhook_callback_url == "https://tek-tranzit-demo.ngrok-free.app/webhook"
    assert provider.tokens_set == [secret_token]
    assert provider.connect_calls == [(8015, "http", True)]
    assert secret_token not in json.dumps(active_plan.to_dict())

    stop_ngrok_tunnel(active_plan.public_url, provider=provider)
    assert provider.disconnected == [active_plan.public_url]
    assert provider.killed is True

    assert (
        build_webhook_callback_url("https://example.ngrok-free.app/")
        == "https://example.ngrok-free.app/webhook"
    )


def test_scripted_offline_simulation_runner_passes() -> None:
    report = run_scripted_simulation()
    assert report["status"] == "passed"
    assert report["health_handler_mode"] == "GeminiInboundMessageHandler"
    assert report["ready_status"] == "ready"
    assert report["webhook_verification"]["valid_status"] == 200
    assert report["webhook_verification"]["invalid_status"] == 403
    assert report["signature_rejection_status"] == 403
    assert report["status_only"]["reason"] == "status_only"
    assert report["scenarios"]["faq_replies"] == 1
    assert report["scenarios"]["fare_replies"] == 1
    assert report["scenarios"]["unavailable_driver_replies"] == 1
    assert report["scenarios"]["confirm_replies"] == 1
    assert report["scenarios"]["duplicate_delivery"]["reason"] == "duplicate_only"
    assert report["scenarios"]["duplicate_delivery"]["replies_sent"] == 0
    assert (
        report["scenarios"]["duplicate_delivery"]["graph_calls_before"]
        == report["scenarios"]["duplicate_delivery"]["graph_calls_after"]
    )
    assert report["persistence"]["customer_bookings_count"] == 1
    assert report["persistence"]["final_booking_status"] == "cancelled"
    assert report["graph_api_v25_dispatches"]["all_endpoints_v25"] is True


def test_preflight_and_ngrok_cli_offline_json(capsys: pytest.CaptureFixture[str]) -> None:
    rc_preflight = preflight_main(
        [
            "--mode",
            "offline",
            "--no-env-file",
            "--skip-port-check",
            "--port",
            "8000",
            "--json",
        ]
    )
    assert rc_preflight == 0
    preflight_payload = json.loads(capsys.readouterr().out)
    assert preflight_payload["mode"] == "offline"
    assert preflight_payload["ok"] is True
    assert preflight_payload["config_summary"]["port"] == 8000

    rc_ngrok = start_ngrok_main(
        ["--dry-run", "--no-env-file", "--port", "8000", "--json"]
    )
    assert rc_ngrok == 0
    ngrok_payload = json.loads(capsys.readouterr().out)
    assert ngrok_payload["dry_run"] is True
    assert ngrok_payload["port"] == 8000
    assert ngrok_payload["local_url"] == "http://127.0.0.1:8000"
    assert ngrok_payload["webhook_callback_url"].endswith("/webhook")


def test_windows_docs_and_scripts_deliverables_present() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    required_paths = [
        "README.md",
        "requirements.txt",
        ".env.example",
        "scripts/preflight.ps1",
        "scripts/start_bot.ps1",
        "scripts/run_offline_tests.ps1",
        "scripts/start_ngrok.py",
        "scripts/simulate_local.py",
        "scripts/verify_webhook_offline.py",
    ]
    for rel in required_paths:
        target = repo_root / rel
        assert target.exists(), f"Missing required deliverable: {rel}"
        assert target.stat().st_size > 0, f"Deliverable file is empty: {rel}"

    readme_text = (repo_root / "README.md").read_text(encoding="utf-8")
    for expected_snippet in (
        "requirements.txt",
        "start_bot.ps1",
        "run_offline_tests.ps1",
        "preflight.ps1",
        "start_ngrok.py",
        "simulate_local.py",
        "Meta App Dashboard",
        "v25.0",
    ):
        assert expected_snippet in readme_text, f"README.md missing section for {expected_snippet}"
