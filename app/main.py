"""FastAPI application scaffold and runtime wiring for the Tek Tranzit cab booking bot."""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Literal

import httpx
from fastapi import FastAPI, HTTPException, Query, Request, Response, status
from fastapi.responses import JSONResponse, PlainTextResponse
from pydantic import BaseModel, Field

from app import __version__
from app.boundaries.platform import OutboundChannelBoundary
from app.channels import (
    InboundMessageHandler,
    SimulatedChannel,
    WebhookProcessingResult,
    WebhookSignatureError,
    WebhookVerificationError,
    build_simulated_interactive_webhook,
    build_simulated_text_webhook,
)
from app.config import Settings, load_settings
from app.container import AppContainer, build_container
from app.data import (
    BookingNotFoundError,
    FareRuleNotFoundError,
    NoAvailableDriverError,
    SheetsClientProtocol,
)
from app.engine import (
    ConversationRequest,
    ConversationResponse,
    GeminiModelProtocol,
)
from app.models import (
    BookingRecord,
    BookingRequest,
    BookingWriteResult,
    Driver,
    FAQEntry,
    FareQuote,
    FareRule,
    SyncResult,
    VehicleType,
)


class FareQuoteRequest(BaseModel):
    vehicle_type: VehicleType | str
    distance_km: float = Field(gt=0)
    duration_min: float | None = Field(default=None, ge=0)
    is_night: bool = False


class CancelBookingRequest(BaseModel):
    reason: str = ""


class SimulatedInboundRequest(BaseModel):
    sender_phone: str = Field(min_length=6)
    sender_name: str = Field(default="Simulated Rider")
    text: str | None = None
    interactive_id: str | None = None
    interactive_title: str | None = None
    interactive_type: Literal["button_reply", "list_reply"] = "button_reply"
    message_id: str | None = None


def _csv_file_ready(path: Path) -> bool:
    return path.exists() and path.stat().st_size > 0


def _get_container(request: Request) -> AppContainer:
    container: AppContainer | None = getattr(request.app.state, "container", None)
    if container is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Application runtime container is not initialized.",
        )
    return container


