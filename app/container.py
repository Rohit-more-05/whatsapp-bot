"""Dependency container wiring configuration, storage, state, boundaries, and telemetry."""

from __future__ import annotations

from dataclasses import dataclass

import httpx

from app.boundaries.platform import (
    OutboundChannelBoundary,
    PlatformBoundaries,
    build_platform_boundaries,
)
from app.channels.webhook import (
    DefaultTekTranzitMessageHandler,
    InboundMessageHandler,
    WebhookProcessor,
)
from app.config import Settings
from app.data.csv_store import CSVDataStore
from app.data.sheets_sync import SheetsClientProtocol, SheetsSyncService
from app.engine import (
    GeminiBookingFAQEngine,
    GeminiInboundMessageHandler,
    GeminiModelProtocol,
    GoogleGenAIClient,
)
from app.state.sqlite_store import SQLiteStateStore
from app.telemetry import TelemetryRecorder


@dataclass
class AppContainer:
    """Central service container attached to ``app.state.container``."""

    settings: Settings
    state_store: SQLiteStateStore
    telemetry: TelemetryRecorder
    boundaries: PlatformBoundaries
    sheets_sync: SheetsSyncService
    data_store: CSVDataStore
    conversation_engine: GeminiBookingFAQEngine
    message_handler: InboundMessageHandler
    webhook_processor: WebhookProcessor

    def startup(self) -> None:
        """Initialize SQLite state and seed offline CSV storage if configured."""
        self.state_store.initialize()
        seed_result: dict[str, str] = {}
        if self.settings.auto_seed_csv:
            seed_result = self.data_store.ensure_seeded(force=False)
        self.telemetry.emit(
            "app.startup",
            component="app.container",
            attributes={
                "app_env": self.settings.app_env,
                "channel_mode": self.settings.channel_mode,
                "platform_boundary_mode": self.settings.platform_boundary_mode,
                "google_sheets_sync_enabled": self.settings.google_sheets_sync_enabled,
                "seed_result": seed_result,
            },
        )

    def shutdown(self) -> None:
        """Close owned channel transport resources and emit graceful shutdown telemetry."""
        close_fn = getattr(self.boundaries.channel, "close", None)
        if callable(close_fn):
            close_fn()
        self.telemetry.emit(
            "app.shutdown",
            component="app.container",
            attributes={"app_env": self.settings.app_env},
        )


def build_container(
    settings: Settings,
    *,
    sheets_client: SheetsClientProtocol | None = None,
    channel: OutboundChannelBoundary | None = None,
    whatsapp_http_client: httpx.Client | None = None,
    whatsapp_transport: httpx.BaseTransport | None = None,
    gemini_client: GeminiModelProtocol | None = None,
    use_gemini_handler: bool | None = None,
    message_handler: InboundMessageHandler | None = None,
) -> AppContainer:
    """Construct a fully wired AppContainer from typed Settings."""
    state_store = SQLiteStateStore(settings.sqlite_db_path)
    telemetry = TelemetryRecorder(
        enabled=settings.telemetry_enabled,
        store_in_sqlite=settings.telemetry_store_in_sqlite,
        state_store=state_store,
    )
    boundaries = build_platform_boundaries(
        settings=settings,
        state_store=state_store,
        telemetry=telemetry,
        channel=channel,
        whatsapp_http_client=whatsapp_http_client,
        whatsapp_transport=whatsapp_transport,
    )
    sheets_sync = SheetsSyncService.from_settings(
        settings=settings,
        client=sheets_client,
        telemetry=telemetry,
    )
    data_store = CSVDataStore(
        data_dir=settings.data_dir,
        state_store=state_store,
        sheets_sync=sheets_sync,
        boundaries=boundaries,
        telemetry=telemetry,
        auto_seed=settings.auto_seed_csv,
    )
    resolved_model: GeminiModelProtocol = (
        gemini_client
        if gemini_client is not None
        else GoogleGenAIClient.from_settings(settings, boundaries=boundaries)
    )
    conversation_engine = GeminiBookingFAQEngine(
        model=resolved_model,
        data_store=data_store,
        state_store=state_store,
        boundaries=boundaries,
        telemetry=telemetry,
        temperature=settings.gemini_temperature,
        max_tool_rounds=settings.gemini_max_tool_rounds,
        history_limit=settings.conversation_history_limit,
    )
    should_use_gemini_handler = (
        use_gemini_handler
        if use_gemini_handler is not None
        else (
            gemini_client is not None
            or (settings.platform_boundary_mode == "live" and settings.has_gemini_credentials)
        )
    )
    if message_handler is not None:
        resolved_handler: InboundMessageHandler = message_handler
    elif should_use_gemini_handler:
        resolved_handler = GeminiInboundMessageHandler(
            engine=conversation_engine,
            channel=boundaries.channel,
            telemetry=telemetry,
        )
    else:
        resolved_handler = DefaultTekTranzitMessageHandler(
            data_store=data_store,
            state_store=state_store,
            channel=boundaries.channel,
            telemetry=telemetry,
        )
    webhook_processor = WebhookProcessor(
        settings=settings,
        state_store=state_store,
        handler=resolved_handler,
        telemetry=telemetry,
    )
    return AppContainer(
        settings=settings,
        state_store=state_store,
        telemetry=telemetry,
        boundaries=boundaries,
        sheets_sync=sheets_sync,
        data_store=data_store,
        conversation_engine=conversation_engine,
        message_handler=resolved_handler,
        webhook_processor=webhook_processor,
    )
