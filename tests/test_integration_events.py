"""Regression tests for authenticated POST /integration/events and idempotent thank-you flow (§7.8)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
from fastapi.testclient import TestClient

from app.channels import SimulatedChannel
from app.config import load_settings
from app.main import create_app
from app.models import BookingRequest, BookingStatus, DriverStatus, VehicleType
from app.security import compute_integration_signature


def test_integration_events_fail_closed_when_unconfigured(tmp_path: Path) -> None:
    settings = load_settings(
        env_file=None,
        app_env="test",
        data_dir=tmp_path / "data",
        sqlite_db_path=tmp_path / "state.db",
    )
    app = create_app(settings=settings)
    with TestClient(app) as client:
        resp_no_auth = client.post(
            "/integration/events",
            json={"event_id": "evt-unauth-1", "event_type": "booking.completed"},
        )
        assert resp_no_auth.status_code == 401

        resp_with_key = client.post(
            "/integration/events",
            json={"event_id": "evt-unauth-2", "event_type": "booking.completed"},
            headers={"Authorization": "Bearer some-random-key"},
        )
        assert resp_with_key.status_code == 401


def test_integration_events_api_key_and_hmac_authentication(tmp_path: Path) -> None:
    api_key = "never-leak-integration-api-key"
    hmac_secret = "never-leak-integration-hmac-secret"
    settings = load_settings(
        env_file=None,
        app_env="test",
        data_dir=tmp_path / "data",
        sqlite_db_path=tmp_path / "state.db",
        integration_api_key=api_key,
        integration_webhook_secret=hmac_secret,
    )
    app = create_app(settings=settings)
    payload = {
        "event_id": "evt-dual-auth-1",
        "event_type": "website.lead",
        "source": "website",
        "payload": {"origin": "homepage"},
    }
    raw = json.dumps(payload).encode("utf-8")
    valid_sig = compute_integration_signature(raw, hmac_secret)

    with TestClient(app) as client:
        # Missing both credentials -> 401
        r_missing = client.post(
            "/integration/events",
            content=raw,
            headers={"Content-Type": "application/json"},
        )
        assert r_missing.status_code == 401

        # Wrong API key -> 401
        r_bad_key = client.post(
            "/integration/events",
            content=raw,
            headers={
                "Content-Type": "application/json",
                "X-Integration-Key": "wrong-key",
                "X-Integration-Signature": valid_sig,
            },
        )
        assert r_bad_key.status_code == 401

        # Valid API key, missing HMAC -> 401
        r_no_hmac = client.post(
            "/integration/events",
            content=raw,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {api_key}",
            },
        )
        assert r_no_hmac.status_code == 401

        # Valid API key, tampered HMAC -> 403
        r_bad_hmac = client.post(
            "/integration/events",
            content=raw,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {api_key}",
                "X-Integration-Signature": "sha256=deadbeef",
            },
        )
        assert r_bad_hmac.status_code == 403

        # Valid API key + valid HMAC -> 200
        r_ok = client.post(
            "/integration/events",
            content=raw,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {api_key}",
                "X-Integration-Signature": valid_sig,
            },
        )
        assert r_ok.status_code == 200
        body = r_ok.json()
        assert body["status"] == "processed"
        assert body["auth_method"] == "api_key+hmac"
        assert body["thank_you_sent"] is False

        # Ensure secrets never leak in diagnostics or health
        health_text = client.get("/health").text
        diag_text = client.get("/api/v1/diagnostics/events").text
        for secret in (api_key, hmac_secret):
            assert secret not in health_text
            assert secret not in diag_text


def test_integration_events_idempotent_thank_you_flow_and_restart(tmp_path: Path) -> None:
    api_key = "int-key-thank-you-test"
    settings = load_settings(
        env_file=None,
        app_env="test",
        data_dir=tmp_path / "data",
        sqlite_db_path=tmp_path / "state.db",
        channel_mode="simulated",
        platform_boundary_mode="dummy",
        integration_api_key=api_key,
    )
    app = create_app(settings=settings)
    headers = {"X-Integration-Key": api_key}

    with TestClient(app) as client:
        container = app.state.container
        write_res = container.data_store.create_booking(
            BookingRequest(
                customer_phone="+919876543210",
                customer_name="Ananya Rao",
                pickup_location="Indiranagar",
                dropoff_location="Kempegowda Airport",
                pickup_time="2026-12-11 08:00",
                vehicle_type=VehicleType.SEDAN,
                distance_km=32.0,
                idempotency_key="ty-booking-1",
            )
        )
        booking = write_res.booking
        assigned_driver = container.data_store.get_driver(booking.driver_id)
        assert assigned_driver is not None
        assert assigned_driver.status == DriverStatus.ASSIGNED

        # 1. First booking.completed completes ride, releases driver, and sends 1 thank-you card
        r1 = client.post(
            "/integration/events",
            headers=headers,
            json={
                "event_id": "evt-complete-001",
                "event_type": "booking.completed",
                "source": "website",
                "booking_id": booking.booking_id,
            },
        )
        assert r1.status_code == 200
        b1 = r1.json()
        assert b1["status"] == "processed"
        assert b1["deduplicated"] is False
        assert b1["booking_completed"] is True
        assert b1["thank_you_sent"] is True
        assert b1["thank_you_deduplicated"] is False
        assert b1["outbound_event_id"] is not None

        updated_booking = container.data_store.get_booking(booking.booking_id)
        assert updated_booking is not None
        assert updated_booking.status == BookingStatus.COMPLETED
        released_driver = container.data_store.get_driver(booking.driver_id)
        assert released_driver is not None
        assert released_driver.status == DriverStatus.AVAILABLE

        channel = container.boundaries.channel
        assert isinstance(channel, SimulatedChannel)
        assert len(channel.sent_messages) == 1
        assert "Thank you for riding with Tek Tranzit" in channel.sent_messages[0].payload["body_text"]

        # 2. Exact replay of event_id -> duplicate, zero additional outbound replies
        r2 = client.post(
            "/integration/events",
            headers=headers,
            json={
                "event_id": "evt-complete-001",
                "event_type": "booking.completed",
                "source": "website",
                "booking_id": booking.booking_id,
            },
        )
        assert r2.status_code == 200
        b2 = r2.json()
        assert b2["status"] == "duplicate"
        assert b2["deduplicated"] is True
        assert b2["thank_you_sent"] is False
        assert len(channel.sent_messages) == 1

        # 3. Different event_id for the SAME booking_id -> thank-you dedup guard prevents 2nd thank-you
        r3 = client.post(
            "/integration/events",
            headers=headers,
            json={
                "event_id": "evt-complete-002",
                "event_type": "thank_you.requested",
                "source": "website",
                "booking_id": booking.booking_id,
            },
        )
        assert r3.status_code == 200
        b3 = r3.json()
        assert b3["status"] == "thank_you_already_sent"
        assert b3["thank_you_sent"] is False
        assert b3["thank_you_deduplicated"] is True
        assert len(channel.sent_messages) == 1

        # 4. Separate chat log captured outbound thank-you message with masked phone
        chat_logs = container.state_store.list_chat_logs(limit=10)
        assert len(chat_logs) == 1
        assert chat_logs[0].intent == "thank_you"
        assert "+919876543210" not in chat_logs[0].sender_masked

    # 5. Full app restart preserves integration event & thank-you idempotency
    restarted_app = create_app(settings=settings)
    with TestClient(restarted_app) as restarted_client:
        r_after_restart = restarted_client.post(
            "/integration/events",
            headers=headers,
            json={
                "event_id": "evt-complete-003",
                "event_type": "ride.completed",
                "source": "website",
                "booking_id": booking.booking_id,
            },
        )
        assert r_after_restart.status_code == 200
        assert r_after_restart.json()["thank_you_sent"] is False
        assert r_after_restart.json()["thank_you_deduplicated"] is True
        restarted_channel = restarted_app.state.container.boundaries.channel
        assert isinstance(restarted_channel, SimulatedChannel)
        assert len(restarted_channel.sent_messages) == 0


def test_integration_events_thank_you_dispatches_via_mock_graph_v25_and_validates_schema(
    tmp_path: Path,
) -> None:
    hmac_secret = "graph-hmac-secret"
    graph_calls: list[dict[str, Any]] = []

    def mock_graph(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        graph_calls.append({"url": str(request.url), "body": body})
        return httpx.Response(200, json={"messages": [{"id": f"wamid.ty.{len(graph_calls)}"}]})

    settings = load_settings(
        env_file=None,
        app_env="test",
        data_dir=tmp_path / "data",
        sqlite_db_path=tmp_path / "state.db",
        channel_mode="whatsapp",
        platform_boundary_mode="live",
        wa_token="mock-wa-token",
        wa_phone_number_id="998877665544332",
        wa_api_version="v25.0",
        integration_webhook_secret=hmac_secret,
    )
    app = create_app(settings=settings, whatsapp_transport=httpx.MockTransport(mock_graph))

    with TestClient(app) as client:
        # Unsupported event type -> 422
        bad_payload = json.dumps({"event_id": "evt-bad-1", "event_type": "unknown.type"}).encode()
        r_bad = client.post(
            "/integration/events",
            content=bad_payload,
            headers={
                "Content-Type": "application/json",
                "X-Integration-Signature": compute_integration_signature(bad_payload, hmac_secret),
            },
        )
        assert r_bad.status_code == 422

        # Valid completion event with customer_phone dispatches Graph API v25.0 interactive message
        good_payload = json.dumps(
            {
                "event_id": "evt-graph-1",
                "event_type": "booking.completed",
                "source": "website",
                "booking_id": "TTB-EXT-99",
                "customer_phone": "+919800112233",
                "customer_name": "Rohan",
                "payload": {
                    "pickup_location": "MG Road",
                    "dropoff_location": "Airport",
                    "estimated_fare_inr": 650.0,
                },
            }
        ).encode("utf-8")
        r_ok = client.post(
            "/integration/events",
            content=good_payload,
            headers={
                "Content-Type": "application/json",
                "X-Integration-Signature": compute_integration_signature(good_payload, hmac_secret),
            },
        )
        assert r_ok.status_code == 200
        assert r_ok.json()["thank_you_sent"] is True
        assert len(graph_calls) == 1
        assert graph_calls[0]["url"] == "https://graph.facebook.com/v25.0/998877665544332/messages"
        assert graph_calls[0]["body"]["type"] == "interactive"
