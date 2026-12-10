"""Typed models for Meta WhatsApp webhooks, interactive replies, and simulated channels."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field


class LocationPayload(BaseModel):
    """Geographic location pin received in a WhatsApp message."""

    latitude: float
    longitude: float
    name: str = ""
    address: str = ""


class InboundMessage(BaseModel):
    """Channel-neutral representation of a single inbound customer message."""

    message_id: str = Field(min_length=1)
    channel: str = "whatsapp"
    sender_id: str = Field(min_length=1)
    sender_name: str = "Guest"
    message_type: str = "text"
    text: str = ""
    interactive_id: str | None = None
    interactive_title: str | None = None
    location: LocationPayload | None = None
    timestamp: str = ""
    phone_number_id: str = ""
    raw_payload: dict[str, Any] = Field(default_factory=dict)


class WebhookStatusEvent(BaseModel):
    """Parsed Meta WhatsApp outbound delivery/read status notification."""

    message_id: str
    recipient_id: str = ""
    status: str
    timestamp: str = ""
    conversation_id: str | None = None
    errors: list[dict[str, Any]] = Field(default_factory=list)


class ParsedWebhookBatch(BaseModel):
    """Structured extraction result for a Meta webhook POST payload."""

    object_type: str = ""
    supported_object: bool = True
    messages: list[InboundMessage] = Field(default_factory=list)
    statuses: list[WebhookStatusEvent] = Field(default_factory=list)
    ignored_changes: int = 0


class InteractiveButton(BaseModel):
    """WhatsApp Graph API v25.0 interactive reply button."""

    id: str = Field(min_length=1, max_length=256)
    title: str = Field(min_length=1, max_length=20)


class InteractiveListRow(BaseModel):
    """WhatsApp Graph API v25.0 interactive list row."""

    id: str = Field(min_length=1, max_length=200)
    title: str = Field(min_length=1, max_length=24)
    description: str = Field(default="", max_length=72)


class InteractiveListSection(BaseModel):
    """WhatsApp Graph API v25.0 interactive list section."""

    title: str = Field(min_length=1, max_length=24)
    rows: list[InteractiveListRow] = Field(min_length=1, max_length=10)


class WebhookProcessingResult(BaseModel):
    """Summary returned by POST /webhook and simulated channel inbound endpoints."""

    status: str = "ok"
    channel: str = "whatsapp"
    signature_validated: bool = False
    received_messages: int = 0
    processed_messages: int = 0
    duplicate_messages: int = 0
    in_progress_messages: int = 0
    status_events: int = 0
    replies_sent: int = 0
    ignored_changes: int = 0
    reason: str = ""
    message_ids: list[str] = Field(default_factory=list)
    duplicate_message_ids: list[str] = Field(default_factory=list)
    in_progress_message_ids: list[str] = Field(default_factory=list)
    reply_event_ids: list[str] = Field(default_factory=list)
