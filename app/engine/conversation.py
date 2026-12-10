"""Channel-neutral Gemini booking & FAQ conversation engine and channel adapter."""

from __future__ import annotations

import json
import time
from typing import Any, Protocol

from app.boundaries.platform import (
    LivePlatformBoundaryBlockedError,
    OutboundChannelBoundary,
)
from app.channels.models import InboundMessage
from app.channels.webhook import active_message_claim_token, dispatch_planned_replies
from app.chat_logger import ChatLogger
from app.data.csv_store import CSVDataStore
from app.engine.gemini_client import (
    GeminiConfigurationError,
    GeminiModelProtocol,
    GeminiTimeoutError,
)
from app.engine.models import (
    ConversationRequest,
    ConversationResponse,
    SuggestedAction,
    ToolExecutionResult,
    TripDraft,
)
from app.engine.tools import (
    TekTranzitToolbox,
    TekTranzitToolContext,
    load_trip_draft,
    mask_session_id,
    save_trip_draft,
)
from app.models import PlatformEvent
from app.state.sqlite_store import SQLiteStateStore
from app.telemetry import TelemetryRecorder

TEK_TRANZIT_SYSTEM_PROMPT = """You are the official Tek Tranzit cab booking and customer support assistant.
Follow these operating rules strictly:
1. FAQ Grounding: Always call `search_faq` before answering policy, cancellation, payment, airport, waiting-charge, outstation, safety, or support questions. Never invent policies not returned by the FAQ tool.
2. Fare Quotes: Always call `quote_fares` (or `list_fare_cards`) for Mini, Sedan, and SUV fares in INR. Never guess or fabricate fare numbers.
3. Driver Availability: Call `check_driver_availability` to verify whether Mini, Sedan, or SUV drivers are currently available, and suggest available alternatives if a category is full.
4. Collect Missing Trip Details: Every booking requires pickup_location, dropoff_location, pickup_time, vehicle_type (Mini, Sedan, or SUV), and distance_km. Call `update_trip_details` as the customer shares details and politely ask only for the remaining missing fields.
5. Explicit Confirmation & Single Persistence: Before calling `confirm_and_create_booking`, summarize the complete trip details and quoted fare and obtain explicit customer confirmation. Only pass `customer_confirmed=true` after the customer clearly confirms. Never create duplicate bookings for the same confirmed ride.
6. Keep replies clear, polite, accurate, and concise for chat and WhatsApp messaging."""

SUPPORTED_MESSAGE_TYPES = frozenset({"text", "interactive", "button", "location"})


class ConversationEngine(Protocol):
    """Channel-neutral conversation interface usable by WhatsApp, web, CLI, or simulated channels."""

    def handle_turn(self, request: ConversationRequest) -> ConversationResponse:
        ...


def _normalize_inbound_text(request: ConversationRequest) -> str:
    """Build a normalized user text turn from text, interactive reply, or location pin."""
    if request.message_type == "location" and request.location:
        loc_name = str(request.location.get("name") or "").strip()
        loc_address = str(request.location.get("address") or "").strip()
        lat = request.location.get("latitude")
        lon = request.location.get("longitude")
        label = loc_name or loc_address or f"{lat}, {lon}"
        extra_text = request.text.strip()
        if extra_text:
            return f"Shared pickup location: {label}. {extra_text}"
        return f"Shared pickup location: {label}."

    if request.interactive_id:
        title = (request.interactive_title or request.text or request.interactive_id).strip()
        return f"{title} [interactive_id={request.interactive_id}]"

    return request.text.strip()


def _build_system_instruction(
    *,
    session_id: str,
    channel: str,
    customer_name: str,
    draft: TripDraft,
    last_booking_id: str | None,
) -> str:
    context_snapshot = {
        "session_id": mask_session_id(session_id),
        "channel": channel,
        "customer_name": customer_name,
        "trip_draft": draft.model_dump(mode="json"),
        "missing_fields": draft.missing_fields(),
        "ready_for_confirmation": draft.is_complete() and draft.confirmed_booking_id is None,
        "confirmed_booking_id": draft.confirmed_booking_id,
        "last_booking_id": last_booking_id,
    }
    return (
        f"{TEK_TRANZIT_SYSTEM_PROMPT}\n\n"
        f"Current session state (JSON):\n{json.dumps(context_snapshot, sort_keys=True)}"
    )


