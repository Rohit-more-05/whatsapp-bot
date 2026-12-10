"""Meta WhatsApp webhook verification, deduplication, status handling, and reply orchestration."""

from __future__ import annotations

import contextvars
import hashlib
import hmac
import json
import re
from typing import Any, Protocol

from app.boundaries.platform import OutboundChannelBoundary
from app.channels.models import (
    InboundMessage,
    InteractiveListRow,
    InteractiveListSection,
    WebhookProcessingResult,
)
from app.channels.whatsapp import parse_meta_webhook_payload, verify_meta_signature
from app.chat_logger import ChatLogger
from app.config import Settings
from app.data.csv_store import (
    BookingNotFoundError,
    CSVDataStore,
    NoAvailableDriverError,
)
from app.models import BookingRecord, BookingRequest, PlatformEvent, VehicleType
from app.state.sqlite_store import SQLiteStateStore
from app.telemetry import TelemetryRecorder

_ACTIVE_MESSAGE_CLAIM: contextvars.ContextVar[tuple[str, str] | None] = contextvars.ContextVar(
    "tek_tranzit_active_message_claim",
    default=None,
)


def active_message_claim_token(message_id: str) -> str | None:
    """Return the active claim_token bound for ``message_id`` in the current context, if any."""
    bound = _ACTIVE_MESSAGE_CLAIM.get()
    if bound is not None and bound[0] == message_id:
        return bound[1]
    return None


def dispatch_planned_replies(
    *,
    channel: OutboundChannelBoundary,
    state_store: SQLiteStateStore | None,
    message_id: str,
    planned_replies: list[dict[str, Any]],
    recovery_state: dict[str, Any],
) -> list[PlatformEvent]:
    """Dispatch planned outbound replies while checkpointing each succeeded send in SQLite.

    Any reply index already present in ``recovery_state["sent_replies"]`` is returned
    directly without re-sending on redelivery.
    """
    claim_token = active_message_claim_token(message_id)
    sent_replies: dict[str, Any] = dict(recovery_state.get("sent_replies") or {})
    events: list[PlatformEvent] = []

    for idx, spec in enumerate(planned_replies):
        idx_key = str(idx)
        if idx_key in sent_replies:
            events.append(PlatformEvent.model_validate(sent_replies[idx_key]))
            continue

        kind = str(spec.get("kind", ""))
        if kind == "booking_confirmation":
            booking = BookingRecord.model_validate(spec["booking"])
            ev = channel.send_booking_confirmation(booking)
        elif kind == "interactive":
            ev = channel.send_interactive(
                recipient=str(spec["recipient"]),
                body_text=str(spec["body_text"]),
                buttons=list(spec.get("buttons") or []),
                metadata=dict(spec.get("metadata") or {}),
            )
        elif kind == "interactive_list":
            ev = channel.send_interactive_list(
                recipient=str(spec["recipient"]),
                body_text=str(spec["body_text"]),
                button_text=str(spec["button_text"]),
                sections=list(spec.get("sections") or []),
                metadata=dict(spec.get("metadata") or {}),
            )
        elif kind == "text":
            ev = channel.send_text(
                recipient=str(spec["recipient"]),
                text=str(spec["text"]),
                metadata=dict(spec.get("metadata") or {}),
            )
        else:
            raise ValueError(f"Unsupported planned reply kind: {kind!r}")

        sent_replies[idx_key] = ev.model_dump(mode="json")
        recovery_state["sent_replies"] = sent_replies
        if state_store is not None:
            state_store.save_message_recovery_state(
                message_id,
                recovery_state,
                claim_token=claim_token,
            )
        events.append(ev)

    return events

_ROUTE_RE = re.compile(
    r"from\s+(?P<pickup>[^,]+?)\s+to\s+(?P<dropoff>[^,]+?)"
    r"(?:\s+(?:at|on)\s+(?P<pickup_time>[A-Za-z0-9:\-\s]+?))?"
    r"(?:\s+(?P<distance>\d+(?:\.\d+)?)\s*km)?\s*$",
    re.IGNORECASE,
)
_DISTANCE_RE = re.compile(r"(\d+(?:\.\d+)?)\s*km\b", re.IGNORECASE)
_GREETING_WORDS = frozenset({"hi", "hello", "hey", "menu", "start", "help", "namaste"})


class WebhookVerificationError(RuntimeError):
    """Raised when GET /webhook verification parameters fail validation."""

    def __init__(self, detail: str, *, status_code: int = 403) -> None:
        super().__init__(detail)
        self.detail = detail
        self.status_code = status_code


