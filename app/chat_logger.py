"""Separate structured chat logging pipeline isolated from operational telemetry (§9).

Chat logs capture conversational audit records in their own logger
(``tek_tranzit.chat_log``, non-propagating), their own JSONL file sink
(``data/logs/chat_transcripts.jsonl`` by default), and their own SQLite table
(``chat_logs``). Toggling operational telemetry on/off does NOT affect chat
logging, and vice versa.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import uuid
from pathlib import Path
from typing import Any, Literal

from app.models import ChatLogEntry, utc_now_iso
from app.state.sqlite_store import SQLiteStateStore
from app.telemetry import mask_phone, sanitize_attributes

_PHONE_TEXT_RE = re.compile(r"(?<!\w)(?:\+?\d[\d\-\s]{8,14}\d)(?!\w)")
_SECRET_TEXT_RE = re.compile(
    r"(?i)\b(bearer\s+[A-Za-z0-9._\-]+|sk-[A-Za-z0-9_\-]{8,}|AIza[A-Za-z0-9_\-]{12,}|EAAG[A-Za-z0-9_\-]{10,})\b"
)


def redact_chat_text(text: str) -> str:
    """Redact inline secret tokens and mask phone numbers inside logged chat text."""
    redacted = _SECRET_TEXT_RE.sub("[REDACTED_SECRET]", text)

    def _mask_match(match: re.Match[str]) -> str:
        raw = match.group(0)
        digits = "".join(ch for ch in raw if ch.isdigit())
        if len(digits) < 9:
            return raw
        return mask_phone(digits)

    return _PHONE_TEXT_RE.sub(_mask_match, redacted)


def _mask_session_for_log(session_id: str) -> str:
    if ":" not in session_id:
        digits = "".join(ch for ch in session_id if ch.isdigit())
        if len(digits) >= 8:
            return mask_phone(session_id)
        return session_id
    prefix, remainder = session_id.split(":", 1)
    digits = "".join(ch for ch in remainder if ch.isdigit())
    if len(digits) >= 8:
        return f"{prefix}:{mask_phone(remainder)}"
    return session_id


class ChatLogger:
    """Dedicated chat transcript logger separated from operational telemetry."""

    def __init__(
        self,
        *,
        enabled: bool = True,
        log_path: str | Path | None = None,
        store_in_sqlite: bool = True,
        state_store: SQLiteStateStore | None = None,
        redact_pii: bool = True,
        logger_name: str = "tek_tranzit.chat_log",
    ) -> None:
        self._lock = threading.RLock()
        self.enabled = enabled
        self.log_path = Path(log_path) if log_path is not None else None
        self.store_in_sqlite = store_in_sqlite
        self.state_store = state_store
        self.redact_pii = redact_pii
        self.logger_name = logger_name
        self._logger = logging.getLogger(logger_name)
        self._logger.propagate = False
        self.in_memory_entries: list[ChatLogEntry] = []
        self.dropped_while_disabled_count: int = 0
        self.last_toggled_at: str | None = None

    def set_enabled(self, enabled: bool) -> dict[str, Any]:
        with self._lock:
            self.enabled = bool(enabled)
            self.last_toggled_at = utc_now_iso()
            return self.status()

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "enabled": self.enabled,
                "separate_from_telemetry": True,
                "logger_name": self.logger_name,
                "log_path": str(self.log_path) if self.log_path is not None else None,
                "store_in_sqlite": self.store_in_sqlite,
                "redact_pii": self.redact_pii,
                "in_memory_count": len(self.in_memory_entries),
                "dropped_while_disabled_count": self.dropped_while_disabled_count,
                "last_toggled_at": self.last_toggled_at,
            }

    def log_message(
        self,
        *,
        session_id: str,
        channel: str,
        direction: Literal["inbound", "outbound"],
        role: Literal["user", "assistant", "system"],
        sender_id: str,
        content: str,
        message_type: str = "text",
        intent: str | None = None,
        correlation_id: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> ChatLogEntry | None:
        """Persist a single chat transcript entry separately from telemetry."""
        with self._lock:
            if not self.enabled:
                self.dropped_while_disabled_count += 1
                return None

            safe_content = redact_chat_text(content) if self.redact_pii else content
            entry = ChatLogEntry(
                log_id=f"chat_{uuid.uuid4().hex[:12]}",
                session_id=_mask_session_for_log(session_id),
                channel=channel,
                direction=direction,
                role=role,
                sender_masked=mask_phone(sender_id),
                message_type=message_type,
                content=safe_content,
                intent=intent,
                correlation_id=correlation_id,
                metadata=sanitize_attributes(metadata),
                created_at=utc_now_iso(),
            )
            self.in_memory_entries.append(entry)

            serialized = json.dumps(entry.model_dump(), sort_keys=True)
            self._logger.info(serialized)

            if self.log_path is not None:
                self.log_path.parent.mkdir(parents=True, exist_ok=True)
                with self.log_path.open("a", encoding="utf-8") as fh:
                    fh.write(serialized + "\n")

            if self.store_in_sqlite and self.state_store is not None:
                self.state_store.record_chat_log(entry)

            return entry
