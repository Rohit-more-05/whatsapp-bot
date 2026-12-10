"""Tests for typed config loading, dummy platform boundaries, SQLite state, and telemetry."""

from __future__ import annotations

from pathlib import Path

import pytest

from app.boundaries import (
    LivePlatformBoundaryBlockedError,
    build_platform_boundaries,
)
from app.config import Settings, load_settings
from app.models import BookingRecord, VehicleType, utc_now_iso
from app.state import SQLiteStateStore
from app.telemetry import TelemetryRecorder, mask_phone, sanitize_attributes


def test_typed_config_defaults_and_redacted_summary(tmp_path: Path) -> None:
    cfg = load_settings(
        env_file=None,
        log_level="debug",
        wa_api_version="25.0",
        wa_token="secret-wa-token-value",
        gemini_api_key="secret-gemini-key-value",
        data_dir=tmp_path / "data",
        sqlite_db_path=tmp_path / "state.db",
    )
    assert isinstance(cfg, Settings)
    assert cfg.log_level == "DEBUG"
    assert cfg.wa_api_version == "v25.0"
    assert cfg.is_dummy_boundary is True
    assert cfg.google_sheets_sync_enabled is False
    assert cfg.fares_csv_path == tmp_path / "data" / "fares.csv"
    assert cfg.bookings_csv_path == tmp_path / "data" / "bookings.csv"

    summary = cfg.redacted_summary()
    summary_text = str(summary)
    assert "secret-wa-token-value" not in summary_text
    assert "secret-gemini-key-value" not in summary_text
    assert summary["credentials_present"]["wa_token"] is True
    assert summary["credentials_present"]["gemini_api_key"] is True
    assert summary["platform_boundary_mode"] == "dummy"
    assert summary["google_sheets_sync_enabled"] is False


def test_env_example_contains_all_expected_keys() -> None:
    env_example = Path(__file__).resolve().parents[1] / ".env.example"
    text = env_example.read_text(encoding="utf-8")
    for expected_key in (
        "WA_TOKEN=",
        "WA_PHONE_NUMBER_ID=",
        "WA_VERIFY_TOKEN=",
        "WA_API_VERSION=",
        "GEMINI_API_KEY=",
        "DATA_DIR=",
        "SQLITE_DB_PATH=",
        "AUTO_SEED_CSV=",
        "CHANNEL_MODE=",
        "PLATFORM_BOUNDARY_MODE=",
        "GOOGLE_SHEETS_SYNC_ENABLED=",
        "TELEMETRY_ENABLED=",
    ):
        assert expected_key in text


def test_dummy_platform_boundaries_block_live_and_persist_events(
    offline_settings: Settings,
    sqlite_store: SQLiteStateStore,
    telemetry_recorder: TelemetryRecorder,
) -> None:
    boundaries = build_platform_boundaries(
        offline_settings,
        state_store=sqlite_store,
        telemetry=telemetry_recorder,
    )
    assert boundaries.mode == "dummy"
    assert boundaries.channel.is_dummy is True
    assert boundaries.website.is_dummy is True
    assert boundaries.dispatch.is_dummy is True

    with pytest.raises(LivePlatformBoundaryBlockedError):
        boundaries.assert_live_allowed("send_whatsapp_graph_api")

    now = utc_now_iso()
    sample_booking = BookingRecord(
        booking_id="TTB-DEMO0001",
        idempotency_key="demo-key-1",
        created_at=now,
        updated_at=now,
        customer_phone="+919876543210",
        customer_name="Ananya",
        pickup_location="Indiranagar",
        dropoff_location="Airport",
        pickup_time="Tomorrow 09:00",
        vehicle_type=VehicleType.SEDAN,
        distance_km=32.0,
        estimated_fare_inr=688.0,
        driver_id="DRV-201",
        driver_name="Arjun Mehta",
        driver_phone="+919800002201",
        vehicle_number="KA-03-TT-2201",
    )

    ch_ev = boundaries.channel.send_booking_confirmation(sample_booking)
    dsp_ev = boundaries.dispatch.notify_driver_assignment(sample_booking)
    web_ev = boundaries.website.emit_event("booking_created", {"booking_id": sample_booking.booking_id})

    assert ch_ev.status == "recorded_dummy"
    assert dsp_ev.status == "recorded_dummy"
    assert web_ev.status == "recorded_dummy"

    persisted = sqlite_store.list_platform_events(limit=10)
    assert len(persisted) == 3
    assert {e.boundary for e in persisted} == {
        "channel_dummy",
        "dispatch_dummy",
        "website_dummy",
    }


def test_sqlite_state_persistence_and_deduplication(offline_settings: Settings) -> None:
    store = SQLiteStateStore(offline_settings.sqlite_db_path)
    store.initialize()
    assert store.ping() is True

    assert store.mark_message_processed("wamid.001", "whatsapp", "+919999999999", "hash1") is True
    assert store.mark_message_processed("wamid.001", "whatsapp", "+919999999999", "hash1") is False
    assert store.is_message_processed("wamid.001") is True

    store.upsert_session("sess-1", "simulated", "+919999999999", {"step": "quote"})
    store.append_turn("sess-1", "simulated", "+919999999999", "user", "Need a sedan to airport")
    store.append_turn("sess-1", "simulated", "+919999999999", "assistant", "Estimated fare is INR 688")

    # Verify persistence across a fresh SQLiteStateStore instance.
    reopened = SQLiteStateStore(offline_settings.sqlite_db_path)
    reopened.initialize()
    assert reopened.is_message_processed("wamid.001") is True
    assert reopened.get_session_state("sess-1") == {"step": "quote"}
    history = reopened.get_conversation_history("sess-1")
    assert [t.role for t in history] == ["user", "assistant"]


def test_telemetry_redacts_secrets_and_masks_phones(
    sqlite_store: SQLiteStateStore,
    telemetry_recorder: TelemetryRecorder,
) -> None:
    assert mask_phone("+919876543210") == "*********3210"
    sanitized = sanitize_attributes(
        {
            "wa_token": "super-secret",
            "nested": {"api_key": "abc123", "customer_phone": "+919876543210"},
            "safe": "value",
        }
    )
    assert sanitized["wa_token"] == "[REDACTED]"
    assert sanitized["nested"]["api_key"] == "[REDACTED]"
    assert sanitized["nested"]["customer_phone"] == "*********3210"
    assert sanitized["safe"] == "value"

    with telemetry_recorder.span(
        "test.operation",
        component="test.suite",
        correlation_id="corr-123",
        attributes={"customer_phone": "+919876543210", "auth_token": "do-not-leak"},
    ) as attrs:
        attrs["rows"] = 2

    events = sqlite_store.list_telemetry_events(event_name="test.operation")
    assert len(events) == 1
    ev = events[0]
    assert ev.correlation_id == "corr-123"
    assert ev.duration_ms is not None and ev.duration_ms >= 0.0
    assert ev.attributes["customer_phone"] == "*********3210"
    assert ev.attributes["auth_token"] == "[REDACTED]"
    assert ev.attributes["rows"] == 2
