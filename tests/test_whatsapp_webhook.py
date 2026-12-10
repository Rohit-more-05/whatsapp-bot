"""Offline fixture-driven tests for Meta WhatsApp GET/POST /webhook processing."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from app.channels import SimulatedChannel, compute_meta_signature
from app.config import Settings, load_settings
from app.main import create_app

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures" / "whatsapp"


def _load_fixture(name: str) -> dict[str, Any]:
    return json.loads((FIXTURES_DIR / name).read_text(encoding="utf-8"))


def _webhook_settings(
    tmp_path: Path,
    *,
    verify_token: str = "tek-tranzit-verify-secret",
    app_secret: str = "",
) -> Settings:
    return load_settings(
        env_file=None,
        app_env="test",
        data_dir=tmp_path / "data",
        sqlite_db_path=tmp_path / "state" / "webhook_test.db",
        auto_seed_csv=True,
        channel_mode="simulated",
        platform_boundary_mode="dummy",
        wa_verify_token=verify_token,
        wa_app_secret=app_secret,
        wa_api_version="v25.0",
        telemetry_enabled=True,
        telemetry_store_in_sqlite=True,
    )


def test_webhook_get_verification_success_and_error_cases(tmp_path: Path) -> None:
    settings = _webhook_settings(tmp_path, verify_token="my-verify-token-secret")
    app = create_app(settings=settings)

    with TestClient(app) as client:
        ok_resp = client.get(
            "/webhook",
            params={
                "hub.mode": "subscribe",
                "hub.verify_token": "my-verify-token-secret",
                "hub.challenge": "challenge_123456789",
            },
        )
        assert ok_resp.status_code == 200
        assert ok_resp.text == "challenge_123456789"
        assert ok_resp.headers["content-type"].startswith("text/plain")

        bad_token = client.get(
            "/webhook",
            params={
                "hub.mode": "subscribe",
                "hub.verify_token": "wrong-token",
                "hub.challenge": "challenge_123456789",
            },
        )
        assert bad_token.status_code == 403

        bad_mode = client.get(
            "/webhook",
            params={
                "hub.mode": "unsubscribe",
                "hub.verify_token": "my-verify-token-secret",
                "hub.challenge": "challenge_123456789",
            },
        )
        assert bad_mode.status_code == 403

        missing_challenge = client.get(
            "/webhook",
            params={
                "hub.mode": "subscribe",
                "hub.verify_token": "my-verify-token-secret",
            },
        )
        assert missing_challenge.status_code == 400

        # Ensure the verify token never leaks into stored telemetry.
        events = app.state.container.state_store.list_telemetry_events(
            event_name="webhook.verify", limit=20
        )
        assert len(events) == 4
        assert "my-verify-token-secret" not in str([e.model_dump() for e in events])


def test_webhook_get_rejects_when_verify_token_unconfigured(tmp_path: Path) -> None:
    settings = _webhook_settings(tmp_path, verify_token="")
    app = create_app(settings=settings)

    with TestClient(app) as client:
        resp = client.get(
            "/webhook",
            params={
                "hub.mode": "subscribe",
                "hub.verify_token": "",
                "hub.challenge": "12345",
            },
        )
        assert resp.status_code == 403


def test_webhook_post_signature_validation_when_configured(tmp_path: Path) -> None:
    app_secret = "super-secret-meta-app-secret"
    settings = _webhook_settings(tmp_path, app_secret=app_secret)
    app = create_app(settings=settings)
    payload = _load_fixture("text_greeting.json")
    raw_body = json.dumps(payload).encode("utf-8")
    valid_sig = compute_meta_signature(raw_body, app_secret)

    with TestClient(app) as client:
        # Missing signature -> 403
        missing = client.post(
            "/webhook",
            content=raw_body,
            headers={"Content-Type": "application/json"},
        )
        assert missing.status_code == 403

        # Wrong signature -> 403
        wrong = client.post(
            "/webhook",
            content=raw_body,
            headers={
                "Content-Type": "application/json",
                "X-Hub-Signature-256": "sha256=deadbeef",
            },
        )
        assert wrong.status_code == 403

        # Valid HMAC-SHA256 signature -> 200
        ok = client.post(
            "/webhook",
            content=raw_body,
            headers={
                "Content-Type": "application/json",
                "X-Hub-Signature-256": valid_sig,
            },
        )
        assert ok.status_code == 200
        body = ok.json()
        assert body["status"] == "ok"
        assert body["signature_validated"] is True
        assert body["processed_messages"] == 1
        assert body["replies_sent"] == 1

        # Secret must never appear in response or telemetry.
        assert app_secret not in ok.text
        telemetry = app.state.container.state_store.list_telemetry_events(limit=50)
        assert app_secret not in str([e.model_dump() for e in telemetry])


def test_webhook_post_allows_unsigned_when_app_secret_not_configured(tmp_path: Path) -> None:
    settings = _webhook_settings(tmp_path, app_secret="")
    app = create_app(settings=settings)
    payload = _load_fixture("text_greeting.json")

    with TestClient(app) as client:
        resp = client.post("/webhook", json=payload)
        assert resp.status_code == 200
        data = resp.json()
        assert data["signature_validated"] is False
        assert data["processed_messages"] == 1
        assert data["replies_sent"] == 1


def test_webhook_post_handles_status_only_events_without_replies(tmp_path: Path) -> None:
    settings = _webhook_settings(tmp_path)
    app = create_app(settings=settings)

    with TestClient(app) as client:
        delivered_resp = client.post("/webhook", json=_load_fixture("status_only_delivered.json"))
        assert delivered_resp.status_code == 200
        delivered = delivered_resp.json()
        assert delivered["status"] == "ok"
        assert delivered["reason"] == "status_only"
        assert delivered["status_events"] == 2
        assert delivered["received_messages"] == 0
        assert delivered["replies_sent"] == 0

        failed_resp = client.post("/webhook", json=_load_fixture("status_failed.json"))
        assert failed_resp.status_code == 200
        failed = failed_resp.json()
        assert failed["reason"] == "status_only"
        assert failed["status_events"] == 1
        assert failed["replies_sent"] == 0

        channel = app.state.container.boundaries.channel
        assert isinstance(channel, SimulatedChannel)
        assert len(channel.sent_messages) == 0

        status_telemetry = app.state.container.state_store.list_telemetry_events(
            event_name="webhook.status", limit=10
        )
        assert len(status_telemetry) == 3
        # Phone numbers must be masked in telemetry.
        assert "919876543210" not in str([e.model_dump() for e in status_telemetry])


def test_webhook_post_deduplicates_retries_and_mixed_batches(tmp_path: Path) -> None:
    settings = _webhook_settings(tmp_path)
    app = create_app(settings=settings)
    greeting = _load_fixture("text_greeting.json")
    mixed = _load_fixture("mixed_batch_payload.json")

    with TestClient(app) as client:
        first = client.post("/webhook", json=greeting)
        assert first.status_code == 200
        assert first.json()["processed_messages"] == 1
        assert first.json()["duplicate_messages"] == 0
        assert first.json()["replies_sent"] == 1

        # Exact Meta retry with same wamid must not send a second reply.
        retry = client.post("/webhook", json=greeting)
        assert retry.status_code == 200
        retry_data = retry.json()
        assert retry_data["reason"] == "duplicate_only"
        assert retry_data["processed_messages"] == 0
        assert retry_data["duplicate_messages"] == 1
        assert retry_data["replies_sent"] == 0

        # Mixed batch has 1 ignored field, 1 status event, and 2 copies of the same wamid.
        batch_resp = client.post("/webhook", json=mixed)
        assert batch_resp.status_code == 200
        batch_data = batch_resp.json()
        assert batch_data["ignored_changes"] == 1
        assert batch_data["status_events"] == 1
        assert batch_data["received_messages"] == 2
        assert batch_data["processed_messages"] == 1
        assert batch_data["duplicate_messages"] == 1
        assert batch_data["replies_sent"] == 1

        channel = app.state.container.boundaries.channel
        assert isinstance(channel, SimulatedChannel)
        # Exactly 2 total outbound replies (1 greeting + 1 airport FAQ answer).
        assert len(channel.sent_messages) == 2
        faq_reply_text = channel.sent_messages[1].payload["text"].lower()
        assert "airport" in faq_reply_text


def test_webhook_end_to_end_booking_journey_from_fixtures(tmp_path: Path) -> None:
    settings = _webhook_settings(tmp_path)
    app = create_app(settings=settings)

    with TestClient(app) as client:
        # 1. Customer sends greeting -> receives interactive main menu buttons
        r1 = client.post("/webhook", json=_load_fixture("text_greeting.json"))
        assert r1.status_code == 200
        assert r1.json()["replies_sent"] == 1

        # 2. Customer taps "Check Fares" interactive button -> receives fare card + cab buttons
        r2 = client.post("/webhook", json=_load_fixture("interactive_button_fares.json"))
        assert r2.status_code == 200
        assert r2.json()["replies_sent"] == 1

        # 3. Customer sends route -> receives fare quote + Confirm Booking button
        r3 = client.post("/webhook", json=_load_fixture("text_route_booking.json"))
        assert r3.status_code == 200
        assert r3.json()["replies_sent"] == 1

        # 4. Customer taps "Confirm Booking" -> booking saved + booking confirmation sent
        r4 = client.post("/webhook", json=_load_fixture("interactive_button_confirm.json"))
        assert r4.status_code == 200
        assert r4.json()["replies_sent"] == 1

        channel = app.state.container.boundaries.channel
        assert isinstance(channel, SimulatedChannel)
        assert len(channel.sent_messages) == 4

        menu_ev, fares_ev, quote_ev, confirm_ev = channel.sent_messages
        assert menu_ev.event_type == "outbound_interactive"
        assert menu_ev.payload["graph_payload"]["interactive"]["type"] == "button"

        assert fares_ev.event_type == "outbound_interactive"
        assert "Mini" in fares_ev.payload["body_text"]
        assert "Sedan" in fares_ev.payload["body_text"]

        assert quote_ev.event_type == "outbound_interactive"
        assert "Indiranagar" in quote_ev.payload["body_text"]
        assert "Airport" in quote_ev.payload["body_text"]

        assert confirm_ev.event_type == "booking_confirmation"
        booking_id = confirm_ev.payload["booking_id"]
        assert booking_id.startswith("TTB-")
        assert confirm_ev.payload["graph_payload"]["messaging_product"] == "whatsapp"
        assert confirm_ev.payload["graph_payload"]["type"] == "interactive"

        # Verify booking persisted to CSV data store.
        booking_resp = client.get(f"/api/v1/bookings/{booking_id}")
        assert booking_resp.status_code == 200
        booking = booking_resp.json()
        assert booking["pickup_location"] == "Indiranagar"
        assert booking["dropoff_location"] == "Airport"
        assert booking["vehicle_type"] == "Sedan"
        assert booking["channel"] == "whatsapp"


def test_webhook_list_reply_location_media_and_invalid_payloads(tmp_path: Path) -> None:
    settings = _webhook_settings(tmp_path)
    app = create_app(settings=settings)

    with TestClient(app) as client:
        # Interactive list reply (SUV)
        r_list = client.post("/webhook", json=_load_fixture("interactive_list_vehicle.json"))
        assert r_list.status_code == 200
        assert r_list.json()["processed_messages"] == 1

        # Location pin message
        r_loc = client.post("/webhook", json=_load_fixture("location_pickup.json"))
        assert r_loc.status_code == 200
        assert r_loc.json()["processed_messages"] == 1
        loc_state = app.state.container.state_store.get_session_state("whatsapp:919822334455")
        assert loc_state is not None
        assert loc_state["pickup_location"] == "MG Road Metro Station"

        # Unsupported image media -> polite text fallback
        r_media = client.post("/webhook", json=_load_fixture("unsupported_media_message.json"))
        assert r_media.status_code == 200
        assert r_media.json()["replies_sent"] == 1

        # Unsupported Meta object -> 200 ignored
        r_ignored = client.post("/webhook", json={"object": "instagram", "entry": []})
        assert r_ignored.status_code == 200
        assert r_ignored.json()["status"] == "ignored"
        assert r_ignored.json()["reason"] == "unsupported_object:instagram"

        # Malformed JSON -> 400
        r_bad_json = client.post(
            "/webhook",
            content=b"{not-valid-json",
            headers={"Content-Type": "application/json"},
        )
        assert r_bad_json.status_code == 400

        # Non-object JSON -> 400
        r_list_json = client.post("/webhook", json=[1, 2, 3])
        assert r_list_json.status_code == 400