def _derive_intent(
    *,
    ctx: TekTranzitToolContext,
    draft: TripDraft,
    fallback_used: bool,
) -> str:
    if fallback_used:
        return "fallback"
    if ctx.booking_cancelled:
        return "booking_cancelled"
    if ctx.booking_created or ctx.booking_deduplicated:
        return "booking_confirmed"
    if ctx.confirmation_blocked or (draft.is_complete() and draft.confirmed_booking_id is None):
        return "booking_confirmation"
    if ctx.trip_draft_updated and draft.missing_fields():
        return "collect_details"
    if ctx.availability_checked:
        return "availability"
    if ctx.quotes:
        return "fare_quote"
    if ctx.faq_answered:
        return "faq"
    return "general"


def _build_suggested_actions(
    *,
    ctx: TekTranzitToolContext,
    draft: TripDraft,
    fallback_used: bool,
) -> list[SuggestedAction]:
    if fallback_used:
        return [
            SuggestedAction(id="action_book", title="Book a Cab"),
            SuggestedAction(id="action_fares", title="Check Fares"),
            SuggestedAction(id="action_faq", title="FAQs"),
        ]
    if ctx.booking_created or ctx.booking_deduplicated or ctx.booking_cancelled:
        return []
    if ctx.availability_alternatives:
        return [
            SuggestedAction(id=f"vehicle_{vt.lower()}", title=f"Book {vt}"[:20])
            for vt in ctx.availability_alternatives[:3]
        ]
    if draft.is_complete() and draft.confirmed_booking_id is None:
        return [
            SuggestedAction(id="confirm_booking", title="Confirm Booking"),
            SuggestedAction(id="action_fares", title="Change Cab"),
            SuggestedAction(id="action_menu", title="Cancel"),
        ]
    if len(ctx.quotes) >= 2:
        seen: list[str] = []
        for quote in ctx.quotes:
            vt = quote.vehicle_type.value
            if vt not in seen:
                seen.append(vt)
        return [
            SuggestedAction(id=f"vehicle_{vt.lower()}", title=f"Choose {vt}"[:20])
            for vt in seen[:3]
        ]
    return []


def _fallback_message(error_code: str, draft: TripDraft) -> str:
    missing = draft.missing_fields()
    if error_code == "unsupported_media":
        return (
            "Thanks for messaging Tek Tranzit! We currently support text messages, "
            "quick-reply buttons, and location pins. Please type your trip details or question."
        )
    if error_code == "live_boundary_blocked":
        return (
            "Tek Tranzit is currently running in offline dummy boundary mode and live AI calls "
            "are disabled. Please check your configuration or use an offline model double."
        )
    if missing and (draft.pickup_location or draft.dropoff_location or draft.vehicle_type):
        return (
            "Sorry, I ran into a temporary issue processing that request. "
            f"Your saved trip draft still needs: {', '.join(missing)}. "
            "Please resend your details or try again in a moment."
        )
    return (
        "Sorry, I ran into a temporary issue right now. Please try again in a moment, "
        "or share your pickup, drop-off, time, distance, and preferred cab (Mini, Sedan, or SUV)."
    )


