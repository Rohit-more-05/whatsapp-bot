"""Deterministic offline CSV seeding for Tek Tranzit data files."""

from __future__ import annotations

import argparse
import csv
import os
import tempfile
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path

FARES_HEADERS: tuple[str, ...] = (
    "vehicle_type",
    "base_fare_inr",
    "per_km_inr",
    "per_min_inr",
    "minimum_fare_inr",
    "waiting_per_min_inr",
    "night_surcharge_pct",
    "seating_capacity",
    "luggage_capacity",
    "description",
)

DRIVERS_HEADERS: tuple[str, ...] = (
    "driver_id",
    "name",
    "phone",
    "vehicle_type",
    "vehicle_model",
    "vehicle_number",
    "zone",
    "rating",
    "status",
    "current_booking_id",
)

FAQ_HEADERS: tuple[str, ...] = (
    "faq_id",
    "category",
    "question",
    "keywords",
    "answer",
)

BOOKINGS_HEADERS: tuple[str, ...] = (
    "booking_id",
    "idempotency_key",
    "created_at",
    "updated_at",
    "status",
    "channel",
    "customer_phone",
    "customer_name",
    "pickup_location",
    "dropoff_location",
    "pickup_time",
    "vehicle_type",
    "distance_km",
    "estimated_fare_inr",
    "currency",
    "driver_id",
    "driver_name",
    "driver_phone",
    "vehicle_number",
    "notes",
    "sheets_synced",
)

DEFAULT_FARES: list[dict[str, object]] = [
    {
        "vehicle_type": "Mini",
        "base_fare_inr": 60.0,
        "per_km_inr": 12.0,
        "per_min_inr": 1.5,
        "minimum_fare_inr": 110.0,
        "waiting_per_min_inr": 2.0,
        "night_surcharge_pct": 15.0,
        "seating_capacity": 4,
        "luggage_capacity": 2,
        "description": "Compact AC hatchback ideal for quick city rides and budget commuters.",
    },
    {
        "vehicle_type": "Sedan",
        "base_fare_inr": 90.0,
        "per_km_inr": 16.0,
        "per_min_inr": 2.0,
        "minimum_fare_inr": 160.0,
        "waiting_per_min_inr": 2.5,
        "night_surcharge_pct": 15.0,
        "seating_capacity": 4,
        "luggage_capacity": 3,
        "description": "Comfortable AC sedan with spacious boot for airport and business trips.",
    },
    {
        "vehicle_type": "SUV",
        "base_fare_inr": 140.0,
        "per_km_inr": 22.0,
        "per_min_inr": 2.5,
        "minimum_fare_inr": 240.0,
        "waiting_per_min_inr": 3.0,
        "night_surcharge_pct": 20.0,
        "seating_capacity": 6,
        "luggage_capacity": 5,
        "description": "Spacious 6-seater AC SUV suited for families, groups, and outstation travel.",
    },
]

