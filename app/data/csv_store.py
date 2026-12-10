"""CSV-backed data layer for fares, drivers, FAQ, and retry-safe bookings."""

from __future__ import annotations

import csv
import hashlib
import re
import threading
import uuid
from pathlib import Path
from typing import Any

from app.boundaries.platform import PlatformBoundaries
from app.data.seed import (
    BOOKINGS_HEADERS,
    DRIVERS_HEADERS,
    seed_csv_data,
    write_csv_atomic,
)
from app.data.sheets_sync import SheetsSyncService
from app.models import (
    BookingRecord,
    BookingRequest,
    BookingStatus,
    BookingWriteResult,
    Driver,
    DriverStatus,
    FAQEntry,
    FareQuote,
    FareRule,
    SyncResult,
    VehicleType,
    utc_now_iso,
)
from app.state.sqlite_store import SQLiteStateStore
from app.telemetry import TelemetryRecorder

DEFAULT_MINUTES_PER_KM = 2.0
_TOKEN_RE = re.compile(r"[a-z0-9]+")
_FAQ_STOPWORDS = frozenset(
    {
        "a",
        "an",
        "and",
        "are",
        "can",
        "do",
        "for",
        "how",
        "i",
        "if",
        "in",
        "is",
        "it",
        "my",
        "of",
        "on",
        "or",
        "the",
        "to",
        "what",
        "with",
        "you",
    }
)


class DataLayerError(RuntimeError):
    """Base exception for Tek Tranzit CSV data layer errors."""


class FareRuleNotFoundError(DataLayerError):
    """Raised when no fare rule exists for a requested vehicle type."""


class NoAvailableDriverError(DataLayerError):
    """Raised when no driver is available for a requested vehicle type."""


class BookingNotFoundError(DataLayerError):
    """Raised when a booking cannot be found by ID."""


def _phones_match(phone_a: str, phone_b: str) -> bool:
    digits_a = "".join(ch for ch in phone_a if ch.isdigit())
    digits_b = "".join(ch for ch in phone_b if ch.isdigit())
    if digits_a and digits_b:
        return digits_a == digits_b
    return phone_a.strip() == phone_b.strip()


def _parse_bool(raw: Any) -> bool:
    if isinstance(raw, bool):
        return raw
    return str(raw).strip().lower() in {"1", "true", "yes", "y"}


def _booking_to_csv_row(booking: BookingRecord) -> dict[str, Any]:
    return {
        "booking_id": booking.booking_id,
        "idempotency_key": booking.idempotency_key,
        "created_at": booking.created_at,
        "updated_at": booking.updated_at,
        "status": booking.status.value,
        "channel": booking.channel,
        "customer_phone": booking.customer_phone,
        "customer_name": booking.customer_name,
        "pickup_location": booking.pickup_location,
        "dropoff_location": booking.dropoff_location,
        "pickup_time": booking.pickup_time,
        "vehicle_type": booking.vehicle_type.value,
        "distance_km": f"{booking.distance_km:.2f}",
        "estimated_fare_inr": f"{booking.estimated_fare_inr:.2f}",
        "currency": booking.currency,
        "driver_id": booking.driver_id,
        "driver_name": booking.driver_name,
        "driver_phone": booking.driver_phone,
        "vehicle_number": booking.vehicle_number,
        "notes": booking.notes,
        "sheets_synced": "true" if booking.sheets_synced else "false",
    }


def _driver_to_csv_row(driver: Driver) -> dict[str, Any]:
    return {
        "driver_id": driver.driver_id,
        "name": driver.name,
        "phone": driver.phone,
        "vehicle_type": driver.vehicle_type.value,
        "vehicle_model": driver.vehicle_model,
        "vehicle_number": driver.vehicle_number,
        "zone": driver.zone,
        "rating": f"{driver.rating:.2f}",
        "status": driver.status.value,
        "current_booking_id": driver.current_booking_id,
    }