class GeminiBookingFAQEngine:
    """Channel-neutral Gemini tool-calling engine for Tek Tranzit booking and FAQs."""

    def __init__(
        self,
        *,
        model: GeminiModelProtocol,
        data_store: CSVDataStore,
        state_store: SQLiteStateStore,
        boundaries: Any | None = None,
        telemetry: TelemetryRecorder | None = None,
        chat_logger: ChatLogger | None = None,
        temperature: float = 0.2,
        max_tool_rounds: int = 6,
        history_limit: int = 20,
    ) -> None:
        self._model = model
        self._data_store = data_store
        self._state_store = state_store
        self._boundaries = boundaries
        self._telemetry = telemetry
        self._chat_logger = chat_logger
        self._temperature = temperature
        self._max_tool_rounds = max(1, max_tool_rounds)
        self._history_limit = max(2, history_limit)
        self._toolbox = TekTranzitToolbox(
            data_store=data_store,
            state_store=state_store,
            boundaries=boundaries,
            telemetry=telemetry,
        )

    @property
    def toolbox(self) -> TekTranzitToolbox:
        return self._toolbox

    def _emit_fallback_telemetry(
        self,
        *,
        reason: str,
        ctx: TekTranzitToolContext,
        error_type: str | None = None,
    ) -> None:
        if self._telemetry is None:
            return
        self._telemetry.emit(
            "engine.turn.fallback",
            component="engine.gemini",
            status="error",
            level="WARNING",
            correlation_id=ctx.correlation_id,
            attributes={
                "reason": reason,
                "error_type": error_type or "",
                "session_id": mask_session_id(ctx.session_id),
                "channel": ctx.channel,
                "customer_id": ctx.customer_id,
                "model_name": self._model.model_name,
            },
        )

    def handle_turn(self, request: ConversationRequest) -> ConversationResponse:
        """Process a single channel-neutral customer turn with Gemini tool calling."""
        turn_start = time.perf_counter()
        session_id = request.resolved_session_id()
        ctx = TekTranzitToolContext(
            session_id=session_id,
            channel=request.channel,
            customer_id=request.customer_id,
            customer_name=request.customer_name,
            message_id=request.message_id,
            identity_verified=request.identity_verified,
            correlation_id=request.correlation_id,
        )

        # Load prior conversation memory & structured session state before appending current turn.
        prior_turns = self._state_store.get_conversation_history(
            session_id,
            limit=self._history_limit,
        )
        session_state = self._state_store.get_session_state(session_id) or {}
        draft = load_trip_draft(session_state)

        # Capture location pin directly into the session's TripDraft pickup_location.
        if request.message_type == "location" and request.location:
            loc_label = (
                str(request.location.get("name") or "").strip()
                or str(request.location.get("address") or "").strip()
                or f"{request.location.get('latitude')}, {request.location.get('longitude')}"
            )
            if loc_label:
                if draft.confirmed_booking_id is not None and loc_label != draft.pickup_location:
                    draft = TripDraft(pickup_location=loc_label)
                else:
                    draft = draft.model_copy(update={"pickup_location": loc_label})
                save_trip_draft(
                    self._state_store,
                    session_id=session_id,
                    channel=request.channel,
                    customer_id=request.customer_id,
                    draft=draft,
                )

        normalized_user_text = _normalize_inbound_text(request) or f"[{request.message_type}]"
        self._state_store.append_turn(
            session_id=session_id,
            channel=request.channel,
            customer_id=request.customer_id,
            role="user",
            content=normalized_user_text,
            metadata={
                "message_id": request.message_id,
                "message_type": request.message_type,
                "interactive_id": request.interactive_id,
                "correlation_id": request.correlation_id,
            },
        )
        if self._chat_logger is not None:
            self._chat_logger.log_message(
                session_id=session_id,
                channel=request.channel,
                direction="inbound",
                role="user",
                sender_id=request.customer_id,
                content=normalized_user_text,
                message_type=request.message_type,
                correlation_id=request.correlation_id,
                metadata={
                    "message_id": request.message_id,
                    "interactive_id": request.interactive_id,
                    "identity_verified": request.identity_verified,
                },
            )

        # Fast-path unsupported media types without wasting a model call.
        if request.message_type not in SUPPORTED_MESSAGE_TYPES:
            reply_text = _fallback_message("unsupported_media", draft)
            return self._finalize_turn(
                request=request,
                ctx=ctx,
                reply_text=reply_text,
                executed_tools=[],
                model_rounds=0,
                fallback_used=True,
                error_code="unsupported_media",
                turn_start=turn_start,
            )

        # Build message transcript from persisted SQLite conversation memory + current user message.
        messages: list[dict[str, Any]] = [
            {
                "role": "model" if turn.role == "assistant" else "user",
                "text": turn.content,
            }
            for turn in prior_turns
        ]
        while messages and messages[0]["role"] == "model":
            messages.pop(0)
        messages.append({"role": "user", "text": normalized_user_text})

        tool_specs = self._toolbox.tool_specs()
        executed_tools: list[ToolExecutionResult] = []
        final_text = ""
        fallback_used = False
        error_code: str | None = None
        model_rounds = 0

        for round_idx in range(self._max_tool_rounds):
            model_rounds = round_idx + 1
            latest_state = self._state_store.get_session_state(session_id) or {}
            latest_draft = load_trip_draft(latest_state)
            system_instruction = _build_system_instruction(
                session_id=session_id,
                channel=request.channel,
                customer_name=request.customer_name,
                draft=latest_draft,
                last_booking_id=latest_state.get("last_booking_id"),
            )

            gen_start = time.perf_counter()
            try:
                model_resp = self._model.generate(
                    system_instruction=system_instruction,
                    messages=messages,
                    tools=tool_specs,
                    temperature=self._temperature,
                )
                gen_ms = round((time.perf_counter() - gen_start) * 1000.0, 3)
                if self._telemetry is not None:
                    self._telemetry.emit(
                        "engine.model.generate",
                        component="engine.gemini",
                        status="ok",
                        correlation_id=ctx.correlation_id,
                        duration_ms=gen_ms,
                        attributes={
                            "model_name": self._model.model_name,
                            "is_live": self._model.is_live,
                            "round_index": round_idx,
                            "tool_calls_returned": len(model_resp.tool_calls),
                            "finish_reason": model_resp.finish_reason,
                            "usage": model_resp.usage,
                            "session_id": mask_session_id(session_id),
                            "customer_id": request.customer_id,
                        },
                    )
            except LivePlatformBoundaryBlockedError as exc:
                gen_ms = round((time.perf_counter() - gen_start) * 1000.0, 3)
                self._emit_model_error(
                    ctx=ctx,
                    round_idx=round_idx,
                    duration_ms=gen_ms,
                    exc=exc,
                )
                error_code = "live_boundary_blocked"
                fallback_used = True
                self._emit_fallback_telemetry(
                    reason=error_code, ctx=ctx, error_type=type(exc).__name__
                )
                break
            except GeminiConfigurationError as exc:
                gen_ms = round((time.perf_counter() - gen_start) * 1000.0, 3)
                self._emit_model_error(
                    ctx=ctx,
                    round_idx=round_idx,
                    duration_ms=gen_ms,
                    exc=exc,
                )
                error_code = "gemini_not_configured"
                fallback_used = True
                self._emit_fallback_telemetry(
                    reason=error_code, ctx=ctx, error_type=type(exc).__name__
                )
                break
            except (TimeoutError, GeminiTimeoutError) as exc:
                gen_ms = round((time.perf_counter() - gen_start) * 1000.0, 3)
                self._emit_model_error(
                    ctx=ctx,
                    round_idx=round_idx,
                    duration_ms=gen_ms,
                    exc=exc,
                )
                error_code = "model_timeout"
                fallback_used = True
                self._emit_fallback_telemetry(
                    reason=error_code, ctx=ctx, error_type=type(exc).__name__
                )
                break
            except Exception as exc:  # noqa: BLE001 - isolate arbitrary model/SDK failures into safe fallback
                gen_ms = round((time.perf_counter() - gen_start) * 1000.0, 3)
                self._emit_model_error(
                    ctx=ctx,
                    round_idx=round_idx,
                    duration_ms=gen_ms,
                    exc=exc,
                )
                error_code = "model_error"
                fallback_used = True
                self._emit_fallback_telemetry(
                    reason=error_code, ctx=ctx, error_type=type(exc).__name__
                )
                break

            if not model_resp.tool_calls:
                cleaned_reply = model_resp.text.strip()
                if cleaned_reply:
                    final_text = cleaned_reply
                else:
                    fallback_used = True
                    error_code = "empty_model_response"
                    self._emit_fallback_telemetry(reason=error_code, ctx=ctx)
                break

            # Record model tool-call message, execute each requested tool, and feed results back.
            messages.append(
                {
                    "role": "model",
                    "text": model_resp.text,
                    "tool_calls": [
                        {
                            "call_id": tc.call_id,
                            "name": tc.name,
                            "arguments": tc.arguments,
                        }
                        for tc in model_resp.tool_calls
                    ],
                    "raw_model_content": model_resp.raw_model_content,
                }
            )
            round_tool_responses: list[dict[str, Any]] = []
            for call in model_resp.tool_calls:
                exec_result = self._toolbox.execute(call, ctx, round_index=round_idx)
                executed_tools.append(exec_result)
                round_tool_responses.append(
                    {
                        "call_id": exec_result.call_id,
                        "name": exec_result.name,
                        "response": exec_result.result,
                    }
                )

            messages.append(
                {
                    "role": "tool",
                    "tool_responses": round_tool_responses,
                }
            )
        else:
            # Loop completed all rounds without producing a final text reply.
            fallback_used = True
            error_code = "max_tool_rounds_exceeded"
            self._emit_fallback_telemetry(reason=error_code, ctx=ctx)

        latest_draft = load_trip_draft(self._state_store.get_session_state(session_id))
        if fallback_used and not final_text:
            final_text = _fallback_message(error_code or "model_error", latest_draft)

        return self._finalize_turn(
            request=request,
            ctx=ctx,
            reply_text=final_text,
            executed_tools=executed_tools,
            model_rounds=model_rounds,
            fallback_used=fallback_used,
            error_code=error_code,
            turn_start=turn_start,
        )

    def _emit_model_error(
        self,
        *,
        ctx: TekTranzitToolContext,
        round_idx: int,
        duration_ms: float,
        exc: Exception,
    ) -> None:
        if self._telemetry is None:
            return
        self._telemetry.emit(
            "engine.model.generate",
            component="engine.gemini",
            status="error",
            level="ERROR",
            correlation_id=ctx.correlation_id,
            duration_ms=duration_ms,
            attributes={
                "model_name": self._model.model_name,
                "is_live": self._model.is_live,
                "round_index": round_idx,
                "error_type": type(exc).__name__,
                "error_message": str(exc),
                "session_id": mask_session_id(ctx.session_id),
                "customer_id": ctx.customer_id,
            },
        )

    def _finalize_turn(
        self,
        *,
        request: ConversationRequest,
        ctx: TekTranzitToolContext,
        reply_text: str,
        executed_tools: list[ToolExecutionResult],
        model_rounds: int,
        fallback_used: bool,
        error_code: str | None,
        turn_start: float,
    ) -> ConversationResponse:
        latest_state = self._state_store.get_session_state(ctx.session_id) or {}
        latest_draft = load_trip_draft(latest_state)
        missing_fields = latest_draft.missing_fields()
        intent = _derive_intent(ctx=ctx, draft=latest_draft, fallback_used=fallback_used)
        suggested_actions = _build_suggested_actions(
            ctx=ctx,
            draft=latest_draft,
            fallback_used=fallback_used,
        )

        self._state_store.append_turn(
            session_id=ctx.session_id,
            channel=request.channel,
            customer_id=request.customer_id,
            role="assistant",
            content=reply_text,
            metadata={
                "intent": intent,
                "tool_names": [t.name for t in executed_tools],
                "booking_id": ctx.booking.booking_id if ctx.booking else None,
                "booking_created": ctx.booking_created,
                "booking_deduplicated": ctx.booking_deduplicated,
                "fallback_used": fallback_used,
                "error_code": error_code,
                "correlation_id": ctx.correlation_id,
            },
        )
        if self._chat_logger is not None:
            self._chat_logger.log_message(
                session_id=ctx.session_id,
                channel=request.channel,
                direction="outbound",
                role="assistant",
                sender_id=request.customer_id,
                content=reply_text,
                message_type="text",
                intent=intent,
                correlation_id=ctx.correlation_id,
                metadata={
                    "tool_names": [t.name for t in executed_tools],
                    "booking_id": ctx.booking.booking_id if ctx.booking else None,
                    "fallback_used": fallback_used,
                },
            )

        elapsed_ms = round((time.perf_counter() - turn_start) * 1000.0, 3)
        if self._telemetry is not None:
            self._telemetry.emit(
                "engine.turn.completed",
                component="engine.gemini",
                status="error" if fallback_used else "ok",
                level="WARNING" if fallback_used else "INFO",
                correlation_id=ctx.correlation_id,
                duration_ms=elapsed_ms,
                attributes={
                    "session_id": mask_session_id(ctx.session_id),
                    "channel": request.channel,
                    "customer_id": request.customer_id,
                    "model_name": self._model.model_name,
                    "model_rounds": model_rounds,
                    "intent": intent,
                    "tool_calls_count": len(executed_tools),
                    "tool_names": [t.name for t in executed_tools],
                    "booking_created": ctx.booking_created,
                    "booking_deduplicated": ctx.booking_deduplicated,
                    "fallback_used": fallback_used,
                    "error_code": error_code,
                },
            )

        return ConversationResponse(
            session_id=ctx.session_id,
            channel=request.channel,
            customer_id=request.customer_id,
            reply_text=reply_text,
            intent=intent,
            booking=ctx.booking,
            booking_created=ctx.booking_created,
            booking_deduplicated=ctx.booking_deduplicated,
            quotes=ctx.quotes,
            missing_fields=missing_fields,
            trip_draft=latest_draft.model_dump(mode="json"),
            tool_calls=executed_tools,
            suggested_actions=suggested_actions,
            fallback_used=fallback_used,
            error_code=error_code,
            correlation_id=ctx.correlation_id,
        )