DEFAULT_DRIVERS: list[dict[str, object]] = [
    {
        "driver_id": "DRV-101",
        "name": "Aarav Sharma",
        "phone": "+919800001101",
        "vehicle_type": "Mini",
        "vehicle_model": "Maruti WagonR",
        "vehicle_number": "KA-01-TT-1101",
        "zone": "Central",
        "rating": 4.8,
        "status": "available",
        "current_booking_id": "",
    },
    {
        "driver_id": "DRV-102",
        "name": "Priya Nair",
        "phone": "+919800001102",
        "vehicle_type": "Mini",
        "vehicle_model": "Hyundai Grand i10",
        "vehicle_number": "KA-01-TT-1102",
        "zone": "Airport",
        "rating": 4.9,
        "status": "available",
        "current_booking_id": "",
    },
    {
        "driver_id": "DRV-201",
        "name": "Rohan Kulkarni",
        "phone": "+919800002201",
        "vehicle_type": "Sedan",
        "vehicle_model": "Maruti Dzire",
        "vehicle_number": "KA-03-TT-2201",
        "zone": "Airport",
        "rating": 4.9,
        "status": "available",
        "current_booking_id": "",
    },
    {
        "driver_id": "DRV-202",
        "name": "Meera Iyer",
        "phone": "+919800002202",
        "vehicle_type": "Sedan",
        "vehicle_model": "Honda Amaze",
        "vehicle_number": "KA-03-TT-2202",
        "zone": "TechPark",
        "rating": 4.7,
        "status": "available",
        "current_booking_id": "",
    },
    {
        "driver_id": "DRV-203",
        "name": "Vikram Rao",
        "phone": "+919800002203",
        "vehicle_type": "Sedan",
        "vehicle_model": "Hyundai Aura",
        "vehicle_number": "KA-03-TT-2203",
        "zone": "Central",
        "rating": 4.6,
        "status": "offline",
        "current_booking_id": "",
    },
    {
        "driver_id": "DRV-301",
        "name": "Kabir Singh",
        "phone": "+919800003301",
        "vehicle_type": "SUV",
        "vehicle_model": "Toyota Innova Crysta",
        "vehicle_number": "KA-05-TT-3301",
        "zone": "Airport",
        "rating": 4.9,
        "status": "available",
        "current_booking_id": "",
    },
    {
        "driver_id": "DRV-302",
        "name": "Neha Deshmukh",
        "phone": "+919800003302",
        "vehicle_type": "SUV",
        "vehicle_model": "Maruti Ertiga",
        "vehicle_number": "KA-05-TT-3302",
        "zone": "Central",
        "rating": 4.8,
        "status": "available",
        "current_booking_id": "",
    },
]

DEFAULT_FAQS: list[dict[str, object]] = [
    {
        "faq_id": "FAQ-01",
        "category": "booking",
        "question": "How do I book a cab with Tek Tranzit?",
        "keywords": "book,booking,ride,cab,reserve,how to book",
        "answer": (
            "Send your pickup location, drop-off location, pickup time, and preferred cab type "
            "(Mini, Sedan, or SUV) on WhatsApp. We will quote the fare, check driver availability, "
            "and send an instant booking confirmation."
        ),
    },
    {
        "faq_id": "FAQ-02",
        "category": "vehicles",
        "question": "What cab types are available?",
        "keywords": "mini,sedan,suv,vehicle,car,capacity,luggage,seating",
        "answer": (
            "Tek Tranzit offers Mini (4 seats, 2 bags), Sedan (4 seats, 3 bags), and SUV "
            "(6 seats, 5 bags). All vehicles are air-conditioned and sanitized."
        ),
    },
    {
        "faq_id": "FAQ-03",
        "category": "pricing",
        "question": "How are fares calculated and are there night charges?",
        "keywords": "fare,price,rate,night,surcharge,cost,estimate,minimum",
        "answer": (
            "Fares include a base fare plus per-kilometer and per-minute rates, subject to a "
            "category minimum fare. Night rides between 11:00 PM and 5:00 AM carry a 15% surcharge "
            "for Mini/Sedan and 20% for SUV."
        ),
    },
    {
        "faq_id": "FAQ-04",
        "category": "cancellation",
        "question": "What is the cancellation policy?",
        "keywords": "cancel,cancellation,refund,fee,penalty",
        "answer": (
            "Free cancellation is available up to 15 minutes before scheduled pickup or within "
            "5 minutes of booking confirmation. Later cancellations incur a Rs. 50 fee."
        ),
    },
    {
        "faq_id": "FAQ-05",
        "category": "payments",
        "question": "What payment methods do you accept?",
        "keywords": "payment,pay,upi,cash,card,receipt,invoice",
        "answer": (
            "We accept UPI, credit/debit cards, corporate billing, and cash paid directly to the "
            "driver. Digital GST invoices are available upon request."
        ),
    },
    {
        "faq_id": "FAQ-06",
        "category": "airport",
        "question": "Do you provide 24x7 airport pickups and drops?",
        "keywords": "airport,flight,terminal,pickup,drop,24x7",
        "answer": (
            "Yes, Tek Tranzit operates 24x7 airport transfers with complimentary 30-minute waiting "
            "time for airport arrivals when you share your flight number."
        ),
    },
    {
        "faq_id": "FAQ-07",
        "category": "waiting",
        "question": "Are there waiting charges?",
        "keywords": "waiting,wait,delay,grace,extra time",
        "answer": (
            "The first 5 minutes of pickup waiting are free (30 minutes for airport pickups). "
            "Afterward, waiting charges apply at Rs. 2/min for Mini, Rs. 2.5/min for Sedan, "
            "and Rs. 3/min for SUV."
        ),
    },
    {
        "faq_id": "FAQ-08",
        "category": "outstation",
        "question": "Can I book an outstation or round-trip cab?",
        "keywords": "outstation,intercity,round trip,highway,long distance",
        "answer": (
            "Yes, Sedan and SUV cabs are available for one-way and round-trip outstation travel. "
            "Tolls, state taxes, and parking fees are billed at actuals."
        ),
    },
    {
        "faq_id": "FAQ-09",
        "category": "safety",
        "question": "Are Tek Tranzit drivers verified?",
        "keywords": "safety,verified,background,driver,gps,sos",
        "answer": (
            "Every Tek Tranzit driver undergoes police background verification, license checks, "
            "and regular vehicle safety inspections. Live trip details are shared on confirmation."
        ),
    },
    {
        "faq_id": "FAQ-10",
        "category": "support",
        "question": "How can I contact customer support?",
        "keywords": "support,help,contact,phone,lost,found,complaint",
        "answer": (
            "Reply 'support' in this WhatsApp chat or call our 24x7 Tek Tranzit helpdesk for "
            "urgent ride assistance, billing help, or lost-and-found inquiries."
        ),
    },
]