class WebhookSignatureError(RuntimeError):
    """Raised when X-Hub-Signature-256 validation fails while WA_APP_SECRET is configured."""

    def __init__(self, detail: str, *, status_code: int = 403) -> None:
        super().__init__(detail)
        self.detail = detail
        self.status_code = status_code


class WebhookDeliveryInProgressError(RuntimeError):
    """Raised when an overlapping webhook delivery targets an actively processing message."""

    def __init__(
        self,
        detail: str,
        *,
        in_progress_message_ids: list[str],
        result: WebhookProcessingResult | None = None,
        status_code: int = 409,
    ) -> None:
        super().__init__(detail)
        self.detail = detail
        self.in_progress_message_ids = list(in_progress_message_ids)
        self.result = result
        self.status_code = status_code


class InboundMessageHandler(Protocol):
    """Pluggable handler invoked for each unique inbound customer message."""

    def handle_message(
        self,
        message: InboundMessage,
        *,
        correlation_id: str | None = None,
    ) -> list[PlatformEvent]:
        ...


def _extract_vehicle_type(text: str) -> VehicleType | None:
    lowered = text.lower()
    if "suv" in lowered or "muv" in lowered:
        return VehicleType.SUV
    if "sedan" in lowered:
        return VehicleType.SEDAN
    if "mini" in lowered or "hatchback" in lowered:
        return VehicleType.MINI
    return None


def _hash_payload(data: dict[str, Any]) -> str:
    canonical = json.dumps(data, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:32]


