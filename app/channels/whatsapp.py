"""Meta WhatsApp Cloud API (Graph API v25.0) signature checks, parser, and reply sender."""

from __future__ import annotations

import hashlib
import hmac
import re
import time
from collections.abc import Sequence
from typing import Any

import httpx

from app.channels.models import (
    InboundMessage,
    InteractiveButton,
    LocationPayload,
    ParsedWebhookBatch,
    WebhookStatusEvent,
)
from app.config import Settings
from app.models import BookingRecord, PlatformEvent
from app.state.sqlite_store import SQLiteStateStore
from app.telemetry import TelemetryRecorder

_NON_DIGIT_RE = re.compile(r"\D+")
RETRYABLE_STATUS_CODES = frozenset({408, 429, 500, 502, 503, 504})


class WhatsAppSendError(RuntimeError):
    """Base error raised when sending a message via Meta Graph API fails."""


class WhatsAppConfigurationError(WhatsAppSendError):
    """Raised when required WhatsApp Cloud API credentials are missing."""


class WhatsAppAPIError(WhatsAppSendError):
    """Raised when Meta Graph API returns an HTTP error response."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        error_code: int | None = None,
        error_subcode: int | None = None,
        fbtrace_id: str | None = None,
        response_data: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.error_code = error_code
        self.error_subcode = error_subcode
        self.fbtrace_id = fbtrace_id
        self.response_data = response_data or {}


def normalize_whatsapp_recipient(phone: str) -> str:
    """Normalize a phone number into Meta Cloud API digit format (no leading '+')."""
    digits = _NON_DIGIT_RE.sub("", str(phone).strip())
    if not digits:
        raise ValueError(f"Invalid WhatsApp recipient phone number: {phone!r}")
    return digits


def compute_meta_signature(raw_body: bytes, app_secret: str) -> str:
    """Compute Meta's ``X-Hub-Signature-256`` header value for raw payload bytes."""
    digest = hmac.new(app_secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def verify_meta_signature(
    raw_body: bytes,
    signature_header: str | None,
    app_secret: str,
) -> bool:
    """Constant-time validation of Meta's ``X-Hub-Signature-256`` header."""
    secret = app_secret.strip()
    if not secret:
        return True
    if not signature_header:
        return False
    cleaned = signature_header.strip()
    if not cleaned.lower().startswith("sha256="):
        return False
    provided = f"sha256={cleaned[7:].strip().lower()}"
    expected = compute_meta_signature(raw_body, secret)
    return hmac.compare_digest(provided, expected)


def parse_meta_webhook_payload(
    payload: dict[str, Any],
    *,
    channel: str = "whatsapp",
) -> ParsedWebhookBatch:
    """Parse a Meta WhatsApp Business Account webhook payload into messages and statuses."""
    if not isinstance(payload, dict):
        return ParsedWebhookBatch(object_type="", supported_object=False, ignored_changes=1)

    object_type = str(payload.get("object", "")).strip()
    if object_type != "whatsapp_business_account":
        return ParsedWebhookBatch(object_type=object_type, supported_object=False)

    entries = payload.get("entry")
    if not isinstance(entries, list):
        return ParsedWebhookBatch(object_type=object_type, supported_object=True, ignored_changes=1)

    messages: list[InboundMessage] = []
    statuses: list[WebhookStatusEvent] = []
    ignored_changes = 0

    for entry in entries:
        if not isinstance(entry, dict):
            ignored_changes += 1
            continue
        changes = entry.get("changes")
        if not isinstance(changes, list):
            ignored_changes += 1
            continue

        for change in changes:
            if not isinstance(change, dict):
                ignored_changes += 1
                continue
            field = change.get("field")
            value = change.get("value")
            if field != "messages" or not isinstance(value, dict):
                ignored_changes += 1
                continue

            metadata = value.get("metadata") if isinstance(value.get("metadata"), dict) else {}
            phone_number_id = str(metadata.get("phone_number_id", ""))

            contact_names = _extract_contact_names(value.get("contacts"))

            raw_statuses = value.get("statuses")
            if isinstance(raw_statuses, list):
                for raw_status in raw_statuses:
                    parsed_status = _parse_status_event(raw_status)
                    if parsed_status is not None:
                        statuses.append(parsed_status)
                    else:
                        ignored_changes += 1

            raw_messages = value.get("messages")
            if isinstance(raw_messages, list):
                for raw_msg in raw_messages:
                    parsed_msg = _parse_inbound_message(
                        raw_msg,
                        channel=channel,
                        contact_names=contact_names,
                        phone_number_id=phone_number_id,
                    )
                    if parsed_msg is not None:
                        messages.append(parsed_msg)
                    else:
                        ignored_changes += 1

    return ParsedWebhookBatch(
        object_type=object_type,
        supported_object=True,
        messages=messages,
        statuses=statuses,
        ignored_changes=ignored_changes,
    )


def _extract_contact_names(raw_contacts: Any) -> dict[str, str]:
    mapping: dict[str, str] = {}
    if not isinstance(raw_contacts, list):
        return mapping
    for contact in raw_contacts:
        if not isinstance(contact, dict):
            continue
        wa_id = str(contact.get("wa_id", "")).strip()
        profile = contact.get("profile")
        name = str(profile.get("name", "")).strip() if isinstance(profile, dict) else ""
        if wa_id and name:
            mapping[wa_id] = name
    return mapping


def _parse_status_event(raw_status: Any) -> WebhookStatusEvent | None:
    if not isinstance(raw_status, dict):
        return None
    message_id = str(raw_status.get("id", "")).strip()
    status_val = str(raw_status.get("status", "")).strip()
    if not message_id or not status_val:
        return None
    conversation = raw_status.get("conversation")
    conversation_id = (
        str(conversation.get("id"))
        if isinstance(conversation, dict) and conversation.get("id")
        else None
    )
    errors = raw_status.get("errors")
    return WebhookStatusEvent(
        message_id=message_id,
        recipient_id=str(raw_status.get("recipient_id", "")),
        status=status_val,
        timestamp=str(raw_status.get("timestamp", "")),
        conversation_id=conversation_id,
        errors=errors if isinstance(errors, list) else [],
    )


def _parse_inbound_message(
    raw_msg: Any,
    *,
    channel: str,
    contact_names: dict[str, str],
    phone_number_id: str,
) -> InboundMessage | None:
    if not isinstance(raw_msg, dict):
        return None
    message_id = str(raw_msg.get("id", "")).strip()
    sender_id = str(raw_msg.get("from", "")).strip()
    if not message_id or not sender_id:
        return None

    msg_type = str(raw_msg.get("type", "unknown")).strip().lower()
    text = ""
    interactive_id: str | None = None
    interactive_title: str | None = None
    location: LocationPayload | None = None

    if msg_type == "text":
        text_obj = raw_msg.get("text")
        if isinstance(text_obj, dict):
            text = str(text_obj.get("body", "")).strip()
    elif msg_type == "interactive":
        interactive_obj = raw_msg.get("interactive")
        if isinstance(interactive_obj, dict):
            i_type = str(interactive_obj.get("type", "")).strip().lower()
            if i_type == "button_reply" and isinstance(interactive_obj.get("button_reply"), dict):
                btn = interactive_obj["button_reply"]
                interactive_id = str(btn.get("id", "")).strip() or None
                interactive_title = str(btn.get("title", "")).strip() or None
                text = interactive_title or interactive_id or ""
            elif i_type == "list_reply" and isinstance(interactive_obj.get("list_reply"), dict):
                row = interactive_obj["list_reply"]
                interactive_id = str(row.get("id", "")).strip() or None
                interactive_title = str(row.get("title", "")).strip() or None
                text = interactive_title or interactive_id or ""
    elif msg_type == "button":
        button_obj = raw_msg.get("button")
        if isinstance(button_obj, dict):
            interactive_id = str(button_obj.get("payload", "")).strip() or None
            interactive_title = str(button_obj.get("text", "")).strip() or None
            text = interactive_title or interactive_id or ""
    elif msg_type == "location":
        loc_obj = raw_msg.get("location")
        if isinstance(loc_obj, dict):
            lat = loc_obj.get("latitude")
            lon = loc_obj.get("longitude")
            if lat is not None and lon is not None:
                location = LocationPayload(
                    latitude=float(lat),
                    longitude=float(lon),
                    name=str(loc_obj.get("name", "")).strip(),
                    address=str(loc_obj.get("address", "")).strip(),
                )
                text = location.name or location.address or f"{location.latitude},{location.longitude}"

    sender_name = contact_names.get(sender_id, "Guest")
    return InboundMessage(
        message_id=message_id,
        channel=channel,
        sender_id=sender_id,
        sender_name=sender_name,
        message_type=msg_type,
        text=text,
        interactive_id=interactive_id,
        interactive_title=interactive_title,
        location=location,
        timestamp=str(raw_msg.get("timestamp", "")),
        phone_number_id=phone_number_id,
        raw_payload=raw_msg,
    )


# --- Meta Graph API v25.0 Outbound Payload Builders ---


def build_text_payload(
    recipient: str,
    text: str,
    *,
    preview_url: bool = False,
    reply_to_message_id: str | None = None,
) -> dict[str, Any]:
    """Build a Meta Graph API v25.0 WhatsApp text message payload."""
    body = text.strip()
    if not body:
        raise ValueError("WhatsApp text message body must not be empty.")
    payload: dict[str, Any] = {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": normalize_whatsapp_recipient(recipient),
        "type": "text",
        "text": {
            "preview_url": preview_url,
            "body": body[:4096],
        },
    }
    if reply_to_message_id:
        payload["context"] = {"message_id": reply_to_message_id}
    return payload


def build_interactive_buttons_payload(
    recipient: str,
    body_text: str,
    buttons: Sequence[InteractiveButton | dict[str, str]],
    *,
    header_text: str | None = None,
    footer_text: str | None = None,
    reply_to_message_id: str | None = None,
) -> dict[str, Any]:
    """Build a Meta Graph API v25.0 interactive reply-button payload (1 to 3 buttons)."""
    body = body_text.strip()
    if not body:
        raise ValueError("Interactive button message body must not be empty.")
    if not buttons:
        raise ValueError("WhatsApp interactive button reply requires at least 1 button.")
    if len(buttons) > 3:
        raise ValueError("WhatsApp interactive button reply supports at most 3 buttons.")

    formatted_buttons: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for raw_btn in buttons:
        btn = (
            raw_btn
            if isinstance(raw_btn, InteractiveButton)
            else InteractiveButton.model_validate(raw_btn)
        )
        if btn.id in seen_ids:
            raise ValueError(f"Duplicate interactive button id: {btn.id!r}")
        seen_ids.add(btn.id)
        formatted_buttons.append(
            {
                "type": "reply",
                "reply": {
                    "id": btn.id,
                    "title": btn.title,
                },
            }
        )

    interactive: dict[str, Any] = {
        "type": "button",
        "body": {"text": body[:1024]},
        "action": {"buttons": formatted_buttons},
    }
    if header_text and header_text.strip():
        interactive["header"] = {"type": "text", "text": header_text.strip()[:60]}
    if footer_text and footer_text.strip():
        interactive["footer"] = {"text": footer_text.strip()[:60]}

    payload: dict[str, Any] = {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": normalize_whatsapp_recipient(recipient),
        "type": "interactive",
        "interactive": interactive,
    }
    if reply_to_message_id:
        payload["context"] = {"message_id": reply_to_message_id}
    return payload


def build_interactive_list_payload(
    recipient: str,
    body_text: str,
    button_text: str,
    sections: Sequence[dict[str, Any]],
    *,
    header_text: str | None = None,
    footer_text: str | None = None,
    reply_to_message_id: str | None = None,
) -> dict[str, Any]:
    """Build a Meta Graph API v25.0 interactive list message payload."""
    body = body_text.strip()
    if not body:
        raise ValueError("Interactive list message body must not be empty.")
    if not sections:
        raise ValueError("WhatsApp interactive list message requires at least 1 section.")

    formatted_sections: list[dict[str, Any]] = []
    total_rows = 0
    for section in sections:
        sec_title = str(section.get("title", "")).strip()
        raw_rows = section.get("rows")
        if not sec_title or not isinstance(raw_rows, list) or not raw_rows:
            raise ValueError("Each interactive list section requires a title and at least 1 row.")
        formatted_rows: list[dict[str, Any]] = []
        for row in raw_rows:
            row_id = str(row.get("id", "")).strip()
            row_title = str(row.get("title", "")).strip()
            row_desc = str(row.get("description", "")).strip()
            if not row_id or not row_title:
                raise ValueError("Each interactive list row requires non-empty 'id' and 'title'.")
            row_obj: dict[str, Any] = {
                "id": row_id[:200],
                "title": row_title[:24],
            }
            if row_desc:
                row_obj["description"] = row_desc[:72]
            formatted_rows.append(row_obj)
            total_rows += 1
        formatted_sections.append({"title": sec_title[:24], "rows": formatted_rows})

    if total_rows == 0 or total_rows > 10:
        raise ValueError(f"WhatsApp interactive list supports 1 to 10 total rows, got {total_rows}.")

    interactive: dict[str, Any] = {
        "type": "list",
        "body": {"text": body[:1024]},
        "action": {
            "button": (button_text.strip() or "Options")[:20],
            "sections": formatted_sections,
        },
    }
    if header_text and header_text.strip():
        interactive["header"] = {"type": "text", "text": header_text.strip()[:60]}
    if footer_text and footer_text.strip():
        interactive["footer"] = {"text": footer_text.strip()[:60]}

    payload: dict[str, Any] = {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": normalize_whatsapp_recipient(recipient),
        "type": "interactive",
        "interactive": interactive,
    }
    if reply_to_message_id:
        payload["context"] = {"message_id": reply_to_message_id}
    return payload


def format_booking_confirmation_text(booking: BookingRecord) -> str:
    """Format a structured WhatsApp booking confirmation body."""
    return (
        f"Booking Confirmed: {booking.booking_id}\n"
        f"Route: {booking.pickup_location} -> {booking.dropoff_location}\n"
        f"Pickup Time: {booking.pickup_time}\n"
        f"Cab: {booking.vehicle_type.value} ({booking.vehicle_number})\n"
        f"Driver: {booking.driver_name} ({booking.driver_phone})\n"
        f"Estimated Fare: {booking.currency} {booking.estimated_fare_inr:.2f}"
    )


def build_booking_confirmation_payload(
    booking: BookingRecord,
    *,
    include_buttons: bool = True,
) -> dict[str, Any]:
    """Build a Meta Graph API v25.0 booking confirmation payload with quick actions."""
    body_text = format_booking_confirmation_text(booking)
    if not include_buttons:
        return build_text_payload(booking.customer_phone, body_text)
    return build_interactive_buttons_payload(
        booking.customer_phone,
        body_text,
        buttons=[
            {"id": f"booking_status:{booking.booking_id}", "title": "Ride Status"},
            {"id": f"booking_cancel:{booking.booking_id}", "title": "Cancel Ride"},
            {"id": "action_menu", "title": "Main Menu"},
        ],
        header_text="Booking Confirmed",
        footer_text="Tek Tranzit 24/7 Cab Service",
    )


def build_mark_read_payload(message_id: str) -> dict[str, Any]:
    """Build a Meta Graph API v25.0 read receipt payload."""
    cleaned = message_id.strip()
    if not cleaned:
        raise ValueError("message_id must not be empty.")
    return {
        "messaging_product": "whatsapp",
        "status": "read",
        "message_id": cleaned,
    }


# --- Meta Graph API v25.0 Sender Implementing OutboundChannelBoundary ---


class WhatsAppCloudAPISender:
    """Graph API v25.0 outbound sender implementing ``OutboundChannelBoundary``."""

    boundary_name = "channel_whatsapp"
    is_dummy = False

    def __init__(
        self,
        *,
        access_token: str,
        phone_number_id: str,
        api_version: str = "v25.0",
        timeout_seconds: float = 10.0,
        max_retries: int = 2,
        retry_backoff_seconds: float = 0.25,
        http_client: httpx.Client | None = None,
        transport: httpx.BaseTransport | None = None,
        state_store: SQLiteStateStore | None = None,
        telemetry: TelemetryRecorder | None = None,
    ) -> None:
        self._access_token = access_token.strip()
        self.phone_number_id = phone_number_id.strip()
        cleaned_ver = api_version.strip() or "v25.0"
        self.api_version = cleaned_ver if cleaned_ver.startswith("v") else f"v{cleaned_ver}"
        self.timeout_seconds = timeout_seconds
        self.max_retries = max(0, max_retries)
        self.retry_backoff_seconds = max(0.0, retry_backoff_seconds)
        self._http_client = http_client
        self._transport = transport
        self._state_store = state_store
        self._telemetry = telemetry
        self.sent_messages: list[PlatformEvent] = []

    @classmethod
    def from_settings(
        cls,
        *,
        settings: Settings,
        http_client: httpx.Client | None = None,
        transport: httpx.BaseTransport | None = None,
        state_store: SQLiteStateStore | None = None,
        telemetry: TelemetryRecorder | None = None,
    ) -> WhatsAppCloudAPISender:
        return cls(
            access_token=settings.wa_token.get_secret_value(),
            phone_number_id=settings.wa_phone_number_id,
            api_version=settings.wa_api_version,
            http_client=http_client,
            transport=transport,
            state_store=state_store,
            telemetry=telemetry,
        )

    @property
    def messages_url(self) -> str:
        return f"https://graph.facebook.com/{self.api_version}/{self.phone_number_id}/messages"

    def _send_graph_request(self, graph_payload: dict[str, Any]) -> dict[str, Any]:
        if not self._access_token or not self.phone_number_id:
            raise WhatsAppConfigurationError(
                "Missing WhatsApp Cloud API credentials (WA_TOKEN and WA_PHONE_NUMBER_ID required)."
            )

        headers = {
            "Authorization": f"Bearer {self._access_token}",
            "Content-Type": "application/json",
        }

        last_exc: Exception | None = None
        for attempt in range(self.max_retries + 1):
            try:
                response = self._post(headers=headers, payload=graph_payload)
            except httpx.HTTPError as exc:
                last_exc = exc
                if attempt < self.max_retries:
                    if self.retry_backoff_seconds > 0:
                        time.sleep(self.retry_backoff_seconds * (attempt + 1))
                    continue
                raise WhatsAppSendError(
                    f"WhatsApp Graph API transport error after {attempt + 1} attempts: {exc}"
                ) from exc

            if 200 <= response.status_code < 300:
                decoded = _decode_json_dict(response)
                return decoded

            error_data = _decode_json_dict(response)
            err_obj = error_data.get("error") if isinstance(error_data.get("error"), dict) else {}
            error_code = err_obj.get("code") if isinstance(err_obj.get("code"), int) else None
            error_subcode = (
                err_obj.get("error_subcode")
                if isinstance(err_obj.get("error_subcode"), int)
                else None
            )
            fbtrace_id = (
                str(err_obj.get("fbtrace_id")) if err_obj.get("fbtrace_id") is not None else None
            )
            err_msg = str(err_obj.get("message") or f"HTTP {response.status_code}")

            if response.status_code in RETRYABLE_STATUS_CODES and attempt < self.max_retries:
                if self.retry_backoff_seconds > 0:
                    time.sleep(self.retry_backoff_seconds * (attempt + 1))
                continue

            raise WhatsAppAPIError(
                f"WhatsApp Graph API error (HTTP {response.status_code}, code={error_code}): {err_msg}",
                status_code=response.status_code,
                error_code=error_code,
                error_subcode=error_subcode,
                fbtrace_id=fbtrace_id,
                response_data=error_data,
            )

        raise WhatsAppSendError(f"WhatsApp Graph API send failed: {last_exc}")

    def _post(self, *, headers: dict[str, str], payload: dict[str, Any]) -> httpx.Response:
        if self._http_client is not None:
            return self._http_client.post(
                self.messages_url,
                headers=headers,
                json=payload,
                timeout=self.timeout_seconds,
            )
        client_kwargs: dict[str, Any] = {"timeout": self.timeout_seconds}
        if self._transport is not None:
            client_kwargs["transport"] = self._transport
        with httpx.Client(**client_kwargs) as client:
            return client.post(self.messages_url, headers=headers, json=payload)

    def _persist_event(
        self,
        event_type: str,
        payload: dict[str, Any],
        *,
        status: str,
    ) -> PlatformEvent:
        if self._state_store is not None:
            event = self._state_store.record_platform_event(
                boundary=self.boundary_name,
                event_type=event_type,
                payload=payload,
                status=status,
            )
        else:
            event = PlatformEvent(
                event_id=f"pe_wa_{len(self.sent_messages) + 1}",
                boundary=self.boundary_name,
                event_type=event_type,
                payload=payload,
                status=status,
            )
        self.sent_messages.append(event)
        return event

    def _dispatch(
        self,
        *,
        event_type: str,
        recipient: str,
        graph_payload: dict[str, Any],
        extra: dict[str, Any] | None = None,
    ) -> PlatformEvent:
        record: dict[str, Any] = {
            "recipient": recipient,
            "api_version": self.api_version,
            "endpoint": self.messages_url,
            "graph_payload": graph_payload,
        }
        if extra:
            record.update(extra)

        try:
            api_response = self._send_graph_request(graph_payload)
        except Exception as exc:
            record["error"] = str(exc)
            self._persist_event(event_type, record, status="failed_whatsapp")
            if self._telemetry is not None:
                self._telemetry.emit(
                    f"boundary.{self.boundary_name}.{event_type}",
                    component="boundary.channel.whatsapp",
                    status="error",
                    level="ERROR",
                    attributes={
                        "recipient_phone": recipient,
                        "api_version": self.api_version,
                        "error_type": type(exc).__name__,
                    },
                )
            raise

        wa_message_id = _extract_wa_message_id(api_response)
        record["wa_message_id"] = wa_message_id
        record["api_response"] = api_response
        event = self._persist_event(event_type, record, status="sent_whatsapp")
        if self._telemetry is not None:
            self._telemetry.emit(
                f"boundary.{self.boundary_name}.{event_type}",
                component="boundary.channel.whatsapp",
                attributes={
                    "recipient_phone": recipient,
                    "api_version": self.api_version,
                    "wa_message_id": wa_message_id,
                    "dummy": False,
                },
            )
        return event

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
        return self._dispatch(
            event_type="outbound_text",
            recipient=recipient,
            graph_payload=graph_payload,
            extra={"text": text, "metadata": meta},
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
        return self._dispatch(
            event_type="outbound_interactive",
            recipient=recipient,
            graph_payload=graph_payload,
            extra={"body_text": body_text, "buttons": buttons, "metadata": meta},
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
        return self._dispatch(
            event_type="outbound_interactive_list",
            recipient=recipient,
            graph_payload=graph_payload,
            extra={
                "body_text": body_text,
                "button_text": button_text,
                "sections": sections,
                "metadata": meta,
            },
        )

    def send_booking_confirmation(self, booking: BookingRecord) -> PlatformEvent:
        graph_payload = build_booking_confirmation_payload(booking, include_buttons=True)
        return self._dispatch(
            event_type="booking_confirmation",
            recipient=booking.customer_phone,
            graph_payload=graph_payload,
            extra={
                "booking_id": booking.booking_id,
                "vehicle_type": booking.vehicle_type.value,
                "estimated_fare_inr": booking.estimated_fare_inr,
                "driver_name": booking.driver_name,
                "vehicle_number": booking.vehicle_number,
                "pickup_location": booking.pickup_location,
                "dropoff_location": booking.dropoff_location,
                "pickup_time": booking.pickup_time,
                "confirmation_text": format_booking_confirmation_text(booking),
            },
        )

    def mark_as_read(self, message_id: str) -> PlatformEvent:
        graph_payload = build_mark_read_payload(message_id)
        return self._dispatch(
            event_type="mark_as_read",
            recipient="",
            graph_payload=graph_payload,
            extra={"message_id": message_id},
        )


def _decode_json_dict(response: httpx.Response) -> dict[str, Any]:
    try:
        decoded = response.json()
        return decoded if isinstance(decoded, dict) else {"raw": decoded}
    except ValueError:
        return {"raw": response.text}


def _extract_wa_message_id(api_response: dict[str, Any]) -> str | None:
    messages = api_response.get("messages")
    if isinstance(messages, list) and messages and isinstance(messages[0], dict):
        msg_id = messages[0].get("id")
        if isinstance(msg_id, str) and msg_id.strip():
            return msg_id.strip()
    return None
