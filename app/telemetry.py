"""Structured, secret-safe telemetry recording for Tek Tranzit."""

from __future__ import annotations

import json
import logging
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from app.models import TelemetryEvent, utc_now_iso
from app.state.sqlite_store import SQLiteStateStore

SENSITIVE_KEY_TOKENS = (
    "token",
    "secret",
    "api_key",
    "apikey",
    "password",
    "authorization",
    "authtoken",
    "credential",
    "private_key",
)

PHONE_KEY_TOKENS = ("phone", "wa_id", "customer_id", "msisdn")


def mask_phone(phone: str) -> str:
    """Mask all but the last 4 characters of a phone/WhatsApp number."""
    cleaned = str(phone).strip()
    if len(cleaned) <= 4:
        return "****"
    return f"{'*' * (len(cleaned) - 4)}{cleaned[-4:]}"


def sanitize_attributes(data: dict[str, Any] | None) -> dict[str, Any]:
    """Recursively redact secrets and mask phone numbers in telemetry attributes."""
    if not data:
        return {}
    sanitized: dict[str, Any] = {}
    for key, value in data.items():
        lower_key = str(key).lower()
        if any(token in lower_key for token in SENSITIVE_KEY_TOKENS):
            sanitized[key] = "[REDACTED]"
        elif isinstance(value, dict):
            sanitized[key] = sanitize_attributes(value)
        elif isinstance(value, list):
            sanitized[key] = [
                sanitize_attributes(item) if isinstance(item, dict) else item
                for item in value
            ]
        elif any(token in lower_key for token in PHONE_KEY_TOKENS) and isinstance(value, str):
            sanitized[key] = mask_phone(value)
        else:
            sanitized[key] = value
    return sanitized


class TelemetryRecorder:
    """Emits structured JSON logs and optionally persists telemetry events to SQLite."""

    def __init__(
        self,
        *,
        enabled: bool = True,
        store_in_sqlite: bool = True,
        state_store: SQLiteStateStore | None = None,
        logger_name: str = "tek_tranzit.telemetry",
    ) -> None:
        self.enabled = enabled
        self.store_in_sqlite = store_in_sqlite
        self.state_store = state_store
        self._logger = logging.getLogger(logger_name)
        self.in_memory_events: list[TelemetryEvent] = []

    def emit(
        self,
        event_name: str,
        *,
        component: str,
        status: str = "ok",
        level: str = "INFO",
        correlation_id: str | None = None,
        duration_ms: float | None = None,
        attributes: dict[str, Any] | None = None,
    ) -> TelemetryEvent | None:
        if not self.enabled:
            return None

        event = TelemetryEvent(
            event_id=f"tel_{uuid.uuid4().hex[:12]}",
            event_name=event_name,
            level=level.upper(),
            correlation_id=correlation_id,
            component=component,
            status=status,
            duration_ms=round(duration_ms, 3) if duration_ms is not None else None,
            attributes=sanitize_attributes(attributes),
            created_at=utc_now_iso(),
        )
        self.in_memory_events.append(event)

        log_level = getattr(logging, event.level, logging.INFO)
        self._logger.log(log_level, json.dumps(event.model_dump(), sort_keys=True))

        if self.store_in_sqlite and self.state_store is not None:
            self.state_store.record_telemetry(event)

        return event

    @contextmanager
    def span(
        self,
        event_name: str,
        *,
        component: str,
        correlation_id: str | None = None,
        attributes: dict[str, Any] | None = None,
    ) -> Iterator[dict[str, Any]]:
        """Measure operation latency and emit a telemetry event on completion or error."""
        span_attrs: dict[str, Any] = dict(attributes or {})
        start = time.perf_counter()
        try:
            yield span_attrs
        except Exception as exc:
            elapsed_ms = (time.perf_counter() - start) * 1000.0
            span_attrs["error_type"] = type(exc).__name__
            span_attrs["error_message"] = str(exc)
            self.emit(
                event_name,
                component=component,
                status="error",
                level="ERROR",
                correlation_id=correlation_id,
                duration_ms=elapsed_ms,
                attributes=span_attrs,
            )
            raise
        else:
            elapsed_ms = (time.perf_counter() - start) * 1000.0
            self.emit(
                event_name,
                component=component,
                status="ok",
                level="INFO",
                correlation_id=correlation_id,
                duration_ms=elapsed_ms,
                attributes=span_attrs,
            )
