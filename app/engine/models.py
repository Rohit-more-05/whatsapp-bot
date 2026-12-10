"""Channel-neutral conversation models, trip draft state, and Gemini tool contracts."""

from __future__ import annotations

import uuid
from typing import Any

from pydantic import BaseModel, Field, field_validator

from app.models import BookingRecord, FareQuote, VehicleType

REQUIRED_TRIP_FIELDS: tuple[str, ...] = (
    "pickup_location",
    "dropoff_location",
    "pickup_time",
    "vehicle_type",
    "distance_km",
)


class ConversationRequest(BaseModel):
    """Channel-neutral inbound message request for the Tek Tranzit booking and FAQ engine."""

    customer_id: str = Field(min_length=1)
    customer_name: str = Field(default="Guest")
    channel: str = Field(default="simulated", min_length=1)
    session_id: str | None = None
    text: str = ""
    message_id: str | None = None
    message_type: str = Field(default="text")
    interactive_id: str | None = None
    interactive_title: str | None = None
    location: dict[str, Any] | None = None
    identity_verified: bool = True
    correlation_id: str | None = None

    def resolved_session_id(self) -> str:
        """Return explicit session_id or derive a channel-scoped session identifier."""
        if self.session_id and self.session_id.strip():
            return self.session_id.strip()
        return f"{self.channel}:{self.customer_id}"


class SuggestedAction(BaseModel):
    """Channel-neutral quick-reply action renderable as WhatsApp/web buttons."""

    id: str = Field(min_length=1, max_length=256)
    title: str = Field(min_length=1, max_length=20)


class ToolCallRequest(BaseModel):
    """Normalized Gemini function-call request."""

    call_id: str = Field(default_factory=lambda: f"call_{uuid.uuid4().hex[:8]}")
    name: str = Field(min_length=1)
    arguments: dict[str, Any] = Field(default_factory=dict)


class ToolExecutionResult(BaseModel):
    """Structured result recorded for a single tool invocation."""

    call_id: str = ""
    name: str
    arguments: dict[str, Any] = Field(default_factory=dict)
    ok: bool = True
    result: dict[str, Any] = Field(default_factory=dict)
    error: str | None = None
    duration_ms: float = 0.0


class ModelTurnResponse(BaseModel):
    """Normalized single-round output returned by a Gemini model client."""

    text: str = ""
    tool_calls: list[ToolCallRequest] = Field(default_factory=list)
    finish_reason: str = "STOP"
    usage: dict[str, Any] = Field(default_factory=dict)
    raw_model_content: Any | None = Field(default=None, exclude=True)


class TripDraft(BaseModel):
    """Structured trip draft persisted in SQLite conversation session state."""

    pickup_location: str | None = None
    dropoff_location: str | None = None
    pickup_time: str | None = None
    vehicle_type: VehicleType | None = None
    distance_km: float | None = Field(default=None, gt=0)
    duration_min: float | None = Field(default=None, ge=0)
    is_night: bool = False
    zone: str | None = None
    notes: str = ""
    quoted_fare_inr: float | None = None
    draft_idempotency_key: str = Field(default_factory=lambda: f"draft_{uuid.uuid4().hex[:12]}")
    confirmed_booking_id: str | None = None

    @field_validator("vehicle_type", mode="before")
    @classmethod
    def _normalize_vehicle(cls, value: Any) -> VehicleType | None:
        if value is None or (isinstance(value, str) and not value.strip()):
            return None
        return VehicleType.normalize(value)

    def missing_fields(self) -> list[str]:
        """Return required booking fields that have not yet been collected."""
        missing: list[str] = []
        if not (self.pickup_location and self.pickup_location.strip()):
            missing.append("pickup_location")
        if not (self.dropoff_location and self.dropoff_location.strip()):
            missing.append("dropoff_location")
        if not (self.pickup_time and self.pickup_time.strip()):
            missing.append("pickup_time")
        if self.vehicle_type is None:
            missing.append("vehicle_type")
        if self.distance_km is None or self.distance_km <= 0:
            missing.append("distance_km")
        return missing

    def is_complete(self) -> bool:
        """Return True when all required trip fields are present."""
        return len(self.missing_fields()) == 0


class ConversationResponse(BaseModel):
    """Channel-neutral engine response returned to API, WhatsApp, or simulated channels."""

    session_id: str
    channel: str
    customer_id: str
    reply_text: str
    intent: str = "general"
    booking: BookingRecord | None = None
    booking_created: bool = False
    booking_deduplicated: bool = False
    quotes: list[FareQuote] = Field(default_factory=list)
    missing_fields: list[str] = Field(default_factory=list)
    trip_draft: dict[str, Any] = Field(default_factory=dict)
    tool_calls: list[ToolExecutionResult] = Field(default_factory=list)
    suggested_actions: list[SuggestedAction] = Field(default_factory=list)
    fallback_used: bool = False
    error_code: str | None = None
    correlation_id: str | None = None