def create_app(
    settings: Settings | None = None,
    *,
    sheets_client: SheetsClientProtocol | None = None,
    channel: OutboundChannelBoundary | None = None,
    whatsapp_http_client: httpx.Client | None = None,
    whatsapp_transport: httpx.BaseTransport | None = None,
    gemini_client: GeminiModelProtocol | None = None,
    use_gemini_handler: bool | None = None,
    message_handler: InboundMessageHandler | None = None,
) -> FastAPI:
    """Create a configured FastAPI application with lazy lifespan initialization."""

    @asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncIterator[None]:
        cfg = settings if settings is not None else load_settings()
        container = build_container(
            cfg,
            sheets_client=sheets_client,
            channel=channel,
            whatsapp_http_client=whatsapp_http_client,
            whatsapp_transport=whatsapp_transport,
            gemini_client=gemini_client,
            use_gemini_handler=use_gemini_handler,
            message_handler=message_handler,
        )
        container.startup()
        application.state.container = container
        try:
            yield
        finally:
            container.shutdown()

    application = FastAPI(
        title="Tek Tranzit Cab Booking Bot",
        version=__version__,
        description="FastAPI scaffold and CSV/SQLite data layer for Tek Tranzit.",
        lifespan=lifespan,
    )

    @application.middleware("http")
    async def telemetry_middleware(request: Request, call_next: Any) -> Response:
        correlation_id = request.headers.get("X-Correlation-ID") or f"req_{uuid.uuid4().hex[:12]}"
        request.state.correlation_id = correlation_id
        start = time.perf_counter()
        response: Response | None = None
        try:
            response = await call_next(request)
            response.headers["X-Correlation-ID"] = correlation_id
            return response
        finally:
            elapsed_ms = (time.perf_counter() - start) * 1000.0
            container: AppContainer | None = getattr(request.app.state, "container", None)
            if container is not None:
                status_code = response.status_code if response is not None else 500
                container.telemetry.emit(
                    "http.request",
                    component="app.http",
                    status="ok" if status_code < 500 else "error",
                    level="INFO" if status_code < 500 else "ERROR",
                    correlation_id=correlation_id,
                    duration_ms=elapsed_ms,
                    attributes={
                        "method": request.method,
                        "path": request.url.path,
                        "status_code": status_code,
                    },
                )

    @application.get("/health")
    def health(request: Request) -> dict[str, Any]:
        container = _get_container(request)
        sqlite_ok = container.state_store.ping()
        return {
            "status": "ok" if sqlite_ok else "degraded",
            "version": __version__,
            "sqlite_ok": sqlite_ok,
            "datasets": container.data_store.dataset_counts(),
            "boundary_mode": container.boundaries.mode,
            "platform_boundary_mode": container.settings.platform_boundary_mode,
            "channel_mode": container.settings.channel_mode,
            "handler_mode": type(container.message_handler).__name__,
            "google_sheets_sync_enabled": container.sheets_sync.enabled,
            "config": container.settings.redacted_summary(),
        }

    @application.get("/ready")
    def ready(request: Request) -> Response:
        container = _get_container(request)
        sqlite_ok = container.state_store.ping()
        csv_files = {
            "fares.csv": _csv_file_ready(container.settings.fares_csv_path),
            "drivers.csv": _csv_file_ready(container.settings.drivers_csv_path),
            "faq.csv": _csv_file_ready(container.settings.faq_csv_path),
            "bookings.csv": _csv_file_ready(container.settings.bookings_csv_path),
        }
        is_ready = sqlite_ok and all(csv_files.values())
        payload = {
            "status": "ready" if is_ready else "degraded",
            "checks": {
                "sqlite": sqlite_ok,
                "csv_files": csv_files,
                "google_sheets_sync_enabled": container.settings.google_sheets_sync_enabled,
            },
            "config": container.settings.redacted_summary(),
        }
        return JSONResponse(
            status_code=status.HTTP_200_OK if is_ready else status.HTTP_503_SERVICE_UNAVAILABLE,
            content=payload,
        )

    @application.get("/api/v1/fares", response_model=list[FareRule])
    def list_fares(request: Request) -> list[FareRule]:
        container = _get_container(request)
        return container.data_store.list_fares()

    @application.post("/api/v1/fares/quote", response_model=FareQuote)
    def calculate_fare_quote(payload: FareQuoteRequest, request: Request) -> FareQuote:
        container = _get_container(request)
        try:
            return container.data_store.quote_fare(
                payload.vehicle_type,
                payload.distance_km,
                duration_min=payload.duration_min,
                is_night=payload.is_night,
            )
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)
            ) from exc
        except FareRuleNotFoundError as exc:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc

    @application.get("/api/v1/drivers", response_model=list[Driver])
    def list_drivers(
        request: Request,
        vehicle_type: str | None = Query(default=None),
        driver_status: str | None = Query(default=None, alias="status"),
        zone: str | None = Query(default=None),
    ) -> list[Driver]:
        container = _get_container(request)
        try:
            return container.data_store.list_drivers(
                vehicle_type=vehicle_type,
                status=driver_status,
                zone=zone,
            )
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)
            ) from exc

    @application.get("/api/v1/faq", response_model=list[FAQEntry])
    def list_or_search_faq(
        request: Request,
        q: str | None = Query(default=None),
        category: str | None = Query(default=None),
        limit: int = Query(default=5, ge=1, le=50),
    ) -> list[FAQEntry]:
        container = _get_container(request)
        if q is not None and q.strip():
            return container.data_store.search_faq(q, limit=limit)
        return container.data_store.list_faqs(category=category)[:limit]

    @application.get("/api/v1/bookings", response_model=list[BookingRecord])
    def list_bookings(
        request: Request,
        customer_phone: str | None = Query(default=None),
        booking_status: str | None = Query(default=None, alias="status"),
    ) -> list[BookingRecord]:
        container = _get_container(request)
        try:
            return container.data_store.list_bookings(
                customer_phone=customer_phone,
                status=booking_status,
            )
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)
            ) from exc

    @application.get("/api/v1/bookings/{booking_id}", response_model=BookingRecord)
    def get_booking(booking_id: str, request: Request) -> BookingRecord:
        container = _get_container(request)
        booking = container.data_store.get_booking(booking_id)
        if booking is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Booking {booking_id!r} not found.",
            )
        return booking

    @application.post("/api/v1/bookings", response_model=BookingWriteResult)
    def create_booking(
        payload: BookingRequest,
        request: Request,
        response: Response,
    ) -> BookingWriteResult:
        container = _get_container(request)
        correlation_id = getattr(request.state, "correlation_id", None)
        try:
            result = container.data_store.create_booking(payload, correlation_id=correlation_id)
        except NoAvailableDriverError as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
        except FareRuleNotFoundError as exc:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)
            ) from exc

        if result.created:
            response.status_code = status.HTTP_201_CREATED
            container.boundaries.channel.send_booking_confirmation(result.booking)
        else:
            response.status_code = status.HTTP_200_OK

        return result

    @application.post("/api/v1/bookings/{booking_id}/cancel", response_model=BookingRecord)
    def cancel_booking(
        booking_id: str,
        request: Request,
        payload: CancelBookingRequest | None = None,
    ) -> BookingRecord:
        container = _get_container(request)
        correlation_id = getattr(request.state, "correlation_id", None)
        reason = payload.reason if payload is not None else ""
        try:
            return container.data_store.cancel_booking(
                booking_id,
                reason=reason,
                correlation_id=correlation_id,
            )
        except BookingNotFoundError as exc:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc

    @application.post("/api/v1/bookings/sync-sheets", response_model=SyncResult)
    def sync_unsynced_bookings(request: Request) -> SyncResult:
        container = _get_container(request)
        correlation_id = getattr(request.state, "correlation_id", None)
        return container.data_store.sync_unsynced_bookings(correlation_id=correlation_id)

    @application.get("/webhook", response_class=PlainTextResponse)
    def verify_webhook(
        request: Request,
        hub_mode: str | None = Query(default=None, alias="hub.mode"),
        hub_verify_token: str | None = Query(default=None, alias="hub.verify_token"),
        hub_challenge: str | None = Query(default=None, alias="hub.challenge"),
    ) -> PlainTextResponse:
        container = _get_container(request)
        correlation_id = getattr(request.state, "correlation_id", None)
        try:
            challenge = container.webhook_processor.verify_subscription(
                mode=hub_mode,
                verify_token=hub_verify_token,
                challenge=hub_challenge,
                correlation_id=correlation_id,
            )
        except WebhookVerificationError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
        return PlainTextResponse(content=challenge, status_code=status.HTTP_200_OK)

    @application.post("/webhook", response_model=WebhookProcessingResult)
    async def receive_webhook(request: Request) -> WebhookProcessingResult:
        container = _get_container(request)
        correlation_id = getattr(request.state, "correlation_id", None)
        raw_body = await request.body()

        try:
            signature_validated = container.webhook_processor.validate_signature(
                raw_body,
                request.headers.get("X-Hub-Signature-256"),
                correlation_id=correlation_id,
            )
        except WebhookSignatureError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc

        try:
            payload = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid JSON webhook payload.",
            ) from exc

        if not isinstance(payload, dict):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Webhook payload must be a JSON object.",
            )

        return container.webhook_processor.process_payload(
            payload,
            channel="whatsapp",
            signature_validated=signature_validated,
            correlation_id=correlation_id,
        )

    @application.post("/api/v1/channel/simulated/inbound")
    def simulated_inbound(
        payload: SimulatedInboundRequest,
        request: Request,
    ) -> dict[str, Any]:
        container = _get_container(request)
        if not container.boundaries.channel.is_dummy:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Simulated channel endpoint is only enabled in offline/simulated mode.",
            )

        correlation_id = getattr(request.state, "correlation_id", None)
        if payload.interactive_id:
            meta_payload = build_simulated_interactive_webhook(
                sender_phone=payload.sender_phone,
                interactive_id=payload.interactive_id,
                interactive_title=payload.interactive_title or payload.interactive_id,
                interactive_type=payload.interactive_type,
                sender_name=payload.sender_name,
                message_id=payload.message_id,
            )
        elif payload.text and payload.text.strip():
            meta_payload = build_simulated_text_webhook(
                sender_phone=payload.sender_phone,
                text=payload.text,
                sender_name=payload.sender_name,
                message_id=payload.message_id,
            )
        else:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Provide either 'text' or 'interactive_id' for simulated inbound messages.",
            )

        result = container.webhook_processor.process_payload(
            meta_payload,
            channel="simulated",
            signature_validated=False,
            correlation_id=correlation_id,
        )
        replies: list[dict[str, Any]] = []
        if isinstance(container.boundaries.channel, SimulatedChannel):
            reply_id_set = set(result.reply_event_ids)
            replies = [
                ev.model_dump()
                for ev in container.boundaries.channel.sent_messages
                if ev.event_id in reply_id_set
            ]
        return {
            "result": result.model_dump(),
            "replies": replies,
        }

    @application.get("/api/v1/channel/simulated/outbox")
    def simulated_outbox(
        request: Request,
        recipient: str | None = Query(default=None),
        limit: int = Query(default=50, ge=1, le=200),
    ) -> dict[str, Any]:
        container = _get_container(request)
        if isinstance(container.boundaries.channel, SimulatedChannel):
            try:
                events = container.boundaries.channel.list_outbox(
                    recipient=recipient,
                    limit=limit,
                )
            except ValueError as exc:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail=str(exc),
                ) from exc
        else:
            events = container.state_store.list_platform_events(
                boundary=container.boundaries.channel.boundary_name,
                limit=limit,
            )
        return {
            "channel_mode": container.settings.channel_mode,
            "boundary_name": container.boundaries.channel.boundary_name,
            "count": len(events),
            "messages": [ev.model_dump() for ev in events],
        }

    @application.post("/api/v1/conversation/turn", response_model=ConversationResponse)
    def conversation_turn(
        payload: ConversationRequest,
        request: Request,
    ) -> ConversationResponse:
        container = _get_container(request)
        correlation_id = payload.correlation_id or getattr(request.state, "correlation_id", None)
        turn_request = (
            payload
            if payload.correlation_id is not None
            else payload.model_copy(update={"correlation_id": correlation_id})
        )
        return container.conversation_engine.handle_turn(turn_request)

    @application.get("/api/v1/conversation/sessions/{session_id}")
    def get_conversation_session(
        session_id: str,
        request: Request,
        limit: int = Query(default=20, ge=1, le=100),
    ) -> dict[str, Any]:
        container = _get_container(request)
        state = container.state_store.get_session_state(session_id)
        turns = container.state_store.get_conversation_history(session_id, limit=limit)
        if state is None and not turns:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Conversation session {session_id!r} not found.",
            )
        return {
            "session_id": session_id,
            "state": state or {},
            "turn_count": len(turns),
            "turns": [t.model_dump() for t in turns],
        }

    @application.get("/api/v1/diagnostics/events")
    def diagnostics_events(
        request: Request,
        limit: int = Query(default=50, ge=1, le=200),
    ) -> dict[str, Any]:
        container = _get_container(request)
        return {
            "boundary_mode": container.boundaries.mode,
            "platform_events": [
                e.model_dump() for e in container.state_store.list_platform_events(limit=limit)
            ],
            "telemetry_events": [
                e.model_dump() for e in container.state_store.list_telemetry_events(limit=limit)
            ],
        }

    return application


app = create_app()
