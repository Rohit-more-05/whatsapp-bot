"""FastAPI application scaffold and runtime wiring for the Tek Tranzit cab booking bot."""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Literal

import httpx
from fastapi import FastAPI, HTTPException, Query, Request, Response, status
from fastapi.responses import JSONResponse, PlainTextResponse
from pydantic import BaseModel, Field, ValidationError

from app import __version__
from app.boundaries.platform import OutboundChannelBoundary
from app.boundaries.scanner import scan_dummy_components
from app.channels import (
    InboundMessageHandler,
    SimulatedChannel,
    WebhookDeliveryInProgressError,
    WebhookProcessingResult,
    WebhookSignatureError,
    WebhookVerificationError,
    WhatsAppSendError,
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
from app.integration import (
    IntegrationEventInProgressError,
    IntegrationEventRequest,
    IntegrationEventResponse,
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
    utc_now_iso,
)
from app.security import (
    AdminAuthError,
    IntegrationAuthError,
    is_private_admin_path,
    resolve_client_ip,
    verify_admin_request,
    verify_integration_request,
)
from app.telemetry_runner import summarize_telemetry_events
from app.web_chat import WebChatRequest, WebChatResponse, WebIdentityRestrictionError

_SPOOFED_WEB_IDENTITY_KEYS: frozenset[str] = frozenset(
    {
        "channel",
        "customer_id",
        "customer_phone",
        "phone",
        "wa_id",
        "identity_verified",
        "verified",
    }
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


class TelemetryToggleRequest(BaseModel):
    enabled: bool
    reason: str = ""


class ChatLoggingToggleRequest(BaseModel):
    enabled: bool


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
    rate_limit_time_fn: Callable[[], float] | None = None,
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
            rate_limit_time_fn=rate_limit_time_fn,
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
        description="FastAPI application for the Tek Tranzit WhatsApp & Web cab booking bot.",
        lifespan=lifespan,
    )

    @application.middleware("http")
    async def telemetry_and_security_middleware(request: Request, call_next: Any) -> Response:
        correlation_id = request.headers.get("X-Correlation-ID") or f"req_{uuid.uuid4().hex[:12]}"
        request.state.correlation_id = correlation_id
        start = time.perf_counter()
        response: Response | None = None
        container: AppContainer | None = getattr(request.app.state, "container", None)

        try:
            # Shield private administrative routes while preserving explicitly intended
            # public/authenticated entry points (/health, /ready, /webhook, /chat, /integration/events).
            if container is not None and is_private_admin_path(request.url.path):
                try:
                    verify_admin_request(request, container.settings)
                except AdminAuthError as exc:
                    container.telemetry.emit(
                        "security.admin_route_blocked",
                        component="app.security",
                        status="blocked",
                        level="WARNING",
                        correlation_id=correlation_id,
                        attributes={
                            "method": request.method,
                            "path": request.url.path,
                            "status_code": exc.status_code,
                        },
                    )
                    response = JSONResponse(
                        status_code=exc.status_code,
                        content={"detail": exc.detail},
                        headers={"X-Correlation-ID": correlation_id},
                    )
                    return response

            response = await call_next(request)
            response.headers["X-Correlation-ID"] = correlation_id
            return response
        finally:
            elapsed_ms = (time.perf_counter() - start) * 1000.0
            container = getattr(request.app.state, "container", None)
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

    @application.get("/health/deep")
    def deep_health(request: Request) -> Response:
        """Deep operational health diagnostics including dummy registry/scanner & subsystems (§8)."""
        container = _get_container(request)
        try:
            sqlite_info = container.state_store.inspect_health()
            sqlite_ok = bool(sqlite_info.get("ok"))
        except Exception as exc:  # noqa: BLE001
            sqlite_ok = False
            sqlite_info = {"ok": False, "error": type(exc).__name__}

        csv_paths = {
            "fares.csv": container.settings.fares_csv_path,
            "drivers.csv": container.settings.drivers_csv_path,
            "faq.csv": container.settings.faq_csv_path,
            "bookings.csv": container.settings.bookings_csv_path,
        }
        csv_files_info = {
            name: {
                "exists": path.exists(),
                "ready": _csv_file_ready(path),
                "size_bytes": path.stat().st_size if path.exists() else 0,
            }
            for name, path in csv_paths.items()
        }
        csv_ok = all(info["ready"] for info in csv_files_info.values())
        dataset_counts: dict[str, int] = {}
        available_by_vehicle: dict[str, int] = {}
        unsynced_count = 0
        if csv_ok:
            dataset_counts = container.data_store.dataset_counts()
            for drv in container.data_store.find_available_drivers():
                vt = drv.vehicle_type.value
                available_by_vehicle[vt] = available_by_vehicle.get(vt, 0) + 1
            unsynced_count = sum(
                1 for b in container.data_store.list_bookings() if not b.sheets_synced
            )

        registry_summary = container.dummy_registry.summary()
        scan_report = scan_dummy_components(
            registry=container.dummy_registry,
            mode=container.settings.platform_boundary_mode,
        )
        core_healthy = sqlite_ok and csv_ok and scan_report.ok_for_current_mode
        overall_status = "ok" if core_healthy else "degraded"

        table_counts = sqlite_info.get("table_counts", {})
        payload = {
            "status": overall_status,
            "version": __version__,
            "timestamp": utc_now_iso(),
            "app_env": container.settings.app_env,
            "channel_mode": container.settings.channel_mode,
            "platform_boundary_mode": container.settings.platform_boundary_mode,
            "handler_mode": type(container.message_handler).__name__,
            "subsystems": {
                "sqlite": sqlite_info,
                "csv_store": {
                    "ok": csv_ok,
                    "data_dir": str(container.settings.data_dir),
                    "files": csv_files_info,
                    "counts": dataset_counts,
                    "available_drivers_by_vehicle": available_by_vehicle,
                },
                "channel": {
                    "ok": True,
                    "boundary_name": container.boundaries.channel.boundary_name,
                    "is_dummy": container.boundaries.channel.is_dummy,
                    "mode": container.settings.channel_mode,
                    "api_version": container.settings.wa_api_version,
                },
                "engine": {
                    "ok": True,
                    "handler_mode": type(container.message_handler).__name__,
                    "model_name": container.conversation_engine._model.model_name,
                    "model_is_live": container.conversation_engine._model.is_live,
                    "max_tool_rounds": container.settings.gemini_max_tool_rounds,
                    "history_limit": container.settings.conversation_history_limit,
                },
                "sheets_sync": {
                    "ok": True,
                    "enabled": container.sheets_sync.enabled,
                    "configured": container.settings.has_sheets_configuration,
                    "unsynced_bookings_count": unsynced_count,
                },
                "integration": {
                    "ok": True,
                    "require_auth": container.settings.integration_require_auth,
                    "auth_configured": container.settings.has_integration_auth,
                    "processed_events_count": table_counts.get("integration_events", 0),
                    "thank_you_deliveries_count": table_counts.get("thank_you_deliveries", 0),
                },
                "web_chat": {
                    "ok": True,
                    "identity_restrictions_enforced": True,
                    "rate_limiter": container.chat_rate_limiter.stats(),
                },
                "telemetry": {
                    "ok": True,
                    **container.telemetry.status(),
                    "persisted_count": table_counts.get("telemetry_events", 0),
                },
                "chat_logging": {
                    "ok": True,
                    **container.chat_logger.status(),
                    "persisted_count": table_counts.get("chat_logs", 0),
                },
                "dummy_registry": registry_summary,
                "dummy_scanner": {
                    "scanned_files": scan_report.scanned_files,
                    "mode": scan_report.mode,
                    "findings_count": scan_report.findings_count,
                    "unregistered_count": scan_report.unregistered_count,
                    "live_violations_count": scan_report.live_violations_count,
                    "ok_for_current_mode": scan_report.ok_for_current_mode,
                    "ready_for_production": scan_report.ready_for_production,
                },
            },
            "security": {
                "admin_routes_shielded": container.settings.effective_shield_admin_routes,
                "admin_key_configured": container.settings.has_admin_api_key,
                "allow_localhost_admin": container.settings.allow_localhost_admin,
            },
            "config": container.settings.redacted_summary(),
        }
        return JSONResponse(
            status_code=status.HTTP_200_OK if core_healthy else status.HTTP_503_SERVICE_UNAVAILABLE,
            content=payload,
        )

    # --- Explicitly Intended External Entry Points (§7.8, §7.9, Webhook) ---

    @application.post("/integration/events", response_model=IntegrationEventResponse)
    async def receive_integration_event(request: Request) -> IntegrationEventResponse:
        """Authenticated inbound integration event webhook with idempotent thank-you flow (§7.8)."""
        container = _get_container(request)
        correlation_id = getattr(request.state, "correlation_id", None)
        raw_body = await request.body()

        try:
            auth_method = verify_integration_request(
                raw_body=raw_body,
                headers=dict(request.headers),
                settings=container.settings,
            )
        except IntegrationAuthError as exc:
            container.telemetry.emit(
                "integration.auth.failed",
                component="integration.events",
                status="error",
                level="WARNING",
                correlation_id=correlation_id,
                attributes={"status_code": exc.status_code},
            )
            raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc

        try:
            raw_json = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid JSON integration event payload.",
            ) from exc

        if not isinstance(raw_json, dict):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Integration event payload must be a JSON object.",
            )

        try:
            event = IntegrationEventRequest.model_validate(raw_json)
        except ValidationError as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=exc.errors(include_context=False),
            ) from exc

        try:
            return container.integration_service.process_event(
                event,
                auth_method=auth_method,
                correlation_id=correlation_id,
            )
        except IntegrationEventInProgressError as exc:
            raise HTTPException(
                status_code=exc.status_code,
                detail=exc.detail,
                headers={"Retry-After": "1"},
            ) from exc
        except WhatsAppSendError as exc:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail=f"Integration outbound delivery failed; safe to retry: {exc}",
            ) from exc

    @application.post("/chat", response_model=WebChatResponse)
    async def public_web_chat(request: Request, response: Response) -> WebChatResponse:
        """Public web chat endpoint enforcing strict web identity restrictions and rate limits (§7.9)."""
        container = _get_container(request)
        correlation_id = getattr(request.state, "correlation_id", None)

        try:
            raw_body = await request.json()
        except Exception as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid JSON chat payload.",
            ) from exc

        if not isinstance(raw_body, dict):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Chat payload must be a JSON object.",
            )

        # Reject explicit web identity spoofing fields with 403 Forbidden.
        spoofed_keys = sorted(
            key for key in raw_body if str(key).strip().lower() in _SPOOFED_WEB_IDENTITY_KEYS
        )
        if spoofed_keys:
            container.telemetry.emit(
                "web_chat.identity_spoof_blocked",
                component="web.chat",
                status="blocked",
                level="WARNING",
                correlation_id=correlation_id,
                attributes={"spoofed_fields": spoofed_keys},
            )
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=(
                    "Web chat callers cannot override channel or supply verified customer "
                    f"identity fields: {', '.join(spoofed_keys)}."
                ),
            )

        try:
            chat_req = WebChatRequest.model_validate(raw_body)
        except WebIdentityRestrictionError as exc:
            container.telemetry.emit(
                "web_chat.identity_spoof_blocked",
                component="web.chat",
                status="blocked",
                level="WARNING",
                correlation_id=correlation_id,
                attributes={"reason": "forbidden_session_namespace"},
            )
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
        except ValidationError as exc:
            # Check if any nested Pydantic error originated from WebIdentityRestrictionError
            for err in exc.errors():
                msg = str(err.get("msg", ""))
                if "cannot use a privileged" in msg or "cannot impersonate a phone" in msg:
                    raise HTTPException(
                        status_code=status.HTTP_403_FORBIDDEN,
                        detail=msg,
                    ) from exc
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=exc.errors(include_context=False),
            ) from exc

        client_ip = resolve_client_ip(
            request,
            trust_proxy_headers=container.settings.trust_proxy_headers,
        )
        rate_session_key = chat_req.session_id or f"ip:{client_ip}"
        decision = container.chat_rate_limiter.check_and_consume(
            client_ip=client_ip,
            session_id=rate_session_key,
        )
        rate_headers = {
            "X-RateLimit-Limit": str(decision.limit),
            "X-RateLimit-Remaining": str(decision.remaining),
            "X-RateLimit-Reset": str(decision.reset_after_seconds),
        }
        if not decision.allowed:
            container.telemetry.emit(
                "web_chat.rate_limited",
                component="web.chat",
                status="throttled",
                level="WARNING",
                correlation_id=correlation_id,
                attributes={
                    "scope": decision.scope,
                    "limit": decision.limit,
                    "reset_after_seconds": decision.reset_after_seconds,
                },
            )
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=(
                    f"Web chat rate limit exceeded ({decision.scope} limit). "
                    f"Please retry after {decision.reset_after_seconds} seconds."
                ),
                headers={**rate_headers, "Retry-After": str(decision.reset_after_seconds)},
            )

        for hdr_name, hdr_val in rate_headers.items():
            response.headers[hdr_name] = hdr_val

        return container.web_chat_service.handle_chat(
            chat_req,
            client_ip=client_ip,
            correlation_id=correlation_id,
        )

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

        try:
            return container.webhook_processor.process_payload(
                payload,
                channel="whatsapp",
                signature_validated=signature_validated,
                correlation_id=correlation_id,
            )
        except WebhookDeliveryInProgressError as exc:
            raise HTTPException(
                status_code=exc.status_code,
                detail={
                    "message": exc.detail,
                    "in_progress_message_ids": exc.in_progress_message_ids,
                },
                headers={"Retry-After": "1"},
            ) from exc
        except WhatsAppSendError as exc:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail=f"Webhook outbound delivery failed; safe to retry: {exc}",
            ) from exc

    # --- Shielded Private Operational & Administrative Routes (/api/v1/*) ---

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
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)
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
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)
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
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)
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
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)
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
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="Provide either 'text' or 'interactive_id' for simulated inbound messages.",
            )

        try:
            result = container.webhook_processor.process_payload(
                meta_payload,
                channel="simulated",
                signature_validated=False,
                correlation_id=correlation_id,
            )
        except WebhookDeliveryInProgressError as exc:
            raise HTTPException(
                status_code=exc.status_code,
                detail={
                    "message": exc.detail,
                    "in_progress_message_ids": exc.in_progress_message_ids,
                },
                headers={"Retry-After": "1"},
            ) from exc
        except WhatsAppSendError as exc:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail=f"Simulated channel outbound delivery failed; safe to retry: {exc}",
            ) from exc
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
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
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

    @application.get("/api/v1/diagnostics/dummies")
    @application.get("/api/v1/dummies")
    def diagnostics_dummies(request: Request) -> dict[str, Any]:
        """Return runtime dummy registry and static codebase dummy scan report (§8)."""
        container = _get_container(request)
        report = scan_dummy_components(
            registry=container.dummy_registry,
            mode=container.settings.platform_boundary_mode,
        )
        return report.model_dump()

    @application.get("/api/v1/telemetry/status")
    def telemetry_status(
        request: Request,
        limit: int = Query(default=200, ge=1, le=1000),
    ) -> dict[str, Any]:
        """Inspect telemetry runtime status and aggregated metrics (§9)."""
        container = _get_container(request)
        events = container.state_store.list_telemetry_events(limit=limit)
        return {
            "status": container.telemetry.status(),
            "summary": summarize_telemetry_events(events),
        }

    @application.post("/api/v1/telemetry/toggle")
    def telemetry_toggle(
        payload: TelemetryToggleRequest,
        request: Request,
    ) -> dict[str, Any]:
        """Toggle runtime telemetry collection on/off without affecting separate chat logging (§9)."""
        container = _get_container(request)
        correlation_id = getattr(request.state, "correlation_id", None)
        updated = container.telemetry.set_enabled(
            payload.enabled,
            reason=payload.reason,
            correlation_id=correlation_id,
        )
        return {"status": updated}

    @application.get("/api/v1/diagnostics/chat-logs")
    def diagnostics_chat_logs(
        request: Request,
        session_id: str | None = Query(default=None),
        channel: str | None = Query(default=None),
        limit: int = Query(default=50, ge=1, le=200),
    ) -> dict[str, Any]:
        """Inspect separate chat log records isolated from operational telemetry (§9)."""
        container = _get_container(request)
        entries = container.state_store.list_chat_logs(
            session_id=session_id,
            channel=channel,
            limit=limit,
        )
        return {
            "chat_logger": container.chat_logger.status(),
            "count": len(entries),
            "entries": [entry.model_dump() for entry in entries],
        }

    @application.post("/api/v1/chat-logging/toggle")
    def chat_logging_toggle(
        payload: ChatLoggingToggleRequest,
        request: Request,
    ) -> dict[str, Any]:
        """Toggle separate chat logging independently of operational telemetry (§9)."""
        container = _get_container(request)
        updated = container.chat_logger.set_enabled(payload.enabled)
        return {"chat_logger": updated}

    return application


app = create_app()
