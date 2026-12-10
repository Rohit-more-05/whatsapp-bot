"""Public POST /chat web contract with strict web identity restrictions and rate limits (§7.9)."""

from __future__ import annotations

import re
import uuid
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.chat_logger import ChatLogger
from app.data.csv_store import CSVDataStore
from app.engine.conversation import GeminiBookingFAQEngine
from app.engine.models import ConversationRequest, SuggestedAction
from app.models import FareQuote, VehicleType
from app.state.sqlite_store import SQLiteStateStore
from app.telemetry import TelemetryRecorder

_SAFE_SESSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._\-]{2,63}$")
_FORBIDDEN_SESSION_PREFIXES: tuple[str, ...] = (
    "whatsapp:",
    "simulated:",
    "admin:",
    "system:",
    "integration:",
)
_PHONE_LIKE_RE = re.compile(r"^\+?\d{8,15}$")
_SENSITIVE_WEB_INTENT_RE = re.compile(
    r"\b(cancel\s+(?:my\s+)?(?:booking|cab|ride)|confirm\s+(?:my\s+)?booking|"
    r"booking\s+status|track\s+(?:my\s+)?(?:booking|cab|ride)|my\s+bookings?|"
    r"ttb-[a-z0-9]+)\b",
    re.IGNORECASE,
)
_DISTANCE_RE = re.compile(r"(\d+(?:\.\d+)?)\s*km\b", re.IGNORECASE)

WEB_IDENTITY_RESTRICTION_MESSAGE = (
    "For your privacy and account security, web chat sessions use an unverified visitor identity "
    "and cannot confirm bookings, check existing booking status, or cancel rides. "
    "I can answer FAQs, quote fares, check cab availability, and plan your route here—"
    "please continue on WhatsApp from your registered phone number to confirm or manage bookings."
)


class WebIdentityRestrictionError(ValueError):
    """Raised when a web chat request attempts to spoof a privileged or phone-backed identity."""


