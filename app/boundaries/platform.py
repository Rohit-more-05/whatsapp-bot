"""Dummy platform boundaries enforcing clean isolation from external services.

All external platforms (outbound messaging channel, Tek Tranzit website integration,
and driver dispatch notifications) sit behind typed protocols. In ``dummy`` mode,
no outbound network calls are ever attempted; events are recorded locally in memory
and in SQLite ``platform_events`` for deterministic offline verification.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol

import httpx

from app.config import Settings
from app.models import BookingRecord, PlatformEvent
from app.state.sqlite_store import SQLiteStateStore
from app.telemetry import TelemetryRecorder


class LivePlatformBoundaryBlockedError(RuntimeError):
    """Raised if live external platform dispatch is invoked while dummy boundary is enforced."""


class OutboundChannelBoundary(Protocol):
    """Channel-neutral outbound messaging contract (implemented by dummy or Graph API v25.0)."""

    boundary_name: str
    is_dummy: bool

    def send_text(self, recipient: str, text: str, metadata: dict[str, Any] | None = None) -> PlatformEvent:
        ...

    def send_interactive(
        self,
        recipient: str,
        body_text: str,
        buttons: list[dict[str, str]],
        metadata: dict[str, Any] | None = None,
    ) -> PlatformEvent:
        ...

    def send_interactive_list(
        self,
        recipient: str,
        body_text: str,
        button_text: str,
        sections: list[dict[str, Any]],
        metadata: dict[str, Any] | None = None,
    ) -> PlatformEvent:
        ...

    def send_booking_confirmation(self, booking: BookingRecord) -> PlatformEvent:
        ...

    def mark_as_read(self, message_id: str) -> PlatformEvent:
        ...


class WebsiteIntegrationBoundary(Protocol):
    """Boundary for emitting booking and lead events to an external website/CMS."""

    boundary_name: str
    is_dummy: bool

    def emit_event(self, event_type: str, payload: dict[str, Any]) -> PlatformEvent:
        ...


class DispatchBoundary(Protocol):
    """Boundary for notifying assigned drivers or external fleet dispatch systems."""

    boundary_name: str
    is_dummy: bool

    def notify_driver_assignment(self, booking: BookingRecord) -> PlatformEvent:
        ...


class DummyChannelBoundary:
    """Offline/dummy channel adapter that records outbound replies without network I/O."""

    boundary_name = "channel_dummy"
    is_dummy = True

    def __init__(
        self,
        state_store: SQLiteStateStore | None = None,
        telemetry: TelemetryRecorder | None = None,
    ) -> None:
        self._state_store = state_store
        self._telemetry = telemetry
        self.sent_messages: list[PlatformEvent] = []

    def _record(self, event_type: str, payload: dict[str, Any]) -> PlatformEvent:
        if self._state_store is not None:
            event = self._state_store.record_platform_event(
                boundary=self.boundary_name,
                event_type=event_type,
                payload=payload,
                status="recorded_dummy",
            )
        else:
            event = PlatformEvent(
                event_id=f"pe_mem_{len(self.sent_messages) + 1}",
                boundary=self.boundary_name,
                event_type=event_type,
                payload=payload,
                status="recorded_dummy",
            )
        self.sent_messages.append(event)
        if self._telemetry is not None:
            self._telemetry.emit(
                f"boundary.{self.boundary_name}.{event_type}",
                component="boundary.channel",
                attributes={"recipient_phone": payload.get("recipient", ""), "dummy": True},
            )
        return event

    def send_text(
        self, recipient: str, text: str, metadata: dict[str, Any] | None = None
    ) -> PlatformEvent:
        return self._record(
            "outbound_text",
            {"recipient": recipient, "text": text, "metadata": metadata or {}},
        )

    def send_interactive(
        self,
        recipient: str,
        body_text: str,
        buttons: list[dict[str, str]],
        metadata: dict[str, Any] | None = None,
    ) -> PlatformEvent:
        return self._record(
            "outbound_interactive",
            {
                "recipient": recipient,
                "body_text": body_text,
                "buttons": buttons,
                "metadata": metadata or {},
            },
        )

    def send_interactive_list(
        self,
        recipient: str,
        body_text: str,
        button_text: str,
        sections: list[dict[str, Any]],
        metadata: dict[str, Any] | None = None,
    ) -> PlatformEvent:
        return self._record(
            "outbound_interactive_list",
            {
                "recipient": recipient,
                "body_text": body_text,
                "button_text": button_text,
                "sections": sections,
                "metadata": metadata or {},
            },
        )

    def send_booking_confirmation(self, booking: BookingRecord) -> PlatformEvent:
        return self._record(
            "booking_confirmation",
            {
                "recipient": booking.customer_phone,
                "booking_id": booking.booking_id,
                "vehicle_type": booking.vehicle_type.value,
                "estimated_fare_inr": booking.estimated_fare_inr,
                "driver_name": booking.driver_name,
                "vehicle_number": booking.vehicle_number,
                "pickup_location": booking.pickup_location,
                "dropoff_location": booking.dropoff_location,
                "pickup_time": booking.pickup_time,
            },
        )

    def mark_as_read(self, message_id: str) -> PlatformEvent:
        return self._record("mark_as_read", {"message_id": message_id})


class DummyWebsiteIntegrationBoundary:
    """Offline/dummy website event publisher preserving the website integration contract."""

    boundary_name = "website_dummy"
    is_dummy = True

    def __init__(
        self,
        state_store: SQLiteStateStore | None = None,
        telemetry: TelemetryRecorder | None = None,
    ) -> None:
        self._state_store = state_store
        self._telemetry = telemetry
        self.emitted_events: list[PlatformEvent] = []

    def emit_event(self, event_type: str, payload: dict[str, Any]) -> PlatformEvent:
        if self._state_store is not None:
            event = self._state_store.record_platform_event(
                boundary=self.boundary_name,
                event_type=event_type,
                payload=payload,
                status="recorded_dummy",
            )
        else:
            event = PlatformEvent(
                event_id=f"pe_web_{len(self.emitted_events) + 1}",
                boundary=self.boundary_name,
                event_type=event_type,
                payload=payload,
                status="recorded_dummy",
            )
        self.emitted_events.append(event)
        if self._telemetry is not None:
            self._telemetry.emit(
                f"boundary.website.{event_type}",
                component="boundary.website",
                attributes={"event_type": event_type, "dummy": True},
            )
        return event


class DummyDispatchBoundary:
    """Offline/dummy fleet dispatch adapter recording driver assignments locally."""

    boundary_name = "dispatch_dummy"
    is_dummy = True

    def __init__(
        self,
        state_store: SQLiteStateStore | None = None,
        telemetry: TelemetryRecorder | None = None,
    ) -> None:
        self._state_store = state_store
        self._telemetry = telemetry
        self.dispatched: list[PlatformEvent] = []

    def notify_driver_assignment(self, booking: BookingRecord) -> PlatformEvent:
        payload = {
            "booking_id": booking.booking_id,
            "driver_id": booking.driver_id,
            "driver_name": booking.driver_name,
            "vehicle_type": booking.vehicle_type.value,
            "vehicle_number": booking.vehicle_number,
            "pickup_location": booking.pickup_location,
            "dropoff_location": booking.dropoff_location,
            "pickup_time": booking.pickup_time,
        }
        if self._state_store is not None:
            event = self._state_store.record_platform_event(
                boundary=self.boundary_name,
                event_type="driver_assigned",
                payload=payload,
                status="recorded_dummy",
            )
        else:
            event = PlatformEvent(
                event_id=f"pe_dsp_{len(self.dispatched) + 1}",
                boundary=self.boundary_name,
                event_type="driver_assigned",
                payload=payload,
                status="recorded_dummy",
            )
        self.dispatched.append(event)
        if self._telemetry is not None:
            self._telemetry.emit(
                "boundary.dispatch.driver_assigned",
                component="boundary.dispatch",
                attributes={
                    "booking_id": booking.booking_id,
                    "driver_id": booking.driver_id,
                    "dummy": True,
                },
            )
        return event


@dataclass
class PlatformBoundaries:
    """Container bundling all external platform boundaries."""

    mode: str
    channel: OutboundChannelBoundary
    website: WebsiteIntegrationBoundary
    dispatch: DispatchBoundary

    def assert_live_allowed(self, action: str) -> None:
        """Guard preventing live external API execution while in dummy boundary mode."""
        if self.mode == "dummy":
            raise LivePlatformBoundaryBlockedError(
                f"Live external platform action '{action}' is blocked while "
                "PLATFORM_BOUNDARY_MODE=dummy."
            )


def build_platform_boundaries(
    settings: Settings,
    state_store: SQLiteStateStore | None = None,
    telemetry: TelemetryRecorder | None = None,
    *,
    channel: OutboundChannelBoundary | None = None,
    whatsapp_http_client: httpx.Client | None = None,
    whatsapp_transport: httpx.BaseTransport | None = None,
) -> PlatformBoundaries:
    """Build platform boundaries honoring the configured channel and boundary mode.

    When ``channel_mode == "whatsapp"`` and ``platform_boundary_mode == "live"``,
    constructs the Graph API v25.0 ``WhatsAppCloudAPISender``. In all simulated or
    dummy modes, constructs ``SimulatedChannel`` so no outbound network calls occur.
    """
    resolved_channel: OutboundChannelBoundary
    if channel is not None:
        resolved_channel = channel
    elif settings.channel_mode == "whatsapp" and settings.platform_boundary_mode == "live":
        from app.channels.whatsapp import WhatsAppCloudAPISender

        resolved_channel = WhatsAppCloudAPISender.from_settings(
            settings=settings,
            http_client=whatsapp_http_client,
            transport=whatsapp_transport,
            state_store=state_store,
            telemetry=telemetry,
        )
    else:
        from app.channels.simulated import SimulatedChannel

        resolved_channel = SimulatedChannel(
            api_version=settings.wa_api_version,
            state_store=state_store,
            telemetry=telemetry,
        )

    return PlatformBoundaries(
        mode=settings.platform_boundary_mode,
        channel=resolved_channel,
        website=DummyWebsiteIntegrationBoundary(state_store=state_store, telemetry=telemetry),
        dispatch=DummyDispatchBoundary(state_store=state_store, telemetry=telemetry),
    )
