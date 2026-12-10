"""Offline simulated WhatsApp channel for deterministic local verification."""

from __future__ import annotations

import time
import uuid
from typing import Any, Literal

from app.boundaries.platform import DummyChannelBoundary
from app.channels.whatsapp import (
    build_booking_confirmation_payload,
    build_interactive_buttons_payload,
    build_interactive_list_payload,
    build_mark_read_payload,
    build_text_payload,
    format_booking_confirmation_text,
    normalize_whatsapp_recipient,
)
from app.models import BookingRecord, PlatformEvent
from app.state.sqlite_store import SQLiteStateStore
from app.telemetry import TelemetryRecorder


class SimulatedChannel(DummyChannelBoundary):
    """Offline channel recording validated Graph API v25.0 payloads without network I/O.

    Preserves ``boundary_name = "channel_dummy"`` and ``is_dummy = True`` so existing
    dummy-boundary invariants remain intact while verifying exact Graph API v25.0
    message schemas offline.
    """

    boundary_name = "channel_dummy"
    is_dummy = True

    def __init__(
        self,
        *,
        api_version: str = "v25.0",
        state_store: SQLiteStateStore | None = None,
        telemetry: TelemetryRecorder | None = None,
    ) -> None:
        super().__init__(state_store=state_store, telemetry=telemetry)
        self.api_version = api_version

    def send_text(
        self,
        recipient: str,
        text: str,
        metadata: dict[str, Any] | None = None,
    ) -> PlatformEvent:
        meta = metadata or {}
        graph_payload = build_text_payload(
            recipient,
            text,
            preview_url=bool(meta.get("preview_url", False)),
            reply_to_message_id=meta.get("reply_to_message_id"),
        )
        return self._record(
            "outbound_text",
            {
                "recipient": recipient,
                "text": text,
                "api_version": self.api_version,
                "graph_payload": graph_payload,
                "metadata": meta,
            },
        )

    def send_interactive(
        self,
        recipient: str,
        body_text: str,
        buttons: list[dict[str, str]],
        metadata: dict[str, Any] | None = None,
    ) -> PlatformEvent:
        meta = metadata or {}
        graph_payload = build_interactive_buttons_payload(
            recipient,
            body_text,
            buttons,
            header_text=meta.get("header_text"),
            footer_text=meta.get("footer_text"),
            reply_to_message_id=meta.get("reply_to_message_id"),
        )
        return self._record(
            "outbound_interactive",
            {
                "recipient": recipient,
                "body_text": body_text,
                "buttons": buttons,
                "api_version": self.api_version,
                "graph_payload": graph_payload,
                "metadata": meta,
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
        meta = metadata or {}
        graph_payload = build_interactive_list_payload(
            recipient,
            body_text,
            button_text,
            sections,
            header_text=meta.get("header_text"),
            footer_text=meta.get("footer_text"),
            reply_to_message_id=meta.get("reply_to_message_id"),
        )
        return self._record(
            "outbound_interactive_list",
            {
                "recipient": recipient,
                "body_text": body_text,
                "button_text": button_text,
                "sections": sections,
                "api_version": self.api_version,
                "graph_payload": graph_payload,
                "metadata": meta,
            },
        )

    def send_booking_confirmation(self, booking: BookingRecord) -> PlatformEvent:
        graph_payload = build_booking_confirmation_payload(booking, include_buttons=True)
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
                "confirmation_text": format_booking_confirmation_text(booking),
                "api_version": self.api_version,
                "graph_payload": graph_payload,
            },
        )

    def mark_as_read(self, message_id: str) -> PlatformEvent:
        graph_payload = build_mark_read_payload(message_id)
        return self._record(
            "mark_as_read",
            {
                "message_id": message_id,
                "api_version": self.api_version,
                "graph_payload": graph_payload,
            },
        )

    def list_outbox(
        self,
        *,
        recipient: str | None = None,
        limit: int = 50,
    ) -> list[PlatformEvent]:
        """Return recorded outbound events, optionally filtered by recipient phone."""
        events = list(self.sent_messages)
        if recipient is not None and recipient.strip():
            normalized = normalize_whatsapp_recipient(recipient)
            filtered: list[PlatformEvent] = []
            for ev in events:
                raw_recipient = str(ev.payload.get("recipient", "")).strip()
                if not raw_recipient:
                    continue
                try:
                    if normalize_whatsapp_recipient(raw_recipient) == normalized:
                        filtered.append(ev)
                except ValueError:
                    continue
            events = filtered
        return events[-limit:]

    def clear_outbox(self) -> None:
        """Clear the in-memory outbox buffer (SQLite audit records remain intact)."""
        self.sent_messages.clear()


