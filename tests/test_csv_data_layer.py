"""Tests for CSV offline seeding, fares, drivers, FAQ, persistence, and retry-safe bookings."""

from __future__ import annotations

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from app.config import Settings
from app.data import (
    BOOKINGS_HEADERS,
    CSVDataStore,
    NoAvailableDriverError,
    write_csv_atomic,
)
from app.models import BookingRequest, BookingStatus, DriverStatus, VehicleType
from app.state import SQLiteStateStore
from app.telemetry import TelemetryRecorder


def _make_booking_request(**overrides: object) -> BookingRequest:
    base: dict[str, object] = {
        "customer_phone": "+919876543210",
        "customer_name": "Priya Nair",
        "pickup_location": "Airport Terminal 1",
        "dropoff_location": "MG Road",
        "pickup_time": "2026-12-11 08:30",
        "vehicle_type": "Sedan",
        "distance_km": 20.0,
        "duration_min": 40.0,
        "zone": "Airport",
        "idempotency_key": "req-key-001",
    }
    base.update(overrides)
    return BookingRequest.model_validate(base)


def test_offline_seeding_and_idempotency(
    offline_settings: Settings,
    sqlite_store: SQLiteStateStore,
    telemetry_recorder: TelemetryRecorder,
) -> None:
    store = CSVDataStore(
        offline_settings.data_dir,
        state_store=sqlite_store,
        telemetry=telemetry_recorder,
        auto_seed=False,
    )
    first = store.ensure_seeded(force=False)
    assert first == {
        "fares.csv": "seeded",
        "drivers.csv": "seeded",
        "faq.csv": "seeded",
        "bookings.csv": "seeded",
    }
    assert len(store.list_fares()) == 3
    assert len(store.list_drivers()) >= 6
    assert len(store.list_faqs()) >= 6
    assert store.list_bookings() == []

    # Mutate bookings, then verify re-seeding without force preserves existing CSV data.
    created = store.create_booking(_make_booking_request())
    assert created.created is True

    second = store.ensure_seeded(force=False)
    assert second == {
        "fares.csv": "preserved",
        "drivers.csv": "preserved",
        "faq.csv": "preserved",
        "bookings.csv": "preserved",
    }
    assert len(store.list_bookings()) == 1

    # Force re-seed resets files cleanly.
    forced = store.ensure_seeded(force=True)
    assert all(val == "overwritten" for val in forced.values())
    assert store.list_bookings() == []


def test_fares_and_quote_calculations(csv_store: CSVDataStore) -> None:
    mini_rule = csv_store.get_fare_rule("hatchback")
    assert mini_rule.vehicle_type == VehicleType.MINI

    # Minimum fare floor applies to very short trips.
    short_quote = csv_store.calculate_fare_quote("Mini", 1.0, duration_min=2.0, is_night=False)
    assert short_quote.estimated_fare_inr == mini_rule.minimum_fare_inr

    # Standard + night surcharge calculation for Sedan (90 base + 16/km + 2/min, 15% night).
    day_quote = csv_store.calculate_fare_quote("Sedan", 10.0, duration_min=20.0, is_night=False)
    assert day_quote.estimated_fare_inr == 290.0
    assert day_quote.night_surcharge_inr == 0.0

    night_quote = csv_store.calculate_fare_quote("Sedan", 10.0, duration_min=20.0, is_night=True)
    assert night_quote.night_surcharge_inr == 43.5
    assert night_quote.estimated_fare_inr == 333.5


def test_drivers_zone_preference_and_faq_search(csv_store: CSVDataStore) -> None:
    airport_sedan = csv_store.find_available_driver("Sedan", zone="Airport")
    assert airport_sedan is not None
    assert airport_sedan.zone == "Airport"
    assert airport_sedan.driver_id == "DRV-201"

    faqs = csv_store.search_faq("What is your cancellation fee policy?", limit=2)
    assert len(faqs) >= 1
    assert faqs[0].category == "cancellation"


def test_retry_safe_booking_write_and_persistence_across_restart(
    offline_settings: Settings,
    sqlite_store: SQLiteStateStore,
    telemetry_recorder: TelemetryRecorder,
) -> None:
    store = CSVDataStore(
        offline_settings.data_dir,
        state_store=sqlite_store,
        telemetry=telemetry_recorder,
        auto_seed=True,
    )
    req = _make_booking_request(idempotency_key="retry-safe-key-1")

    first = store.create_booking(req, correlation_id="corr-1")
    assert first.created is True
    assert first.deduplicated is False
    assert first.booking.driver_id == "DRV-201"

    # Immediate retry with the same idempotency key returns the exact same booking.
    second = store.create_booking(req, correlation_id="corr-2")
    assert second.created is False
    assert second.deduplicated is True
    assert second.booking.booking_id == first.booking.booking_id
    assert second.booking.driver_id == first.booking.driver_id
    assert len(store.list_bookings()) == 1

    # Re-instantiate both stores from disk to verify persistence across process restarts.
    reopened_sqlite = SQLiteStateStore(offline_settings.sqlite_db_path)
    reopened_sqlite.initialize()
    reopened_csv = CSVDataStore(
        offline_settings.data_dir,
        state_store=reopened_sqlite,
        auto_seed=True,
    )

    persisted_booking = reopened_csv.get_booking(first.booking.booking_id)
    assert persisted_booking is not None
    assert persisted_booking.idempotency_key == "retry-safe-key-1"

    assigned_driver = reopened_csv.get_driver("DRV-201")
    assert assigned_driver is not None
    assert assigned_driver.status == DriverStatus.ASSIGNED
    assert assigned_driver.current_booking_id == first.booking.booking_id

    # Retry after restart still deduplicates cleanly.
    third = reopened_csv.create_booking(req)
    assert third.created is False
    assert third.deduplicated is True
    assert third.booking.booking_id == first.booking.booking_id
    assert len(reopened_csv.list_bookings()) == 1