class DefaultTekTranzitMessageHandler:
    """Deterministic offline Tek Tranzit handler using CSVDataStore and OutboundChannelBoundary.

    Handles greetings, fare queries, interactive vehicle selection, FAQ lookups,
    location messages, booking confirmations, and ride cancellations without
    requiring an external LLM. Future conversational agents can implement
    ``InboundMessageHandler`` and plug in transparently.
    """

    def __init__(
        self,
        *,
        data_store: CSVDataStore,
        state_store: SQLiteStateStore,
        channel: OutboundChannelBoundary,
        telemetry: TelemetryRecorder | None = None,
        chat_logger: ChatLogger | None = None,
    ) -> None:
        self._data_store = data_store
        self._state_store = state_store
        self._channel = channel
        self._telemetry = telemetry
        self._chat_logger = chat_logger

    def _session_id(self, message: InboundMessage) -> str:
        return f"{message.channel}:{message.sender_id}"

    def _plan_main_menu(
        self, message: InboundMessage, greeting_prefix: str = ""
    ) -> dict[str, Any]:
        intro = greeting_prefix or (
            f"Welcome to Tek Tranzit, {message.sender_name}! "
            "How can we help with your ride today?"
        )
        return {
            "kind": "interactive",
            "recipient": message.sender_id,
            "body_text": intro,
            "buttons": [
                {"id": "action_book", "title": "Book a Cab"},
                {"id": "action_fares", "title": "Check Fares"},
                {"id": "action_faq", "title": "FAQs"},
            ],
            "metadata": {
                "header_text": "Tek Tranzit Cabs",
                "footer_text": "Reply or tap an option below",
                "reply_to_message_id": message.message_id,
            },
        }

    def _plan_fares_overview(self, message: InboundMessage) -> dict[str, Any]:
        fares = self._data_store.list_fares()
        lines = ["Tek Tranzit Cab Fares (INR):"]
        buttons: list[dict[str, str]] = []
        for rule in fares[:3]:
            lines.append(
                f"- {rule.vehicle_type.value}: Base INR {rule.base_fare_inr:.0f} + "
                f"INR {rule.per_km_inr:.0f}/km (Min INR {rule.minimum_fare_inr:.0f}, "
                f"{rule.seating_capacity} seats)"
            )
            buttons.append(
                {
                    "id": f"vehicle_{rule.vehicle_type.value.lower()}",
                    "title": f"{rule.vehicle_type.value} Quote",
                }
            )
        return {
            "kind": "interactive",
            "recipient": message.sender_id,
            "body_text": "\n".join(lines),
            "buttons": buttons,
            "metadata": {
                "header_text": "Fare Card",
                "footer_text": "Tap a cab for an instant estimate",
                "reply_to_message_id": message.message_id,
            },
        }

    def _plan_vehicle_list(self, message: InboundMessage) -> dict[str, Any]:
        fares = self._data_store.list_fares()
        rows = [
            InteractiveListRow(
                id=f"vehicle_{rule.vehicle_type.value.lower()}",
                title=rule.vehicle_type.value,
                description=(
                    f"Base INR {rule.base_fare_inr:.0f}, INR {rule.per_km_inr:.0f}/km, "
                    f"{rule.seating_capacity} seats"
                )[:72],
            )
            for rule in fares
        ]
        section = InteractiveListSection(title="Cab Categories", rows=rows)
        return {
            "kind": "interactive_list",
            "recipient": message.sender_id,
            "body_text": (
                "Select a cab category to get started, or send:\n"
                "'Book Sedan from Indiranagar to Airport at 10:00'"
            ),
            "button_text": "Select Cab",
            "sections": [section.model_dump()],
            "metadata": {
                "header_text": "Book a Tek Tranzit Cab",
                "footer_text": "24/7 city & airport transfers",
                "reply_to_message_id": message.message_id,
            },
        }

    def _plan_faq_list(self, message: InboundMessage) -> dict[str, Any]:
        faqs = self._data_store.list_faqs()[:8]
        rows = [
            InteractiveListRow(
                id=f"faq:{entry.faq_id}",
                title=entry.question[:24].rstrip(),
                description=entry.category[:72],
            )
            for entry in faqs
        ]
        section = InteractiveListSection(title="Common Questions", rows=rows)
        return {
            "kind": "interactive_list",
            "recipient": message.sender_id,
            "body_text": "Choose a topic below or type your question directly.",
            "button_text": "Browse FAQs",
            "sections": [section.model_dump()],
            "metadata": {
                "header_text": "Tek Tranzit FAQs",
                "footer_text": "Instant answers",
                "reply_to_message_id": message.message_id,
            },
        }

    def _plan_vehicle_selection(
        self,
        message: InboundMessage,
        vehicle_type: VehicleType,
        session_id: str,
    ) -> dict[str, Any]:
        state = self._state_store.upsert_session(
            session_id=session_id,
            channel=message.channel,
            customer_id=message.sender_id,
            state={"vehicle_type": vehicle_type.value},
        )
        distance_km = float(state.get("distance_km") or 12.0)
        quote = self._data_store.quote_fare(vehicle_type, distance_km=distance_km)

        if state.get("pickup_location") and state.get("dropoff_location"):
            body = (
                f"{vehicle_type.value} Quote for {state['pickup_location']} -> "
                f"{state['dropoff_location']} ({distance_km:.1f} km):\n"
                f"Estimated Fare: INR {quote.estimated_fare_inr:.2f}\n"
                f"Pickup Time: {state.get('pickup_time', 'ASAP')}"
            )
            buttons = [
                {"id": "confirm_booking", "title": "Confirm Booking"},
                {"id": "action_fares", "title": "Change Cab"},
                {"id": "action_menu", "title": "Main Menu"},
            ]
        else:
            body = (
                f"{vehicle_type.value} selected! Sample {distance_km:.0f} km estimate: "
                f"INR {quote.estimated_fare_inr:.2f} (Base INR {quote.base_fare_inr:.0f} + "
                f"INR {quote.distance_charge_inr:.0f} distance).\n"
                "Reply with your route like: 'Book Sedan from Indiranagar to Airport at 10:00'"
            )
            buttons = [
                {"id": "action_fares", "title": "All Fares"},
                {"id": "action_faq", "title": "FAQs"},
                {"id": "action_menu", "title": "Main Menu"},
            ]

        return {
            "kind": "interactive",
            "recipient": message.sender_id,
            "body_text": body,
            "buttons": buttons,
            "metadata": {
                "header_text": f"{vehicle_type.value} Estimate",
                "reply_to_message_id": message.message_id,
            },
        }

    def _plan_confirm_booking_from_session(
        self,
        message: InboundMessage,
        session_id: str,
        *,
        override_vehicle: VehicleType | None = None,
        correlation_id: str | None = None,
    ) -> list[dict[str, Any]]:
        idem_key = f"{message.channel}-msg-{message.message_id}"
        existing_booking = self._data_store.get_booking_by_idempotency_key(idem_key)
        if existing_booking is not None:
            return [
                {
                    "kind": "booking_confirmation",
                    "booking": existing_booking.model_dump(mode="json"),
                }
            ]

        state = self._state_store.get_session_state(session_id) or {}
        pickup = str(state.get("pickup_location") or "").strip()
        dropoff = str(state.get("dropoff_location") or "").strip()
        if not pickup or not dropoff:
            return [
                {
                    "kind": "text",
                    "recipient": message.sender_id,
                    "text": (
                        "Please share your pickup and dropoff first, for example:\n"
                        "'Book Sedan from Indiranagar to Airport at 10:00'"
                    ),
                    "metadata": {"reply_to_message_id": message.message_id},
                }
            ]

        vehicle = override_vehicle or VehicleType.normalize(state.get("vehicle_type") or "Sedan")
        pickup_time = str(state.get("pickup_time") or "ASAP").strip()
        distance_km = float(state.get("distance_km") or 12.0)

        try:
            result = self._data_store.create_booking(
                BookingRequest(
                    customer_phone=message.sender_id,
                    customer_name=message.sender_name,
                    pickup_location=pickup,
                    dropoff_location=dropoff,
                    pickup_time=pickup_time,
                    vehicle_type=vehicle,
                    distance_km=distance_km,
                    channel=message.channel,
                    idempotency_key=idem_key,
                ),
                correlation_id=correlation_id,
            )
        except NoAvailableDriverError:
            return [
                {
                    "kind": "interactive",
                    "recipient": message.sender_id,
                    "body_text": (
                        f"Sorry, no {vehicle.value} driver is currently available. "
                        "Would you like to check another cab category?"
                    ),
                    "buttons": [
                        {"id": "action_fares", "title": "Other Cabs"},
                        {"id": "action_menu", "title": "Main Menu"},
                    ],
                    "metadata": {"reply_to_message_id": message.message_id},
                }
            ]

        self._state_store.upsert_session(
            session_id=session_id,
            channel=message.channel,
            customer_id=message.sender_id,
            state={
                "last_booking_id": result.booking.booking_id,
                "pending_confirmation": False,
            },
        )
        return [
            {
                "kind": "booking_confirmation",
                "booking": result.booking.model_dump(mode="json"),
            }
        ]

    def _plan_replies(
        self,
        message: InboundMessage,
        session_id: str,
        *,
        correlation_id: str | None = None,
    ) -> list[dict[str, Any]]:
        planned: list[dict[str, Any]] = []
        inter_id = (message.interactive_id or "").strip()
        lowered_text = message.text.strip().lower()

        if message.message_type not in {"text", "interactive", "button", "location"}:
            planned.append(
                {
                    "kind": "text",
                    "recipient": message.sender_id,
                    "text": (
                        "Thanks for messaging Tek Tranzit! We currently support text messages, "
                        "interactive buttons, and location pins. Send 'menu' to view options."
                    ),
                    "metadata": {"reply_to_message_id": message.message_id},
                }
            )
        elif message.message_type == "location" and message.location is not None:
            loc_label = (
                message.location.name
                or message.location.address
                or f"{message.location.latitude:.5f}, {message.location.longitude:.5f}"
            )
            self._state_store.upsert_session(
                session_id=session_id,
                channel=message.channel,
                customer_id=message.sender_id,
                state={
                    "pickup_location": loc_label,
                    "pickup_lat": message.location.latitude,
                    "pickup_lon": message.location.longitude,
                },
            )
            planned.append(
                {
                    "kind": "interactive",
                    "recipient": message.sender_id,
                    "body_text": (
                        f"Saved pickup location: {loc_label}.\n"
                        "Tell us your dropoff location or choose a cab below."
                    ),
                    "buttons": [
                        {"id": "action_book", "title": "Select Cab"},
                        {"id": "action_fares", "title": "Check Fares"},
                        {"id": "action_menu", "title": "Main Menu"},
                    ],
                    "metadata": {"reply_to_message_id": message.message_id},
                }
            )
        elif inter_id == "action_menu":
            planned.append(self._plan_main_menu(message))
        elif inter_id == "action_fares":
            planned.append(self._plan_fares_overview(message))
        elif inter_id == "action_book":
            planned.append(self._plan_vehicle_list(message))
        elif inter_id == "action_faq":
            planned.append(self._plan_faq_list(message))
        elif inter_id.startswith("vehicle_"):
            vehicle_token = inter_id.removeprefix("vehicle_")
            planned.append(
                self._plan_vehicle_selection(
                    message, VehicleType.normalize(vehicle_token), session_id
                )
            )
        elif inter_id.startswith("faq:"):
            faq_id = inter_id.removeprefix("faq:")
            faqs = {f.faq_id: f for f in self._data_store.list_faqs()}
            entry = faqs.get(faq_id)
            reply_text = (
                f"{entry.question}\n\n{entry.answer}"
                if entry is not None
                else "Sorry, that FAQ topic was not found. Send 'menu' for options."
            )
            planned.append(
                {
                    "kind": "text",
                    "recipient": message.sender_id,
                    "text": reply_text,
                    "metadata": {"reply_to_message_id": message.message_id},
                }
            )
        elif inter_id == "confirm_booking" or inter_id.startswith("confirm_booking:"):
            override_vehicle: VehicleType | None = None
            if ":" in inter_id:
                override_vehicle = VehicleType.normalize(inter_id.split(":", 1)[1])
            planned.extend(
                self._plan_confirm_booking_from_session(
                    message,
                    session_id,
                    override_vehicle=override_vehicle,
                    correlation_id=correlation_id,
                )
            )
        elif inter_id.startswith("booking_status:"):
            booking_id = inter_id.removeprefix("booking_status:")
            booking = self._data_store.get_booking(booking_id)
            if booking is None:
                text = f"Booking {booking_id} was not found."
            else:
                text = (
                    f"Booking {booking.booking_id} ({booking.status.value})\n"
                    f"Route: {booking.pickup_location} -> {booking.dropoff_location}\n"
                    f"Pickup: {booking.pickup_time}\n"
                    f"Driver: {booking.driver_name} ({booking.vehicle_number})"
                )
            planned.append(
                {
                    "kind": "text",
                    "recipient": message.sender_id,
                    "text": text,
                    "metadata": {"reply_to_message_id": message.message_id},
                }
            )
        elif inter_id.startswith("booking_cancel:"):
            booking_id = inter_id.removeprefix("booking_cancel:")
            try:
                cancelled = self._data_store.cancel_booking(
                    booking_id,
                    reason="Cancelled via WhatsApp",
                    correlation_id=correlation_id,
                )
                text = (
                    f"Booking {cancelled.booking_id} has been cancelled. "
                    "Your assigned driver has been released."
                )
            except BookingNotFoundError:
                text = f"Booking {booking_id} could not be found."
            planned.append(
                {
                    "kind": "text",
                    "recipient": message.sender_id,
                    "text": text,
                    "metadata": {"reply_to_message_id": message.message_id},
                }
            )
        else:
            # Free-text handling
            route_match = _ROUTE_RE.search(message.text)
            if route_match:
                pickup = route_match.group("pickup").strip()
                dropoff = route_match.group("dropoff").strip()
                pickup_time = (route_match.group("pickup_time") or "ASAP").strip()
                dist_str = route_match.group("distance")
                distance_km = float(dist_str) if dist_str else 15.0
                vehicle = _extract_vehicle_type(message.text) or VehicleType.SEDAN
                quote = self._data_store.quote_fare(vehicle, distance_km=distance_km)
                self._state_store.upsert_session(
                    session_id=session_id,
                    channel=message.channel,
                    customer_id=message.sender_id,
                    state={
                        "pickup_location": pickup,
                        "dropoff_location": dropoff,
                        "pickup_time": pickup_time,
                        "vehicle_type": vehicle.value,
                        "distance_km": distance_km,
                        "pending_confirmation": True,
                    },
                )
                body = (
                    f"Route Quote ({vehicle.value}):\n"
                    f"From: {pickup}\n"
                    f"To: {dropoff}\n"
                    f"Time: {pickup_time}\n"
                    f"Est. Distance: {distance_km:.1f} km\n"
                    f"Estimated Fare: INR {quote.estimated_fare_inr:.2f}"
                )
                planned.append(
                    {
                        "kind": "interactive",
                        "recipient": message.sender_id,
                        "body_text": body,
                        "buttons": [
                            {"id": "confirm_booking", "title": "Confirm Booking"},
                            {"id": "action_fares", "title": "Change Cab"},
                            {"id": "action_menu", "title": "Cancel"},
                        ],
                        "metadata": {
                            "header_text": "Confirm Your Ride",
                            "footer_text": "Tap Confirm Booking to dispatch a driver",
                            "reply_to_message_id": message.message_id,
                        },
                    }
                )
            elif lowered_text in {"confirm", "confirm booking", "yes"}:
                planned.extend(
                    self._plan_confirm_booking_from_session(
                        message, session_id, correlation_id=correlation_id
                    )
                )
            elif any(word in lowered_text for word in ("fare", "price", "rate", "cost", "tariff")):
                vehicle = _extract_vehicle_type(lowered_text)
                dist_match = _DISTANCE_RE.search(lowered_text)
                if vehicle is not None and dist_match is not None:
                    distance_km = float(dist_match.group(1))
                    self._state_store.upsert_session(
                        session_id=session_id,
                        channel=message.channel,
                        customer_id=message.sender_id,
                        state={"distance_km": distance_km},
                    )
                    planned.append(self._plan_vehicle_selection(message, vehicle, session_id))
                elif vehicle is not None:
                    planned.append(self._plan_vehicle_selection(message, vehicle, session_id))
                else:
                    planned.append(self._plan_fares_overview(message))
            elif "book" in lowered_text:
                planned.append(self._plan_vehicle_list(message))
            elif lowered_text in _GREETING_WORDS or any(
                lowered_text.startswith(f"{w} ") for w in _GREETING_WORDS
            ):
                planned.append(self._plan_main_menu(message))
            else:
                faq_hits = self._data_store.search_faq(message.text, limit=1)
                if faq_hits:
                    top = faq_hits[0]
                    planned.append(
                        {
                            "kind": "text",
                            "recipient": message.sender_id,
                            "text": f"{top.question}\n\n{top.answer}",
                            "metadata": {"reply_to_message_id": message.message_id},
                        }
                    )
                else:
                    planned.append(self._plan_main_menu(message))

        return planned

    def handle_message(
        self,
        message: InboundMessage,
        *,
        correlation_id: str | None = None,
    ) -> list[PlatformEvent]:
        session_id = self._session_id(message)
        user_content = message.text or f"[{message.message_type}]"
        claim_token = active_message_claim_token(message.message_id)
        recovery_state = self._state_store.get_message_recovery_state(message.message_id)

        if not recovery_state.get("user_turn_logged"):
            self._state_store.append_turn(
                session_id=session_id,
                channel=message.channel,
                customer_id=message.sender_id,
                role="user",
                content=user_content,
                metadata={
                    "message_id": message.message_id,
                    "message_type": message.message_type,
                    "interactive_id": message.interactive_id,
                },
            )
            if self._chat_logger is not None:
                self._chat_logger.log_message(
                    session_id=session_id,
                    channel=message.channel,
                    direction="inbound",
                    role="user",
                    sender_id=message.sender_id,
                    content=user_content,
                    message_type=message.message_type,
                    correlation_id=correlation_id,
                    metadata={
                        "message_id": message.message_id,
                        "interactive_id": message.interactive_id,
                    },
                )
            recovery_state["user_turn_logged"] = True
            self._state_store.save_message_recovery_state(
                message.message_id,
                recovery_state,
                claim_token=claim_token,
            )

        planned_replies = recovery_state.get("planned_replies")
        if not isinstance(planned_replies, list):
            planned_replies = self._plan_replies(
                message,
                session_id,
                correlation_id=correlation_id,
            )
            recovery_state["planned_replies"] = planned_replies
            recovery_state.setdefault("sent_replies", {})
            self._state_store.save_message_recovery_state(
                message.message_id,
                recovery_state,
                claim_token=claim_token,
            )

        events = dispatch_planned_replies(
            channel=self._channel,
            state_store=self._state_store,
            message_id=message.message_id,
            planned_replies=planned_replies,
            recovery_state=recovery_state,
        )

        if not recovery_state.get("assistant_turns_logged"):
            for ev in events:
                assistant_summary = str(
                    ev.payload.get("text")
                    or ev.payload.get("body_text")
                    or ev.event_type
                )
                self._state_store.append_turn(
                    session_id=session_id,
                    channel=message.channel,
                    customer_id=message.sender_id,
                    role="assistant",
                    content=assistant_summary,
                    metadata={"event_id": ev.event_id, "event_type": ev.event_type},
                )
                if self._chat_logger is not None:
                    self._chat_logger.log_message(
                        session_id=session_id,
                        channel=message.channel,
                        direction="outbound",
                        role="assistant",
                        sender_id=message.sender_id,
                        content=assistant_summary,
                        message_type=ev.event_type,
                        correlation_id=correlation_id,
                        metadata={"event_id": ev.event_id},
                    )
            recovery_state["assistant_turns_logged"] = True
            self._state_store.save_message_recovery_state(
                message.message_id,
                recovery_state,
                claim_token=claim_token,
            )

        return events