def _write_csv_file_atomic(
    path: Path, fieldnames: Sequence[str], rows: Iterable[Mapping[str, object]]
) -> None:
    """Atomically write a CSV file using a sibling temporary file + os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=str(path.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=list(fieldnames), extrasaction="ignore")
            writer.writeheader()
            for row in rows:
                writer.writerow(row)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


write_csv_atomic = _write_csv_file_atomic


def seed_csv_data(data_dir: str | Path, *, force: bool = False) -> dict[str, str]:
    """Idempotently seed fares.csv, drivers.csv, faq.csv, and bookings.csv offline.

    Existing non-empty CSV files are preserved unless ``force=True``.
    Returns a mapping of filename to action taken (``seeded``, ``preserved``, ``overwritten``).
    """
    target_dir = Path(data_dir)
    target_dir.mkdir(parents=True, exist_ok=True)

    specs: list[tuple[str, Sequence[str], list[dict[str, object]]]] = [
        ("fares.csv", FARES_HEADERS, DEFAULT_FARES),
        ("drivers.csv", DRIVERS_HEADERS, DEFAULT_DRIVERS),
        ("faq.csv", FAQ_HEADERS, DEFAULT_FAQS),
        ("bookings.csv", BOOKINGS_HEADERS, []),
    ]

    results: dict[str, str] = {}
    for filename, headers, rows in specs:
        file_path = target_dir / filename
        exists_non_empty = file_path.exists() and file_path.stat().st_size > 0
        if exists_non_empty and not force:
            results[filename] = "preserved"
            continue

        _write_csv_file_atomic(file_path, headers, rows)
        results[filename] = "overwritten" if exists_non_empty else "seeded"

    return results


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Seed Tek Tranzit offline CSV data files.")
    parser.add_argument("--data-dir", default="data", help="Directory for CSV files.")
    parser.add_argument(
        "--force",
        action="store_true",
        help="Overwrite existing CSV files with fresh defaults.",
    )
    args = parser.parse_args(argv)
    summary = seed_csv_data(args.data_dir, force=args.force)
    for name, action in summary.items():
        print(f"{name}: {action}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