class WebChatRequest(BaseModel):
    """Strict public web chat payload forbidding spoofed channel/identity fields."""

    model_config = ConfigDict(extra="forbid")

    message: str = Field(min_length=1, max_length=2000)
    session_id: str | None = Field(default=None, max_length=80)
    visitor_name: str = Field(default="Web Visitor", min_length=1, max_length=80)
    interactive_id: str | None = Field(default=None, max_length=128)
    interactive_title: str | None = Field(default=None, max_length=128)
    metadata: dict[str, Any] = Field(default_factory=dict)

    @field_validator("message")
    @classmethod
    def _clean_message(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("message must not be blank.")
        return cleaned

    @field_validator("session_id")
    @classmethod
    def _validate_session_id(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned:
            return None
        lowered = cleaned.lower()
        if any(lowered.startswith(prefix) for prefix in _FORBIDDEN_SESSION_PREFIXES):
            raise WebIdentityRestrictionError(
                "Web chat session_id cannot use a privileged or non-web channel namespace."
            )
        if lowered.startswith("web:"):
            cleaned = cleaned[4:].strip()
        if _PHONE_LIKE_RE.match(cleaned):
            raise WebIdentityRestrictionError(
                "Web chat session_id cannot impersonate a phone number identity."
            )
        if not _SAFE_SESSION_RE.match(cleaned):
            raise ValueError(
                "session_id must be 3-64 alphanumeric/._- characters starting with a letter or digit."
            )
        return cleaned


class WebChatResponse(BaseModel):
    """Sanitized response returned by ``POST /chat``."""

    session_id: str
    channel: Literal["web"] = "web"
    reply_text: str
    intent: str
    quotes: list[FareQuote] = Field(default_factory=list)
    missing_fields: list[str] = Field(default_factory=list)
    suggested_actions: list[SuggestedAction] = Field(default_factory=list)
    identity_verified: bool = False
    identity_restricted: bool = False
    restriction_reason: str | None = None
    fallback_used: bool = False
    correlation_id: str | None = None


def _extract_vehicle_type(text: str) -> VehicleType | None:
    lowered = text.lower()
    if "suv" in lowered or "muv" in lowered:
        return VehicleType.SUV
    if "sedan" in lowered:
        return VehicleType.SEDAN
    if "mini" in lowered or "hatchback" in lowered:
        return VehicleType.MINI
    return None


class WebChatService:
    """Handles public ``POST /chat`` turns with enforced web identity isolation."""

    def __init__(
        self,
        *,
        data_store: CSVDataStore,
        state_store: SQLiteStateStore,
        engine: GeminiBookingFAQEngine,
        use_gemini_engine: bool,
        telemetry: TelemetryRecorder | None = None,
        chat_logger: ChatLogger | None = None,
    ) -> None:
        self._data_store = data_store
        self._state_store = state_store
        self._engine = engine
        self._use_gemini_engine = use_gemini_engine
        self._telemetry = telemetry
        self._chat_logger = chat_logger

    def handle_chat(
        self,
        payload: WebChatRequest,
        *,
        client_ip: str,
        correlation_id: str | None = None,
    ) -> WebChatResponse:
        raw_sid = payload.session_id or f"anon_{uuid.uuid4().hex[:12]}"
        scoped_session_id = f"web:{raw_sid}"
        scoped_customer_id = f"web:{raw_sid}"

        # Use the Gemini tool-calling engine when active (with identity_verified=False so
        # confirm_and_create_booking, get_booking_status, and cancel_booking are enforced at
        # the tool layer even against prompt injection).
        if self._use_gemini_engine:
            conv_req = ConversationRequest(
                customer_id=scoped_customer_id,
                customer_name=payload.visitor_name,
                channel="web",
                session_id=scoped_session_id,
                text=payload.message,
                message_type="interactive" if payload.interactive_id else "text",
                interactive_id=payload.interactive_id,
                interactive_title=payload.interactive_title,
                identity_verified=False,
                correlation_id=correlation_id,
            )
            conv_resp = self._engine.handle_turn(conv_req)
            restricted = any(
                (not tc.ok and tc.result.get("error") == "web_identity_restricted")
                for tc in conv_resp.tool_calls
            )
            restriction_reason = "web_identity_restricted" if restricted else None
            if restricted and self._telemetry is not None:
                self._telemetry.emit(
                    "web_chat.identity_restricted",
                    component="web.chat",
                    status="ok",
                    level="WARNING",
                    correlation_id=correlation_id,
                    attributes={
                        "session_id": scoped_session_id,
                        "client_ip": client_ip,
                        "reason": restriction_reason,
                    },
                )
            return WebChatResponse(
                session_id=scoped_session_id,
                reply_text=conv_resp.reply_text,
                intent="identity_restricted" if restricted else conv_resp.intent,
                quotes=conv_resp.quotes,
                missing_fields=conv_resp.missing_fields,
                suggested_actions=conv_resp.suggested_actions,
                identity_verified=False,
                identity_restricted=restricted,
                restriction_reason=restriction_reason,
                fallback_used=conv_resp.fallback_used,
                correlation_id=correlation_id,
            )

        # Deterministic offline web handler (when Gemini live/double handler is not enabled).
        return self._handle_offline_web_turn(
            payload=payload,
            scoped_session_id=scoped_session_id,
            scoped_customer_id=scoped_customer_id,
            client_ip=client_ip,
            correlation_id=correlation_id,
        )

    def _handle_offline_web_turn(
        self,
        *,
        payload: WebChatRequest,
        scoped_session_id: str,
        scoped_customer_id: str,
        client_ip: str,
        correlation_id: str | None,
    ) -> WebChatResponse:
        text = payload.message
        lowered = text.lower()
        interactive = (payload.interactive_id or "").strip().lower()

        self._state_store.append_turn(
            session_id=scoped_session_id,
            channel="web",
            customer_id=scoped_customer_id,
            role="user",
            content=text,
            metadata={"correlation_id": correlation_id, "identity_verified": False},
        )
        if self._chat_logger is not None:
            self._chat_logger.log_message(
                session_id=scoped_session_id,
                channel="web",
                direction="inbound",
                role="user",
                sender_id=scoped_customer_id,
                content=text,
                message_type="interactive" if interactive else "text",
                correlation_id=correlation_id,
                metadata={"identity_verified": False},
            )

        quotes: list[FareQuote] = []
        suggested_actions: list[SuggestedAction] = []
        identity_restricted = False
        restriction_reason: str | None = None
        intent = "general"

        if interactive == "confirm_booking" or _SENSITIVE_WEB_INTENT_RE.search(text):
            identity_restricted = True
            restriction_reason = "web_identity_restricted"
            intent = "identity_restricted"
            reply_text = WEB_IDENTITY_RESTRICTION_MESSAGE
            suggested_actions = [
                SuggestedAction(id="action_fares", title="Check Fares"),
                SuggestedAction(id="action_faq", title="FAQs"),
            ]
            if self._telemetry is not None:
                self._telemetry.emit(
                    "web_chat.identity_restricted",
                    component="web.chat",
                    status="ok",
                    level="WARNING",
                    correlation_id=correlation_id,
                    attributes={
                        "session_id": scoped_session_id,
                        "client_ip": client_ip,
                        "reason": restriction_reason,
                    },
                )
        elif any(k in lowered for k in ("fare", "price", "rate", "cost", "quote")) or (
            interactive == "action_fares"
        ):
            intent = "fare_quote"
            dist_match = _DISTANCE_RE.search(text)
            distance_km = float(dist_match.group(1)) if dist_match else 15.0
            vt = _extract_vehicle_type(text)
            if vt is not None:
                quotes = [self._data_store.quote_fare(vt, distance_km=distance_km)]
            else:
                quotes = [
                    self._data_store.quote_fare(rule.vehicle_type, distance_km=distance_km)
                    for rule in self._data_store.list_fares()
                ]
            lines = [f"Estimated Tek Tranzit fares for {distance_km:.1f} km:"]
            for q in quotes:
                lines.append(
                    f"- {q.vehicle_type.value}: INR {q.estimated_fare_inr:.2f} "
                    f"(Base INR {q.base_fare_inr:.0f} + INR {q.distance_charge_inr:.0f} distance)"
                )
            lines.append("Message us on WhatsApp when you are ready to confirm your booking.")
            reply_text = "\n".join(lines)
            suggested_actions = [
                SuggestedAction(id=f"vehicle_{q.vehicle_type.value.lower()}", title=q.vehicle_type.value)
                for q in quotes[:3]
            ]
        elif any(k in lowered for k in ("available", "availability", "driver")):
            intent = "availability"
            vt = _extract_vehicle_type(text)
            drivers = self._data_store.find_available_drivers(vehicle_type=vt)
            if drivers:
                counts: dict[str, int] = {}
                for drv in drivers:
                    counts[drv.vehicle_type.value] = counts.get(drv.vehicle_type.value, 0) + 1
                summary = ", ".join(f"{k}: {v}" for k, v in sorted(counts.items()))
                reply_text = (
                    f"Available Tek Tranzit drivers right now: {summary}. "
                    "Continue on WhatsApp to confirm a ride with verified phone identity."
                )
            else:
                all_avail = self._data_store.find_available_drivers()
                alts = sorted({d.vehicle_type.value for d in all_avail})
                alt_text = ", ".join(alts) if alts else "none right now"
                reply_text = (
                    f"No {vt.value if vt else ''} drivers are currently available. "
                    f"Available alternatives: {alt_text}."
                )
        else:
            matches = self._data_store.search_faq(text, limit=2)
            if matches:
                intent = "faq"
                top = matches[0]
                reply_text = f"{top.question}\n{top.answer}"
            else:
                intent = "general"
                reply_text = (
                    f"Welcome to Tek Tranzit Web Chat, {payload.visitor_name}! "
                    "Ask about our cab fares (Mini, Sedan, SUV), policies/FAQs, or driver availability. "
                    "To confirm or manage bookings, continue on WhatsApp from your verified number."
                )
                suggested_actions = [
                    SuggestedAction(id="action_fares", title="Check Fares"),
                    SuggestedAction(id="action_faq", title="FAQs"),
                ]

        self._state_store.append_turn(
            session_id=scoped_session_id,
            channel="web",
            customer_id=scoped_customer_id,
            role="assistant",
            content=reply_text,
            metadata={
                "intent": intent,
                "identity_restricted": identity_restricted,
                "correlation_id": correlation_id,
            },
        )
        if self._chat_logger is not None:
            self._chat_logger.log_message(
                session_id=scoped_session_id,
                channel="web",
                direction="outbound",
                role="assistant",
                sender_id=scoped_customer_id,
                content=reply_text,
                message_type="text",
                intent=intent,
                correlation_id=correlation_id,
                metadata={"identity_restricted": identity_restricted},
            )

        if self._telemetry is not None:
            self._telemetry.emit(
                "web_chat.turn.completed",
                component="web.chat",
                correlation_id=correlation_id,
                attributes={
                    "session_id": scoped_session_id,
                    "intent": intent,
                    "identity_restricted": identity_restricted,
                    "quotes_count": len(quotes),
                },
            )

        return WebChatResponse(
            session_id=scoped_session_id,
            reply_text=reply_text,
            intent=intent,
            quotes=quotes,
            missing_fields=[],
            suggested_actions=suggested_actions,
            identity_verified=False,
            identity_restricted=identity_restricted,
            restriction_reason=restriction_reason,
            fallback_used=False,
            correlation_id=correlation_id,
        )