class WebhookProcessor:
    """Coordinates Meta webhook verification, signature checks, deduplication, and reply dispatch."""

    def __init__(
        self,
        *,
        settings: Settings,
        state_store: SQLiteStateStore,
        handler: InboundMessageHandler,
        telemetry: TelemetryRecorder | None = None,
    ) -> None:
        self._settings = settings
        self._state_store = state_store
        self._handler = handler
        self._telemetry = telemetry

    def verify_subscription(
        self,
        *,
        mode: str | None,
        verify_token: str | None,
        challenge: str | None,
        correlation_id: str | None = None,
    ) -> str:
        """Validate Meta GET /webhook challenge query parameters."""
        expected_token = self._settings.wa_verify_token.get_secret_value().strip()
        if not expected_token:
            self._emit_verify_telemetry("rejected", "verify_token_not_configured", correlation_id)
            raise WebhookVerificationError(
                "Webhook verify token is not configured on the server.",
                status_code=403,
            )

        if mode != "subscribe":
            self._emit_verify_telemetry("rejected", "invalid_hub_mode", correlation_id)
            raise WebhookVerificationError("Invalid hub.mode; expected 'subscribe'.", status_code=403)

        if not verify_token or not hmac.compare_digest(verify_token, expected_token):
            self._emit_verify_telemetry("rejected", "verify_token_mismatch", correlation_id)
            raise WebhookVerificationError("Webhook verify token mismatch.", status_code=403)

        if not challenge:
            self._emit_verify_telemetry("rejected", "missing_hub_challenge", correlation_id)
            raise WebhookVerificationError("Missing hub.challenge parameter.", status_code=400)

        self._emit_verify_telemetry("ok", "verified", correlation_id)
        return challenge

    def _emit_verify_telemetry(
        self,
        status: str,
        reason: str,
        correlation_id: str | None,
    ) -> None:
        if self._telemetry is None:
            return
        self._telemetry.emit(
            "webhook.verify",
            component="channels.webhook",
            status=status,
            level="INFO" if status == "ok" else "WARNING",
            correlation_id=correlation_id,
            attributes={"reason": reason},
        )

    def validate_signature(
        self,
        raw_body: bytes,
        signature_header: str | None,
        *,
        correlation_id: str | None = None,
    ) -> bool:
        """Validate ``X-Hub-Signature-256`` when ``WA_APP_SECRET`` is configured.

        Returns ``True`` if validated, ``False`` if ``WA_APP_SECRET`` is unconfigured
        (skipped). Raises ``WebhookSignatureError`` if configured and validation fails.
        """
        app_secret = self._settings.wa_app_secret.get_secret_value().strip()
        if not app_secret:
            return False

        if not verify_meta_signature(raw_body, signature_header, app_secret):
            if self._telemetry is not None:
                self._telemetry.emit(
                    "webhook.signature.invalid",
                    component="channels.webhook",
                    status="error",
                    level="WARNING",
                    correlation_id=correlation_id,
                    attributes={
                        "signature_present": bool(signature_header),
                    },
                )
            raise WebhookSignatureError(
                "Invalid or missing X-Hub-Signature-256 header.",
                status_code=403,
            )
        return True

    def process_payload(
        self,
        payload: dict[str, Any],
        *,
        channel: str = "whatsapp",
        signature_validated: bool = False,
        correlation_id: str | None = None,
    ) -> WebhookProcessingResult:
        """Parse, deduplicate, record status events, and dispatch replies for a webhook batch."""
        batch = parse_meta_webhook_payload(payload, channel=channel)
        if not batch.supported_object:
            if self._telemetry is not None:
                self._telemetry.emit(
                    "webhook.ignored",
                    component="channels.webhook",
                    status="ok",
                    correlation_id=correlation_id,
                    attributes={"object_type": batch.object_type},
                )
            return WebhookProcessingResult(
                status="ignored",
                channel=channel,
                signature_validated=signature_validated,
                reason=f"unsupported_object:{batch.object_type}",
            )

        for status_event in batch.statuses:
            if self._telemetry is not None:
                self._telemetry.emit(
                    "webhook.status",
                    component="channels.webhook",
                    status="error" if status_event.status == "failed" else "ok",
                    level="WARNING" if status_event.status == "failed" else "INFO",
                    correlation_id=correlation_id,
                    attributes={
                        "message_id": status_event.message_id,
                        "delivery_status": status_event.status,
                        "recipient_phone": status_event.recipient_id,
                        "error_count": len(status_event.errors),
                    },
                )

        processed_ids: list[str] = []
        duplicate_ids: list[str] = []
        in_progress_ids: list[str] = []
        reply_event_ids: list[str] = []

        for msg in batch.messages:
            payload_hash = _hash_payload(msg.raw_payload)
            claim = self._state_store.claim_message_processing(
                message_id=msg.message_id,
                channel=msg.channel,
                sender_id=msg.sender_id,
                payload_hash=payload_hash,
            )
            if claim.outcome == "completed":
                duplicate_ids.append(msg.message_id)
                if self._telemetry is not None:
                    self._telemetry.emit(
                        "webhook.message.duplicate",
                        component="channels.webhook",
                        status="ok",
                        correlation_id=correlation_id,
                        attributes={
                            "message_id": msg.message_id,
                            "sender_phone": msg.sender_id,
                            "channel": msg.channel,
                        },
                    )
                continue

            if claim.outcome == "in_progress":
                in_progress_ids.append(msg.message_id)
                if self._telemetry is not None:
                    self._telemetry.emit(
                        "webhook.message.in_progress",
                        component="channels.webhook",
                        status="ok",
                        level="WARNING",
                        correlation_id=correlation_id,
                        attributes={
                            "message_id": msg.message_id,
                            "sender_phone": msg.sender_id,
                            "channel": msg.channel,
                            "attempt_count": claim.attempt_count,
                        },
                    )
                continue

            assert claim.claim_token is not None
            ctx_token = _ACTIVE_MESSAGE_CLAIM.set((msg.message_id, claim.claim_token))
            try:
                reply_events = self._handler.handle_message(msg, correlation_id=correlation_id)
            except Exception as exc:
                self._state_store.fail_message_processing(
                    msg.message_id,
                    claim_token=claim.claim_token,
                    error=f"{type(exc).__name__}: {exc}",
                )
                if self._telemetry is not None:
                    self._telemetry.emit(
                        "webhook.message.failed",
                        component="channels.webhook",
                        status="error",
                        level="ERROR",
                        correlation_id=correlation_id,
                        attributes={
                            "message_id": msg.message_id,
                            "message_type": msg.message_type,
                            "sender_phone": msg.sender_id,
                            "channel": msg.channel,
                            "attempt_count": claim.attempt_count,
                            "error_type": type(exc).__name__,
                        },
                    )
                raise
            finally:
                _ACTIVE_MESSAGE_CLAIM.reset(ctx_token)

            event_ids = [ev.event_id for ev in reply_events]
            self._state_store.complete_message_processing(
                msg.message_id,
                claim_token=claim.claim_token,
                reply_event_ids=event_ids,
            )
            processed_ids.append(msg.message_id)
            reply_event_ids.extend(event_ids)
            if self._telemetry is not None:
                self._telemetry.emit(
                    "webhook.message.processed",
                    component="channels.webhook",
                    status="ok",
                    correlation_id=correlation_id,
                    attributes={
                        "message_id": msg.message_id,
                        "message_type": msg.message_type,
                        "sender_phone": msg.sender_id,
                        "channel": msg.channel,
                        "replies_sent": len(reply_events),
                        "recovered": claim.outcome == "reclaimed",
                        "attempt_count": claim.attempt_count,
                    },
                )

        reason = ""
        if not batch.messages and batch.statuses:
            reason = "status_only"
        elif batch.messages and not processed_ids and in_progress_ids:
            reason = "in_progress"
        elif batch.messages and not processed_ids and duplicate_ids:
            reason = "duplicate_only"

        result = WebhookProcessingResult(
            status="in_progress" if in_progress_ids else "ok",
            channel=channel,
            signature_validated=signature_validated,
            received_messages=len(batch.messages),
            processed_messages=len(processed_ids),
            duplicate_messages=len(duplicate_ids),
            in_progress_messages=len(in_progress_ids),
            status_events=len(batch.statuses),
            replies_sent=len(reply_event_ids),
            ignored_changes=batch.ignored_changes,
            reason=reason,
            message_ids=processed_ids,
            duplicate_message_ids=duplicate_ids,
            in_progress_message_ids=in_progress_ids,
            reply_event_ids=reply_event_ids,
        )

        if in_progress_ids:
            raise WebhookDeliveryInProgressError(
                (
                    "Webhook message delivery is already in progress on another worker: "
                    f"{', '.join(in_progress_ids)}"
                ),
                in_progress_message_ids=in_progress_ids,
                result=result,
            )

        return result
