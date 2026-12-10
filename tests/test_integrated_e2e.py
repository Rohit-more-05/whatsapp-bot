"""Full-stack offline E2E integration tests: receiver -> engine -> storage -> sender.

Exercises the complete integrated Tek Tranzit bot strictly offline with ``env_file=None``,
``FakeGeminiModel``, ``httpx.MockTransport`` (Graph API v25.0), ``SimulatedChannel``, and
``FakeSheetsClient``. Never inspects, copies, logs, or edits any real ``.env`` file.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
from fastapi.testclient import TestClient

from app.channels import (
    SimulatedChannel,
    build_simulated_interactive_webhook,
    build_simulated_status_webhook,
    build_simulated_text_webhook,
    compute_meta_signature,
)
from app.config import load_settings
from app.engine import FakeGeminiModel, ModelTurnResponse, ToolCallRequest
from app.main import create_app
from app.models import BookingRequest, BookingStatus, DriverStatus, VehicleType
from tests.conftest import FakeSheetsClient


def _signed_post(
    client: TestClient,
    payload: dict[str, Any],
    app_secret: str,
) -> dict[str, Any]:
    raw = json.dumps(payload).encode("utf-8")
    sig = compute_meta_signature(raw, app_secret)
    resp = client.post(
        "/webhook",
        content=raw,
        headers={
            "Content-Type": "application/json",
            "X-Hub-Signature-256": sig,
        },
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


def test_full_integrated_webhook_engine_storage_graph_sender_e2e(tmp_path: Path) -> None:
    """Verify FAQ, fares, unavailable drivers, confirmation, duplicate delivery, and restart."""
    verify_token = "e2e-verify-secret-token"
    app_secret = "e2e-meta-app-secret"
    wa_token = "e2e-never-leak-wa-token"
    gemini_key = "e2e-never-leak-gemini-key"
    phone_number_id = "998877665544332"
    customer_phone = "+919876543210"
    customer_name = "Ananya Rao"

    graph_calls: list[dict[str, Any]] = []

    def mock_graph_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        graph_calls.append(
            {
                "url": str(request.url),
                "auth_header": request.headers.get("authorization", ""),
                "body": body,
            }
        )
        return httpx.Response(
            200,
            json={
                "messaging_product": "whatsapp",
                "contacts": [{"input": body.get("to", ""), "wa_id": body.get("to", "")}],
                "messages": [{"id": f"wamid.out.e2e.{len(graph_calls)}"}],
            },
        )

    fake_model = FakeGeminiModel()
    fake_sheets = FakeSheetsClient()

    settings = load_settings(
        env_file=None,
        app_env="test",
        data_dir=tmp_path / "data",
        sqlite_db_path=tmp_path / "state" / "integrated_e2e.db",
        auto_seed_csv=True,
        channel_mode="whatsapp",
        platform_boundary_mode="live",
        wa_token=wa_token,
        wa_phone_number_id=phone_number_id,
        wa_verify_token=verify_token,
        wa_app_secret=app_secret,
        wa_api_version="v25.0",
        gemini_api_key=gemini_key,
        google_sheets_sync_enabled=True,
        google_sheets_spreadsheet_id="e2e-sheet-id",
        telemetry_enabled=True,
        telemetry_store_in_sqlite=True,
    )

    app = create_app(
        settings=settings,
        sheets_client=fake_sheets,
        whatsapp_transport=httpx.MockTransport(mock_graph_handler),
        gemini_client=fake_model,
        use_gemini_handler=True,
    )

    with TestClient(app) as client:
        # 1. Health & Ready verify integrated wiring and zero secret leakage
        health = client.get("/health")
        assert health.status_code == 200
        health_body = health.json()
        assert health_body["status"] == "ok"
        assert health_body["handler_mode"] == "GeminiInboundMessageHandler"
        assert health_body["channel_mode"] == "whatsapp"
        assert health_body["platform_boundary_mode"] == "live"
        for secret in (verify_token, app_secret, wa_token, gemini_key):
            assert secret not in health.text

        ready = client.get("/ready")
        assert ready.status_code == 200
        assert ready.json()["status"] == "ready"

        # 2. Webhook GET verification and invalid signature rejection
        verify_ok = client.get(
            "/webhook",
            params={
                "hub.mode": "subscribe",
                "hub.verify_token": verify_token,
                "hub.challenge": "e2e-challenge-01",
            },
        )
        assert verify_ok.status_code == 200
        assert verify_ok.text == "e2e-challenge-01"

        bad_sig = client.post(
            "/webhook",
            content=json.dumps(
                build_simulated_text_webhook(
                    sender_phone=customer_phone,
                    sender_name=customer_name,
                    text="Hi",
                    message_id="wamid.e2e.badsig",
                )
            ).encode("utf-8"),
            headers={"Content-Type": "application/json", "X-Hub-Signature-256": "sha256=bad"},
        )
        assert bad_sig.status_code == 403
        assert len(graph_calls) == 0

        # 3. Status-only delivery event produces no outbound reply
        status_res = _signed_post(
            client,
            build_simulated_status_webhook(
                message_id="wamid.e2e.status.1",
                status="delivered",
                recipient_id=customer_phone,
            ),
            app_secret,
        )
        assert status_res["reason"] == "status_only"
        assert status_res["status_events"] == 1
        assert status_res["replies_sent"] == 0
        assert len(graph_calls) == 0

        # 4. FAQ scenario grounded in data/faq.csv
        fake_model.enqueue(
            ModelTurnResponse(
                tool_calls=[
                    ToolCallRequest(
                        call_id="faq_1",
                        name="search_faq",
                        arguments={"query": "cancellation policy", "limit": 2},
                    )
                ]
            ),
            ModelTurnResponse(
                text=(
                    "Free cancellation is available up to 15 minutes before scheduled pickup "
                    "or within 5 minutes of booking confirmation."
                )
            ),
        )
        faq_res = _signed_post(
            client,
            build_simulated_text_webhook(
                sender_phone=customer_phone,
                sender_name=customer_name,
                text="What is your cancellation policy?",
                message_id="wamid.e2e.faq.1",
            ),
            app_secret,
        )
        assert faq_res["processed_messages"] == 1
        assert faq_res["replies_sent"] == 1
        assert len(graph_calls) == 1
        assert graph_calls[-1]["url"] == (
            f"https://graph.facebook.com/v25.0/{phone_number_id}/messages"
        )
        assert graph_calls[-1]["body"]["type"] == "text"
        assert "Free cancellation" in graph_calls[-1]["body"]["text"]["body"]

        # 5. Fare quote scenario across Mini, Sedan, SUV from data/fares.csv
        fake_model.enqueue(
            ModelTurnResponse(
                tool_calls=[
                    ToolCallRequest(
                        call_id="fare_1",
                        name="quote_fares",
                        arguments={"distance_km": 18.0, "is_night": False},
                    )
                ]
            ),
            ModelTurnResponse(
                text="18 km estimates: Mini INR 330.00, Sedan INR 450.00, SUV INR 626.00."
            ),
        )
        fare_res = _signed_post(
            client,
            build_simulated_text_webhook(
                sender_phone=customer_phone,
                sender_name=customer_name,
                text="Quote fares for 18 km for Mini, Sedan, and SUV.",
                message_id="wamid.e2e.fare.1",
            ),
            app_secret,
        )
        assert fare_res["replies_sent"] == 1
        assert len(graph_calls) == 2
        assert graph_calls[-1]["body"]["type"] == "interactive"
        fare_buttons = [
            b["reply"]["id"]
            for b in graph_calls[-1]["body"]["interactive"]["action"]["buttons"]
        ]
        assert fare_buttons == ["vehicle_mini", "vehicle_sedan", "vehicle_suv"]

        # 6. Unavailable drivers scenario: exhaust all SUV drivers first
        container = app.state.container
        for idx in range(2):
            container.data_store.create_booking(
                BookingRequest(
                    customer_phone=f"+91980008880{idx}",
                    customer_name=f"Existing SUV Rider {idx + 1}",
                    pickup_location="Airport",
                    dropoff_location="Whitefield",
                    pickup_time="2026-12-11 08:30",
                    vehicle_type=VehicleType.SUV,
                    distance_km=20.0,
                    idempotency_key=f"e2e-exhaust-suv-{idx}",
                )
            )
        assert len(container.data_store.find_available_drivers(vehicle_type=VehicleType.SUV)) == 0
        sheets_rows_before_customer = len(fake_sheets.rows)

        fake_model.enqueue(
            ModelTurnResponse(
                tool_calls=[
                    ToolCallRequest(
                        call_id="unavail_1",
                        name="check_driver_availability",
                        arguments={"vehicle_type": "SUV"},
                    )
                ]
            ),
            ModelTurnResponse(
                text=(
                    "No SUV drivers are currently available, but Mini and Sedan cabs are ready. "
                    "Would you like to book a Sedan?"
                )
            ),
        )
        unavail_res = _signed_post(
            client,
            build_simulated_text_webhook(
                sender_phone=customer_phone,
                sender_name=customer_name,
                text="Do you have an SUV available now?",
                message_id="wamid.e2e.unavail.1",
            ),
            app_secret,
        )
        assert unavail_res["replies_sent"] == 1
        assert len(graph_calls) == 3
        assert graph_calls[-1]["body"]["type"] == "interactive"
        alt_btn_ids = [
            b["reply"]["id"]
            for b in graph_calls[-1]["body"]["interactive"]["action"]["buttons"]
        ]
        assert "vehicle_sedan" in alt_btn_ids
        assert "vehicle_mini" in alt_btn_ids
        assert container.data_store.list_bookings(customer_phone=customer_phone) == []

        # 7. Collect details & confirm gate: refuse booking before explicit confirmation
        fake_model.enqueue(
            ModelTurnResponse(
                tool_calls=[
                    ToolCallRequest(
                        call_id="draft_1",
                        name="update_trip_details",
                        arguments={
                            "pickup_location": "Indiranagar",
                            "dropoff_location": "Airport",
                            "pickup_time": "2026-12-11 10:00",
                            "vehicle_type": "Sedan",
                            "distance_km": 32.0,
                            "zone": "Airport",
                        },
                    )
                ]
            ),
            ModelTurnResponse(
                text=(
                    "Sedan from Indiranagar to Airport at 2026-12-11 10:00 (32 km) is quoted at "
                    "INR 730.00. Please confirm to assign a driver."
                )
            ),
        )
        draft_res = _signed_post(
            client,
            build_simulated_text_webhook(
                sender_phone=customer_phone,
                sender_name=customer_name,
                text="Book a Sedan from Indiranagar to Airport at 2026-12-11 10:00, 32 km",
                message_id="wamid.e2e.draft.1",
            ),
            app_secret,
        )
        assert draft_res["replies_sent"] == 1
        assert len(graph_calls) == 4
        assert graph_calls[-1]["body"]["type"] == "interactive"
        confirm_btn_ids = [
            b["reply"]["id"]
            for b in graph_calls[-1]["body"]["interactive"]["action"]["buttons"]
        ]
        assert "confirm_booking" in confirm_btn_ids
        assert container.data_store.list_bookings(customer_phone=customer_phone) == []

        # 8. Explicit confirmation -> single booking persisted + Graph API v25.0 confirmation card
        fake_model.enqueue(
            ModelTurnResponse(
                tool_calls=[
                    ToolCallRequest(
                        call_id="confirm_1",
                        name="confirm_and_create_booking",
                        arguments={"customer_confirmed": True},
                    )
                ]
            ),
            ModelTurnResponse(text="Your Sedan booking is confirmed!"),
        )
        confirm_webhook = build_simulated_interactive_webhook(
            sender_phone=customer_phone,
            sender_name=customer_name,
            interactive_id="confirm_booking",
            interactive_title="Confirm Booking",
            message_id="wamid.e2e.confirm.1",
        )
        confirm_res = _signed_post(client, confirm_webhook, app_secret)
        assert confirm_res["processed_messages"] == 1
        assert confirm_res["replies_sent"] == 1
        assert len(graph_calls) == 5

        customer_bookings = container.data_store.list_bookings(customer_phone=customer_phone)
        assert len(customer_bookings) == 1
        booking = customer_bookings[0]
        assert booking.status == BookingStatus.CONFIRMED
        assert booking.vehicle_type == VehicleType.SEDAN
        assert booking.sheets_synced is True
        assert len(fake_sheets.rows) == sheets_rows_before_customer + 1

        confirm_payload = graph_calls[-1]["body"]
        assert confirm_payload["type"] == "interactive"
        assert booking.booking_id in confirm_payload["interactive"]["body"]["text"]
        assert booking.driver_name in confirm_payload["interactive"]["body"]["text"]

        # Assigned driver is marked ASSIGNED in drivers.csv
        assigned_driver = next(
            d for d in container.data_store.list_drivers() if d.driver_id == booking.driver_id
        )
        assert assigned_driver.status == DriverStatus.ASSIGNED
        assert assigned_driver.current_booking_id == booking.booking_id

        # 9. Duplicate webhook delivery (exact same message_id replayed)
        dup_webhook_res = _signed_post(client, confirm_webhook, app_secret)
        assert dup_webhook_res["reason"] == "duplicate_only"
        assert dup_webhook_res["processed_messages"] == 0
        assert dup_webhook_res["duplicate_messages"] == 1
        assert dup_webhook_res["replies_sent"] == 0
        assert len(graph_calls) == 5
        assert len(container.data_store.list_bookings(customer_phone=customer_phone)) == 1
        assert len(fake_sheets.rows) == sheets_rows_before_customer + 1

        # 10. Duplicate confirmation intent on a NEW message_id deduplicates via booking_idempotency
        fake_model.enqueue(
            ModelTurnResponse(
                tool_calls=[
                    ToolCallRequest(
                        call_id="confirm_dup_2",
                        name="confirm_and_create_booking",
                        arguments={"customer_confirmed": True},
                    )
                ]
            ),
            ModelTurnResponse(
                text=f"Your booking {booking.booking_id} is already confirmed with {booking.driver_name}."
            ),
        )
        second_confirm_res = _signed_post(
            client,
            build_simulated_text_webhook(
                sender_phone=customer_phone,
                sender_name=customer_name,
                text="Yes please confirm my booking again",
                message_id="wamid.e2e.confirm.2",
            ),
            app_secret,
        )
        assert second_confirm_res["processed_messages"] == 1
        assert second_confirm_res["replies_sent"] == 1
        assert len(container.data_store.list_bookings(customer_phone=customer_phone)) == 1
        assert len(fake_sheets.rows) == sheets_rows_before_customer + 1
        # Does not emit a duplicate booking_confirmation interactive card; sends informative text
        assert graph_calls[-1]["body"]["type"] == "text"
        assert booking.booking_id in graph_calls[-1]["body"]["text"]["body"]

        # 11. Verify telemetry masks phone numbers and never leaks secrets
        telemetry_events = container.state_store.list_telemetry_events(limit=200)
        telemetry_blob = json.dumps([e.model_dump() for e in telemetry_events])
        assert customer_phone not in telemetry_blob
        assert "919876543210" not in telemetry_blob
        for secret in (verify_token, app_secret, wa_token, gemini_key):
            assert secret not in telemetry_blob

    # 12. Restart persistence check: fresh app instance preserves bookings, processed_messages, and memory
    restarted_model = FakeGeminiModel()
    restarted_app = create_app(
        settings=settings,
        sheets_client=fake_sheets,
        whatsapp_transport=httpx.MockTransport(mock_graph_handler),
        gemini_client=restarted_model,
        use_gemini_handler=True,
    )
    with TestClient(restarted_app) as restarted_client:
        # Replaying old message_id after restart is still deduplicated by SQLite
        replay_after_restart = _signed_post(restarted_client, confirm_webhook, app_secret)
        assert replay_after_restart["duplicate_messages"] == 1
        assert replay_after_restart["replies_sent"] == 0

        # Booking and session history survive restart
        booking_resp = restarted_client.get(f"/api/v1/bookings/{booking.booking_id}")
        assert booking_resp.status_code == 200
        assert booking_resp.json()["booking_id"] == booking.booking_id

        session_resp = restarted_client.get("/api/v1/conversation/sessions/whatsapp:919876543210")
        assert session_resp.status_code == 200
        assert session_resp.json()["turn_count"] >= 8


def test_simulated_offline_channel_unavailable_driver_and_duplicate_delivery(
    tmp_path: Path,
) -> None:
    """Verify offline SimulatedChannel + deterministic handler handles unavailable drivers and duplicates."""
    settings = load_settings(
        env_file=None,
        app_env="test",
        data_dir=tmp_path / "data",
        sqlite_db_path=tmp_path / "state" / "sim_offline.db",
        auto_seed_csv=True,
        channel_mode="simulated",
        platform_boundary_mode="dummy",
    )
    app = create_app(settings=settings)

    with TestClient(app) as client:
        container = app.state.container
        channel = container.boundaries.channel
        assert isinstance(channel, SimulatedChannel)

        # Exhaust all available Sedan drivers (DRV-201, DRV-202)
        for idx in range(2):
            container.data_store.create_booking(
                BookingRequest(
                    customer_phone=f"+91981110000{idx}",
                    customer_name=f"Prior Sedan {idx}",
                    pickup_location="Indiranagar",
                    dropoff_location="Airport",
                    pickup_time="2026-12-11 09:00",
                    vehicle_type=VehicleType.SEDAN,
                    distance_km=25.0,
                    idempotency_key=f"sim-exhaust-sedan-{idx}",
                )
            )

        # Rider requests Sedan route and tries to confirm when none are available
        route_resp = client.post(
            "/api/v1/channel/simulated/inbound",
            json={
                "sender_phone": "+919876509999",
                "sender_name": "Kiran",
                "text": "Book Sedan from Koramangala to Airport at 11:00 30 km",
                "message_id": "wamid.sim.unavail.route",
            },
        )
        assert route_resp.status_code == 200
        assert route_resp.json()["result"]["replies_sent"] == 1

        confirm_resp = client.post(
            "/api/v1/channel/simulated/inbound",
            json={
                "sender_phone": "+919876509999",
                "sender_name": "Kiran",
                "interactive_id": "confirm_booking",
                "interactive_title": "Confirm Booking",
                "message_id": "wamid.sim.unavail.confirm",
            },
        )
        assert confirm_resp.status_code == 200
        replies = confirm_resp.json()["replies"]
        assert len(replies) == 1
        assert "no Sedan driver is currently available" in replies[0]["payload"]["body_text"]
        assert container.data_store.list_bookings(customer_phone="+919876509999") == []

        # Duplicate delivery of the exact same message_id returns 0 new replies
        dup_resp = client.post(
            "/api/v1/channel/simulated/inbound",
            json={
                "sender_phone": "+919876509999",
                "sender_name": "Kiran",
                "interactive_id": "confirm_booking",
                "interactive_title": "Confirm Booking",
                "message_id": "wamid.sim.unavail.confirm",
            },
        )
        assert dup_resp.status_code == 200
        assert dup_resp.json()["result"]["duplicate_messages"] == 1
        assert dup_resp.json()["replies"] == []
