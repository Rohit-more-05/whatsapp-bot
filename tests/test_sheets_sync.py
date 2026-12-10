"""Tests for the separately enabled Google Sheets sync option using offline doubles."""

from __future__ import annotations

from pathlib import Path

from app.config import load_settings
from app.data import CSVDataStore, build_sheets_sync
from app.models import BookingRequest
from app.state import SQLiteStateStore
from app.telemetry import TelemetryRecorder
from tests.conftest import FakeSheetsClient


def _sample_request(key: str = "sheets-key-1") -> BookingRequest:
    return BookingRequest(
        customer_phone="+919811112222",
        customer_name="Rohan Kapoor",
        pickup_location="Indiranagar",
        dropoff_location="Airport",
        pickup_time="2026-12-12 06:00",
        vehicle_type="Sedan",
        distance_km=30.0,
        idempotency_key=key,
    )


def test_sheets_sync_disabled_by_default(
    tmp_path: Path,
    fake_sheets_client: FakeSheetsClient,
) -> None:
    cfg = load_settings(
        env_file=None,
        data_dir=tmp_path / "data",
        sqlite_db_path=tmp_path / "state.db",
        google_sheets_sync_enabled=False,
        google_sheets_spreadsheet_id="sheet-123",
    )
    state_store = SQLiteStateStore(cfg.sqlite_db_path)
    state_store.initialize()
    telemetry = TelemetryRecorder(state_store=state_store)
    sync = build_sheets_sync(cfg, telemetry=telemetry, client=fake_sheets_client)
    store = CSVDataStore(cfg.data_dir, state_store=state_store, sheets_sync=sync, telemetry=telemetry)

    result = store.create_booking(_sample_request())
    assert result.created is True
    assert result.booking.sheets_synced is False
    assert result.sheets_sync is not None
    assert result.sheets_sync.enabled is False
    assert result.sheets_sync.synced is False
    assert result.sheets_sync.reason == "disabled"
    assert fake_sheets_client.calls == []


def test_sheets_sync_enabled_with_offline_double_and_no_duplicate_on_retry(
    tmp_path: Path,
    fake_sheets_client: FakeSheetsClient,
) -> None:
    cfg = load_settings(
        env_file=None,
        data_dir=tmp_path / "data",
        sqlite_db_path=tmp_path / "state.db",
        google_sheets_sync_enabled=True,
        google_sheets_spreadsheet_id="sheet-offline-123",
        google_sheets_bookings_range="bookings!A1",
    )
    state_store = SQLiteStateStore(cfg.sqlite_db_path)
    state_store.initialize()
    telemetry = TelemetryRecorder(state_store=state_store)
    sync = build_sheets_sync(cfg, telemetry=telemetry, client=fake_sheets_client)
    store = CSVDataStore(cfg.data_dir, state_store=state_store, sheets_sync=sync, telemetry=telemetry)

    req = _sample_request("sheets-dedup-1")
    first = store.create_booking(req)
    assert first.created is True
    assert first.booking.sheets_synced is True
    assert first.sheets_sync is not None
    assert first.sheets_sync.synced is True
    assert first.sheets_sync.rows_synced == 1
    assert len(fake_sheets_client.rows) == 1

    # Retrying the same booking must NOT append a second row to Google Sheets.
    retry = store.create_booking(req)
    assert retry.created is False
    assert retry.deduplicated is True
    assert retry.sheets_sync is not None
    assert retry.sheets_sync.reason == "already_synced"
    assert len(fake_sheets_client.rows) == 1
    assert len(fake_sheets_client.calls) == 1


def test_sheets_sync_failure_preserves_csv_booking_and_recovers_on_retry(
    tmp_path: Path,
) -> None:
    flaky_client = FakeSheetsClient(fail_times=1)
    cfg = load_settings(
        env_file=None,
        data_dir=tmp_path / "data",
        sqlite_db_path=tmp_path / "state.db",
        google_sheets_sync_enabled=True,
        google_sheets_spreadsheet_id="sheet-flaky-123",
    )
    state_store = SQLiteStateStore(cfg.sqlite_db_path)
    state_store.initialize()
    telemetry = TelemetryRecorder(state_store=state_store)
    sync = build_sheets_sync(cfg, telemetry=telemetry, client=flaky_client)
    store = CSVDataStore(cfg.data_dir, state_store=state_store, sheets_sync=sync, telemetry=telemetry)

    req = _sample_request("sheets-flaky-1")
    first = store.create_booking(req)
    # Primary CSV booking succeeds even when optional Google Sheets sync fails.
    assert first.created is True
    assert first.booking.sheets_synced is False
    assert first.sheets_sync is not None
    assert first.sheets_sync.synced is False
    assert first.sheets_sync.reason == "sync_error"
    assert len(store.list_bookings()) == 1

    # Retrying unsynced bookings succeeds without duplicating the CSV row.
    recovered = store.sync_unsynced_bookings()
    assert recovered.synced is True
    assert recovered.rows_synced == 1
    assert len(flaky_client.rows) == 1

    refreshed = store.get_booking(first.booking.booking_id)
    assert refreshed is not None
    assert refreshed.sheets_synced is True


def test_sheets_sync_blocked_without_double_in_dummy_boundary_mode(tmp_path: Path) -> None:
    cfg = load_settings(
        env_file=None,
        data_dir=tmp_path / "data",
        sqlite_db_path=tmp_path / "state.db",
        platform_boundary_mode="dummy",
        google_sheets_sync_enabled=True,
        google_sheets_spreadsheet_id="sheet-live-blocked",
    )
    sync = build_sheets_sync(cfg)
    store = CSVDataStore(cfg.data_dir, sheets_sync=sync)

    result = store.create_booking(_sample_request("sheets-dummy-guard"))
    assert result.created is True
    assert result.booking.sheets_synced is False
    assert result.sheets_sync is not None
    assert result.sheets_sync.enabled is True
    assert result.sheets_sync.synced is False
    assert result.sheets_sync.reason == "blocked_by_dummy_boundary"
