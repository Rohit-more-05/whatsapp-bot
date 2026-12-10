"""Tek Tranzit Gemini tool declarations and data-layer tool execution."""

from __future__ import annotations

import hashlib
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

from pydantic import ValidationError

from app.boundaries.platform import PlatformBoundaries
from app.data.csv_store import (
    BookingNotFoundError,
    CSVDataStore,
    FareRuleNotFoundError,
    NoAvailableDriverError,
)
from app.engine.models import ToolCallRequest, ToolExecutionResult, TripDraft
from app.models import BookingRecord, BookingRequest, FareQuote, VehicleType
from app.state.sqlite_store import SQLiteStateStore
from app.telemetry import TelemetryRecorder, mask_phone

TOOL_SPECS: list[dict[str, Any]] = [
    {
        "name": "search_faq",
        "description": (
            "Search Tek Tranzit FAQ entries for cancellation policy, payment methods, "
            "airport pickups, waiting charges, outstation trips, safety, cab types, or support."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Search query or customer question keywords.",
                },
                "limit": {
                    "type": "integer",
                    "description": "Maximum number of FAQ entries to return (1-10).",
                },
            },
            "required": ["query"],
        },
    },
    {
        "name": "list_fare_cards",
        "description": (
            "Return the complete fare card for Mini, Sedan, and SUV cabs including base fare, "
            "per-km rate, per-min rate, minimum fare, night surcharge, and capacity."
        ),
        "parameters": {
            "type": "object",
            "properties": {},
        },
    },
    {
        "name": "quote_fares",
        "description": (
            "Quote INR fares for a given trip distance. Omit vehicle_type or pass 'all' "
            "to quote Mini, Sedan, and SUV together, or specify a single vehicle_type."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "distance_km": {
                    "type": "number",
                    "description": "Trip distance in kilometers (must be > 0).",
                },
                "vehicle_type": {
                    "type": "string",
                    "description": "Optional cab category: 'Mini', 'Sedan', 'SUV', or 'all'.",
                },
                "duration_min": {
                    "type": "number",
                    "description": "Optional estimated trip duration in minutes (>= 0).",
                },
                "is_night": {
                    "type": "boolean",
                    "description": "Whether night surcharge (11 PM - 5 AM) applies.",
                },
            },
            "required": ["distance_km"],
        },
    },
    {
        "name": "check_driver_availability",
        "description": (
            "Check available Tek Tranzit drivers filtered by cab category (Mini, Sedan, SUV) "
            "and/or pickup zone. Returns counts and available alternatives when full."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "vehicle_type": {
                    "type": "string",
                    "description": "Optional cab category: 'Mini', 'Sedan', or 'SUV'.",
                },
                "zone": {
                    "type": "string",
                    "description": "Optional pickup zone or locality (e.g. Airport, Central).",
                },
            },
        },
    },
    {
        "name": "update_trip_details",
        "description": (
            "Update collected trip details in conversation memory and report which required "
            "fields are still missing before booking confirmation."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "pickup_location": {"type": "string"},
                "dropoff_location": {"type": "string"},
                "pickup_time": {"type": "string"},
                "vehicle_type": {"type": "string"},
                "distance_km": {"type": "number"},
                "duration_min": {"type": "number"},
                "is_night": {"type": "boolean"},
                "zone": {"type": "string"},
                "notes": {"type": "string"},
            },
        },
    },
    {
        "name": "confirm_and_create_booking",
        "description": (
            "Confirm and persist a cab booking once. Pass customer_confirmed=true ONLY after "
            "all required fields are present and the customer explicitly confirmed."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "customer_confirmed": {
                    "type": "boolean",
                    "description": "True only after explicit customer confirmation.",
                },
                "pickup_location": {"type": "string"},
                "dropoff_location": {"type": "string"},
                "pickup_time": {"type": "string"},
                "vehicle_type": {"type": "string"},
                "distance_km": {"type": "number"},
                "duration_min": {"type": "number"},
                "is_night": {"type": "boolean"},
                "zone": {"type": "string"},
                "notes": {"type": "string"},
            },
            "required": ["customer_confirmed"],
        },
    },
    {
        "name": "get_booking_status",
        "description": (
            "Retrieve booking details for the current customer by booking_id, or their latest booking."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "booking_id": {"type": "string"},
            },
        },
    },
    {
        "name": "cancel_booking",
        "description": (
            "Cancel an existing booking belonging to the current customer and release its driver."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "booking_id": {"type": "string"},
                "reason": {"type": "string"},
            },
        },
    },
]


