"""Offline tests for Graph API v25.0 reply sender and the simulated verification channel."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from app.channels import (
    SimulatedChannel,
    WhatsAppAPIError,
    WhatsAppCloudAPISender,
    WhatsAppConfigurationError,
    WhatsAppSendError,
    build_simulated_interactive_webhook,
    build_simulated_status_webhook,
    build_simulated_text_webhook,
    compute_meta_signature,
)
from app.config import load_settings
from app.main import create_app
from app.models import BookingRecord, VehicleType, utc_now_iso
from app.state import SQLiteStateStore
from app.telemetry import TelemetryRecorder

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures" / "whatsapp"


def _load_fixture(name: str) -> dict[str, Any]:
    return json.loads((FIXTURES_DIR / name).read_text(encoding="utf-8"))


def _sample_booking() -> BookingRecord:
    now = utc_now_iso()
    return BookingRecord(
        booking_id="TTB-GRAPH2501",
        idempotency_key="idem-graph-1",
        created_at=now,
        updated_at=now,
        channel="whatsapp",
        customer_phone="+919876543210",
        customer_name="Aarav Sharma",
        pickup_location="Indiranagar",
        dropoff_location="Airport",
        pickup_time="2026-12-11 10:00",
        vehicle_type=VehicleType.SEDAN,
        distance_km=32.0,
        estimated_fare_inr=688.0,
        driver_id="DRV-201",
        driver_name="Arjun Mehta",
        driver_phone="+919800002201",
        vehicle_number="KA-03-TT-2201",
    )


def test_graph_api_v25_sender_text_interactive_list_confirmation_and_read(
    sqlite_store: SQLiteStateStore,
    telemetry_recorder: TelemetryRecorder,
) -> None:
    captured_requests: list[tuple[str, dict[str, str], dict[str, Any]]] = []
    success_fixture = _load_fixture("graph_api_send_success.json")

    def handler(request: httpx.Request) -> httpx.Response:
        captured_requests.append(
            (str(request.url), dict(request.headers), json.loads(request.content.decode("utf-8")))
        )
        return httpx.Response(200, json=success_fixture)

    sender = WhatsAppCloudAPISender(
        access_token="secret-meta-bearer-token",
        phone_number_id="998877665544332",
        api_version="v25.0",
        transport=httpx.MockTransport(handler),
        state_store=sqlite_store,
        telemetry=telemetry_recorder,
    )

    # 1. Text reply with context
    ev_text = sender.send_text(
        "+91 98765-43210",
        "Welcome to Tek Tranzit!",
        metadata={"reply_to_message_id": "wamid.in.1"},
    )
    assert ev_text.status == "sent_whatsapp"
    assert ev_text.boundary == "channel_whatsapp"
    assert ev_text.payload["wa_message_id"] == "wamid.HBgMOTE5ODc2NTQzMjEwFQIAERgST1VUMjUwMDE="

    # 2. Interactive reply buttons
    ev_btn = sender.send_interactive(
        "+919876543210",
        "Choose your cab category:",
        buttons=[
            {"id": "vehicle_mini", "title": "Mini"},
            {"id": "vehicle_sedan", "title": "Sedan"},
            {"id": "vehicle_suv", "title": "SUV"},
        ],
        metadata={"header_text": "Tek Tranzit", "footer_text": "24/7 Service"},
    )
    assert ev_btn.event_type == "outbound_interactive"

    # 3. Interactive list message
    ev_list = sender.send_interactive_list(
        "+919876543210",
        "Pick a topic:",
        button_text="Browse Topics",
        sections=[
            {
                "title": "Cab Options",
                "rows": [
                    {"id": "row_mini", "title": "Mini", "description": "Compact hatchback"},
                    {"id": "row_sedan", "title": "Sedan", "description": "Comfortable 4-seater"},
                ],
            }
        ],
    )
    assert ev_list.event_type == "outbound_interactive_list"

    # 4. Booking confirmation
    booking = _sample_booking()
    ev_conf = sender.send_booking_confirmation(booking)
    assert ev_conf.event_type == "booking_confirmation"
    assert ev_conf.payload["booking_id"] == "TTB-GRAPH2501"

    # 5. Mark as read
    ev_read = sender.mark_as_read("wamid.in.1")
    assert ev_read.event_type == "mark_as_read"

    assert len(captured_requests) == 5
    expected_url = "https://graph.facebook.com/v25.0/998877665544332/messages"
    for url, headers, _ in captured_requests:
        assert url == expected_url
        assert headers["authorization"] == "Bearer secret-meta-bearer-token"

    # Validate Graph API v25.0 payload shapes
    text_body = captured_requests[0][2]
    assert text_body["messaging_product"] == "whatsapp"
    assert text_body["to"] == "919876543210"
    assert text_body["type"] == "text"
    assert text_body["context"] == {"message_id": "wamid.in.1"}

    btn_body = captured_requests[1][2]
    assert btn_body["type"] == "interactive"
    assert btn_body["interactive"]["type"] == "button"
    assert len(btn_body["interactive"]["action"]["buttons"]) == 3
    assert btn_body["interactive"]["header"] == {"type": "text", "text": "Tek Tranzit"}
    assert btn_body["interactive"]["footer"] == {"text": "24/7 Service"}

    list_body = captured_requests[2][2]
    assert list_body["interactive"]["type"] == "list"
    assert list_body["interactive"]["action"]["button"] == "Browse Topics"
    assert len(list_body["interactive"]["action"]["sections"][0]["rows"]) == 2

    conf_body = captured_requests[3][2]
    assert conf_body["type"] == "interactive"
    assert "TTB-GRAPH2501" in conf_body["interactive"]["body"]["text"]
    assert "Arjun Mehta" in conf_body["interactive"]["body"]["text"]
    assert "KA-03-TT-2201" in conf_body["interactive"]["body"]["text"]

    read_body = captured_requests[4][2]
    assert read_body == {
        "messaging_product": "whatsapp",
        "status": "read",
        "message_id": "wamid.in.1",
    }

    # Verify token never leaked into stored events or telemetry, and phone numbers masked.
    events_blob = str([e.model_dump() for e in sqlite_store.list_platform_events(limit=20)])
    telemetry_blob = str([e.model_dump() for e in sqlite_store.list_telemetry_events(limit=20)])
    assert "secret-meta-bearer-token" not in events_blob
    assert "secret-meta-bearer-token" not in telemetry_blob
    assert "919876543210" not in telemetry_blob


def test_graph_api_sender_retries_transient_errors_and_surfaces_meta_4xx(
    sqlite_store: SQLiteStateStore,
    telemetry_recorder: TelemetryRecorder,
) -> None:
    success_fixture = _load_fixture("graph_api_send_success.json")
    error_fixture = _load_fixture("graph_api_send_error.json")
    attempts = {"count": 0}

    def flaky_handler(request: httpx.Request) -> httpx.Response:
        attempts["count"] += 1
        if attempts["count"] == 1:
            return httpx.Response(429, json={"error": {"message": "Rate limited"}})
        return httpx.Response(200, json=success_fixture)

    sender = WhatsAppCloudAPISender(
        access_token="token-123",
        phone_number_id="123456",
        api_version="v25.0",
        max_retries=2,
        retry_backoff_seconds=0.0,
        transport=httpx.MockTransport(flaky_handler),
        state_store=sqlite_store,
        telemetry=telemetry_recorder,
    )
    ev = sender.send_text("+919876543210", "Retry test")
    assert attempts["count"] == 2
    assert ev.status == "sent_whatsapp"

    # Non-retryable 400 Meta API error raises WhatsAppAPIError immediately without retrying.
    err_calls = {"count": 0}

    def error_handler(request: httpx.Request) -> httpx.Response:
        err_calls["count"] += 1
        return httpx.Response(400, json=error_fixture)

    err_sender = WhatsAppCloudAPISender(
        access_token="token-123",
        phone_number_id="123456",
        api_version="v25.0",
        max_retries=2,
        transport=httpx.MockTransport(error_handler),
        state_store=sqlite_store,
        telemetry=telemetry_recorder,
    )
    with pytest.raises(WhatsAppAPIError) as exc_info:
        err_sender.send_text("+919876543210", "Should fail")
    assert err_calls["count"] == 1
    assert exc_info.value.status_code == 400
    assert exc_info.value.error_code == 131030
    assert exc_info.value.error_subcode == 2494055
    assert exc_info.value.fbtrace_id == "AfB1234567890TestTrace"


def test_graph_api_sender_validation_guards() -> None:
    sender = WhatsAppCloudAPISender(
        access_token="",
        phone_number_id="",
        api_version="v25.0",
    )
    with pytest.raises(WhatsAppConfigurationError):
        sender.send_text("+919876543210", "Missing creds")

    with pytest.raises(ValueError, match="at most 3"):
        sender.send_interactive(
            "+919876543210",
            "Too many buttons",
            buttons=[
                {"id": "b1", "title": "One"},
                {"id": "b2", "title": "Two"},
                {"id": "b3", "title": "Three"},
                {"id": "b4", "title": "Four"},
            ],
        )


def test_webhook_wired_to_live_graph_api_sender_with_offline_mock_transport(
    tmp_path: Path,
) -> None:
    sent_payloads: list[tuple[str, dict[str, Any]]] = []
    success_fixture = _load_fixture("graph_api_send_success.json")

    def mock_graph(request: httpx.Request) -> httpx.Response:
        sent_payloads.append((str(request.url), json.loads(request.content.decode("utf-8"))))
        return httpx.Response(200, json=success_fixture)

    app_secret = "live-mode-app-secret"
    settings = load_settings(
        env_file=None,
        app_env="test",
        data_dir=tmp_path / "data",
        sqlite_db_path=tmp_path / "state" / "live_mock.db",
        channel_mode="whatsapp",
        platform_boundary_mode="live",
        wa_token="live-mock-bearer-token",
        wa_phone_number_id="555000111222",
        wa_verify_token="live-verify-token",
        wa_app_secret=app_secret,
        wa_api_version="v25.0",
    )
    app = create_app(
        settings=settings,
        whatsapp_transport=httpx.MockTransport(mock_graph),
    )

    with TestClient(app) as client:
        assert app.state.container.boundaries.channel.is_dummy is False
        assert app.state.container.boundaries.channel.boundary_name == "channel_whatsapp"

        # Simulated inbound endpoint is blocked in live WhatsApp mode.
        sim_blocked = client.post(
            "/api/v1/channel/simulated/inbound",
            json={"sender_phone": "+919876543210", "text": "Hi"},
        )
        assert sim_blocked.status_code == 403

        # Send route + confirm fixtures signed with X-Hub-Signature-256 -> dispatches Graph API v25.0!
        for fixture_name in ("text_route_booking.json", "interactive_button_confirm.json"):
            raw = json.dumps(_load_fixture(fixture_name)).encode("utf-8")
            sig = compute_meta_signature(raw, app_secret)
            resp = client.post(
                "/webhook",
                content=raw,
                headers={
                    "Content-Type": "application/json",
                    "X-Hub-Signature-256": sig,
                },
            )
            assert resp.status_code == 200
            assert resp.json()["signature_validated"] is True
            assert resp.json()["replies_sent"] == 1

        assert len(sent_payloads) == 2
        assert sent_payloads[0][0] == "https://graph.facebook.com/v25.0/555000111222/messages"
        assert sent_payloads[0][1]["type"] == "interactive"
        assert sent_payloads[1][0] == "https://graph.facebook.com/v25.0/555000111222/messages"
        assert "Booking Confirmed: TTB-" in sent_payloads[1][1]["interactive"]["body"]["text"]


def test_simulated_channel_offline_api_end_to_end_booking_and_cancel(tmp_path: Path) -> None:
    settings = load_settings(
        env_file=None,
        app_env="test",
        data_dir=tmp_path / "data",
        sqlite_db_path=tmp_path / "state" / "sim_test.db",
        channel_mode="simulated",
        platform_boundary_mode="dummy",
    )
    app = create_app(settings=settings)

    with TestClient(app) as client:
        assert isinstance(app.state.container.boundaries.channel, SimulatedChannel)

        # 1. Customer requests a cab route on the simulated channel
        step1 = client.post(
            "/api/v1/channel/simulated/inbound",
            json={
                "sender_phone": "+919800112233",
                "sender_name": "Neha Kapoor",
                "text": "Book Mini from Koramangala to MG Road at 14:30 10 km",
                "message_id": "sim-msg-001",
            },
        )
        assert step1.status_code == 200
        d1 = step1.json()
        assert d1["result"]["channel"] == "simulated"
        assert d1["result"]["processed_messages"] == 1
        assert len(d1["replies"]) == 1
        assert d1["replies"][0]["event_type"] == "outbound_interactive"
        assert d1["replies"][0]["payload"]["graph_payload"]["messaging_product"] == "whatsapp"

        # 2. Replaying same simulated message_id deduplicates cleanly
        dup = client.post(
            "/api/v1/channel/simulated/inbound",
            json={
                "sender_phone": "+919800112233",
                "sender_name": "Neha Kapoor",
                "text": "Book Mini from Koramangala to MG Road at 14:30 10 km",
                "message_id": "sim-msg-001",
            },
        )
        assert dup.status_code == 200
        assert dup.json()["result"]["duplicate_messages"] == 1
        assert dup.json()["replies"] == []

        # 3. Customer taps Confirm Booking button
        step2 = client.post(
            "/api/v1/channel/simulated/inbound",
            json={
                "sender_phone": "+919800112233",
                "sender_name": "Neha Kapoor",
                "interactive_id": "confirm_booking",
                "interactive_title": "Confirm Booking",
                "message_id": "sim-msg-002",
            },
        )
        assert step2.status_code == 200
        d2 = step2.json()
        assert len(d2["replies"]) == 1
        confirm_reply = d2["replies"][0]
        assert confirm_reply["event_type"] == "booking_confirmation"
        booking_id = confirm_reply["payload"]["booking_id"]

        # 4. Customer taps Cancel Ride button from the booking confirmation
        step3 = client.post(
            "/api/v1/channel/simulated/inbound",
            json={
                "sender_phone": "+919800112233",
                "sender_name": "Neha Kapoor",
                "interactive_id": f"booking_cancel:{booking_id}",
                "interactive_title": "Cancel Ride",
                "message_id": "sim-msg-003",
            },
        )
        assert step3.status_code == 200
        assert "cancelled" in step3.json()["replies"][0]["payload"]["text"].lower()

        # 5. Inspect simulated outbox filtered by recipient
        outbox = client.get(
            "/api/v1/channel/simulated/outbox",
            params={"recipient": "+919800112233"},
        )
        assert outbox.status_code == 200
        assert outbox.json()["count"] == 3
        assert outbox.json()["boundary_name"] == "channel_dummy"

        # Confirm helper payload builders produce valid Meta webhook envelopes
        assert build_simulated_text_webhook(sender_phone="+919800112233", text="Hi")["object"] == (
            "whatsapp_business_account"
        )
        assert build_simulated_interactive_webhook(
            sender_phone="+919800112233",
            interactive_id="action_book",
            interactive_title="Book a Cab",
        )["entry"][0]["changes"][0]["value"]["messages"][0]["type"] == "interactive"
        assert build_simulated_status_webhook(message_id="wamid.1")["entry"][0]["changes"][0][
            "value"
        ]["statuses"][0]["status"] == "delivered"


def test_graph_api_sender_transport_error_retries_and_raises(
    sqlite_store: SQLiteStateStore,
    telemetry_recorder: TelemetryRecorder,
) -> None:
    attempts = {"count": 0}

    def broken_transport(request: httpx.Request) -> httpx.Response:
        attempts["count"] += 1
        raise httpx.ConnectError("Simulated offline network unreachable", request=request)

    sender = WhatsAppCloudAPISender(
        access_token="secret-transport-token",
        phone_number_id="123456",
        api_version="v25.0",
        max_retries=2,
        retry_backoff_seconds=0.0,
        transport=httpx.MockTransport(broken_transport),
        state_store=sqlite_store,
        telemetry=telemetry_recorder,
    )
    with pytest.raises(WhatsAppSendError, match="transport error"):
        sender.send_text("+919876543210", "Transport retry test")

    assert attempts["count"] == 3
    telemetry_blob = str([e.model_dump() for e in sqlite_store.list_telemetry_events(limit=10)])
    assert "secret-transport-token" not in telemetry_blob
    assert "919876543210" not in telemetry_blob


def test_offline_fixture_demo_runs_end_to_end() -> None:
    from app.channels.demo import run_offline_fixture_demo

    report = run_offline_fixture_demo()
    assert report["webhook_verify"] == {
        "valid_status": 200,
        "valid_challenge": "demo-challenge-2026",
        "invalid_status": 403,
    }
    assert report["signature_validation"]["invalid_status"] == 403
    assert report["signature_validation"]["signature_validated"] is True
    assert report["deduplication"] == {
        "reason": "duplicate_only",
        "duplicate_messages": 1,
        "replies_sent": 0,
    }
    assert report["status_only"] == {
        "reason": "status_only",
        "status_events": 2,
        "replies_sent": 0,
    }
    assert report["simulated_journey"]["outbox_count"] == 4
    assert str(report["simulated_journey"]["booking_id"]).startswith("TTB-")
    assert report["graph_api_v25_mock"]["calls_captured"] == 2
    assert report["graph_api_v25_mock"]["endpoints"] == [
        "https://graph.facebook.com/v25.0/998877665544332/messages",
        "https://graph.facebook.com/v25.0/998877665544332/messages",
    ]

