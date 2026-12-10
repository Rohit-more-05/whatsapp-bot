"""SQLite-backed operational state store for deduplication, memory, events, and telemetry."""

from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from app.models import (
    BookingRecord,
    ConversationTurn,
    PlatformEvent,
    TelemetryEvent,
    utc_now_iso,
)

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS processed_messages (
    message_id TEXT PRIMARY KEY,
    channel TEXT NOT NULL,
    sender_id TEXT NOT NULL,
    payload_hash TEXT NOT NULL DEFAULT '',
    received_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS conversation_sessions (
    session_id TEXT PRIMARY KEY,
    channel TEXT NOT NULL,
    customer_id TEXT NOT NULL,
    state_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS conversation_turns (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    role TEXT NOT NULL,
    content TEXT NOT NULL,
    metadata_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    FOREIGN KEY(session_id) REFERENCES conversation_sessions(session_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_conversation_turns_session
    ON conversation_turns(session_id, id);

CREATE TABLE IF NOT EXISTS booking_idempotency (
    idempotency_key TEXT PRIMARY KEY,
    booking_id TEXT NOT NULL,
    booking_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS platform_events (
    event_id TEXT PRIMARY KEY,
    boundary TEXT NOT NULL,
    event_type TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    status TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_platform_events_boundary
    ON platform_events(boundary, created_at);

CREATE TABLE IF NOT EXISTS telemetry_events (
    event_id TEXT PRIMARY KEY,
    event_name TEXT NOT NULL,
    level TEXT NOT NULL,
    correlation_id TEXT,
    component TEXT NOT NULL,
    status TEXT NOT NULL,
    duration_ms REAL,
    attributes_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_telemetry_events_name
    ON telemetry_events(event_name, created_at);
"""


class SQLiteStateStore:
    """Thread-safe SQLite store (WAL mode) for Tek Tranzit operational state."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self._lock = threading.RLock()
        self._initialized = False

    def initialize(self) -> None:
        """Create parent directories and initialize SQLite schema in WAL mode."""
        with self._lock:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            with self._connect() as conn:
                conn.executescript(SCHEMA_SQL)
            self._initialized = True

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=10.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            conn.execute("PRAGMA foreign_keys=ON;")
            conn.execute("PRAGMA busy_timeout=5000;")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def ping(self) -> bool:
        """Verify database reachability."""
        with self._lock:
            if not self._initialized:
                self.initialize()
            with self._connect() as conn:
                row = conn.execute("SELECT 1 AS ok").fetchone()
                return bool(row and row["ok"] == 1)

    # --- Webhook / Message Deduplication ---

    def mark_message_processed(
        self,
        message_id: str,
        channel: str,
        sender_id: str,
        payload_hash: str = "",
    ) -> bool:
        """Record a message ID atomically.

        Returns ``True`` if this is the first time the message was seen,
        or ``False`` if it was already processed (duplicate delivery).
        """
        with self._lock, self._connect() as conn:
            cursor = conn.execute(
                """
                    INSERT OR IGNORE INTO processed_messages
                        (message_id, channel, sender_id, payload_hash, received_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                (message_id, channel, sender_id, payload_hash, utc_now_iso()),
            )
            return cursor.rowcount == 1

    def is_message_processed(self, message_id: str) -> bool:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM processed_messages WHERE message_id = ?",
                (message_id,),
            ).fetchone()
            return row is not None

    # --- Conversation Sessions & Memory ---

    def upsert_session(
        self,
        session_id: str,
        channel: str,
        customer_id: str,
        state: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        now = utc_now_iso()
        state_dict = state if state is not None else {}
        with self._lock, self._connect() as conn:
            existing = conn.execute(
                "SELECT state_json FROM conversation_sessions WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            if existing is None:
                conn.execute(
                    """
                        INSERT INTO conversation_sessions
                            (session_id, channel, customer_id, state_json, created_at, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?)
                        """,
                    (
                        session_id,
                        channel,
                        customer_id,
                        json.dumps(state_dict, sort_keys=True),
                        now,
                        now,
                    ),
                )
                return state_dict
            merged = json.loads(existing["state_json"])
            merged.update(state_dict)
            conn.execute(
                """
                    UPDATE conversation_sessions
                    SET state_json = ?, updated_at = ?
                    WHERE session_id = ?
                    """,
                (json.dumps(merged, sort_keys=True), now, session_id),
            )
            return merged

    def get_session_state(self, session_id: str) -> dict[str, Any] | None:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT state_json FROM conversation_sessions WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            if row is None:
                return None
            return json.loads(row["state_json"])

    def append_turn(
        self,
        session_id: str,
        channel: str,
        customer_id: str,
        role: str,
        content: str,
        metadata: dict[str, Any] | None = None,
    ) -> ConversationTurn:
        turn = ConversationTurn(
            role=role,
            content=content,
            metadata=metadata or {},
            created_at=utc_now_iso(),
        )
        with self._lock:
            self.upsert_session(session_id=session_id, channel=channel, customer_id=customer_id)
            with self._connect() as conn:
                conn.execute(
                    """
                    INSERT INTO conversation_turns
                        (session_id, role, content, metadata_json, created_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        session_id,
                        turn.role,
                        turn.content,
                        json.dumps(turn.metadata, sort_keys=True),
                        turn.created_at,
                    ),
                )
                conn.execute(
                    "UPDATE conversation_sessions SET updated_at = ? WHERE session_id = ?",
                    (turn.created_at, session_id),
                )
        return turn

    def get_conversation_history(
        self, session_id: str, limit: int = 20
    ) -> list[ConversationTurn]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                    SELECT role, content, metadata_json, created_at
                    FROM conversation_turns
                    WHERE session_id = ?
                    ORDER BY id DESC
                    LIMIT ?
                    """,
                (session_id, limit),
            ).fetchall()
        turns = [
            ConversationTurn(
                role=row["role"],
                content=row["content"],
                metadata=json.loads(row["metadata_json"]),
                created_at=row["created_at"],
            )
            for row in reversed(rows)
        ]
        return turns

    # --- Retry-Safe Booking Idempotency ---

    def get_booking_by_idempotency_key(self, idempotency_key: str) -> BookingRecord | None:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT booking_json FROM booking_idempotency WHERE idempotency_key = ?",
                (idempotency_key,),
            ).fetchone()
            if row is None:
                return None
            return BookingRecord.model_validate_json(row["booking_json"])

    def save_booking_idempotency(self, booking: BookingRecord) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                    INSERT OR REPLACE INTO booking_idempotency
                        (idempotency_key, booking_id, booking_json, created_at)
                    VALUES (?, ?, ?, ?)
                    """,
                (
                    booking.idempotency_key,
                    booking.booking_id,
                    booking.model_dump_json(),
                    booking.created_at,
                ),
            )

    # --- Platform Boundary Events (Website / Dispatch / Dummy Channel) ---

    def record_platform_event(
        self,
        boundary: str,
        event_type: str,
        payload: dict[str, Any],
        status: str = "recorded_dummy",
    ) -> PlatformEvent:
        event = PlatformEvent(
            event_id=f"pe_{uuid.uuid4().hex[:12]}",
            boundary=boundary,
            event_type=event_type,
            payload=payload,
            status=status,
            created_at=utc_now_iso(),
        )
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                    INSERT INTO platform_events
                        (event_id, boundary, event_type, payload_json, status, created_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                (
                    event.event_id,
                    event.boundary,
                    event.event_type,
                    json.dumps(event.payload, sort_keys=True, default=str),
                    event.status,
                    event.created_at,
                ),
            )
        return event

    def list_platform_events(
        self, boundary: str | None = None, limit: int = 50
    ) -> list[PlatformEvent]:
        with self._lock, self._connect() as conn:
            if boundary:
                rows = conn.execute(
                    """
                        SELECT event_id, boundary, event_type, payload_json, status, created_at
                        FROM platform_events
                        WHERE boundary = ?
                        ORDER BY created_at DESC
                        LIMIT ?
                        """,
                    (boundary, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                        SELECT event_id, boundary, event_type, payload_json, status, created_at
                        FROM platform_events
                        ORDER BY created_at DESC
                        LIMIT ?
                        """,
                    (limit,),
                ).fetchall()
        return [
            PlatformEvent(
                event_id=row["event_id"],
                boundary=row["boundary"],
                event_type=row["event_type"],
                payload=json.loads(row["payload_json"]),
                status=row["status"],
                created_at=row["created_at"],
            )
            for row in rows
        ]

    # --- Telemetry Events ---

    def record_telemetry(self, event: TelemetryEvent) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                    INSERT INTO telemetry_events
                        (event_id, event_name, level, correlation_id, component,
                         status, duration_ms, attributes_json, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                (
                    event.event_id,
                    event.event_name,
                    event.level,
                    event.correlation_id,
                    event.component,
                    event.status,
                    event.duration_ms,
                    json.dumps(event.attributes, sort_keys=True, default=str),
                    event.created_at,
                ),
            )

    def list_telemetry_events(
        self, event_name: str | None = None, limit: int = 50
    ) -> list[TelemetryEvent]:
        with self._lock, self._connect() as conn:
            if event_name:
                rows = conn.execute(
                    """
                        SELECT event_id, event_name, level, correlation_id, component,
                               status, duration_ms, attributes_json, created_at
                        FROM telemetry_events
                        WHERE event_name = ?
                        ORDER BY created_at DESC
                        LIMIT ?
                        """,
                    (event_name, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                        SELECT event_id, event_name, level, correlation_id, component,
                               status, duration_ms, attributes_json, created_at
                        FROM telemetry_events
                        ORDER BY created_at DESC
                        LIMIT ?
                        """,
                    (limit,),
                ).fetchall()
        return [
            TelemetryEvent(
                event_id=row["event_id"],
                event_name=row["event_name"],
                level=row["level"],
                correlation_id=row["correlation_id"],
                component=row["component"],
                status=row["status"],
                duration_ms=row["duration_ms"],
                attributes=json.loads(row["attributes_json"]),
                created_at=row["created_at"],
            )
            for row in rows
        ]