def mask_session_id(session_id: str) -> str:
    """Mask phone/customer identifiers embedded inside a session_id."""
    if ":" not in session_id:
        return mask_phone(session_id)
    channel, customer_part = session_id.split(":", 1)
    return f"{channel}:{mask_phone(customer_part)}"


def _to_float(value: Any, *, field_name: str, positive: bool = False) -> float:
    if isinstance(value, bool):
        raise TypeError(f"{field_name} must be a numeric value.")
    try:
        parsed = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field_name} must be a valid number, got {value!r}.") from exc
    if positive and parsed <= 0:
        raise ValueError(f"{field_name} must be greater than 0.")
    if not positive and parsed < 0:
        raise ValueError(f"{field_name} cannot be negative.")
    return parsed


def _to_bool(value: Any, *, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in {"true", "1", "yes", "y"}:
            return True
        if lowered in {"false", "0", "no", "n"}:
            return False
    raise ValueError(f"Expected boolean value, got {value!r}.")


def _digits_only(phone: str) -> str:
    return "".join(ch for ch in str(phone) if ch.isdigit())


def _same_customer(phone_a: str, phone_b: str) -> bool:
    da = _digits_only(phone_a)
    db = _digits_only(phone_b)
    if da and db:
        return da == db
    return phone_a.strip() == phone_b.strip()


def load_trip_draft(session_state: dict[str, Any] | None) -> TripDraft:
    """Hydrate ``TripDraft`` from persisted SQLite session state."""
    state = session_state or {}
    raw_draft = state.get("trip_draft")
    if isinstance(raw_draft, dict):
        try:
            return TripDraft.model_validate(raw_draft)
        except (ValidationError, ValueError, TypeError):
            pass

    seed: dict[str, Any] = {}
    for key in (
        "pickup_location",
        "dropoff_location",
        "pickup_time",
        "vehicle_type",
        "distance_km",
        "duration_min",
        "is_night",
        "zone",
        "notes",
    ):
        val = state.get(key)
        if val is not None and val != "":
            seed[key] = val
    if state.get("last_booking_id"):
        seed["confirmed_booking_id"] = str(state["last_booking_id"])
    try:
        return TripDraft.model_validate(seed)
    except (ValidationError, ValueError, TypeError):
        return TripDraft()


def save_trip_draft(
    state_store: SQLiteStateStore,
    *,
    session_id: str,
    channel: str,
    customer_id: str,
    draft: TripDraft,
) -> None:
    """Persist ``TripDraft`` and mirrored flat keys into SQLite session state."""
    update: dict[str, Any] = {
        "trip_draft": draft.model_dump(mode="json"),
        "pickup_location": draft.pickup_location or "",
        "dropoff_location": draft.dropoff_location or "",
        "pickup_time": draft.pickup_time or "",
        "vehicle_type": draft.vehicle_type.value if draft.vehicle_type else "",
        "distance_km": draft.distance_km,
        "pending_confirmation": draft.is_complete() and draft.confirmed_booking_id is None,
    }
    if draft.confirmed_booking_id:
        update["last_booking_id"] = draft.confirmed_booking_id
    state_store.upsert_session(
        session_id=session_id,
        channel=channel,
        customer_id=customer_id,
        state=update,
    )


@dataclass
class TekTranzitToolContext:
    """Per-turn execution context shared across tool invocations."""

    session_id: str
    channel: str
    customer_id: str
    customer_name: str
    message_id: str | None = None
    identity_verified: bool = True
    correlation_id: str | None = None
    booking: BookingRecord | None = None
    booking_created: bool = False
    booking_deduplicated: bool = False
    booking_cancelled: bool = False
    confirmation_blocked: bool = False
    trip_draft_updated: bool = False
    availability_checked: bool = False
    availability_alternatives: list[str] = field(default_factory=list)
    quotes: list[FareQuote] = field(default_factory=list)
    faq_answered: bool = False


class TekTranzitToolbox:
    """Registry and executor wiring Gemini tool calls to CSVDataStore and PlatformBoundaries."""

    def __init__(
        self,
        *,
        data_store: CSVDataStore,
        state_store: SQLiteStateStore,
        boundaries: PlatformBoundaries | None = None,
        telemetry: TelemetryRecorder | None = None,
    ) -> None:
        self._data_store = data_store
        self._state_store = state_store
        self._boundaries = boundaries
        self._telemetry = telemetry

    def tool_specs(self) -> list[dict[str, Any]]:
        """Return JSON-schema tool declarations exposed to Gemini."""
        return [dict(spec) for spec in TOOL_SPECS]

    def _emit_website_event(self, event_type: str, payload: dict[str, Any]) -> None:
        if self._boundaries is not None:
            self._boundaries.website.emit_event(event_type, payload)

    def _emit_tool_telemetry(
        self,
        result: ToolExecutionResult,
        ctx: TekTranzitToolContext,
        *,
        round_index: int,
    ) -> None:
        if self._telemetry is None:
            return
        self._telemetry.emit(
            "engine.tool.execute",
            component="engine.tools",
            status="ok" if result.ok else "error",
            level="INFO" if result.ok else "WARNING",
            correlation_id=ctx.correlation_id,
            duration_ms=result.duration_ms,
            attributes={
                "tool_name": result.name,
                "round_index": round_index,
                "ok": result.ok,
                "error": result.error or "",
                "channel": ctx.channel,
                "session_id": mask_session_id(ctx.session_id),
                "customer_id": ctx.customer_id,
            },
        )

    def execute(
        self,
        call: ToolCallRequest,
        ctx: TekTranzitToolContext,
        *,
        round_index: int = 0,
    ) -> ToolExecutionResult:
        """Execute a Gemini tool call safely and emit structured telemetry."""
        start = time.perf_counter()
        handlers = {
            "search_faq": self._search_faq,
            "list_fare_cards": self._list_fare_cards,
            "quote_fares": self._quote_fares,
            "check_driver_availability": self._check_driver_availability,
            "update_trip_details": self._update_trip_details,
            "confirm_and_create_booking": self._confirm_and_create_booking,
            "get_booking_status": self._get_booking_status,
            "cancel_booking": self._cancel_booking,
        }

        handler = handlers.get(call.name)
        if handler is None:
            elapsed_ms = round((time.perf_counter() - start) * 1000.0, 3)
            result = ToolExecutionResult(
                call_id=call.call_id,
                name=call.name,
                arguments=call.arguments,
                ok=False,
                error="unknown_tool",
                result={
                    "ok": False,
                    "error": "unknown_tool",
                    "message": (
                        f"Unknown tool {call.name!r}. Valid tools: {', '.join(sorted(handlers))}."
                    ),
                },
                duration_ms=elapsed_ms,
            )
            self._emit_tool_telemetry(result, ctx, round_index=round_index)
            return result

        try:
            payload = handler(call.arguments, ctx)
            elapsed_ms = round((time.perf_counter() - start) * 1000.0, 3)
            ok_flag = bool(payload.get("ok", True))
            err_code = str(payload["error"]) if not ok_flag and payload.get("error") else None
            result = ToolExecutionResult(
                call_id=call.call_id,
                name=call.name,
                arguments=call.arguments,
                ok=ok_flag,
                error=err_code,
                result=payload,
                duration_ms=elapsed_ms,
            )
        except (ValueError, TypeError) as exc:
            elapsed_ms = round((time.perf_counter() - start) * 1000.0, 3)
            result = ToolExecutionResult(
                call_id=call.call_id,
                name=call.name,
                arguments=call.arguments,
                ok=False,
                error="validation_error",
                result={
                    "ok": False,
                    "error": "validation_error",
                    "message": str(exc),
                },
                duration_ms=elapsed_ms,
            )
        except Exception as exc:  # noqa: BLE001 - isolate unexpected tool errors as structured tool output
            elapsed_ms = round((time.perf_counter() - start) * 1000.0, 3)
            result = ToolExecutionResult(
                call_id=call.call_id,
                name=call.name,
                arguments=call.arguments,
                ok=False,
                error="tool_execution_error",
                result={
                    "ok": False,
                    "error": "tool_execution_error",
                    "message": str(exc),
                },
                duration_ms=elapsed_ms,
            )

        self._emit_tool_telemetry(result, ctx, round_index=round_index)
        return result

    # --- Tool Implementations ---

    def _search_faq(self, args: dict[str, Any], ctx: TekTranzitToolContext) -> dict[str, Any]:
        query = str(args.get("query", "")).strip()
        if not query:
            raise ValueError("query must be a non-empty string.")
        raw_limit = args.get("limit", 3)
        try:
            limit = max(1, min(10, int(raw_limit)))
        except (TypeError, ValueError) as exc:
            raise ValueError(f"limit must be an integer, got {raw_limit!r}.") from exc

        hits = self._data_store.search_faq(query, limit=limit)
        ctx.faq_answered = True
        self._emit_website_event(
            "conversation.faq_answered",
            {
                "channel": ctx.channel,
                "faq_ids": [entry.faq_id for entry in hits],
                "categories": sorted({entry.category for entry in hits}),
                "match_count": len(hits),
            },
        )
        if not hits:
            return {
                "ok": True,
                "found": False,
                "match_count": 0,
                "entries": [],
                "available_categories": sorted(
                    {entry.category for entry in self._data_store.list_faqs()}
                ),
            }
        return {
            "ok": True,
            "found": True,
            "match_count": len(hits),
            "entries": [
                {
                    "faq_id": entry.faq_id,
                    "category": entry.category,
                    "question": entry.question,
                    "answer": entry.answer,
                }
                for entry in hits
            ],
        }

    def _list_fare_cards(
        self, args: dict[str, Any], ctx: TekTranzitToolContext
    ) -> dict[str, Any]:
        del args, ctx
        rules = self._data_store.list_fares()
        return {
            "ok": True,
            "currency": "INR",
            "fare_cards": [rule.model_dump(mode="json") for rule in rules],
        }

    def _quote_fares(self, args: dict[str, Any], ctx: TekTranzitToolContext) -> dict[str, Any]:
        distance_km = _to_float(args.get("distance_km"), field_name="distance_km", positive=True)
        duration_min = (
            _to_float(args["duration_min"], field_name="duration_min", positive=False)
            if args.get("duration_min") is not None
            else None
        )
        is_night = _to_bool(args.get("is_night"), default=False)
        raw_vehicle = args.get("vehicle_type")

        if raw_vehicle is None or str(raw_vehicle).strip().lower() in {"", "all"}:
            quotes = self._data_store.quote_all_fares(
                distance_km,
                duration_min=duration_min,
                is_night=is_night,
            )
        else:
            quotes = [
                self._data_store.quote_fare(
                    str(raw_vehicle),
                    distance_km,
                    duration_min=duration_min,
                    is_night=is_night,
                )
            ]

        ctx.quotes.extend(quotes)

        self._emit_website_event(
            "conversation.fare_quoted",
            {
                "channel": ctx.channel,
                "distance_km": round(distance_km, 2),
                "is_night": is_night,
                "quotes": [
                    {
                        "vehicle_type": q.vehicle_type.value,
                        "estimated_fare_inr": q.estimated_fare_inr,
                    }
                    for q in quotes
                ],
            },
        )

        return {
            "ok": True,
            "currency": "INR",
            "distance_km": round(distance_km, 2),
            "is_night": is_night,
            "quotes": [q.model_dump(mode="json") for q in quotes],
        }

    def _check_driver_availability(
        self, args: dict[str, Any], ctx: TekTranzitToolContext
    ) -> dict[str, Any]:
        raw_vehicle = args.get("vehicle_type")
        zone = str(args.get("zone") or "").strip() or None

        normalized_vehicle: VehicleType | None = None
        if raw_vehicle is not None and str(raw_vehicle).strip().lower() not in {"", "all"}:
            normalized_vehicle = VehicleType.normalize(str(raw_vehicle))

        drivers = self._data_store.find_available_drivers(
            vehicle_type=normalized_vehicle,
            zone=zone,
        )
        all_available = self._data_store.find_available_drivers(vehicle_type=None, zone=zone)
        counts_by_vehicle: dict[str, int] = {
            VehicleType.MINI.value: 0,
            VehicleType.SEDAN.value: 0,
            VehicleType.SUV.value: 0,
        }
        for drv in all_available:
            counts_by_vehicle[drv.vehicle_type.value] = (
                counts_by_vehicle.get(drv.vehicle_type.value, 0) + 1
            )

        alternatives = [
            vt
            for vt, count in counts_by_vehicle.items()
            if count > 0 and (normalized_vehicle is None or vt != normalized_vehicle.value)
        ]

        ctx.availability_checked = True
        if not drivers and alternatives:
            ctx.availability_alternatives = alternatives

        self._emit_website_event(
            "conversation.availability_checked",
            {
                "channel": ctx.channel,
                "vehicle_type": normalized_vehicle.value if normalized_vehicle else "all",
                "zone": zone,
                "available": len(drivers) > 0,
                "available_count": len(drivers),
            },
        )

        # Never expose driver phone numbers before booking confirmation.
        return {
            "ok": True,
            "requested_vehicle_type": normalized_vehicle.value if normalized_vehicle else "all",
            "zone": zone,
            "available": len(drivers) > 0,
            "available_count": len(drivers),
            "availability_by_vehicle": counts_by_vehicle,
            "available_alternatives": alternatives,
            "drivers": [
                {
                    "driver_id": drv.driver_id,
                    "name": drv.name,
                    "vehicle_type": drv.vehicle_type.value,
                    "vehicle_model": drv.vehicle_model,
                    "zone": drv.zone,
                    "rating": drv.rating,
                }
                for drv in drivers[:5]
            ],
        }

    def _merge_draft(
        self,
        draft: TripDraft,
        args: dict[str, Any],
        *,
        allow_new_trip_reset: bool = True,
    ) -> TripDraft:
        updates: dict[str, Any] = {}
        for text_field in (
            "pickup_location",
            "dropoff_location",
            "pickup_time",
            "zone",
            "notes",
        ):
            raw_val = args.get(text_field)
            if raw_val is not None and str(raw_val).strip():
                updates[text_field] = str(raw_val).strip()

        if args.get("vehicle_type") is not None and str(args["vehicle_type"]).strip():
            updates["vehicle_type"] = VehicleType.normalize(str(args["vehicle_type"]))

        if args.get("distance_km") is not None:
            updates["distance_km"] = round(
                _to_float(args["distance_km"], field_name="distance_km", positive=True), 2
            )

        if args.get("duration_min") is not None:
            updates["duration_min"] = round(
                _to_float(args["duration_min"], field_name="duration_min", positive=False), 2
            )

        if args.get("is_night") is not None:
            updates["is_night"] = _to_bool(args["is_night"], default=draft.is_night)

        if allow_new_trip_reset and draft.confirmed_booking_id is not None:
            trip_changed = any(
                key in updates and updates[key] != getattr(draft, key)
                for key in ("pickup_location", "dropoff_location", "pickup_time", "vehicle_type")
            )
            if trip_changed:
                merged = TripDraft.model_validate(updates)
            else:
                merged = draft.model_copy(update=updates)
        else:
            merged = draft.model_copy(update=updates)
        if merged.vehicle_type is not None and merged.distance_km is not None:
            try:
                quote = self._data_store.quote_fare(
                    merged.vehicle_type,
                    merged.distance_km,
                    duration_min=merged.duration_min,
                    is_night=merged.is_night,
                )
                merged = merged.model_copy(update={"quoted_fare_inr": quote.estimated_fare_inr})
            except FareRuleNotFoundError:
                pass
        return merged

    def _update_trip_details(
        self, args: dict[str, Any], ctx: TekTranzitToolContext
    ) -> dict[str, Any]:
        current_state = self._state_store.get_session_state(ctx.session_id)
        draft = load_trip_draft(current_state)
        updated = self._merge_draft(draft, args, allow_new_trip_reset=True)
        save_trip_draft(
            self._state_store,
            session_id=ctx.session_id,
            channel=ctx.channel,
            customer_id=ctx.customer_id,
            draft=updated,
        )
        ctx.trip_draft_updated = True
        missing = updated.missing_fields()

        self._emit_website_event(
            "conversation.trip_draft_updated",
            {
                "channel": ctx.channel,
                "vehicle_type": updated.vehicle_type.value if updated.vehicle_type else None,
                "missing_fields": missing,
                "ready_for_confirmation": len(missing) == 0,
            },
        )

        return {
            "ok": True,
            "trip_draft": updated.model_dump(mode="json"),
            "missing_fields": missing,
            "ready_for_confirmation": len(missing) == 0,
        }

    def _confirm_and_create_booking(
        self, args: dict[str, Any], ctx: TekTranzitToolContext
    ) -> dict[str, Any]:
        if not ctx.identity_verified:
            ctx.confirmation_blocked = True
            return {
                "ok": False,
                "error": "web_identity_restricted",
                "message": (
                    "Booking confirmation requires a verified WhatsApp identity. "
                    "Please continue on WhatsApp from your registered phone number."
                ),
            }
        customer_confirmed = _to_bool(args.get("customer_confirmed"), default=False)

        current_state = self._state_store.get_session_state(ctx.session_id)
        draft = load_trip_draft(current_state)
        merged = self._merge_draft(draft, args, allow_new_trip_reset=False)
        save_trip_draft(
            self._state_store,
            session_id=ctx.session_id,
            channel=ctx.channel,
            customer_id=ctx.customer_id,
            draft=merged,
        )

        missing = merged.missing_fields()
        if not customer_confirmed:
            ctx.confirmation_blocked = True
            return {
                "ok": False,
                "error": "confirmation_required",
                "message": (
                    "Explicit customer confirmation is required before persisting a booking."
                ),
                "missing_fields": missing,
                "trip_draft": merged.model_dump(mode="json"),
            }

        if missing:
            ctx.confirmation_blocked = True
            return {
                "ok": False,
                "error": "missing_trip_details",
                "message": f"Missing required trip details: {', '.join(missing)}.",
                "missing_fields": missing,
                "trip_draft": merged.model_dump(mode="json"),
            }

        assert merged.pickup_location is not None
        assert merged.dropoff_location is not None
        assert merged.pickup_time is not None
        assert merged.vehicle_type is not None
        assert merged.distance_km is not None

        session_digest = hashlib.sha256(ctx.session_id.encode("utf-8")).hexdigest()[:16]
        idempotency_key = f"engine:{session_digest}:{merged.draft_idempotency_key}"
        booking_req = BookingRequest(
            customer_phone=ctx.customer_id,
            customer_name=ctx.customer_name or "Guest",
            pickup_location=merged.pickup_location,
            dropoff_location=merged.dropoff_location,
            pickup_time=merged.pickup_time,
            vehicle_type=merged.vehicle_type,
            distance_km=merged.distance_km,
            duration_min=merged.duration_min,
            is_night=merged.is_night,
            zone=merged.zone or merged.pickup_location,
            channel=ctx.channel,
            idempotency_key=idempotency_key,
            notes=merged.notes,
        )

        try:
            write_result = self._data_store.create_booking(
                booking_req,
                correlation_id=ctx.correlation_id,
            )
        except NoAvailableDriverError as exc:
            all_available = self._data_store.find_available_drivers()
            available_alternatives = sorted(
                {
                    drv.vehicle_type.value
                    for drv in all_available
                    if drv.vehicle_type != merged.vehicle_type
                }
            )
            ctx.availability_alternatives = available_alternatives
            return {
                "ok": False,
                "error": "no_available_driver",
                "message": str(exc),
                "requested_vehicle_type": merged.vehicle_type.value,
                "available_alternatives": available_alternatives,
            }

        booking = write_result.booking
        ctx.booking = booking
        ctx.booking_created = ctx.booking_created or write_result.created
        ctx.booking_deduplicated = ctx.booking_deduplicated or write_result.deduplicated

        confirmed_draft = merged.model_copy(
            update={
                "confirmed_booking_id": booking.booking_id,
                "quoted_fare_inr": booking.estimated_fare_inr,
            }
        )
        save_trip_draft(
            self._state_store,
            session_id=ctx.session_id,
            channel=ctx.channel,
            customer_id=ctx.customer_id,
            draft=confirmed_draft,
        )

        return {
            "ok": True,
            "created": write_result.created,
            "deduplicated": write_result.deduplicated,
            "booking": booking.model_dump(mode="json"),
        }

    def _resolve_customer_booking(
        self,
        *,
        booking_id: str | None,
        ctx: TekTranzitToolContext,
    ) -> BookingRecord | None:
        cleaned_id = str(booking_id or "").strip()
        if cleaned_id:
            candidate = self._data_store.get_booking(cleaned_id)
            if candidate is not None and _same_customer(candidate.customer_phone, ctx.customer_id):
                return candidate
            return None

        state = self._state_store.get_session_state(ctx.session_id) or {}
        draft = load_trip_draft(state)
        for fallback_id in (draft.confirmed_booking_id, state.get("last_booking_id")):
            if fallback_id:
                candidate = self._data_store.get_booking(str(fallback_id))
                if candidate is not None and _same_customer(
                    candidate.customer_phone, ctx.customer_id
                ):
                    return candidate

        customer_bookings = [
            b
            for b in self._data_store.list_bookings()
            if _same_customer(b.customer_phone, ctx.customer_id)
        ]
        return customer_bookings[-1] if customer_bookings else None

    def _get_booking_status(
        self, args: dict[str, Any], ctx: TekTranzitToolContext
    ) -> dict[str, Any]:
        if not ctx.identity_verified:
            return {
                "ok": False,
                "error": "web_identity_restricted",
                "message": (
                    "Looking up existing bookings requires a verified WhatsApp identity. "
                    "Please message us on WhatsApp from your registered phone number."
                ),
            }
        booking = self._resolve_customer_booking(
            booking_id=args.get("booking_id"),
            ctx=ctx,
        )
        if booking is None:
            return {
                "ok": False,
                "error": "booking_not_found",
                "message": "No matching booking found for this customer.",
            }
        return {
            "ok": True,
            "booking": booking.model_dump(mode="json"),
        }

    def _cancel_booking(self, args: dict[str, Any], ctx: TekTranzitToolContext) -> dict[str, Any]:
        if not ctx.identity_verified:
            return {
                "ok": False,
                "error": "web_identity_restricted",
                "message": (
                    "Cancelling an existing booking requires a verified WhatsApp identity. "
                    "Please message us on WhatsApp from your registered phone number."
                ),
            }
        booking = self._resolve_customer_booking(
            booking_id=args.get("booking_id"),
            ctx=ctx,
        )
        if booking is None:
            return {
                "ok": False,
                "error": "booking_not_found",
                "message": "No matching booking found for this customer.",
            }

        reason = str(args.get("reason") or "").strip()
        try:
            cancelled = self._data_store.cancel_booking(
                booking.booking_id,
                reason=reason,
                correlation_id=ctx.correlation_id,
            )
        except BookingNotFoundError as exc:
            return {
                "ok": False,
                "error": "booking_not_found",
                "message": str(exc),
            }

        ctx.booking = cancelled
        ctx.booking_cancelled = True

        state = self._state_store.get_session_state(ctx.session_id)
        draft = load_trip_draft(state)
        if draft.confirmed_booking_id == cancelled.booking_id:
            cleared_draft = draft.model_copy(
                update={
                    "confirmed_booking_id": None,
                    "draft_idempotency_key": f"draft_{uuid.uuid4().hex[:12]}",
                }
            )
            save_trip_draft(
                self._state_store,
                session_id=ctx.session_id,
                channel=ctx.channel,
                customer_id=ctx.customer_id,
                draft=cleared_draft,
            )

        return {
            "ok": True,
            "status": "cancelled",
            "booking": cancelled.model_dump(mode="json"),
        }
