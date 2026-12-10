"""SQLite-backed operational state store for deduplication, memory, events, and telemetry."""

from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from app.models import (
    BookingRecord,
    ChatLogEntry,
    ConversationTurn,
    IntegrationEventRecord,
    PlatformEvent,
    TelemetryEvent,
    utc_now_iso,
)

TERMINAL_INTEGRATION_STATUSES: frozenset[str] = frozenset(
    {
        "processed",
        "processed_no_recipient",
        "thank_you_already_sent",
    }
)
RECOVERABLE_INTEGRATION_STATUSES: frozenset[str] = frozenset(
    {
        "delivery_failed",
        "failed",
        "abandoned",
    }
)


@dataclass(frozen=True)
class MessageClaimResult:
    """Atomic claim outcome for inbound webhook message processing."""

    outcome: Literal["claimed", "reclaimed", "in_progress", "completed"]
    message_id: str
    claim_token: str | None = None
    attempt_count: int = 1
    reply_event_ids: list[str] = field(default_factory=list)
    recovery_state: dict[str, Any] = field(default_factory=dict)
    last_error: str | None = None


@dataclass(frozen=True)
class IntegrationEventClaimResult:
    """Atomic claim outcome for authenticated integration event processing."""

    outcome: Literal["claimed", "reclaimed", "in_progress", "completed"]
    record: IntegrationEventRecord
    claim_token: str | None = None


@dataclass(frozen=True)
class ThankYouClaimResult:
    """Atomic claim outcome for one-time thank-you outbound delivery."""

    outcome: Literal["claimed", "reclaimed", "in_progress", "already_sent"]
    dedup_key: str
    claim_token: str | None = None
    event_id: str | None = None
    outbound_event_id: str | None = None