def build_simulated_text_webhook(
    *,
    sender_phone: str,
    text: str,
    sender_name: str = "Simulated Rider",
    message_id: str | None = None,
    phone_number_id: str = "simulated_phone_number_id",
) -> dict[str, Any]:
    """Construct a Meta WhatsApp webhook envelope for a simulated inbound text message."""
    wa_id = normalize_whatsapp_recipient(sender_phone)
    msg_id = (message_id or "").strip() or f"wamid.sim.{uuid.uuid4().hex[:12]}"
    return {
        "object": "whatsapp_business_account",
        "entry": [
            {
                "id": "simulated_waba_id",
                "changes": [
                    {
                        "field": "messages",
                        "value": {
                            "messaging_product": "whatsapp",
                            "metadata": {
                                "display_phone_number": "15550000000",
                                "phone_number_id": phone_number_id,
                            },
                            "contacts": [
                                {
                                    "profile": {"name": sender_name},
                                    "wa_id": wa_id,
                                }
                            ],
                            "messages": [
                                {
                                    "from": wa_id,
                                    "id": msg_id,
                                    "timestamp": str(int(time.time())),
                                    "type": "text",
                                    "text": {"body": text},
                                }
                            ],
                        },
                    }
                ],
            }
        ],
    }


def build_simulated_interactive_webhook(
    *,
    sender_phone: str,
    interactive_id: str,
    interactive_title: str,
    interactive_type: Literal["button_reply", "list_reply"] = "button_reply",
    sender_name: str = "Simulated Rider",
    message_id: str | None = None,
    phone_number_id: str = "simulated_phone_number_id",
) -> dict[str, Any]:
    """Construct a Meta WhatsApp webhook envelope for a simulated interactive reply."""
    wa_id = normalize_whatsapp_recipient(sender_phone)
    msg_id = (message_id or "").strip() or f"wamid.sim.{uuid.uuid4().hex[:12]}"
    return {
        "object": "whatsapp_business_account",
        "entry": [
            {
                "id": "simulated_waba_id",
                "changes": [
                    {
                        "field": "messages",
                        "value": {
                            "messaging_product": "whatsapp",
                            "metadata": {
                                "display_phone_number": "15550000000",
                                "phone_number_id": phone_number_id,
                            },
                            "contacts": [
                                {
                                    "profile": {"name": sender_name},
                                    "wa_id": wa_id,
                                }
                            ],
                            "messages": [
                                {
                                    "from": wa_id,
                                    "id": msg_id,
                                    "timestamp": str(int(time.time())),
                                    "type": "interactive",
                                    "interactive": {
                                        "type": interactive_type,
                                        interactive_type: {
                                            "id": interactive_id,
                                            "title": interactive_title,
                                        },
                                    },
                                }
                            ],
                        },
                    }
                ],
            }
        ],
    }


def build_simulated_status_webhook(
    *,
    message_id: str,
    status: str = "delivered",
    recipient_id: str = "919876543210",
    phone_number_id: str = "simulated_phone_number_id",
) -> dict[str, Any]:
    """Construct a Meta WhatsApp webhook envelope for a status-only delivery event."""
    return {
        "object": "whatsapp_business_account",
        "entry": [
            {
                "id": "simulated_waba_id",
                "changes": [
                    {
                        "field": "messages",
                        "value": {
                            "messaging_product": "whatsapp",
                            "metadata": {
                                "display_phone_number": "15550000000",
                                "phone_number_id": phone_number_id,
                            },
                            "statuses": [
                                {
                                    "id": message_id,
                                    "status": status,
                                    "timestamp": str(int(time.time())),
                                    "recipient_id": normalize_whatsapp_recipient(recipient_id),
                                }
                            ],
                        },
                    }
                ],
            }
        ],
    }
