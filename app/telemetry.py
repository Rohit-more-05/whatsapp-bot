"""Structured, secret-safe telemetry recording for Tek Tranzit."""

from __future__ import annotations

import json
import logging
import threading
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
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
    """Emits structured JSON logs and optionally persists telemetry events to SQLite/JSONL.

    Supports thread-safe runtime toggling (§9) while remaining strictly separate from
    chat transcript logging (``ChatLogger``).
    """

    def __init__(
        self,
        *,
        enabled: bool = True,
        store_in_sqlite: bool = True,
        state_store: SQLiteStateStore | None = None,
        write_jsonl: bool = False,
        jsonl_path: str | Path | None = None,
        logger_name: str = "tek_tranzit.telemetry",
    ) -> None:
        self._lock = threading.RLock()
        self.enabled = enabled
        self.store_in_sqlite = store_in_sqlite
        self.state_store = state_store
        self.write_jsonl = write_jsonl
        self.jsonl_path = Path(jsonl_path) if jsonl_path is not None else None
        self.logger_name = logger_name
        self._logger = logging.getLogger(logger_name)
        self.in_memory_events: list[TelemetryEvent] = []
        self.dropped_while_disabled_count: int = 0
        self.last_toggled_at: str | None = None

    def set_enabled(
        self,
        enabled: bool,
        *,
        reason: str = "",
        correlation_id: str | None = None,
    ) -> dict[str, Any]:
        """Enable or disable telemetry recording at runtime and emit a transition marker."""
        target = bool(enabled)
        with self._lock:
            previous = self.enabled
            now = utc_now_iso()
            if previous and not target:
                # Record the disabling transition while still enabled, then turn off.
                self._emit_unlocked(
                    "telemetry.toggled",
                    component="app.telemetry",
                    correlation_id=correlation_id,
                    attributes={"previous": True, "enabled": False, "reason": reason},
                )
                self.enabled = False
                self.last_toggled_at = now
            elif not previous and target:
                self.enabled = True
                self.last_toggled_at = now
                self._emit_unlocked(
                    "telemetry.toggled",
                    component="app.telemetry",
                    correlation_id=correlation_id,
                    attributes={"previous": False, "enabled": True, "reason": reason},
                )
            else:
                self.last_toggled_at = now
            return self.status()

    def toggle(self, *, reason: str = "", correlation_id: str | None = None) -> bool:
        """Flip runtime telemetry enabled state and return the new boolean value."""
        with self._lock:
            self.set_enabled(not self.enabled, reason=reason, correlation_id=correlation_id)
            return self.enabled

    def status(self) -> dict[str, Any]:
        """Return current telemetry configuration and counters."""
        with self._lock:
            return {
                "enabled": self.enabled,
                "store_in_sqlite": self.store_in_sqlite,
                "write_jsonl": self.write_jsonl,
                "jsonl_path": str(self.jsonl_path) if self.jsonl_path is not None else None,
                "logger_name": self.logger_name,
                "in_memory_count": len(self.in_memory_events),
                "dropped_while_disabled_count": self.dropped_while_disabled_count,
                "last_toggled_at": self.last_toggled_at,
            }

    def _emit_unlocked(
        self,
        event_name: str,
        *,
        component: str,
        status: str = "ok",
        level: str = "INFO",
        correlation_id: str | None = None,
        duration_ms: float | None = None,
        attributes: dict[str, Any] | None = None,
    ) -> TelemetryEvent:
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

        serialized = json.dumps(event.model_dump(), sort_keys=True)
        log_level = getattr(logging, event.level, logging.INFO)
        self._logger.log(log_level, serialized)

        if self.write_jsonl and self.jsonl_path is not None:
            self.jsonl_path.parent.mkdir(parents=True, exist_ok=True)
            with self.jsonl_path.open("a", encoding="utf-8") as fh:
                fh.write(serialized + "\n")

        if self.store_in_sqlite and self.state_store is not None:
            self.state_store.record_telemetry(event)

        return event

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
        with self._lock:
            if not self.enabled:
                self.dropped_while_disabled_count += 1
                return None
            return self._emit_unlocked(
                event_name,
                component=component,
                status=status,
                level=level,
                correlation_id=correlation_id,
                duration_ms=duration_ms,
                attributes=attributes,
            )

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
