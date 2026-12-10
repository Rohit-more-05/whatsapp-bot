"""End-to-end offline tests for the FastAPI project scaffold."""

from __future__ import annotations

from fastapi.testclient import TestClient

from app.config import Settings, load_settings
from app.main import create_app
from tests.conftest import FakeSheetsClient


def test_health_and_read_endpoints(offline_settings: Settings) -> None:
    app = create_app(settings=offline_settings)
    with TestClient(app) as client:
        health_resp = client.get("/health", headers={"X-Correlation-ID": "corr-health-1"})
        assert health_resp.status_code == 200
        assert health_resp.headers["X-Correlation-ID"] == "corr-health-1"
        body = health_resp.json()
        assert body["status"] == "ok"
        assert body["sqlite_ok"] is True
        assert body["boundary_mode"] == "dummy"
        assert body["platform_boundary_mode"] == "dummy"
        assert body["google_sheets_sync_enabled"] is False
        assert body["datasets"]["fares"] == 3
        assert body["datasets"]["drivers"] >= 6
        assert body["datasets"]["faq"] >= 6
        assert body["datasets"]["bookings"] == 0

        fares_resp = client.get("/api/v1/fares")
        assert fares_resp.status_code == 200
        assert {f["vehicle_type"] for f in fares_resp.json()} == {"Mini", "Sedan", "SUV"}

        quote_resp = client.post(
            "/api/v1/fares/quote",
            json={"vehicle_type": "SUV", "distance_km": 15.0, "duration_min": 30.0, "is_night": True},
        )
        assert quote_resp.status_code == 200
        quote = quote_resp.json()
        assert quote["vehicle_type"] == "SUV"
        # 140 + (15 * 22 = 330) + (30 * 2.5 = 75) = 545, + 20% night surcharge (109) = 654.0
        assert quote["estimated_fare_inr"] == 654.0

        drivers_resp = client.get(
            "/api/v1/drivers", params={"vehicle_type": "Sedan", "status": "available"}
        )
        assert drivers_resp.status_code == 200
        assert len(drivers_resp.json()) == 2

        faq_resp = client.get("/api/v1/faq", params={"q": "airport pickup"})
        assert faq_resp.status_code == 200
        assert len(faq_resp.json()) >= 1


def test_booking_lifecycle_retry_dedup_and_diagnostics(
    offline_settings: Settings,
    fake_sheets_client: FakeSheetsClient,
) -> None:
    enabled_settings = load_settings(
        env_file=None,
        app_env="test",
        data_dir=offline_settings.data_dir,
        sqlite_db_path=offline_settings.sqlite_db_path,
        platform_boundary_mode="dummy",
        google_sheets_sync_enabled=True,
        google_sheets_spreadsheet_id="test-sheet-id",
    )
    app = create_app(settings=enabled_settings, sheets_client=fake_sheets_client)

    payload = {
        "customer_phone": "+919876501234",
        "customer_name": "Meera Iyer",
        "pickup_location": "Airport",
        "dropoff_location": "Koramangala",
        "pickup_time": "2026-12-11 10:00",
        "vehicle_type": "Sedan",
        "distance_km": 35.0,
        "zone": "Airport",
        "idempotency_key": "api-booking-retry-1",
    }

    with TestClient(app) as client:
        # First booking creates record (201), syncs to fake sheet, emits 3 dummy boundary events.
        first = client.post("/api/v1/bookings", json=payload)
        assert first.status_code == 201
        first_data = first.json()
        assert first_data["created"] is True
        assert first_data["deduplicated"] is False
        assert first_data["booking"]["sheets_synced"] is True
        booking_id = first_data["booking"]["booking_id"]
        assert len(fake_sheets_client.rows) == 1

        # Second identical request deduplicates (200) and does NOT duplicate sheet or boundary events.
        second = client.post("/api/v1/bookings", json=payload)
        assert second.status_code == 200
        second_data = second.json()
        assert second_data["created"] is False
        assert second_data["deduplicated"] is True
        assert second_data["booking"]["booking_id"] == booking_id
        assert len(fake_sheets_client.rows) == 1

        # Retrieve booking by ID and list bookings.
        get_resp = client.get(f"/api/v1/bookings/{booking_id}")
        assert get_resp.status_code == 200
        assert get_resp.json()["booking_id"] == booking_id

        list_resp = client.get("/api/v1/bookings", params={"customer_phone": "+919876501234"})
        assert list_resp.status_code == 200
        assert len(list_resp.json()) == 1

        # Diagnostics verifies exactly 3 creation boundary events and phone masking in telemetry.
        diag_resp = client.get("/api/v1/diagnostics/events", params={"limit": 100})
        assert diag_resp.status_code == 200
        diag = diag_resp.json()
        assert diag["boundary_mode"] == "dummy"
        assert len(diag["platform_events"]) == 3
        telemetry_blob = str(diag["telemetry_events"])
        assert "+919876501234" not in telemetry_blob
        assert "1234" in telemetry_blob

        # Cancel booking releases driver and emits website cancellation event.
        cancel_resp = client.post(
            f"/api/v1/bookings/{booking_id}/cancel",
            json={"reason": "Flight rescheduled"},
        )
        assert cancel_resp.status_code == 200
        assert cancel_resp.json()["status"] == "cancelled"

        # Sync endpoint reports all bookings already synced.
        sync_resp = client.post("/api/v1/bookings/sync-sheets")
        assert sync_resp.status_code == 200
        assert sync_resp.json()["reason"] == "all_synced"
