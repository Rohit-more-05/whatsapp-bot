"""Tests for CSV booking persistence, retry-safe idempotency, rollback, and driver exhaustion."""

from __future__ import annotations

import pytest

from app.config import Settings
from app.container import AppContainer, build_container
from app.data import csv_store as csv_store_module
from app.data.csv_store import NoAvailableDriverError
from app.models import BookingRequest, BookingStatus, DriverStatus, VehicleType


def _sample_request(**overrides: object) -> BookingRequest:
    base: dict[str, object] = {
        "customer_phone": "+919876543210",
        "customer_name": "Ananya Verma",
        "pickup_location": "MG Road Metro",
        "dropoff_location": "Kempegowda International Airport",
        "pickup_time": "2026-12-11 08:30",
        "vehicle_type": VehicleType.SEDAN,
        "distance_km": 32.0,
        "duration_min": 55.0,
        "zone": "Airport",
        "channel": "simulated",
        "idempotency_key": "wa_msg_001",
    }
    base.update(overrides)
    return BookingRequest(**base)


def test_booking_persists_to_csv_and_survives_reload(
    app_container: AppContainer, offline_settings: Settings
) -> None:
    result = app_container.data_store.create_booking(_sample_request())
    assert result.created is True
    assert result.deduplicated is False
    assert result.booking.status == BookingStatus.CONFIRMED
    assert result.booking.driver_id == "DRV-201"  # Airport Sedan driver

    # Reload a brand-new container pointing at the same data_dir & SQLite DB
    reloaded = build_container(offline_settings)
    reloaded.startup()

    persisted = reloaded.data_store.get_booking(result.booking.booking_id)
    assert persisted is not None
    assert persisted.customer_name == "Ananya Verma"
    assert persisted.estimated_fare_inr == result.booking.estimated_fare_inr
    assert persisted.driver_id == "DRV-201"

    assigned_drivers = reloaded.data_store.list_drivers(status=DriverStatus.ASSIGNED)
    assert len(assigned_drivers) == 1
    assert assigned_drivers[0].driver_id == "DRV-201"
    assert assigned_drivers[0].current_booking_id == result.booking.booking_id


def test_retry_safe_booking_write_deduplicates_on_same_key(
    app_container: AppContainer,
) -> None:
    req = _sample_request(idempotency_key="retry-key-42")
    first = app_container.data_store.create_booking(req)
    second = app_container.data_store.create_booking(req)

    assert first.created is True
    assert first.deduplicated is False
    assert second.created is False
    assert second.deduplicated is True
    assert second.booking.booking_id == first.booking.booking_id
    assert second.booking.driver_id == first.booking.driver_id

    # Only one row in bookings.csv and only one assigned driver
    assert len(app_container.data_store.list_bookings()) == 1
    assert len(app_container.data_store.list_drivers(status=DriverStatus.ASSIGNED)) == 1


def test_retry_safe_booking_recovers_from_csv_if_sqlite_index_missing(
    app_container: AppContainer,
) -> None:
    req = _sample_request(idempotency_key="crash-recovery-key")
    first = app_container.data_store.create_booking(req)

    # Simulate crash/loss of SQLite booking_idempotency row while bookings.csv has the write
    with app_container.state_store._connect() as conn:
        conn.execute("DELETE FROM booking_idempotency WHERE idempotency_key = ?", (req.idempotency_key,))

    retried = app_container.data_store.create_booking(req)
    assert retried.created is False
    assert retried.deduplicated is True
    assert retried.booking.booking_id == first.booking.booking_id
    assert len(app_container.data_store.list_bookings()) == 1
    # SQLite cache was also backfilled
    cached = app_container.state_store.get_booking_by_idempotency_key("crash-recovery-key")
    assert cached is not None
    assert cached.booking_id == first.booking.booking_id


def test_auto_derived_idempotency_key_deduplicates_when_caller_omits_key(
    app_container: AppContainer,
) -> None:
    req = _sample_request(idempotency_key=None)
    first = app_container.data_store.create_booking(req)
    second = app_container.data_store.create_booking(req)

    assert first.created is True
    assert second.created is False
    assert second.deduplicated is True
    assert first.booking.booking_id == second.booking.booking_id
    assert len(app_container.data_store.list_bookings()) == 1


def test_unavailable_driver_and_cancellation_release(app_container: AppContainer) -> None:
    # Seeded dataset has 2 available SUV drivers (DRV-301, DRV-302)
    b1 = app_container.data_store.create_booking(
        _sample_request(vehicle_type="SUV", idempotency_key="suv-1")
    )
    b2 = app_container.data_store.create_booking(
        _sample_request(vehicle_type="SUV", idempotency_key="suv-2")
    )
    assert b1.booking.driver_id != b2.booking.driver_id

    # Third SUV request fails cleanly without creating a booking row
    with pytest.raises(NoAvailableDriverError):
        app_container.data_store.create_booking(
            _sample_request(vehicle_type="SUV", idempotency_key="suv-3")
        )
    assert len(app_container.data_store.list_bookings()) == 2

    # Cancelling b1 frees its driver so suv-3 now succeeds
    cancelled = app_container.data_store.cancel_booking(b1.booking.booking_id)
    assert cancelled.status == BookingStatus.CANCELLED
    b3 = app_container.data_store.create_booking(
        _sample_request(vehicle_type="SUV", idempotency_key="suv-3")
    )
    assert b3.created is True
    assert b3.booking.driver_id == b1.booking.driver_id


def test_driver_assignment_rolls_back_if_bookings_csv_write_fails(
    app_container: AppContainer, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_write = csv_store_module.write_csv_atomic

    def flaky_write(path, fieldnames, rows):  # type: ignore[no-untyped-def]
        if path.name == "bookings.csv":
            raise OSError("Simulated disk failure during bookings.csv write")
        return real_write(path, fieldnames, rows)

    monkeypatch.setattr(csv_store_module, "write_csv_atomic", flaky_write)

    with pytest.raises(OSError, match="Simulated disk failure"):
        app_container.data_store.create_booking(_sample_request(idempotency_key="rollback-test"))

    # Driver must be rolled back to available, and no bookings written
    assert len(app_container.data_store.list_drivers(status=DriverStatus.ASSIGNED)) == 0
    assert len(app_container.data_store.list_bookings()) == 0
