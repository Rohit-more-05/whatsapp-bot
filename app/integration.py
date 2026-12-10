"""Authenticated POST /integration/events contract and idempotent thank-you flow (§7.8)."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.boundaries.platform import PlatformBoundaries
from app.chat_logger import ChatLogger
from app.data.csv_store import BookingNotFoundError, CSVDataStore
from app.models import BookingStatus
from app.state.sqlite_store import SQLiteStateStore
from app.telemetry import TelemetryRecorder, mask_phone


class IntegrationEventInProgressError(RuntimeError):
    """Raised when an overlapping integration event targets an active in-flight delivery."""

    def __init__(self, detail: str, *, status_code: int = 409) -> None:
        super().__init__(detail)
        self.detail = detail
        self.status_code = status_code

SUPPORTED_INTEGRATION_EVENT_TYPES: frozenset[str] = frozenset(
    {
        "booking.completed",
        "ride.completed",
        "thank_you.requested",
        "feedback.requested",
        "booking.created",
        "booking.cancelled",
        "website.lead",
        "driver.arrived",
    }
)

THANK_YOU_TRIGGER_EVENTS: frozenset[str] = frozenset(
    {
        "booking.completed",
        "ride.completed",
        "thank_you.requested",
        "feedback.requested",
    }
)

COMPLETION_EVENTS: frozenset[str] = frozenset({"booking.completed", "ride.completed"})


class IntegrationEventRequest(BaseModel):
    """Typed inbound contract for authenticated ``POST /integration/events``."""

    model_config = ConfigDict(extra="forbid")

    event_id: str = Field(min_length=1, max_length=128)
    event_type: str = Field(min_length=1, max_length=64)
    source: str = Field(default="website", min_length=1, max_length=64)
    occurred_at: str | None = None
    idempotency_key: str | None = Field(default=None, max_length=160)
    booking_id: str | None = Field(default=None, max_length=64)
    customer_phone: str | None = Field(default=None, max_length=32)
    customer_name: str | None = Field(default=None, max_length=120)
    payload: dict[str, Any] = Field(default_factory=dict)

    @field_validator("event_type")
    @classmethod
    def _validate_event_type(cls, value: str) -> str:
        normalized = value.strip().lower()
        if normalized not in SUPPORTED_INTEGRATION_EVENT_TYPES:
            allowed = ", ".join(sorted(SUPPORTED_INTEGRATION_EVENT_TYPES))
            raise ValueError(
                f"Unsupported integration event_type {value!r}. Expected one of: {allowed}."
            )
        return normalized

    @field_validator("event_id", "source")
    @classmethod
    def _strip_required(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Field must not be empty.")
        return cleaned

    def resolved_idempotency_key(self) -> str:
        if self.idempotency_key and self.idempotency_key.strip():
            return self.idempotency_key.strip()
        return f"evt:{self.event_id}"

    def resolved_booking_id(self) -> str | None:
        raw = self.booking_id or self.payload.get("booking_id")
        cleaned = str(raw).strip() if raw is not None else ""
        return cleaned or None

    def resolved_customer_phone(self) -> str | None:
        raw = self.customer_phone or self.payload.get("customer_phone")
        cleaned = str(raw).strip() if raw is not None else ""
        return cleaned or None

    def resolved_customer_name(self) -> str:
        raw = self.customer_name or self.payload.get("customer_name")
        cleaned = str(raw).strip() if raw is not None else ""
        return cleaned or "Valued Rider"


class IntegrationEventResponse(BaseModel):
    """Structured response returned by ``POST /integration/events``."""

    event_id: str
    idempotency_key: str
    event_type: str
    source: str
    status: str
    deduplicated: bool = False
    thank_you_sent: bool = False
    thank_you_deduplicated: bool = False
    booking_completed: bool = False
    booking_id: str | None = None
    outbound_event_id: str | None = None
    auth_method: str = ""
    correlation_id: str | None = None


def _build_thank_you_message(
    *,
    customer_name: str,
    booking_id: str | None,
    pickup_location: str | None,
    dropoff_location: str | None,
    driver_name: str | None,
    estimated_fare_inr: float | None,
) -> str:
    lines = [f"Thank you for riding with Tek Tranzit, {customer_name}!"]
    if booking_id:
        lines.append(f"Booking ID: {booking_id}")
    if pickup_location and dropoff_location:
        lines.append(f"Trip: {pickup_location} -> {dropoff_location}")
    if driver_name:
        lines.append(f"Driver: {driver_name}")
    if estimated_fare_inr is not None:
        lines.append(f"Fare: INR {estimated_fare_inr:.2f}")
    lines.append("We hope you had a comfortable journey. Tap below to rate your ride or book again.")
    return "\n".join(lines)


class IntegrationEventService:
    """Processes authenticated inbound integration events with idempotent thank-you delivery."""

    def __init__(
        self,
        *,
        data_store: CSVDataStore,
        state_store: SQLiteStateStore,
        boundaries: PlatformBoundaries,
        telemetry: TelemetryRecorder | None = None,
        chat_logger: ChatLogger | None = None,
    ) -> None:
        self._data_store = data_store
        self._state_store = state_store
        self._boundaries = boundaries
        self._telemetry = telemetry
        self._chat_logger = chat_logger

    def process_event(
        self,
        event: IntegrationEventRequest,
        *,
        auth_method: str,
        correlation_id: str | None = None,
    ) -> IntegrationEventResponse:
        idempotency_key = event.resolved_idempotency_key()
        booking_id = event.resolved_booking_id()
        raw_phone = event.resolved_customer_phone()
        masked_phone = mask_phone(raw_phone) if raw_phone else ""

        claim = self._state_store.claim_integration_event(
            idempotency_key=idempotency_key,
            event_id=event.event_id,
            event_type=event.event_type,
            source=event.source,
            booking_id=booking_id,
            customer_phone_masked=masked_phone,
            payload=event.payload,
        )
        existing = claim.record

        if claim.outcome == "completed":
            if self._telemetry is not None:
                self._telemetry.emit(
                    "integration.event.duplicate",
                    component="integration.events",
                    correlation_id=correlation_id,
                    attributes={
                        "event_id": event.event_id,
                        "idempotency_key": idempotency_key,
                        "event_type": event.event_type,
                        "source": event.source,
                        "booking_id": booking_id,
                    },
                )
            return IntegrationEventResponse(
                event_id=existing.event_id,
                idempotency_key=existing.idempotency_key,
                event_type=existing.event_type,
                source=existing.source,
                status="duplicate",
                deduplicated=True,
                thank_you_sent=False,
                thank_you_deduplicated=existing.thank_you_sent,
                booking_completed=False,
                booking_id=existing.booking_id,
                outbound_event_id=existing.outbound_event_id,
                auth_method=auth_method,
                correlation_id=correlation_id,
            )

        if claim.outcome == "in_progress":
            if self._telemetry is not None:
                self._telemetry.emit(
                    "integration.event.in_progress",
                    component="integration.events",
                    status="ok",
                    level="WARNING",
                    correlation_id=correlation_id,
                    attributes={
                        "event_id": event.event_id,
                        "idempotency_key": idempotency_key,
                        "event_type": event.event_type,
                        "source": event.source,
                        "booking_id": booking_id,
                        "attempt_count": existing.attempt_count,
                    },
                )
            raise IntegrationEventInProgressError(
                f"Integration event {idempotency_key!r} is already being processed."
            )

        assert claim.claim_token is not None
        claim_token = claim.claim_token
        booking_completed = existing.booking_completed
        inbound_recorded = existing.inbound_recorded
        final_masked = existing.customer_phone_masked or masked_phone
        active_ty_key: str | None = None
        active_ty_token: str | None = None

        try:
            # Look up booking in local CSV store if available to enrich details and complete ride.
            booking_record = self._data_store.get_booking(booking_id) if booking_id else None
            if (
                booking_record is not None
                and event.event_type in COMPLETION_EVENTS
                and not booking_completed
            ):
                if booking_record.status == BookingStatus.COMPLETED:
                    booking_completed = True
                else:
                    try:
                        booking_record = self._data_store.complete_booking(
                            booking_record.booking_id,
                            correlation_id=correlation_id,
                        )
                        booking_completed = True
                    except BookingNotFoundError:
                        booking_completed = False
                if booking_completed:
                    self._state_store.update_integration_event_progress(
                        idempotency_key,
                        claim_token=claim_token,
                        booking_completed=True,
                    )

            recipient_phone = raw_phone or (
                booking_record.customer_phone if booking_record is not None else None
            )
            customer_name = (
                event.customer_name
                or str(event.payload.get("customer_name") or "").strip()
                or (booking_record.customer_name if booking_record is not None else "Valued Rider")
            )
            pickup = str(event.payload.get("pickup_location") or "").strip() or (
                booking_record.pickup_location if booking_record is not None else None
            )
            dropoff = str(event.payload.get("dropoff_location") or "").strip() or (
                booking_record.dropoff_location if booking_record is not None else None
            )
            driver_name = str(event.payload.get("driver_name") or "").strip() or (
                booking_record.driver_name if booking_record is not None else None
            )
            fare_raw = event.payload.get("estimated_fare_inr")
            estimated_fare: float | None = None
            if fare_raw is not None:
                try:
                    estimated_fare = float(fare_raw)
                except (TypeError, ValueError):
                    estimated_fare = None
            elif booking_record is not None:
                estimated_fare = booking_record.estimated_fare_inr

            final_masked = mask_phone(recipient_phone) if recipient_phone else final_masked

            # Record inbound integration event once on the platform boundary log.
            if not inbound_recorded:
                self._state_store.record_platform_event(
                    boundary="integration_inbound",
                    event_type=event.event_type,
                    payload={
                        "event_id": event.event_id,
                        "idempotency_key": idempotency_key,
                        "source": event.source,
                        "booking_id": booking_id,
                        "customer_phone_masked": final_masked,
                        "auth_method": auth_method,
                    },
                    status="received",
                )
                inbound_recorded = True
                self._state_store.update_integration_event_progress(
                    idempotency_key,
                    claim_token=claim_token,
                    inbound_recorded=True,
                    customer_phone_masked=final_masked,
                )

            thank_you_sent = False
            persisted_thank_you_sent = False
            thank_you_deduplicated = False
            outbound_event_id: str | None = existing.outbound_event_id
            final_status = "processed"

            if event.event_type in THANK_YOU_TRIGGER_EVENTS:
                if not recipient_phone:
                    final_status = "processed_no_recipient"
                else:
                    thank_you_key = (
                        f"thank_you:booking:{booking_id}"
                        if booking_id
                        else f"thank_you:event:{idempotency_key}"
                    )
                    ty_claim = self._state_store.claim_thank_you_delivery(
                        dedup_key=thank_you_key,
                        booking_id=booking_id,
                        event_id=event.event_id,
                    )
                    if ty_claim.outcome == "in_progress":
                        self._state_store.finalize_integration_event(
                            idempotency_key,
                            claim_token=claim_token,
                            status="delivery_failed",
                            thank_you_sent=False,
                            booking_completed=booking_completed,
                            outbound_event_id=outbound_event_id,
                            customer_phone_masked=final_masked,
                            last_error="thank_you_delivery_in_progress",
                        )
                        raise IntegrationEventInProgressError(
                            f"Thank-you delivery for {thank_you_key!r} is already in progress."
                        )

                    if ty_claim.outcome == "already_sent":
                        thank_you_deduplicated = True
                        outbound_event_id = ty_claim.outbound_event_id
                        if ty_claim.event_id == event.event_id:
                            # Prior attempt of this exact event already sent the thank-you
                            # before crashing; finalize without re-sending.
                            persisted_thank_you_sent = True
                            final_status = "processed"
                        else:
                            final_status = "thank_you_already_sent"
                    else:
                        assert ty_claim.claim_token is not None
                        active_ty_key = thank_you_key
                        active_ty_token = ty_claim.claim_token
                        body = _build_thank_you_message(
                            customer_name=customer_name,
                            booking_id=booking_id,
                            pickup_location=pickup,
                            dropoff_location=dropoff,
                            driver_name=driver_name,
                            estimated_fare_inr=estimated_fare,
                        )
                        try:
                            outbound = self._boundaries.channel.send_interactive(
                                recipient=recipient_phone,
                                body_text=body,
                                buttons=[
                                    {"id": "rate_5", "title": "Rate 5 Stars"},
                                    {"id": "action_book", "title": "Book Again"},
                                    {"id": "action_faq", "title": "Support"},
                                ],
                                metadata={
                                    "header_text": "Thank You from Tek Tranzit",
                                    "footer_text": "We appreciate riding with you",
                                    "integration_event_id": event.event_id,
                                    "booking_id": booking_id or "",
                                    "flow": "thank_you",
                                },
                            )
                        except Exception as exc:
                            self._state_store.fail_thank_you_delivery(
                                thank_you_key,
                                claim_token=ty_claim.claim_token,
                            )
                            active_ty_key = None
                            active_ty_token = None
                            self._state_store.finalize_integration_event(
                                idempotency_key,
                                claim_token=claim_token,
                                status="delivery_failed",
                                thank_you_sent=False,
                                booking_completed=booking_completed,
                                customer_phone_masked=final_masked,
                                last_error=f"{type(exc).__name__}: {exc}",
                            )
                            if self._telemetry is not None:
                                self._telemetry.emit(
                                    "integration.event.delivery_failed",
                                    component="integration.events",
                                    status="error",
                                    level="ERROR",
                                    correlation_id=correlation_id,
                                    attributes={
                                        "event_id": event.event_id,
                                        "idempotency_key": idempotency_key,
                                        "booking_id": booking_id,
                                        "attempt_count": existing.attempt_count,
                                        "error_type": type(exc).__name__,
                                    },
                                )
                            raise

                        thank_you_sent = True
                        persisted_thank_you_sent = True
                        outbound_event_id = outbound.event_id
                        self._state_store.complete_thank_you_delivery(
                            thank_you_key,
                            claim_token=ty_claim.claim_token,
                            outbound_event_id=outbound_event_id,
                        )
                        active_ty_key = None
                        active_ty_token = None

                        if self._chat_logger is not None:
                            self._chat_logger.log_message(
                                session_id=f"integration:{booking_id or event.event_id}",
                                channel=self._boundaries.channel.boundary_name,
                                direction="outbound",
                                role="assistant",
                                sender_id=recipient_phone,
                                content=body,
                                message_type="interactive",
                                intent="thank_you",
                                correlation_id=correlation_id,
                                metadata={
                                    "integration_event_id": event.event_id,
                                    "booking_id": booking_id,
                                    "outbound_event_id": outbound_event_id,
                                },
                            )

            self._state_store.finalize_integration_event(
                idempotency_key,
                claim_token=claim_token,
                status=final_status,
                thank_you_sent=persisted_thank_you_sent,
                booking_completed=booking_completed,
                outbound_event_id=outbound_event_id,
                customer_phone_masked=final_masked,
            )
        except IntegrationEventInProgressError:
            raise
        except Exception as exc:
            if active_ty_key is not None and active_ty_token is not None:
                self._state_store.fail_thank_you_delivery(
                    active_ty_key,
                    claim_token=active_ty_token,
                )
            # Ensure non-send failures never strand the event permanently in 'processing'.
            current = self._state_store.get_integration_event(idempotency_key)
            if current is not None and current.status == "processing":
                self._state_store.finalize_integration_event(
                    idempotency_key,
                    claim_token=claim_token,
                    status="failed",
                    thank_you_sent=False,
                    booking_completed=booking_completed,
                    customer_phone_masked=final_masked,
                    last_error=f"{type(exc).__name__}: {exc}",
                )
            raise

        if self._telemetry is not None:
            self._telemetry.emit(
                "integration.event.processed",
                component="integration.events",
                correlation_id=correlation_id,
                attributes={
                    "event_id": event.event_id,
                    "idempotency_key": idempotency_key,
                    "event_type": event.event_type,
                    "source": event.source,
                    "booking_id": booking_id,
                    "customer_phone": recipient_phone or "",
                    "status": final_status,
                    "thank_you_sent": thank_you_sent,
                    "thank_you_deduplicated": thank_you_deduplicated,
                    "booking_completed": booking_completed,
                    "recovered": claim.outcome == "reclaimed",
                    "attempt_count": existing.attempt_count,
                    "auth_method": auth_method,
                },
            )

        return IntegrationEventResponse(
            event_id=event.event_id,
            idempotency_key=idempotency_key,
            event_type=event.event_type,
            source=event.source,
            status=final_status,
            deduplicated=False,
            thank_you_sent=thank_you_sent,
            thank_you_deduplicated=thank_you_deduplicated,
            booking_completed=booking_completed,
            booking_id=booking_id,
            outbound_event_id=outbound_event_id,
            auth_method=auth_method,
            correlation_id=correlation_id,
        )