def _parse_iso_utc(raw: str | None) -> datetime | None:
    if not raw or not raw.strip():
        return None
    try:
        dt = datetime.fromisoformat(raw.strip())
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _is_claim_stale(
    claimed_at: str | None,
    *,
    now: datetime,
    stale_after_seconds: float,
) -> bool:
    claimed_dt = _parse_iso_utc(claimed_at)
    if claimed_dt is None:
        return True
    return (now - claimed_dt).total_seconds() >= stale_after_seconds


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS processed_messages (
    message_id TEXT PRIMARY KEY,
    channel TEXT NOT NULL,
    sender_id TEXT NOT NULL,
    payload_hash TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'completed',
    claim_token TEXT,
    owner_id TEXT,
    claimed_at TEXT,
    completed_at TEXT,
    attempt_count INTEGER NOT NULL DEFAULT 1,
    last_error TEXT,
    reply_event_ids_json TEXT NOT NULL DEFAULT '[]',
    state_json TEXT NOT NULL DEFAULT '{}',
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
    booking_completed INTEGER NOT NULL DEFAULT 0,
    inbound_recorded INTEGER NOT NULL DEFAULT 0,
    thank_you_sent INTEGER NOT NULL DEFAULT 0,
    outbound_event_id TEXT,
    claim_token TEXT,
    owner_id TEXT,
    claimed_at TEXT,
    attempt_count INTEGER NOT NULL DEFAULT 1,
    last_error TEXT,
    payload_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_integration_events_booking
    ON integration_events(booking_id, created_at);

CREATE TABLE IF NOT EXISTS thank_you_deliveries (
    dedup_key TEXT PRIMARY KEY,
    booking_id TEXT,
    event_id TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'sent',
    claim_token TEXT,
    owner_id TEXT,
    claimed_at TEXT,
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

_SCHEMA_MIGRATIONS: dict[str, tuple[tuple[str, str], ...]] = {
    "processed_messages": (
        ("status", "TEXT NOT NULL DEFAULT 'completed'"),
        ("claim_token", "TEXT"),
        ("owner_id", "TEXT"),
        ("claimed_at", "TEXT"),
        ("completed_at", "TEXT"),
        ("attempt_count", "INTEGER NOT NULL DEFAULT 1"),
        ("last_error", "TEXT"),
        ("reply_event_ids_json", "TEXT NOT NULL DEFAULT '[]'"),
        ("state_json", "TEXT NOT NULL DEFAULT '{}'"),
    ),
    "integration_events": (
        ("booking_completed", "INTEGER NOT NULL DEFAULT 0"),
        ("inbound_recorded", "INTEGER NOT NULL DEFAULT 0"),
        ("claim_token", "TEXT"),
        ("owner_id", "TEXT"),
        ("claimed_at", "TEXT"),
        ("attempt_count", "INTEGER NOT NULL DEFAULT 1"),
        ("last_error", "TEXT"),
    ),
    "thank_you_deliveries": (
        ("status", "TEXT NOT NULL DEFAULT 'sent'"),
        ("claim_token", "TEXT"),
        ("owner_id", "TEXT"),
        ("claimed_at", "TEXT"),
    ),
}


class SQLiteStateStore:
    """Thread-safe SQLite store (WAL mode) for Tek Tranzit operational state."""

    def __init__(
        self,
        db_path: str | Path,
        *,
        claim_timeout_seconds: float = 60.0,
        owner_id: str | None = None,
    ) -> None:
        self.db_path = Path(db_path)
        self.claim_timeout_seconds = max(0.0, float(claim_timeout_seconds))
        self.owner_id = owner_id or f"worker_{uuid.uuid4().hex[:12]}"
        self._lock = threading.RLock()
        self._initialized = False

    def initialize(self) -> None:
        """Create parent directories, initialize SQLite schema in WAL mode, and apply migrations."""
        with self._lock:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            with self._connect() as conn:
                conn.execute("PRAGMA journal_mode=WAL;")
                conn.executescript(SCHEMA_SQL)
                self._apply_migrations(conn)
            self._initialized = True

    def _apply_migrations(self, conn: sqlite3.Connection) -> None:
        for table_name, columns in _SCHEMA_MIGRATIONS.items():
            existing_cols = {
                str(row["name"])
                for row in conn.execute(f"PRAGMA table_info({table_name})").fetchall()
            }
            for col_name, col_def in columns:
                if col_name not in existing_cols:
                    conn.execute(f"ALTER TABLE {table_name} ADD COLUMN {col_name} {col_def}")

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=10.0)
        conn.row_factory = sqlite3.Row
        try:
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

    @contextmanager
    def _write_transaction(self) -> Iterator[sqlite3.Connection]:
        """Execute an atomic BEGIN IMMEDIATE write transaction safe across threads & connections."""
        conn = sqlite3.connect(str(self.db_path), timeout=10.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        in_tx = False
        try:
            conn.execute("PRAGMA synchronous=NORMAL;")
            conn.execute("PRAGMA foreign_keys=ON;")
            conn.execute("PRAGMA busy_timeout=5000;")
            conn.execute("BEGIN IMMEDIATE")
            in_tx = True
            yield conn
            conn.execute("COMMIT")
            in_tx = False
        except Exception:
            if in_tx:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def recover_abandoned_work(self, *, exclude_owner_id: str | None = None) -> dict[str, int]:
        """Mark in-flight claims left behind by crashed/prior workers as abandoned (recoverable)."""
        keep_owner = exclude_owner_id if exclude_owner_id is not None else self.owner_id
        with self._lock, self._write_transaction() as conn:
            msg_cur = conn.execute(
                """
                UPDATE processed_messages
                SET status = 'abandoned'
                WHERE status = 'processing' AND (owner_id IS NULL OR owner_id != ?)
                """,
                (keep_owner,),
            )
            int_cur = conn.execute(
                """
                UPDATE integration_events
                SET status = 'abandoned'
                WHERE status = 'processing' AND (owner_id IS NULL OR owner_id != ?)
                """,
                (keep_owner,),
            )
            ty_cur = conn.execute(
                """
                UPDATE thank_you_deliveries
                SET status = 'abandoned'
                WHERE status = 'in_progress' AND (owner_id IS NULL OR owner_id != ?)
                """,
                (keep_owner,),
            )
            return {
                "processed_messages": msg_cur.rowcount,
                "integration_events": int_cur.rowcount,
                "thank_you_deliveries": ty_cur.rowcount,
            }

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

    # --- Webhook / Message Deduplication & Delivery Recovery ---

    def mark_message_processed(
        self,
        message_id: str,
        channel: str,
        sender_id: str,
        payload_hash: str = "",
    ) -> bool:
        """Record a message ID as completed atomically (direct/legacy API).

        Returns ``True`` if this is the first time the message was seen,
        or ``False`` if it already exists.
        """
        now = utc_now_iso()
        with self._lock, self._write_transaction() as conn:
            cursor = conn.execute(
                """
                INSERT OR IGNORE INTO processed_messages
                    (message_id, channel, sender_id, payload_hash, status,
                     owner_id, claimed_at, completed_at, attempt_count, received_at)
                VALUES (?, ?, ?, ?, 'completed', ?, ?, ?, 1, ?)
                """,
                (message_id, channel, sender_id, payload_hash, self.owner_id, now, now, now),
            )
            return cursor.rowcount == 1

    def is_message_processed(self, message_id: str) -> bool:
        """Return ``True`` only when the message has completed delivery."""
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT status FROM processed_messages WHERE message_id = ?",
                (message_id,),
            ).fetchone()
            return row is not None and row["status"] == "completed"

    def get_processed_message(self, message_id: str) -> dict[str, Any] | None:
        """Return full persisted delivery state for a webhook message ID."""
        with self._lock, self._connect() as conn:
            row = conn.execute(
                """
                SELECT message_id, channel, sender_id, payload_hash, status,
                       claim_token, owner_id, claimed_at, completed_at,
                       attempt_count, last_error, reply_event_ids_json, state_json, received_at
                FROM processed_messages
                WHERE message_id = ?
                """,
                (message_id,),
            ).fetchone()
            if row is None:
                return None
            return {
                "message_id": row["message_id"],
                "channel": row["channel"],
                "sender_id": row["sender_id"],
                "payload_hash": row["payload_hash"],
                "status": row["status"],
                "claim_token": row["claim_token"],
                "owner_id": row["owner_id"],
                "claimed_at": row["claimed_at"],
                "completed_at": row["completed_at"],
                "attempt_count": int(row["attempt_count"]),
                "last_error": row["last_error"],
                "reply_event_ids": json.loads(row["reply_event_ids_json"] or "[]"),
                "recovery_state": json.loads(row["state_json"] or "{}"),
                "received_at": row["received_at"],
            }

    def claim_message_processing(
        self,
        *,
        message_id: str,
        channel: str,
        sender_id: str,
        payload_hash: str = "",
        stale_after_seconds: float | None = None,
    ) -> MessageClaimResult:
        """Atomically claim a webhook message for processing or recovery.

        Outcomes:
        - ``claimed``: First delivery; caller owns active ``claim_token``.
        - ``reclaimed``: Previous attempt failed, was abandoned, or timed out; caller
          owns a fresh ``claim_token`` and receives preserved ``recovery_state``.
        - ``in_progress``: Another active worker holds a non-stale lease.
        - ``completed``: Already delivered successfully; caller must treat as duplicate.
        """
        timeout = (
            self.claim_timeout_seconds
            if stale_after_seconds is None
            else max(0.0, float(stale_after_seconds))
        )
        now_dt = datetime.now(UTC)
        now_iso = now_dt.isoformat()
        claim_token = f"mclm_{uuid.uuid4().hex[:16]}"

        with self._lock, self._write_transaction() as conn:
            row = conn.execute(
                """
                SELECT status, claim_token, claimed_at, attempt_count,
                       last_error, reply_event_ids_json, state_json
                FROM processed_messages
                WHERE message_id = ?
                """,
                (message_id,),
            ).fetchone()

            if row is None:
                conn.execute(
                    """
                    INSERT INTO processed_messages
                        (message_id, channel, sender_id, payload_hash, status,
                         claim_token, owner_id, claimed_at, attempt_count,
                         reply_event_ids_json, state_json, received_at)
                    VALUES (?, ?, ?, ?, 'processing', ?, ?, ?, 1, '[]', '{}', ?)
                    """,
                    (
                        message_id,
                        channel,
                        sender_id,
                        payload_hash,
                        claim_token,
                        self.owner_id,
                        now_iso,
                        now_iso,
                    ),
                )
                return MessageClaimResult(
                    outcome="claimed",
                    message_id=message_id,
                    claim_token=claim_token,
                    attempt_count=1,
                    reply_event_ids=[],
                    recovery_state={},
                )

            current_status = str(row["status"])
            attempt_count = int(row["attempt_count"] or 1)
            reply_event_ids = json.loads(row["reply_event_ids_json"] or "[]")
            recovery_state = json.loads(row["state_json"] or "{}")

            if current_status == "completed":
                return MessageClaimResult(
                    outcome="completed",
                    message_id=message_id,
                    claim_token=None,
                    attempt_count=attempt_count,
                    reply_event_ids=reply_event_ids,
                    recovery_state=recovery_state,
                    last_error=row["last_error"],
                )

            can_reclaim = current_status in {"failed", "abandoned"} or (
                current_status == "processing"
                and _is_claim_stale(row["claimed_at"], now=now_dt, stale_after_seconds=timeout)
            )
            if not can_reclaim:
                return MessageClaimResult(
                    outcome="in_progress",
                    message_id=message_id,
                    claim_token=None,
                    attempt_count=attempt_count,
                    reply_event_ids=reply_event_ids,
                    recovery_state=recovery_state,
                    last_error=row["last_error"],
                )

            next_attempt = attempt_count + 1
            conn.execute(
                """
                UPDATE processed_messages
                SET status = 'processing',
                    claim_token = ?,
                    owner_id = ?,
                    claimed_at = ?,
                    attempt_count = ?,
                    last_error = NULL
                WHERE message_id = ?
                """,
                (claim_token, self.owner_id, now_iso, next_attempt, message_id),
            )
            return MessageClaimResult(
                outcome="reclaimed",
                message_id=message_id,
                claim_token=claim_token,
                attempt_count=next_attempt,
                reply_event_ids=reply_event_ids,
                recovery_state=recovery_state,
                last_error=row["last_error"],
            )

    def get_message_recovery_state(self, message_id: str) -> dict[str, Any]:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT state_json FROM processed_messages WHERE message_id = ?",
                (message_id,),
            ).fetchone()
            if row is None or not row["state_json"]:
                return {}
            return json.loads(row["state_json"])

    def save_message_recovery_state(
        self,
        message_id: str,
        state: dict[str, Any],
        *,
        claim_token: str | None = None,
    ) -> bool:
        """Persist per-message recovery checkpoints (planned/sent replies) while processing."""
        serialized = json.dumps(state, sort_keys=True, default=str)
        with self._lock, self._write_transaction() as conn:
            if claim_token is not None:
                cur = conn.execute(
                    """
                    UPDATE processed_messages
                    SET state_json = ?
                    WHERE message_id = ? AND status = 'processing' AND claim_token = ?
                    """,
                    (serialized, message_id, claim_token),
                )
            else:
                cur = conn.execute(
                    """
                    UPDATE processed_messages
                    SET state_json = ?
                    WHERE message_id = ? AND status = 'processing'
                    """,
                    (serialized, message_id),
                )
            return cur.rowcount == 1

    def complete_message_processing(
        self,
        message_id: str,
        *,
        claim_token: str,
        reply_event_ids: list[str] | None = None,
    ) -> bool:
        """Atomically mark a claimed webhook message as completed."""
        now_iso = utc_now_iso()
        ids_json = json.dumps(reply_event_ids or [], default=str)
        with self._lock, self._write_transaction() as conn:
            cur = conn.execute(
                """
                UPDATE processed_messages
                SET status = 'completed',
                    completed_at = ?,
                    reply_event_ids_json = ?,
                    last_error = NULL
                WHERE message_id = ? AND claim_token = ? AND status = 'processing'
                """,
                (now_iso, ids_json, message_id, claim_token),
            )
            return cur.rowcount == 1

    def fail_message_processing(
        self,
        message_id: str,
        *,
        claim_token: str,
        error: str = "",
    ) -> bool:
        """Mark a claimed webhook message as failed while preserving recovery checkpoints."""
        with self._lock, self._write_transaction() as conn:
            cur = conn.execute(
                """
                UPDATE processed_messages
                SET status = 'failed',
                    last_error = ?
                WHERE message_id = ? AND claim_token = ? AND status = 'processing'
                """,
                (error[:1000], message_id, claim_token),
            )
            return cur.rowcount == 1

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

    def _row_to_integration_record(self, row: sqlite3.Row) -> IntegrationEventRecord:
        return IntegrationEventRecord(
            idempotency_key=row["idempotency_key"],
            event_id=row["event_id"],
            event_type=row["event_type"],
            source=row["source"],
            booking_id=row["booking_id"],
            customer_phone_masked=row["customer_phone_masked"],
            status=row["status"],
            booking_completed=bool(row["booking_completed"]),
            inbound_recorded=bool(row["inbound_recorded"]),
            thank_you_sent=bool(row["thank_you_sent"]),
            outbound_event_id=row["outbound_event_id"],
            attempt_count=int(row["attempt_count"] or 1),
            last_error=row["last_error"],
            payload=json.loads(row["payload_json"]),
            created_at=row["created_at"],
        )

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
        stale_after_seconds: float | None = None,
    ) -> IntegrationEventClaimResult:
        """Atomically claim an integration event by idempotency_key with failure/crash recovery.

        Outcomes:
        - ``claimed``: First sighting; caller holds active ``claim_token``.
        - ``reclaimed``: Previous attempt saved ``delivery_failed``/``failed``/``abandoned``
          or timed out while ``processing``; caller holds a fresh ``claim_token`` and receives
          the preserved ``record`` (including ``booking_completed`` and ``inbound_recorded``).
        - ``in_progress``: Another active worker holds a fresh ``processing`` lease.
        - ``completed``: Event reached a terminal processed status; caller treats as duplicate.
        """
        timeout = (
            self.claim_timeout_seconds
            if stale_after_seconds is None
            else max(0.0, float(stale_after_seconds))
        )
        now_dt = datetime.now(UTC)
        now_iso = now_dt.isoformat()
        clean_payload = payload or {}
        claim_token = f"iclm_{uuid.uuid4().hex[:16]}"

        with self._lock, self._write_transaction() as conn:
            row = conn.execute(
                """
                SELECT idempotency_key, event_id, event_type, source, booking_id,
                       customer_phone_masked, status, booking_completed, inbound_recorded,
                       thank_you_sent, outbound_event_id, claim_token, owner_id, claimed_at,
                       attempt_count, last_error, payload_json, created_at
                FROM integration_events
                WHERE idempotency_key = ?
                """,
                (idempotency_key,),
            ).fetchone()

            if row is None:
                conn.execute(
                    """
                    INSERT INTO integration_events
                        (idempotency_key, event_id, event_type, source, booking_id,
                         customer_phone_masked, status, booking_completed, inbound_recorded,
                         thank_you_sent, outbound_event_id, claim_token, owner_id, claimed_at,
                         attempt_count, last_error, payload_json, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, 'processing', 0, 0, 0, NULL, ?, ?, ?, 1, NULL, ?, ?)
                    """,
                    (
                        idempotency_key,
                        event_id,
                        event_type,
                        source,
                        booking_id,
                        customer_phone_masked,
                        claim_token,
                        self.owner_id,
                        now_iso,
                        json.dumps(clean_payload, sort_keys=True, default=str),
                        now_iso,
                    ),
                )
                created_row = conn.execute(
                    """
                    SELECT idempotency_key, event_id, event_type, source, booking_id,
                           customer_phone_masked, status, booking_completed, inbound_recorded,
                           thank_you_sent, outbound_event_id, claim_token, owner_id, claimed_at,
                           attempt_count, last_error, payload_json, created_at
                    FROM integration_events
                    WHERE idempotency_key = ?
                    """,
                    (idempotency_key,),
                ).fetchone()
                assert created_row is not None
                return IntegrationEventClaimResult(
                    outcome="claimed",
                    record=self._row_to_integration_record(created_row),
                    claim_token=claim_token,
                )

            current_status = str(row["status"])
            existing_record = self._row_to_integration_record(row)

            if current_status in TERMINAL_INTEGRATION_STATUSES:
                return IntegrationEventClaimResult(
                    outcome="completed",
                    record=existing_record,
                    claim_token=None,
                )

            can_reclaim = current_status in RECOVERABLE_INTEGRATION_STATUSES or (
                current_status == "processing"
                and _is_claim_stale(row["claimed_at"], now=now_dt, stale_after_seconds=timeout)
            )
            if not can_reclaim:
                return IntegrationEventClaimResult(
                    outcome="in_progress",
                    record=existing_record,
                    claim_token=None,
                )

            next_attempt = existing_record.attempt_count + 1
            conn.execute(
                """
                UPDATE integration_events
                SET status = 'processing',
                    claim_token = ?,
                    owner_id = ?,
                    claimed_at = ?,
                    attempt_count = ?,
                    last_error = NULL
                WHERE idempotency_key = ?
                """,
                (claim_token, self.owner_id, now_iso, next_attempt, idempotency_key),
            )
            updated_row = conn.execute(
                """
                SELECT idempotency_key, event_id, event_type, source, booking_id,
                       customer_phone_masked, status, booking_completed, inbound_recorded,
                       thank_you_sent, outbound_event_id, claim_token, owner_id, claimed_at,
                       attempt_count, last_error, payload_json, created_at
                FROM integration_events
                WHERE idempotency_key = ?
                """,
                (idempotency_key,),
            ).fetchone()
            assert updated_row is not None
            return IntegrationEventClaimResult(
                outcome="reclaimed",
                record=self._row_to_integration_record(updated_row),
                claim_token=claim_token,
            )

    def update_integration_event_progress(
        self,
        idempotency_key: str,
        *,
        claim_token: str,
        booking_completed: bool | None = None,
        inbound_recorded: bool | None = None,
        customer_phone_masked: str | None = None,
    ) -> bool:
        """Persist intermediate completed mutations so retries preserve them without duplication."""
        assignments: list[str] = []
        params: list[Any] = []
        if booking_completed is not None:
            assignments.append("booking_completed = ?")
            params.append(1 if booking_completed else 0)
        if inbound_recorded is not None:
            assignments.append("inbound_recorded = ?")
            params.append(1 if inbound_recorded else 0)
        if customer_phone_masked is not None:
            assignments.append("customer_phone_masked = ?")
            params.append(customer_phone_masked)
        if not assignments:
            return True
        params.extend([idempotency_key, claim_token])
        with self._lock, self._write_transaction() as conn:
            cur = conn.execute(
                f"""
                UPDATE integration_events
                SET {", ".join(assignments)}
                WHERE idempotency_key = ? AND claim_token = ? AND status = 'processing'
                """,
                tuple(params),
            )
            return cur.rowcount == 1

    def finalize_integration_event(
        self,
        idempotency_key: str,
        *,
        status: str,
        claim_token: str | None = None,
        thank_you_sent: bool = False,
        booking_completed: bool | None = None,
        outbound_event_id: str | None = None,
        customer_phone_masked: str | None = None,
        last_error: str | None = None,
    ) -> bool:
        assignments = [
            "status = ?",
            "thank_you_sent = ?",
            "outbound_event_id = ?",
            "last_error = ?",
        ]
        params: list[Any] = [
            status,
            1 if thank_you_sent else 0,
            outbound_event_id,
            last_error[:1000] if last_error else None,
        ]
        if booking_completed is not None:
            assignments.append("booking_completed = ?")
            params.append(1 if booking_completed else 0)
        if customer_phone_masked is not None:
            assignments.append("customer_phone_masked = ?")
            params.append(customer_phone_masked)

        where_clause = "idempotency_key = ?"
        params.append(idempotency_key)
        if claim_token is not None:
            where_clause += " AND claim_token = ?"
            params.append(claim_token)

        with self._lock, self._write_transaction() as conn:
            cur = conn.execute(
                f"""
                UPDATE integration_events
                SET {", ".join(assignments)}
                WHERE {where_clause}
                """,
                tuple(params),
            )
            return cur.rowcount == 1

    def get_integration_event(self, idempotency_key: str) -> IntegrationEventRecord | None:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                """
                SELECT idempotency_key, event_id, event_type, source, booking_id,
                       customer_phone_masked, status, booking_completed, inbound_recorded,
                       thank_you_sent, outbound_event_id, claim_token, owner_id, claimed_at,
                       attempt_count, last_error, payload_json, created_at
                FROM integration_events
                WHERE idempotency_key = ?
                """,
                (idempotency_key,),
            ).fetchone()
            return self._row_to_integration_record(row) if row is not None else None

    def claim_thank_you_delivery(
        self,
        *,
        dedup_key: str,
        booking_id: str | None,
        event_id: str,
        stale_after_seconds: float | None = None,
    ) -> ThankYouClaimResult:
        """Atomically claim a one-time thank-you delivery with failure and stale-lease recovery."""
        timeout = (
            self.claim_timeout_seconds
            if stale_after_seconds is None
            else max(0.0, float(stale_after_seconds))
        )
        now_dt = datetime.now(UTC)
        now_iso = now_dt.isoformat()
        claim_token = f"tyclm_{uuid.uuid4().hex[:16]}"

        with self._lock, self._write_transaction() as conn:
            row = conn.execute(
                """
                SELECT dedup_key, booking_id, event_id, status, claim_token,
                       owner_id, claimed_at, outbound_event_id
                FROM thank_you_deliveries
                WHERE dedup_key = ?
                """,
                (dedup_key,),
            ).fetchone()

            if row is None:
                conn.execute(
                    """
                    INSERT INTO thank_you_deliveries
                        (dedup_key, booking_id, event_id, status, claim_token,
                         owner_id, claimed_at, outbound_event_id, created_at)
                    VALUES (?, ?, ?, 'in_progress', ?, ?, ?, NULL, ?)
                    """,
                    (
                        dedup_key,
                        booking_id,
                        event_id,
                        claim_token,
                        self.owner_id,
                        now_iso,
                        now_iso,
                    ),
                )
                return ThankYouClaimResult(
                    outcome="claimed",
                    dedup_key=dedup_key,
                    claim_token=claim_token,
                    event_id=event_id,
                )

            current_status = str(row["status"])
            existing_outbound = row["outbound_event_id"]
            if current_status == "sent" or existing_outbound is not None:
                return ThankYouClaimResult(
                    outcome="already_sent",
                    dedup_key=dedup_key,
                    claim_token=None,
                    event_id=str(row["event_id"]),
                    outbound_event_id=existing_outbound,
                )

            can_reclaim = current_status in {"failed", "abandoned"} or (
                current_status == "in_progress"
                and _is_claim_stale(row["claimed_at"], now=now_dt, stale_after_seconds=timeout)
            )
            if not can_reclaim:
                return ThankYouClaimResult(
                    outcome="in_progress",
                    dedup_key=dedup_key,
                    claim_token=None,
                    event_id=str(row["event_id"]),
                    outbound_event_id=None,
                )

            conn.execute(
                """
                UPDATE thank_you_deliveries
                SET event_id = ?,
                    status = 'in_progress',
                    claim_token = ?,
                    owner_id = ?,
                    claimed_at = ?,
                    outbound_event_id = NULL
                WHERE dedup_key = ?
                """,
                (event_id, claim_token, self.owner_id, now_iso, dedup_key),
            )
            return ThankYouClaimResult(
                outcome="reclaimed",
                dedup_key=dedup_key,
                claim_token=claim_token,
                event_id=event_id,
            )

    def complete_thank_you_delivery(
        self,
        dedup_key: str,
        *,
        claim_token: str,
        outbound_event_id: str | None,
    ) -> bool:
        with self._lock, self._write_transaction() as conn:
            cur = conn.execute(
                """
                UPDATE thank_you_deliveries
                SET status = 'sent', outbound_event_id = ?
                WHERE dedup_key = ? AND claim_token = ?
                """,
                (outbound_event_id, dedup_key, claim_token),
            )
            return cur.rowcount == 1

    def fail_thank_you_delivery(
        self,
        dedup_key: str,
        *,
        claim_token: str,
    ) -> bool:
        with self._lock, self._write_transaction() as conn:
            cur = conn.execute(
                """
                UPDATE thank_you_deliveries
                SET status = 'failed'
                WHERE dedup_key = ? AND claim_token = ? AND status = 'in_progress'
                """,
                (dedup_key, claim_token),
            )
            return cur.rowcount == 1

    def update_thank_you_delivery(
        self,
        dedup_key: str,
        *,
        outbound_event_id: str | None,
        claim_token: str | None = None,
    ) -> None:
        if claim_token is not None:
            self.complete_thank_you_delivery(
                dedup_key,
                claim_token=claim_token,
                outbound_event_id=outbound_event_id,
            )
            return
        with self._lock, self._write_transaction() as conn:
            conn.execute(
                """
                UPDATE thank_you_deliveries
                SET status = 'sent', outbound_event_id = ?
                WHERE dedup_key = ?
                """,
                (outbound_event_id, dedup_key),
            )

    def release_thank_you_delivery(
        self,
        dedup_key: str,
        *,
        claim_token: str | None = None,
    ) -> None:
        if claim_token is not None:
            self.fail_thank_you_delivery(dedup_key, claim_token=claim_token)
            return
        with self._lock, self._write_transaction() as conn:
            conn.execute(
                "DELETE FROM thank_you_deliveries WHERE dedup_key = ? AND status != 'sent'",
                (dedup_key,),
            )

    def list_integration_events(self, limit: int = 50) -> list[IntegrationEventRecord]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT idempotency_key, event_id, event_type, source, booking_id,
                       customer_phone_masked, status, booking_completed, inbound_recorded,
                       thank_you_sent, outbound_event_id, claim_token, owner_id, claimed_at,
                       attempt_count, last_error, payload_json, created_at
                FROM integration_events
                ORDER BY created_at DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return [self._row_to_integration_record(row) for row in rows]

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
