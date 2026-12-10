"""Regression tests for dummy registry/scanner, deep health (§8), telemetry toggle/runner, and separate chat logging (§9)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.boundaries import (
    DummyRegistry,
    DummyRegistryEntry,
    scan_dummy_components,
)
from app.boundaries.scanner import main as scanner_main
from app.config import load_settings
from app.main import create_app
from app.telemetry_runner import (
    main as telemetry_runner_main,
)
from app.telemetry_runner import (
    run_telemetry_report,
    run_telemetry_toggle_verification,
)


def test_dummy_registry_and_scanner_detect_registered_unregistered_and_live_violations(
    tmp_path: Path,
) -> None:
    # 1. Clean repository scan passes with zero unregistered dummies and zero live violations
    clean_report = scan_dummy_components(mode="dummy")
    assert clean_report.scanned_files >= 10
    assert clean_report.unregistered_count == 0
    assert clean_report.live_violations_count == 0
    assert clean_report.ok_for_current_mode is True
    discovered_symbols = {f.symbol for f in clean_report.findings}
    assert {
        "DummyChannelBoundary",
        "DummyWebsiteIntegrationBoundary",
        "DummyDispatchBoundary",
        "SimulatedChannel",
        "FakeGeminiModel",
    } <= discovered_symbols

    # 2. Synthetic source directory detects unregistered stub class, TODO(live) marker, and NotImplementedError
    synth_app = tmp_path / "synth_app"
    synth_app.mkdir()
    (synth_app / "unregistered_stub.py").write_text(
        (
            "class DummyUnregisteredPaymentGateway:\n"
            "    is_dummy = True\n"
            "    def charge(self):\n"
            "        # TODO(live): replace with live Razorpay adapter\n"
            "        raise NotImplementedError('pending')\n"
        ),
        encoding="utf-8",
    )
    registry = DummyRegistry(boundary_mode="live")
    registry.register(
        DummyRegistryEntry(
            component_id="channel.outbound",
            category="channel",
            implementation="SimulatedChannel",
            is_dummy=True,
            mode="dummy",
            live_ready=False,
            blocking_for_live=True,
            replacement_target="WhatsAppCloudAPISender",
            module_path="app.channels.simulated",
        )
    )
    violation_report = scan_dummy_components(
        source_root=synth_app,
        registry=registry,
        mode="live",
    )
    assert violation_report.unregistered_count >= 3
    assert violation_report.live_violations_count == 1
    assert violation_report.ok_for_current_mode is False
    assert violation_report.ready_for_production is False
    kinds = {f.kind for f in violation_report.findings}
    assert {"dummy_class", "marker", "not_implemented", "live_mode_violation"} <= kinds


def test_deep_health_and_dummies_endpoint(tmp_path: Path) -> None:
    wa_secret = "never-leak-deep-wa-token"
    admin_secret = "never-leak-deep-admin-key"
    settings = load_settings(
        env_file=None,
        app_env="test",
        data_dir=tmp_path / "data",
        sqlite_db_path=tmp_path / "state.db",
        wa_token=wa_secret,
        admin_api_key=admin_secret,
        shield_admin_routes=True,
    )
    app = create_app(settings=settings)
    headers = {"X-Admin-Key": admin_secret}

    with TestClient(app) as client:
        resp = client.get("/health/deep", headers=headers)
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "ok"
        sub = body["subsystems"]
        assert sub["sqlite"]["ok"] is True
        assert sub["sqlite"]["journal_mode"].lower() == "wal"
        assert "integration_events" in sub["sqlite"]["table_counts"]
        assert "chat_logs" in sub["sqlite"]["table_counts"]
        assert sub["csv_store"]["ok"] is True
        assert sub["csv_store"]["counts"]["fares"] == 3
        assert sub["csv_store"]["available_drivers_by_vehicle"]["Sedan"] >= 1
        assert sub["dummy_registry"]["total"] == 5
        assert sub["dummy_registry"]["dummy_count"] >= 3
        assert sub["dummy_scanner"]["unregistered_count"] == 0
        assert sub["dummy_scanner"]["ok_for_current_mode"] is True
        assert sub["chat_logging"]["separate_from_telemetry"] is True
        assert body["security"]["admin_routes_shielded"] is True

        # Zero secrets leaked in /health/deep
        assert wa_secret not in resp.text
        assert admin_secret not in resp.text

        # Dedicated dummy scanner endpoint returns full finding list
        dummies_resp = client.get("/api/v1/diagnostics/dummies", headers=headers)
        assert dummies_resp.status_code == 200
        assert dummies_resp.json()["unregistered_count"] == 0
        assert client.get("/api/v1/dummies", headers=headers).status_code == 200


def test_deep_health_returns_503_when_csv_missing(tmp_path: Path) -> None:
    settings = load_settings(
        env_file=None,
        app_env="test",
        data_dir=tmp_path / "missing_csv_dir",
        sqlite_db_path=tmp_path / "state.db",
        auto_seed_csv=False,
    )
    app = create_app(settings=settings)
    with TestClient(app) as client:
        resp = client.get("/health/deep")
        assert resp.status_code == 503
        body = resp.json()
        assert body["status"] == "degraded"
        assert body["subsystems"]["csv_store"]["ok"] is False


def test_runtime_telemetry_toggle_and_separate_chat_logging_isolation(tmp_path: Path) -> None:
    settings = load_settings(
        env_file=None,
        app_env="test",
        data_dir=tmp_path / "data",
        sqlite_db_path=tmp_path / "state.db",
        telemetry_enabled=True,
        telemetry_write_jsonl=True,
        chat_logging_enabled=True,
        chat_log_redact_pii=True,
    )
    app = create_app(settings=settings)

    with TestClient(app) as client:
        # 1. Confirm telemetry is active initially
        s1 = client.get("/api/v1/telemetry/status")
        assert s1.status_code == 200
        assert s1.json()["status"]["enabled"] is True

        # 2. Toggle telemetry OFF at runtime
        t_off = client.post(
            "/api/v1/telemetry/toggle",
            json={"enabled": False, "reason": "maintenance_window"},
        )
        assert t_off.status_code == 200
        assert t_off.json()["status"]["enabled"] is False
        count_after_off = len(app.state.container.state_store.list_telemetry_events(limit=500))

        # 3. Send a web chat message containing a phone number while telemetry is OFF
        r_chat = client.post(
            "/chat",
            json={
                "session_id": "iso_visitor_1",
                "message": "What is your airport pickup policy? Call me at +919876543210",
            },
        )
        assert r_chat.status_code == 200

        # Telemetry did NOT persist any new events while disabled!
        count_after_chat = len(app.state.container.state_store.list_telemetry_events(limit=500))
        assert count_after_chat == count_after_off
        assert app.state.container.telemetry.dropped_while_disabled_count >= 1

        # Separate chat logging STILL recorded inbound & outbound turns independently with PII redacted!
        chat_resp = client.get("/api/v1/diagnostics/chat-logs", params={"channel": "web"})
        assert chat_resp.status_code == 200
        chat_data = chat_resp.json()
        assert chat_data["chat_logger"]["separate_from_telemetry"] is True
        assert chat_data["count"] == 2
        assert "+919876543210" not in chat_resp.text

        chat_jsonl = settings.resolved_chat_log_path
        tel_jsonl = settings.resolved_telemetry_log_path
        assert chat_jsonl.exists()
        assert tel_jsonl.exists()
        assert chat_jsonl != tel_jsonl
        assert "+919876543210" not in chat_jsonl.read_text(encoding="utf-8")

        # 4. Toggle chat logging OFF and telemetry ON -> telemetry resumes, chat logging pauses
        c_off = client.post("/api/v1/chat-logging/toggle", json={"enabled": False})
        assert c_off.status_code == 200
        assert c_off.json()["chat_logger"]["enabled"] is False

        t_on = client.post(
            "/api/v1/telemetry/toggle",
            json={"enabled": True, "reason": "resumed"},
        )
        assert t_on.status_code == 200
        assert t_on.json()["status"]["enabled"] is True

        client.post(
            "/chat",
            json={"session_id": "iso_visitor_1", "message": "Quote Mini for 10 km"},
        )
        assert len(app.state.container.state_store.list_telemetry_events(limit=500)) > count_after_off
        # Chat log count stayed at 2 because chat logging was toggled off
        assert len(app.state.container.state_store.list_chat_logs(limit=50)) == 2


def test_telemetry_runner_report_export_and_cli(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # 1. Built-in toggle verification runner passes offline
    verification = run_telemetry_toggle_verification()
    assert verification["ok"] is True
    assert all(verification["checks"].values())

    # 2. Report & JSONL export from a populated SQLite DB
    settings = load_settings(
        env_file=None,
        app_env="test",
        data_dir=tmp_path / "data",
        sqlite_db_path=tmp_path / "runner_state.db",
    )
    app = create_app(settings=settings)
    with TestClient(app) as client:
        client.get("/health")
        client.post("/chat", json={"session_id": "runner_web_1", "message": "Hello"})

    export_file = tmp_path / "exported_telemetry.jsonl"
    report = run_telemetry_report(settings.sqlite_db_path, export_path=export_file)
    assert report["telemetry"]["total_events"] >= 2
    assert report["telemetry"]["privacy_audit"]["clean"] is True
    assert report["separate_chat_logs_count"] == 2
    assert export_file.exists()
    assert report["exported_count"] == report["telemetry"]["total_events"]

    # 3. CLI entry points for scanner and telemetry runner work cleanly
    rc_scan = scanner_main(["--mode", "dummy", "--json"])
    assert rc_scan == 0
    scan_json = json.loads(capsys.readouterr().out)
    assert scan_json["unregistered_count"] == 0

    rc_tel = telemetry_runner_main(["--verify-toggle", "--json"])
    assert rc_tel == 0
    tel_json = json.loads(capsys.readouterr().out)
    assert tel_json["ok"] is True
