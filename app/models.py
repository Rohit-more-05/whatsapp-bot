"""Domain models for the Tek Tranzit cab booking bot."""

from __future__ import annotations

from datetime import UTC, datetime
from enum import Enum
from typing import Any

from pydantic import BaseModel, Field, field_validator


def utc_now_iso() -> str:
    """Return an ISO-8601 UTC timestamp string."""
    return datetime.now(UTC).isoformat()


class VehicleType(str, Enum):
    """Supported Tek Tranzit cab categories."""

    MINI = "Mini"
    SEDAN = "Sedan"
    SUV = "SUV"

    @classmethod
    def normalize(cls, raw: str | VehicleType) -> VehicleType:
        if isinstance(raw, cls):
            return raw
        cleaned = str(raw).strip().lower()
        mapping = {
            "mini": cls.MINI,
            "hatchback": cls.MINI,
            "sedan": cls.SEDAN,
            "suv": cls.SUV,
            "muv": cls.SUV,
        }
        if cleaned not in mapping:
            raise ValueError(
                f"Unsupported vehicle type {raw!r}. Expected one of: Mini, Sedan, SUV."
            )
        return mapping[cleaned]


class DriverStatus(str, Enum):
    AVAILABLE = "available"
    ASSIGNED = "assigned"
    OFFLINE = "offline"


class BookingStatus(str, Enum):
    CONFIRMED = "confirmed"
    CANCELLED = "cancelled"
    COMPLETED = "completed"


class FareRule(BaseModel):
    vehicle_type: VehicleType
    base_fare_inr: float = Field(ge=0)
    per_km_inr: float = Field(ge=0)
    per_min_inr: float = Field(default=0.0, ge=0)
    minimum_fare_inr: float = Field(ge=0)
    waiting_per_min_inr: float = Field(default=0.0, ge=0)
    night_surcharge_pct: float = Field(default=0.0, ge=0)
    seating_capacity: int = Field(ge=1)
    luggage_capacity: int = Field(ge=0)
    description: str = ""

    @field_validator("vehicle_type", mode="before")
    @classmethod
    def _parse_vehicle_type(cls, value: Any) -> VehicleType:
        return VehicleType.normalize(value)


class FareQuote(BaseModel):
    vehicle_type: VehicleType
    distance_km: float = Field(gt=0)
    duration_min: float = Field(ge=0)
    base_fare_inr: float
    distance_charge_inr: float
    time_charge_inr: float
    night_surcharge_inr: float
    estimated_fare_inr: float
    currency: str = "INR"
    seating_capacity: int
    luggage_capacity: int
    description: str = ""


class Driver(BaseModel):
    driver_id: str
    name: str
    phone: str
    vehicle_type: VehicleType
    vehicle_model: str
    vehicle_number: str
    zone: str
    rating: float = Field(ge=0.0, le=5.0)
    status: DriverStatus = DriverStatus.AVAILABLE
    current_booking_id: str = ""

    @field_validator("vehicle_type", mode="before")
    @classmethod
    def _parse_vehicle_type(cls, value: Any) -> VehicleType:
        return VehicleType.normalize(value)


class FAQEntry(BaseModel):
    faq_id: str
    category: str
    question: str
    keywords: str = ""
    answer: str


class BookingRequest(BaseModel):
    customer_phone: str = Field(min_length=4)
    customer_name: str = Field(default="Guest")
    pickup_location: str = Field(min_length=2)
    dropoff_location: str = Field(min_length=2)
    pickup_time: str = Field(min_length=2)
    vehicle_type: VehicleType
    distance_km: float = Field(gt=0)
    duration_min: float | None = Field(default=None, ge=0)
    is_night: bool = False
    zone: str | None = None
    channel: str = Field(default="simulated")
    idempotency_key: str | None = None
    notes: str = ""

    @field_validator("vehicle_type", mode="before")
    @classmethod
    def _parse_vehicle_type(cls, value: Any) -> VehicleType:
        return VehicleType.normalize(value)


class BookingRecord(BaseModel):
    booking_id: str
    idempotency_key: str
    created_at: str
    updated_at: str
    status: BookingStatus = BookingStatus.CONFIRMED
    channel: str = "simulated"
    customer_phone: str
    customer_name: str
    pickup_location: str
    dropoff_location: str
    pickup_time: str
    vehicle_type: VehicleType
    distance_km: float
    estimated_fare_inr: float
    currency: str = "INR"
    driver_id: str
    driver_name: str
    driver_phone: str
    vehicle_number: str
    notes: str = ""
    sheets_synced: bool = False

    @field_validator("vehicle_type", mode="before")
    @classmethod
    def _parse_vehicle_type(cls, value: Any) -> VehicleType:
        return VehicleType.normalize(value)


class BookingWriteResult(BaseModel):
    booking: BookingRecord
    created: bool
    deduplicated: bool
    sheets_sync: SyncResult | None = None


class SyncResult(BaseModel):
    enabled: bool
    synced: bool
    provider: str = "google_sheets"
    rows_synced: int = 0
    reason: str = ""
    error: str | None = None


class ConversationTurn(BaseModel):
    role: str
    content: str
    metadata: dict[str, Any] = Field(default_factory=dict)
    created_at: str = Field(default_factory=utc_now_iso)


class PlatformEvent(BaseModel):
    event_id: str
    boundary: str
    event_type: str
    payload: dict[str, Any] = Field(default_factory=dict)
    status: str = "recorded_dummy"
    created_at: str = Field(default_factory=utc_now_iso)


class TelemetryEvent(BaseModel):
    event_id: str
    event_name: str
    level: str = "INFO"
    correlation_id: str | None = None
    component: str
    status: str = "ok"
    duration_ms: float | None = None
    attributes: dict[str, Any] = Field(default_factory=dict)
    created_at: str = Field(default_factory=utc_now_iso)


class IntegrationEventRecord(BaseModel):
    """Persisted record of an authenticated inbound integration event."""

    idempotency_key: str
    event_id: str
    event_type: str
    source: str = "website"
    booking_id: str | None = None
    customer_phone_masked: str = ""
    status: str = "processed"
    booking_completed: bool = False
    inbound_recorded: bool = False
    thank_you_sent: bool = False
    outbound_event_id: str | None = None
    attempt_count: int = 1
    last_error: str | None = None
    payload: dict[str, Any] = Field(default_factory=dict)
    created_at: str = Field(default_factory=utc_now_iso)


class ChatLogEntry(BaseModel):
    """Structured chat transcript record stored separately from operational telemetry."""

    log_id: str
    session_id: str
    channel: str
    direction: str
    role: str
    sender_masked: str
    message_type: str = "text"
    content: str
    intent: str | None = None
    correlation_id: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)
    created_at: str = Field(default_factory=utc_now_iso)


BookingWriteResult.model_rebuild()
