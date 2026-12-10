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
    ChatLogEntry,
    ConversationTurn,
    IntegrationEventRecord,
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

CREATE TABLE IF NOT EXISTS integration_events (
    idempotency_key TEXT PRIMARY KEY,
    event_id TEXT NOT NULL,
    event_type TEXT NOT NULL,
    source TEXT NOT NULL,
    booking_id TEXT,
    customer_phone_masked TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL,
    thank_you_sent INTEGER NOT NULL DEFAULT 0,
    outbound_event_id TEXT,
    payload_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_integration_events_booking
    ON integration_events(booking_id, created_at);

CREATE TABLE IF NOT EXISTS thank_you_deliveries (
    dedup_key TEXT PRIMARY KEY,
    booking_id TEXT,
    event_id TEXT NOT NULL,
    outbound_event_id TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS chat_logs (
    log_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    channel TEXT NOT NULL,
    direction TEXT NOT NULL,
    role TEXT NOT NULL,
    sender_masked TEXT NOT NULL,
    message_type TEXT NOT NULL,
    content TEXT NOT NULL,
    intent TEXT,
    correlation_id TEXT,
    metadata_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_chat_logs_session
    ON chat_logs(session_id, created_at);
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

    def inspect_health(self) -> dict[str, Any]:
        """Return SQLite journal mode and row counts across operational tables."""
        tables = (
            "processed_messages",
            "conversation_sessions",
            "conversation_turns",
            "booking_idempotency",
            "integration_events",
            "thank_you_deliveries",
            "platform_events",
            "telemetry_events",
            "chat_logs",
        )
        with self._lock:
            if not self._initialized:
                self.initialize()
            with self._connect() as conn:
                jm_row = conn.execute("PRAGMA journal_mode;").fetchone()
                journal_mode = str(jm_row[0]) if jm_row else "unknown"
                counts: dict[str, int] = {}
                for tbl in tables:
                    row = conn.execute(f"SELECT COUNT(*) AS cnt FROM {tbl}").fetchone()
                    counts[tbl] = int(row["cnt"]) if row else 0
        return {
            "ok": True,
            "db_path": str(self.db_path),
            "journal_mode": journal_mode,
            "table_counts": counts,
        }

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

    # --- Authenticated Integration Events & Idempotent Thank-You Flow (§7.8) ---

    def claim_integration_event(
        self,
        *,
        idempotency_key: str,
        event_id: str,
        event_type: str,
        source: str,
        booking_id: str | None = None,
        customer_phone_masked: str = "",
        payload: dict[str, Any] | None = None,
    ) -> tuple[bool, IntegrationEventRecord]:
        """Atomically claim an integration event by idempotency_key.

        Returns ``(True, record)`` on first sighting or ``(False, existing_record)`` on duplicate.
        """
        now = utc_now_iso()
        clean_payload = payload or {}
        with self._lock, self._connect() as conn:
            cursor = conn.execute(
                """
                INSERT OR IGNORE INTO integration_events
                    (idempotency_key, event_id, event_type, source, booking_id,
                     customer_phone_masked, status, thank_you_sent, outbound_event_id,
                     payload_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    idempotency_key,
                    event_id,
                    event_type,
                    source,
                    booking_id,
                    customer_phone_masked,
                    "processing",
                    0,
                    None,
                    json.dumps(clean_payload, sort_keys=True, default=str),
                    now,
                ),
            )
            claimed = cursor.rowcount == 1
            row = conn.execute(
                """
                SELECT idempotency_key, event_id, event_type, source, booking_id,
                       customer_phone_masked, status, thank_you_sent, outbound_event_id,
                       payload_json, created_at
                FROM integration_events
                WHERE idempotency_key = ?
                """,
                (idempotency_key,),
            ).fetchone()
            assert row is not None
            record = IntegrationEventRecord(
                idempotency_key=row["idempotency_key"],
                event_id=row["event_id"],
                event_type=row["event_type"],
                source=row["source"],
                booking_id=row["booking_id"],
                customer_phone_masked=row["customer_phone_masked"],
                status=row["status"],
                thank_you_sent=bool(row["thank_you_sent"]),
                outbound_event_id=row["outbound_event_id"],
                payload=json.loads(row["payload_json"]),
                created_at=row["created_at"],
            )
            return claimed, record

    def finalize_integration_event(
        self,
        idempotency_key: str,
        *,
        status: str,
        thank_you_sent: bool = False,
        outbound_event_id: str | None = None,
        customer_phone_masked: str | None = None,
    ) -> None:
        with self._lock, self._connect() as conn:
            if customer_phone_masked is not None:
                conn.execute(
                    """
                    UPDATE integration_events
                    SET status = ?, thank_you_sent = ?, outbound_event_id = ?,
                        customer_phone_masked = ?
                    WHERE idempotency_key = ?
                    """,
                    (
                        status,
                        1 if thank_you_sent else 0,
                        outbound_event_id,
                        customer_phone_masked,
                        idempotency_key,
                    ),
                )
            else:
                conn.execute(
                    """
                    UPDATE integration_events
                    SET status = ?, thank_you_sent = ?, outbound_event_id = ?
                    WHERE idempotency_key = ?
                    """,
                    (status, 1 if thank_you_sent else 0, outbound_event_id, idempotency_key),
                )

    def claim_thank_you_delivery(
        self,
        *,
        dedup_key: str,
        booking_id: str | None,
        event_id: str,
    ) -> bool:
        """Atomically claim a one-time thank-you delivery per booking/key."""
        with self._lock, self._connect() as conn:
            cursor = conn.execute(
                """
                INSERT OR IGNORE INTO thank_you_deliveries
                    (dedup_key, booking_id, event_id, outbound_event_id, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (dedup_key, booking_id, event_id, None, utc_now_iso()),
            )
            return cursor.rowcount == 1

    def update_thank_you_delivery(
        self,
        dedup_key: str,
        *,
        outbound_event_id: str | None,
    ) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                "UPDATE thank_you_deliveries SET outbound_event_id = ? WHERE dedup_key = ?",
                (outbound_event_id, dedup_key),
            )

    def release_thank_you_delivery(self, dedup_key: str) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                "DELETE FROM thank_you_deliveries WHERE dedup_key = ?",
                (dedup_key,),
            )

    def list_integration_events(self, limit: int = 50) -> list[IntegrationEventRecord]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT idempotency_key, event_id, event_type, source, booking_id,
                       customer_phone_masked, status, thank_you_sent, outbound_event_id,
                       payload_json, created_at
                FROM integration_events
                ORDER BY created_at DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return [
            IntegrationEventRecord(
                idempotency_key=row["idempotency_key"],
                event_id=row["event_id"],
                event_type=row["event_type"],
                source=row["source"],
                booking_id=row["booking_id"],
                customer_phone_masked=row["customer_phone_masked"],
                status=row["status"],
                thank_you_sent=bool(row["thank_you_sent"]),
                outbound_event_id=row["outbound_event_id"],
                payload=json.loads(row["payload_json"]),
                created_at=row["created_at"],
            )
            for row in rows
        ]

    # --- Separate Chat Logs (§9) ---

    def record_chat_log(self, entry: ChatLogEntry) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO chat_logs
                    (log_id, session_id, channel, direction, role, sender_masked,
                     message_type, content, intent, correlation_id, metadata_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    entry.log_id,
                    entry.session_id,
                    entry.channel,
                    entry.direction,
                    entry.role,
                    entry.sender_masked,
                    entry.message_type,
                    entry.content,
                    entry.intent,
                    entry.correlation_id,
                    json.dumps(entry.metadata, sort_keys=True, default=str),
                    entry.created_at,
                ),
            )

    def list_chat_logs(
        self,
        *,
        session_id: str | None = None,
        channel: str | None = None,
        limit: int = 50,
    ) -> list[ChatLogEntry]:
        clauses: list[str] = []
        params: list[Any] = []
        if session_id:
            clauses.append("session_id = ?")
            params.append(session_id)
        if channel:
            clauses.append("channel = ?")
            params.append(channel)
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(limit)
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT log_id, session_id, channel, direction, role, sender_masked,
                       message_type, content, intent, correlation_id, metadata_json, created_at
                FROM chat_logs
                {where_sql}
                ORDER BY created_at DESC
                LIMIT ?
                """,
                tuple(params),
            ).fetchall()
        return [
            ChatLogEntry(
                log_id=row["log_id"],
                session_id=row["session_id"],
                channel=row["channel"],
                direction=row["direction"],
                role=row["role"],
                sender_masked=row["sender_masked"],
                message_type=row["message_type"],
                content=row["content"],
                intent=row["intent"],
                correlation_id=row["correlation_id"],
                metadata=json.loads(row["metadata_json"]),
                created_at=row["created_at"],
            )
            for row in rows
        ]