class GeminiInboundMessageHandler:
    """Adapter bridging channel-specific ``InboundMessage`` to ``GeminiBookingFAQEngine``."""

    def __init__(
        self,
        *,
        engine: ConversationEngine,
        channel: OutboundChannelBoundary,
        state_store: SQLiteStateStore | None = None,
        telemetry: TelemetryRecorder | None = None,
    ) -> None:
        self._engine = engine
        self._channel = channel
        resolved_store = state_store if state_store is not None else getattr(engine, "_state_store", None)
        self._state_store: SQLiteStateStore | None = (
            resolved_store if isinstance(resolved_store, SQLiteStateStore) else None
        )
        self._telemetry = telemetry

    def handle_message(
        self,
        message: InboundMessage,
        *,
        correlation_id: str | None = None,
    ) -> list[PlatformEvent]:
        claim_token = active_message_claim_token(message.message_id)
        recovery_state: dict[str, Any] = (
            self._state_store.get_message_recovery_state(message.message_id)
            if self._state_store is not None
            else {}
        )
        planned_replies = recovery_state.get("planned_replies")

        if not isinstance(planned_replies, list):
            conv_request = ConversationRequest(
                customer_id=message.sender_id,
                customer_name=message.sender_name,
                channel=message.channel,
                text=message.text,
                message_id=message.message_id,
                message_type=message.message_type,
                interactive_id=message.interactive_id,
                interactive_title=message.interactive_title,
                location=message.location.model_dump() if message.location is not None else None,
                correlation_id=correlation_id,
            )
            response = self._engine.handle_turn(conv_request)

            planned_replies = []
            if response.booking is not None and response.booking_created:
                planned_replies.append(
                    {
                        "kind": "booking_confirmation",
                        "booking": response.booking.model_dump(mode="json"),
                    }
                )
            elif response.suggested_actions:
                planned_replies.append(
                    {
                        "kind": "interactive",
                        "recipient": message.sender_id,
                        "body_text": response.reply_text,
                        "buttons": [action.model_dump() for action in response.suggested_actions[:3]],
                        "metadata": {
                            "reply_to_message_id": message.message_id,
                            "intent": response.intent,
                        },
                    }
                )
            else:
                planned_replies.append(
                    {
                        "kind": "text",
                        "recipient": message.sender_id,
                        "text": response.reply_text,
                        "metadata": {
                            "reply_to_message_id": message.message_id,
                            "intent": response.intent,
                        },
                    }
                )

            recovery_state["planned_replies"] = planned_replies
            recovery_state.setdefault("sent_replies", {})
            if self._state_store is not None:
                self._state_store.save_message_recovery_state(
                    message.message_id,
                    recovery_state,
                    claim_token=claim_token,
                )

        return dispatch_planned_replies(
            channel=self._channel,
            state_store=self._state_store,
            message_id=message.message_id,
            planned_replies=planned_replies,
            recovery_state=recovery_state,
        )
