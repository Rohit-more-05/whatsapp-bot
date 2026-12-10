"""Tests for offline CSV seeding, fares, driver availability, and FAQ queries."""

from __future__ import annotations

import csv
from pathlib import Path

import pytest

from app.container import AppContainer
from app.data.csv_store import CSVDataStore
from app.data.seed import seed_csv_data
from app.models import DriverStatus, VehicleType


def test_offline_seeding_is_idempotent_and_preserves_existing_data(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    first = seed_csv_data(data_dir)
    assert first == {
        "fares.csv": "seeded",
        "drivers.csv": "seeded",
        "faq.csv": "seeded",
        "bookings.csv": "seeded",
    }

    # Add a custom row to faq.csv and re-run seeding without force
    faq_path = data_dir / "faq.csv"
    with faq_path.open("a", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["FAQ-99", "custom", "Custom question?", "custom", "Custom answer."])

    second = seed_csv_data(data_dir, force=False)
    assert second == {
        "fares.csv": "preserved",
        "drivers.csv": "preserved",
        "faq.csv": "preserved",
        "bookings.csv": "preserved",
    }

    store = CSVDataStore(data_dir)
    faq_ids = {entry.faq_id for entry in store.list_faqs()}
    assert "FAQ-99" in faq_ids

    # Force re-seeding resets back to clean defaults
    third = seed_csv_data(data_dir, force=True)
    assert third == {
        "fares.csv": "overwritten",
        "drivers.csv": "overwritten",
        "faq.csv": "overwritten",
        "bookings.csv": "overwritten",
    }
    faq_ids_after_force = {entry.faq_id for entry in store.list_faqs()}
    assert "FAQ-99" not in faq_ids_after_force


def test_fare_quotes_for_mini_sedan_suv(app_container: AppContainer) -> None:
    store = app_container.data_store

    all_quotes = store.quote_all_fares(distance_km=10.0, duration_min=20.0)
    by_type = {q.vehicle_type: q for q in all_quotes}
    assert set(by_type.keys()) == {VehicleType.MINI, VehicleType.SEDAN, VehicleType.SUV}

    # Mini: 60 + (10 * 12) + (20 * 1.5) = 210.0
    assert by_type[VehicleType.MINI].estimated_fare_inr == 210.0
    # Sedan: 90 + (10 * 16) + (20 * 2.0) = 290.0
    assert by_type[VehicleType.SEDAN].estimated_fare_inr == 290.0
    # SUV: 140 + (10 * 22) + (20 * 2.5) = 410.0
    assert by_type[VehicleType.SUV].estimated_fare_inr == 410.0

    # Short trip respects minimum fare
    short_mini = store.quote_fare("mini", distance_km=1.0, duration_min=2.0)
    assert short_mini.estimated_fare_inr == 110.0

    # Night surcharge applies on top of subtotal
    night_suv = store.quote_fare("SUV", distance_km=10.0, duration_min=20.0, is_night=True)
    assert night_suv.night_surcharge_inr == 82.0
    assert night_suv.estimated_fare_inr == 492.0

    with pytest.raises(ValueError):
        store.quote_fare("Helicopter", distance_km=5.0)


def test_driver_availability_filtering_and_zone_priority(app_container: AppContainer) -> None:
    store = app_container.data_store

    available_sedans = store.find_available_drivers(vehicle_type="Sedan")
    # DRV-203 is offline and must not appear in available drivers
    assert all(drv.status == DriverStatus.AVAILABLE for drv in available_sedans)
    assert {drv.driver_id for drv in available_sedans} == {"DRV-201", "DRV-202"}

    # Requesting TechPark zone prioritizes DRV-202 ahead of DRV-201
    techpark_sedans = store.find_available_drivers(vehicle_type="Sedan", zone="TechPark")
    assert techpark_sedans[0].driver_id == "DRV-202"


def test_faq_search_offline(app_container: AppContainer) -> None:
    store = app_container.data_store

    cancel_hits = store.search_faq("What is the cancellation fee?")
    assert cancel_hits
    assert cancel_hits[0].category == "cancellation"

    airport_hits = store.search_faq("24x7 airport pickup flight waiting")
    assert airport_hits
    assert airport_hits[0].category == "airport"