def test_retry_safe_without_explicit_idempotency_key(csv_store: CSVDataStore) -> None:
    req = _make_booking_request(idempotency_key=None)
    first = csv_store.create_booking(req)
    second = csv_store.create_booking(req)
    assert first.created is True
    assert second.created is False
    assert second.deduplicated is True
    assert second.booking.booking_id == first.booking.booking_id
    assert first.booking.idempotency_key.startswith("auto:")


def test_crash_recovery_between_csv_and_sqlite(
    offline_settings: Settings,
    sqlite_store: SQLiteStateStore,
) -> None:
    store = CSVDataStore(offline_settings.data_dir, state_store=sqlite_store, auto_seed=True)

    # Case 1: CSV persisted, SQLite idempotency row missing (simulated crash before SQLite write).
    req1 = _make_booking_request(idempotency_key="crash-csv-only")
    res1 = store.create_booking(req1)
    with sqlite3.connect(str(offline_settings.sqlite_db_path)) as conn:
        conn.execute(
            "DELETE FROM booking_idempotency WHERE idempotency_key = ?", ("crash-csv-only",)
        )
        conn.commit()

    retry1 = store.create_booking(req1)
    assert retry1.created is False
    assert retry1.deduplicated is True
    assert retry1.booking.booking_id == res1.booking.booking_id
    assert sqlite_store.get_booking_by_idempotency_key("crash-csv-only") is not None
    assert len(store.list_bookings()) == 1

    # Case 2: SQLite persisted, CSV row missing (simulated partial recovery).
    req2 = _make_booking_request(
        idempotency_key="crash-sqlite-only",
        pickup_location="TechPark",
        zone="TechPark",
    )
    res2 = store.create_booking(req2)
    remaining = [b for b in store.list_bookings() if b.booking_id != res2.booking.booking_id]
    write_csv_atomic(
        store.bookings_path,
        BOOKINGS_HEADERS,
        [b.model_dump(mode="json") for b in remaining],
    )
    assert store.get_booking(res2.booking.booking_id) is None

    retry2 = store.create_booking(req2)
    assert retry2.created is False
    assert retry2.deduplicated is True
    assert retry2.booking.booking_id == res2.booking.booking_id
    assert store.get_booking(res2.booking.booking_id) is not None
    assert len(store.list_bookings()) == 2


def test_atomic_write_rollback_on_csv_failure(
    csv_store: CSVDataStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original_write = write_csv_atomic

    def flaky_write(path: Path, fieldnames: tuple[str, ...], rows: list[dict[str, object]]) -> None:
        if path.name == "bookings.csv":
            raise OSError("Simulated disk write failure")
        original_write(path, fieldnames, rows)

    monkeypatch.setattr("app.data.csv_store.write_csv_atomic", flaky_write)

    with pytest.raises(OSError, match="Simulated disk write failure"):
        csv_store.create_booking(_make_booking_request(idempotency_key="rollback-key"))

    driver = csv_store.get_driver("DRV-201")
    assert driver is not None
    assert driver.status == DriverStatus.AVAILABLE
    assert driver.current_booking_id == ""
    assert csv_store.list_bookings() == []


def test_concurrent_retries_create_single_booking(csv_store: CSVDataStore) -> None:
    req = _make_booking_request(idempotency_key="concurrent-key-1")

    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(lambda _: csv_store.create_booking(req), range(6)))

    created_count = sum(1 for r in results if r.created)
    dedup_count = sum(1 for r in results if r.deduplicated)
    booking_ids = {r.booking.booking_id for r in results}

    assert created_count == 1
    assert dedup_count == 5
    assert len(booking_ids) == 1
    assert len(csv_store.list_bookings()) == 1


def test_driver_exhaustion_and_release_on_cancel_and_complete(csv_store: CSVDataStore) -> None:
    # Mini has 2 available seeded drivers (DRV-101, DRV-102).
    b1 = csv_store.create_booking(
        _make_booking_request(vehicle_type="Mini", zone="Central", idempotency_key="mini-1")
    )
    b2 = csv_store.create_booking(
        _make_booking_request(vehicle_type="Mini", zone="Airport", idempotency_key="mini-2")
    )
    assert b1.booking.driver_id != b2.booking.driver_id

    with pytest.raises(NoAvailableDriverError):
        csv_store.create_booking(
            _make_booking_request(vehicle_type="Mini", idempotency_key="mini-3")
        )

    cancelled = csv_store.cancel_booking(b1.booking.booking_id, reason="Plans changed")
    assert cancelled.status == BookingStatus.CANCELLED
    assert "Plans changed" in cancelled.notes

    b3 = csv_store.create_booking(
        _make_booking_request(vehicle_type="Mini", idempotency_key="mini-3")
    )
    assert b3.created is True
    assert b3.booking.driver_id == b1.booking.driver_id

    completed = csv_store.complete_booking(b2.booking.booking_id)
    assert completed.status == BookingStatus.COMPLETED
    released_driver = csv_store.get_driver(b2.booking.driver_id)
    assert released_driver is not None
    assert released_driver.status == DriverStatus.AVAILABLE
