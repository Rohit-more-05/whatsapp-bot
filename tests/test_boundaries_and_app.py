"""Tests for dummy platform boundaries and the FastAPI application scaffold."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.boundaries.platform import LivePlatformBoundaryBlockedError
from app.config import Settings, load_settings
from app.container import AppContainer
from app.main import create_app
from app.models import BookingRequest, VehicleType


def test_dummy_platform_boundaries_record_locally_and_block_live_calls(
    app_container: AppContainer,
) -> None:
    boundaries = app_container.boundaries
    assert boundaries.mode == "dummy"
    assert boundaries.channel.is_dummy is True
    assert boundaries.website.is_dummy is True
    assert boundaries.dispatch.is_dummy is True

    with pytest.raises(LivePlatformBoundaryBlockedError):
        boundaries.assert_live_allowed("whatsapp_graph_api_send")

    # Booking creation emits website + dispatch boundary events into SQLite
    result = app_container.data_store.create_booking(
        BookingRequest(
            customer_phone="+919811112222",
            customer_name="Devika Rao",
            pickup_location="Koramangala",
            dropoff_location="Electronic City",
            pickup_time="2026-12-11 09:00",
            vehicle_type=VehicleType.MINI,
            distance_km=12.0,
            idempotency_key="boundary-test-1",
        )
    )
    boundaries.channel.send_booking_confirmation(result.booking)

    website_events = app_container.state_store.list_platform_events(boundary="website_dummy")
    dispatch_events = app_container.state_store.list_platform_events(boundary="dispatch_dummy")
    channel_events = app_container.state_store.list_platform_events(boundary="channel_dummy")

    assert any(e.event_type == "booking.created" for e in website_events)
    assert any(e.event_type == "driver_assigned" for e in dispatch_events)
    assert any(e.event_type == "booking_confirmation" for e in channel_events)


def test_fastapi_health_and_ready_endpoints(tmp_path: Path) -> None:
    settings = load_settings(
        env_file=None,
        app_env="test",
        data_dir=tmp_path / "data",
        sqlite_db_path=tmp_path / "state.db",
        wa_token="top-secret-wa-token-never-expose",
        gemini_api_key="top-secret-gemini-key-never-expose",
        auto_seed_csv=True,
    )
    app = create_app(settings=settings)

    with TestClient(app) as client:
        health_resp = client.get("/health")
        assert health_resp.status_code == 200
        health_data = health_resp.json()
        assert health_data["status"] == "ok"
        assert health_data["channel_mode"] == "simulated"
        assert health_data["platform_boundary_mode"] == "dummy"

        ready_resp = client.get("/ready")
        assert ready_resp.status_code == 200
        ready_data = ready_resp.json()
        assert ready_data["status"] == "ready"
        assert ready_data["checks"]["sqlite"] is True
        assert all(ready_data["checks"]["csv_files"].values())
        assert ready_data["checks"]["google_sheets_sync_enabled"] is False
        assert ready_data["config"]["credentials_present"]["wa_token"] is True
        assert ready_data["config"]["credentials_present"]["gemini_api_key"] is True

        # Ensure secrets are never present in endpoint response text
        assert "top-secret-wa-token-never-expose" not in ready_resp.text
        assert "top-secret-gemini-key-never-expose" not in ready_resp.text

        # Startup telemetry was persisted to SQLite
        startup_events = app.state.container.state_store.list_telemetry_events(
            event_name="app.startup"
        )
        assert len(startup_events) == 1


def test_fastapi_ready_reports_degraded_when_csv_missing(tmp_path: Path) -> None:
    settings: Settings = load_settings(
        env_file=None,
        app_env="test",
        data_dir=tmp_path / "empty_data",
        sqlite_db_path=tmp_path / "state.db",
        auto_seed_csv=False,
    )
    app = create_app(settings=settings)

    with TestClient(app) as client:
        ready_resp = client.get("/ready")
        assert ready_resp.status_code == 503
        data = ready_resp.json()
        assert data["status"] == "degraded"
        assert data["checks"]["sqlite"] is True
        assert not any(data["checks"]["csv_files"].values())