def derive_idempotency_key(request: BookingRequest) -> str:
    """Return explicit idempotency key or derive a deterministic key from canonical fields."""
    if request.idempotency_key and request.idempotency_key.strip():
        return request.idempotency_key.strip()

    canonical = "|".join(
        [
            request.customer_phone.strip(),
            request.pickup_location.strip().lower(),
            request.dropoff_location.strip().lower(),
            request.pickup_time.strip().lower(),
            request.vehicle_type.value,
            f"{request.distance_km:.2f}",
            request.channel.strip().lower(),
        ]
    )
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:24]
    return f"auto:{digest}"


class CSVDataStore:
    """Thread-safe CSV repository with offline seeding, atomic writes, and retry-safe bookings."""

    def __init__(
        self,
        data_dir: str | Path,
        *,
        state_store: SQLiteStateStore | None = None,
        sheets_sync: SheetsSyncService | None = None,
        boundaries: PlatformBoundaries | None = None,
        telemetry: TelemetryRecorder | None = None,
        auto_seed: bool = True,
    ) -> None:
        self.data_dir = Path(data_dir)
        self._state_store = state_store
        self._sheets_sync = sheets_sync
        self._boundaries = boundaries
        self._telemetry = telemetry
        self._auto_seed = auto_seed
        self._lock = threading.RLock()

    @property
    def fares_path(self) -> Path:
        return self.data_dir / "fares.csv"

    @property
    def drivers_path(self) -> Path:
        return self.data_dir / "drivers.csv"

    @property
    def faq_path(self) -> Path:
        return self.data_dir / "faq.csv"

    @property
    def bookings_path(self) -> Path:
        return self.data_dir / "bookings.csv"

    def ensure_seeded(self, *, force: bool = False) -> dict[str, str]:
        """Ensure CSV files exist on disk using offline default seed data."""
        with self._lock:
            result = seed_csv_data(self.data_dir, force=force)
            if self._telemetry is not None:
                self._telemetry.emit(
                    "data.csv.seeded",
                    component="data.csv_store",
                    attributes={"data_dir": str(self.data_dir), "seeded": result, "force": force},
                )
            return result

    def _ensure_ready(self) -> None:
        if self._auto_seed and not (
            self.fares_path.exists()
            and self.drivers_path.exists()
            and self.faq_path.exists()
            and self.bookings_path.exists()
        ):
            self.ensure_seeded(force=False)

    def _read_csv_rows(self, path: Path) -> list[dict[str, str]]:
        if not path.exists():
            return []
        with path.open("r", encoding="utf-8", newline="") as handle:
            reader = csv.DictReader(handle)
            return [dict(row) for row in reader if any(v for v in row.values())]

    # --- Fares ---

    def list_fares(self) -> list[FareRule]:
        with self._lock:
            self._ensure_ready()
            rows = self._read_csv_rows(self.fares_path)
            return [FareRule.model_validate(row) for row in rows]

    def get_fare_rule(self, vehicle_type: str | VehicleType) -> FareRule:
        normalized = VehicleType.normalize(vehicle_type)
        for rule in self.list_fares():
            if rule.vehicle_type == normalized:
                return rule
        raise FareRuleNotFoundError(f"No fare rule configured for vehicle type {normalized.value!r}.")

    def quote_fare(
        self,
        vehicle_type: str | VehicleType,
        distance_km: float,
        *,
        duration_min: float | None = None,
        is_night: bool = False,
    ) -> FareQuote:
        if distance_km <= 0:
            raise ValueError("distance_km must be greater than 0.")
        rule = self.get_fare_rule(vehicle_type)
        effective_duration = (
            round(distance_km * DEFAULT_MINUTES_PER_KM, 2)
            if duration_min is None
            else float(duration_min)
        )
        if effective_duration < 0:
            raise ValueError("duration_min cannot be negative.")

        distance_charge = round(distance_km * rule.per_km_inr, 2)
        time_charge = round(effective_duration * rule.per_min_inr, 2)
        subtotal = max(rule.minimum_fare_inr, rule.base_fare_inr + distance_charge + time_charge)
        night_surcharge = (
            round(subtotal * (rule.night_surcharge_pct / 100.0), 2) if is_night else 0.0
        )
        estimated_fare = round(subtotal + night_surcharge, 2)

        quote = FareQuote(
            vehicle_type=rule.vehicle_type,
            distance_km=round(distance_km, 2),
            duration_min=round(effective_duration, 2),
            base_fare_inr=rule.base_fare_inr,
            distance_charge_inr=distance_charge,
            time_charge_inr=time_charge,
            night_surcharge_inr=night_surcharge,
            estimated_fare_inr=estimated_fare,
            seating_capacity=rule.seating_capacity,
            luggage_capacity=rule.luggage_capacity,
            description=rule.description,
        )
        if self._telemetry is not None:
            self._telemetry.emit(
                "fare.quote.calculated",
                component="data.csv_store",
                attributes={
                    "vehicle_type": quote.vehicle_type.value,
                    "distance_km": quote.distance_km,
                    "is_night": is_night,
                    "estimated_fare_inr": quote.estimated_fare_inr,
                },
            )
        return quote

    calculate_fare_quote = quote_fare

    def quote_all_fares(
        self,
        distance_km: float,
        *,
        duration_min: float | None = None,
        is_night: bool = False,
    ) -> list[FareQuote]:
        return [
            self.quote_fare(
                rule.vehicle_type,
                distance_km,
                duration_min=duration_min,
                is_night=is_night,
            )
            for rule in self.list_fares()
        ]

    # --- Drivers ---

    def _load_drivers_unlocked(self) -> list[Driver]:
        self._ensure_ready()
        rows = self._read_csv_rows(self.drivers_path)
        return [Driver.model_validate(row) for row in rows]

    def _save_drivers_unlocked(self, drivers: list[Driver]) -> None:
        rows = [_driver_to_csv_row(driver) for driver in drivers]
        write_csv_atomic(self.drivers_path, DRIVERS_HEADERS, rows)

    def list_drivers(
        self,
        *,
        vehicle_type: str | VehicleType | None = None,
        status: DriverStatus | str | None = None,
        zone: str | None = None,
    ) -> list[Driver]:
        with self._lock:
            drivers = self._load_drivers_unlocked()
            if vehicle_type is not None:
                normalized_type = VehicleType.normalize(vehicle_type)
                drivers = [d for d in drivers if d.vehicle_type == normalized_type]
            if status is not None:
                normalized_status = (
                    status
                    if isinstance(status, DriverStatus)
                    else DriverStatus(status.strip().lower())
                )
                drivers = [d for d in drivers if d.status == normalized_status]
            if zone is not None and zone.strip():
                zone_needle = zone.strip().lower()
                drivers = [d for d in drivers if zone_needle in d.zone.lower()]
            return drivers

    def get_driver(self, driver_id: str) -> Driver | None:
        with self._lock:
            for driver in self._load_drivers_unlocked():
                if driver.driver_id == driver_id:
                    return driver
            return None

    def find_available_drivers(
        self,
        vehicle_type: str | VehicleType | None = None,
        *,
        zone: str | None = None,
    ) -> list[Driver]:
        """Return available drivers prioritized by zone match, then highest rating."""
        with self._lock:
            available = [
                d
                for d in self._load_drivers_unlocked()
                if d.status == DriverStatus.AVAILABLE
            ]
            if vehicle_type is not None:
                normalized_type = VehicleType.normalize(vehicle_type)
                available = [d for d in available if d.vehicle_type == normalized_type]

            zone_needle = zone.strip().lower() if zone else ""

            def sort_key(driver: Driver) -> tuple[int, float, str]:
                zone_match = 0
                if zone_needle:
                    driver_zone = driver.zone.lower()
                    if (
                        driver_zone == zone_needle
                        or driver_zone in zone_needle
                        or zone_needle in driver_zone
                    ):
                        zone_match = 1
                return (-zone_match, -driver.rating, driver.driver_id)

            available.sort(key=sort_key)
            return available

    def find_available_driver(
        self,
        vehicle_type: str | VehicleType,
        *,
        zone: str | None = None,
    ) -> Driver | None:
        candidates = self.find_available_drivers(vehicle_type=vehicle_type, zone=zone)
        return candidates[0] if candidates else None

    def assign_driver(self, driver_id: str, booking_id: str) -> Driver:
        with self._lock:
            drivers = self._load_drivers_unlocked()
            updated: Driver | None = None
            for idx, driver in enumerate(drivers):
                if driver.driver_id == driver_id:
                    updated = driver.model_copy(
                        update={
                            "status": DriverStatus.ASSIGNED,
                            "current_booking_id": booking_id,
                        }
                    )
                    drivers[idx] = updated
                    break
            if updated is None:
                raise DataLayerError(f"Driver {driver_id!r} not found.")
            self._save_drivers_unlocked(drivers)
            return updated

    def release_driver(self, driver_id: str, *, booking_id: str | None = None) -> Driver | None:
        with self._lock:
            drivers = self._load_drivers_unlocked()
            updated: Driver | None = None
            for idx, driver in enumerate(drivers):
                if driver.driver_id == driver_id:
                    if (
                        booking_id
                        and driver.current_booking_id
                        and driver.current_booking_id != booking_id
                    ):
                        return driver
                    updated = driver.model_copy(
                        update={
                            "status": DriverStatus.AVAILABLE,
                            "current_booking_id": "",
                        }
                    )
                    drivers[idx] = updated
                    break
            if updated is not None:
                self._save_drivers_unlocked(drivers)
            return updated

    # --- FAQ ---

    def list_faqs(self, *, category: str | None = None) -> list[FAQEntry]:
        with self._lock:
            self._ensure_ready()
            rows = self._read_csv_rows(self.faq_path)
            entries = [FAQEntry.model_validate(row) for row in rows]
            if category is not None and category.strip():
                needle = category.strip().lower()
                entries = [e for e in entries if e.category.lower() == needle]
            return entries

    def search_faq(self, query: str, *, limit: int = 3) -> list[FAQEntry]:
        cleaned_query = query.strip().lower()
        entries = self.list_faqs()
        if not cleaned_query:
            return entries[:limit]

        raw_tokens = _TOKEN_RE.findall(cleaned_query)
        tokens = [tok for tok in raw_tokens if tok not in _FAQ_STOPWORDS] or raw_tokens
        if not tokens:
            return []

        scored: list[tuple[int, str, FAQEntry]] = []
        for entry in entries:
            category_text = entry.category.lower()
            question_text = entry.question.lower()
            keywords_text = entry.keywords.lower()
            answer_text = entry.answer.lower()

            score = 0
            if cleaned_query in question_text:
                score += 10
            if cleaned_query in keywords_text:
                score += 8
            for tok in tokens:
                if tok in category_text:
                    score += 4
                if tok in keywords_text:
                    score += 4
                if tok in question_text:
                    score += 3
                if tok in answer_text:
                    score += 1
            if score > 0:
                scored.append((score, entry.faq_id, entry))

        scored.sort(key=lambda item: (-item[0], item[1]))
        return [item[2] for item in scored[:limit]]

    # --- Bookings ---

    def _load_bookings_unlocked(self) -> list[BookingRecord]:
        self._ensure_ready()
        rows = self._read_csv_rows(self.bookings_path)
        bookings: list[BookingRecord] = []
        for row in rows:
            normalized_row = dict(row)
            normalized_row["sheets_synced"] = _parse_bool(row.get("sheets_synced", False))
            bookings.append(BookingRecord.model_validate(normalized_row))
        return bookings

    def _save_bookings_unlocked(self, bookings: list[BookingRecord]) -> None:
        rows = [_booking_to_csv_row(booking) for booking in bookings]
        write_csv_atomic(self.bookings_path, BOOKINGS_HEADERS, rows)

    def _update_booking_unlocked(self, updated_booking: BookingRecord) -> None:
        bookings = self._load_bookings_unlocked()
        replaced = False
        for idx, item in enumerate(bookings):
            if item.booking_id == updated_booking.booking_id:
                bookings[idx] = updated_booking
                replaced = True
                break
        if not replaced:
            bookings.append(updated_booking)
        self._save_bookings_unlocked(bookings)
        if self._state_store is not None:
            self._state_store.save_booking_idempotency(updated_booking)

    def list_bookings(
        self,
        *,
        customer_phone: str | None = None,
        status: BookingStatus | str | None = None,
    ) -> list[BookingRecord]:
        with self._lock:
            bookings = self._load_bookings_unlocked()
            if customer_phone is not None and customer_phone.strip():
                needle = customer_phone.strip()
                bookings = [b for b in bookings if _phones_match(b.customer_phone, needle)]
            if status is not None:
                normalized_status = (
                    status
                    if isinstance(status, BookingStatus)
                    else BookingStatus(status.strip().lower())
                )
                bookings = [b for b in bookings if b.status == normalized_status]
            return bookings

    def get_booking(self, booking_id: str) -> BookingRecord | None:
        with self._lock:
            for booking in self._load_bookings_unlocked():
                if booking.booking_id == booking_id:
                    return booking
            return None

    def get_booking_by_idempotency_key(self, idempotency_key: str) -> BookingRecord | None:
        with self._lock:
            if self._state_store is not None:
                cached = self._state_store.get_booking_by_idempotency_key(idempotency_key)
                if cached is not None:
                    return cached
            for booking in self._load_bookings_unlocked():
                if booking.idempotency_key == idempotency_key:
                    return booking
            return None

    def create_booking(
        self,
        request: BookingRequest,
        *,
        correlation_id: str | None = None,
    ) -> BookingWriteResult:
        """Create and persist a cab booking with retry-safe idempotency guarantees."""
        with self._lock:
            self._ensure_ready()
            idempotency_key = derive_idempotency_key(request)

            existing_csv = next(
                (b for b in self._load_bookings_unlocked() if b.idempotency_key == idempotency_key),
                None,
            )
            existing_sqlite = (
                self._state_store.get_booking_by_idempotency_key(idempotency_key)
                if self._state_store is not None
                else None
            )

            existing = existing_csv or existing_sqlite
            if existing is not None:
                # Self-heal partial crash state between CSV and SQLite without duplicating.
                if existing_csv is None and existing_sqlite is not None:
                    bookings = self._load_bookings_unlocked()
                    bookings.append(existing_sqlite)
                    self._save_bookings_unlocked(bookings)
                    if existing_sqlite.status == BookingStatus.CONFIRMED:
                        driver = self.get_driver(existing_sqlite.driver_id)
                        if driver is not None and driver.status == DriverStatus.AVAILABLE:
                            self.assign_driver(existing_sqlite.driver_id, existing_sqlite.booking_id)
                elif (
                    existing_csv is not None
                    and existing_sqlite is None
                    and self._state_store is not None
                ):
                    self._state_store.save_booking_idempotency(existing_csv)

                sheets_result: SyncResult | None = None
                if self._sheets_sync is not None:
                    if not self._sheets_sync.enabled:
                        sheets_result = SyncResult(
                            enabled=False, synced=False, rows_synced=0, reason="disabled"
                        )
                    elif existing.sheets_synced:
                        sheets_result = SyncResult(
                            enabled=True, synced=True, rows_synced=0, reason="already_synced"
                        )
                    else:
                        sheets_result = self._sheets_sync.sync_booking(
                            existing, correlation_id=correlation_id
                        )
                        if sheets_result.synced:
                            existing = existing.model_copy(
                                update={"sheets_synced": True, "updated_at": utc_now_iso()}
                            )
                            self._update_booking_unlocked(existing)

                if self._telemetry is not None:
                    self._telemetry.emit(
                        "booking.create.deduplicated",
                        component="data.csv_store",
                        correlation_id=correlation_id,
                        attributes={
                            "booking_id": existing.booking_id,
                            "idempotency_key": idempotency_key,
                            "customer_phone": existing.customer_phone,
                            "sheets_synced": existing.sheets_synced,
                        },
                    )
                return BookingWriteResult(
                    booking=existing,
                    created=False,
                    deduplicated=True,
                    sheets_sync=sheets_result,
                )

            quote = self.quote_fare(
                request.vehicle_type,
                request.distance_km,
                duration_min=request.duration_min,
                is_night=request.is_night,
            )

            preferred_zone = request.zone or request.pickup_location
            driver = self.find_available_driver(request.vehicle_type, zone=preferred_zone)
            if driver is None:
                raise NoAvailableDriverError(
                    f"No available {request.vehicle_type.value} drivers right now."
                )

            now = utc_now_iso()
            booking = BookingRecord(
                booking_id=f"TTB-{uuid.uuid4().hex[:8].upper()}",
                idempotency_key=idempotency_key,
                created_at=now,
                updated_at=now,
                status=BookingStatus.CONFIRMED,
                channel=request.channel,
                customer_phone=request.customer_phone,
                customer_name=request.customer_name,
                pickup_location=request.pickup_location,
                dropoff_location=request.dropoff_location,
                pickup_time=request.pickup_time,
                vehicle_type=request.vehicle_type,
                distance_km=quote.distance_km,
                estimated_fare_inr=quote.estimated_fare_inr,
                currency=quote.currency,
                driver_id=driver.driver_id,
                driver_name=driver.name,
                driver_phone=driver.phone,
                vehicle_number=driver.vehicle_number,
                notes=request.notes,
                sheets_synced=False,
            )

            # Assign driver, then atomically persist booking CSV. Roll back driver on CSV failure.
            self.assign_driver(driver.driver_id, booking.booking_id)
            try:
                bookings = self._load_bookings_unlocked()
                bookings.append(booking)
                self._save_bookings_unlocked(bookings)
            except Exception:
                self.release_driver(driver.driver_id, booking_id=booking.booking_id)
                raise

            if self._state_store is not None:
                self._state_store.save_booking_idempotency(booking)

            sheets_result = None
            if self._sheets_sync is not None:
                sheets_result = self._sheets_sync.sync_booking(
                    booking, correlation_id=correlation_id
                )
                if sheets_result.synced:
                    booking = booking.model_copy(
                        update={"sheets_synced": True, "updated_at": utc_now_iso()}
                    )
                    self._update_booking_unlocked(booking)

            if self._boundaries is not None:
                self._boundaries.dispatch.notify_driver_assignment(booking)
                self._boundaries.website.emit_event(
                    "booking.created",
                    {
                        "booking_id": booking.booking_id,
                        "vehicle_type": booking.vehicle_type.value,
                        "estimated_fare_inr": booking.estimated_fare_inr,
                        "driver_id": booking.driver_id,
                        "channel": booking.channel,
                    },
                )

            if self._telemetry is not None:
                self._telemetry.emit(
                    "booking.created",
                    component="data.csv_store",
                    correlation_id=correlation_id,
                    attributes={
                        "booking_id": booking.booking_id,
                        "idempotency_key": booking.idempotency_key,
                        "vehicle_type": booking.vehicle_type.value,
                        "driver_id": booking.driver_id,
                        "estimated_fare_inr": booking.estimated_fare_inr,
                        "customer_phone": booking.customer_phone,
                        "sheets_synced": booking.sheets_synced,
                    },
                )

            return BookingWriteResult(
                booking=booking,
                created=True,
                deduplicated=False,
                sheets_sync=sheets_result,
            )

    def cancel_booking(
        self,
        booking_id: str,
        *,
        reason: str = "",
        correlation_id: str | None = None,
    ) -> BookingRecord:
        """Cancel an existing booking and release its assigned driver."""
        with self._lock:
            bookings = self._load_bookings_unlocked()
            target_idx: int | None = None
            for idx, item in enumerate(bookings):
                if item.booking_id == booking_id:
                    target_idx = idx
                    break
            if target_idx is None:
                raise BookingNotFoundError(f"Booking {booking_id!r} not found.")

            booking = bookings[target_idx]
            if booking.status == BookingStatus.CANCELLED:
                return booking

            updated_notes = booking.notes
            if reason.strip():
                suffix = f"Cancelled: {reason.strip()}"
                updated_notes = f"{updated_notes} | {suffix}" if updated_notes else suffix

            updated = booking.model_copy(
                update={
                    "status": BookingStatus.CANCELLED,
                    "updated_at": utc_now_iso(),
                    "notes": updated_notes,
                }
            )
            bookings[target_idx] = updated
            self._save_bookings_unlocked(bookings)
            self.release_driver(updated.driver_id, booking_id=updated.booking_id)

            if self._state_store is not None:
                self._state_store.save_booking_idempotency(updated)

            if self._boundaries is not None:
                self._boundaries.website.emit_event(
                    "booking.cancelled",
                    {"booking_id": updated.booking_id, "driver_id": updated.driver_id},
                )

            if self._telemetry is not None:
                self._telemetry.emit(
                    "booking.cancelled",
                    component="data.csv_store",
                    correlation_id=correlation_id,
                    attributes={
                        "booking_id": updated.booking_id,
                        "driver_id": updated.driver_id,
                        "customer_phone": updated.customer_phone,
                    },
                )
            return updated

    def complete_booking(
        self,
        booking_id: str,
        *,
        correlation_id: str | None = None,
    ) -> BookingRecord:
        """Mark a booking as completed and release its assigned driver."""
        with self._lock:
            bookings = self._load_bookings_unlocked()
            target_idx: int | None = None
            for idx, item in enumerate(bookings):
                if item.booking_id == booking_id:
                    target_idx = idx
                    break
            if target_idx is None:
                raise BookingNotFoundError(f"Booking {booking_id!r} not found.")

            booking = bookings[target_idx]
            if booking.status == BookingStatus.COMPLETED:
                return booking

            updated = booking.model_copy(
                update={"status": BookingStatus.COMPLETED, "updated_at": utc_now_iso()}
            )
            bookings[target_idx] = updated
            self._save_bookings_unlocked(bookings)
            self.release_driver(updated.driver_id, booking_id=updated.booking_id)

            if self._state_store is not None:
                self._state_store.save_booking_idempotency(updated)

            if self._telemetry is not None:
                self._telemetry.emit(
                    "booking.completed",
                    component="data.csv_store",
                    correlation_id=correlation_id,
                    attributes={
                        "booking_id": updated.booking_id,
                        "driver_id": updated.driver_id,
                    },
                )
            return updated

    def sync_unsynced_bookings(
        self,
        *,
        correlation_id: str | None = None,
    ) -> SyncResult:
        """Retry optional Google Sheets sync for any persisted bookings not yet synced."""
        with self._lock:
            if self._sheets_sync is None or not self._sheets_sync.enabled:
                return SyncResult(enabled=False, synced=False, rows_synced=0, reason="disabled")

            bookings = self._load_bookings_unlocked()
            unsynced = [b for b in bookings if not b.sheets_synced]
            if not unsynced:
                return SyncResult(enabled=True, synced=True, rows_synced=0, reason="all_synced")

            result = self._sheets_sync.sync_bookings(unsynced, correlation_id=correlation_id)
            if result.synced:
                synced_ids = {b.booking_id for b in unsynced}
                now = utc_now_iso()
                updated_bookings: list[BookingRecord] = []
                for item in bookings:
                    if item.booking_id in synced_ids:
                        updated_item = item.model_copy(
                            update={"sheets_synced": True, "updated_at": now}
                        )
                        updated_bookings.append(updated_item)
                        if self._state_store is not None:
                            self._state_store.save_booking_idempotency(updated_item)
                    else:
                        updated_bookings.append(item)
                self._save_bookings_unlocked(updated_bookings)
            return result

    def dataset_counts(self) -> dict[str, int]:
        """Return record counts for each CSV dataset."""
        with self._lock:
            return {
                "fares": len(self.list_fares()),
                "drivers": len(self.list_drivers()),
                "faq": len(self.list_faqs()),
                "bookings": len(self.list_bookings()),
            }
