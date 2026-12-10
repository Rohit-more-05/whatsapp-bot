"""Tests for SQLite state store and secret-safe telemetry recording."""

from __future__ import annotations

import pytest

from app.container import AppContainer


def test_sqlite_message_deduplication_and_conversation_memory(
    app_container: AppContainer,
) -> None:
    store = app_container.state_store
    assert store.ping() is True

    # Webhook duplicate delivery check
    assert store.mark_message_processed("wamid.12345", "whatsapp", "+919800000001") is True
    assert store.mark_message_processed("wamid.12345", "whatsapp", "+919800000001") is False
    assert store.is_message_processed("wamid.12345") is True

    # Session state upsert & merge
    s1 = store.upsert_session("sess-1", "simulated", "+919800000001", {"pickup": "MG Road"})
    assert s1 == {"pickup": "MG Road"}
    s2 = store.upsert_session("sess-1", "simulated", "+919800000001", {"vehicle_type": "Sedan"})
    assert s2 == {"pickup": "MG Road", "vehicle_type": "Sedan"}
    assert store.get_session_state("sess-1") == {"pickup": "MG Road", "vehicle_type": "Sedan"}

    # Conversation turn history ordering
    store.append_turn("sess-1", "simulated", "+919800000001", "user", "Need a Sedan to airport")
    store.append_turn(
        "sess-1", "simulated", "+919800000001", "assistant", "What time is your pickup?"
    )
    history = store.get_conversation_history("sess-1", limit=10)
    assert [t.role for t in history] == ["user", "assistant"]
    assert history[0].content == "Need a Sedan to airport"


def test_telemetry_records_to_sqlite_and_redacts_secrets_and_phones(
    app_container: AppContainer,
) -> None:
    telemetry = app_container.telemetry
    event = telemetry.emit(
        "test.secret_check",
        component="tests",
        correlation_id="corr-1",
        attributes={
            "wa_token": "super-secret-token",
            "gemini_api_key": "super-secret-gemini",
            "customer_phone": "+919876543210",
            "nested": {"authorization": "Bearer abc", "safe": "ok"},
        },
    )
    assert event is not None
    assert event.attributes["wa_token"] == "[REDACTED]"
    assert event.attributes["gemini_api_key"] == "[REDACTED]"
    assert event.attributes["nested"]["authorization"] == "[REDACTED]"
    assert event.attributes["nested"]["safe"] == "ok"
    assert event.attributes["customer_phone"] == "*********3210"

    persisted = app_container.state_store.list_telemetry_events(event_name="test.secret_check")
    assert len(persisted) == 1
    assert persisted[0].attributes["wa_token"] == "[REDACTED]"
    assert persisted[0].attributes["customer_phone"] == "*********3210"


def test_telemetry_span_records_latency_and_errors(app_container: AppContainer) -> None:
    with app_container.telemetry.span("test.op_ok", component="tests") as attrs:
        attrs["step"] = "quote"

    ok_events = app_container.state_store.list_telemetry_events(event_name="test.op_ok")
    assert len(ok_events) == 1
    assert ok_events[0].status == "ok"
    assert ok_events[0].duration_ms is not None
    assert ok_events[0].duration_ms >= 0.0

    with (
        pytest.raises(ValueError, match="boom"),
        app_container.telemetry.span("test.op_fail", component="tests"),
    ):
        raise ValueError("boom")

    fail_events = app_container.state_store.list_telemetry_events(event_name="test.op_fail")
    assert len(fail_events) == 1
    assert fail_events[0].status == "error"
    assert fail_events[0].attributes["error_type"] == "ValueError"
