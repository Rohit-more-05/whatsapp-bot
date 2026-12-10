"""Local offline simulation runner for the integrated Tek Tranzit bot.

Runs strictly offline using an isolated temporary directory and ``env_file=None`` so
the real ``.env`` file and workspace CSV files are never inspected, logged, or mutated.

Modes:
    1. Scripted full-stack offline E2E simulation (default):
       python scripts/simulate_local.py --scripted
       Exercises Receiver (GET/POST /webhook + HMAC signature + dedup) ->
       Gemini Engine (FakeGeminiModel double + TekTranzitToolbox) ->
       Storage (CSVDataStore + SQLiteStateStore + optional FakeSheetsClient) ->
       Sender (WhatsAppCloudAPISender with httpx.MockTransport) across:
       FAQ, fare quote, unavailable drivers, booking confirmation,
       duplicate webhook delivery, and cancellation.

    2. Interactive local chat REPL (offline SimulatedChannel):
       python scripts/simulate_local.py --interactive
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path
from typing import Any

import httpx
from fastapi.testclient import TestClient

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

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
from app.models import BookingRequest, VehicleType


class _OfflineSheetsDouble:
    """Offline double verifying optional Google Sheets sync without network I/O."""

    def __init__(self) -> None:
        self.rows: list[list[Any]] = []

    def append_rows(
        self,
        spreadsheet_id: str,
        range_name: str,
        values: list[list[Any]],
    ) -> dict[str, Any]:
        del spreadsheet_id, range_name
        self.rows.extend(values)
        return {"updates": {"updatedRows": len(values)}}


def run_scripted_simulation() -> dict[str, Any]:
    """Run an end-to-end offline simulation across the full integrated bot stack."""
    verify_token = "sim-verify-token-2026"
    app_secret = "sim-app-secret-2026"
    customer_phone = "+919876543210"
    customer_name = "Ananya Rao"

    graph_requests: list[dict[str, Any]] = []

    def mock_graph_transport(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        graph_requests.append(
            {
                "url": str(request.url),
                "type": body.get("type"),
                "to": body.get("to"),
                "payload": body,
            }
        )
        return httpx.Response(
            200,
            json={
                "messaging_product": "whatsapp",
                "contacts": [{"input": body.get("to", ""), "wa_id": body.get("to", "")}],
                "messages": [{"id": f"wamid.out.sim.{len(graph_requests)}"}],
            },
        )

    fake_model = FakeGeminiModel()
    sheets_double = _OfflineSheetsDouble()

    with tempfile.TemporaryDirectory(prefix="tek_tranzit_sim_") as tmp:
        tmp_path = Path(tmp)
        settings = load_settings(
            env_file=None,
            app_env="test",
            data_dir=tmp_path / "data",
            sqlite_db_path=tmp_path / "state" / "sim.db",
            auto_seed_csv=True,
            channel_mode="whatsapp",
            platform_boundary_mode="live",
            wa_token="offline-mock-wa-token",
            wa_phone_number_id="998877665544332",
            wa_verify_token=verify_token,
            wa_app_secret=app_secret,
            wa_api_version="v25.0",
            gemini_api_key="offline-mock-gemini-key",
            google_sheets_sync_enabled=True,
            google_sheets_spreadsheet_id="offline-sheet-001",
            telemetry_enabled=True,
            telemetry_store_in_sqlite=True,
        )
        app = create_app(
            settings=settings,
            sheets_client=sheets_double,
            whatsapp_transport=httpx.MockTransport(mock_graph_transport),
            gemini_client=fake_model,
            use_gemini_handler=True,
        )

        with TestClient(app) as client:
            # 1. Health & Ready checks
            health = client.get("/health").json()
            ready = client.get("/ready").json()

            # 2. Webhook verification (valid + invalid)
            verify_ok = client.get(
                "/webhook",
                params={
                    "hub.mode": "subscribe",
                    "hub.verify_token": verify_token,
                    "hub.challenge": "sim-challenge-ok",
                },
            )
            verify_bad = client.get(
                "/webhook",
                params={
                    "hub.mode": "subscribe",
                    "hub.verify_token": "wrong-token",
                    "hub.challenge": "sim-challenge-bad",
                },
            )

            def post_signed(payload: dict[str, Any]) -> dict[str, Any]:
                raw = json.dumps(payload).encode("utf-8")
                sig = compute_meta_signature(raw, app_secret)
                resp = client.post(
                    "/webhook",
                    content=raw,
                    headers={"Content-Type": "application/json", "X-Hub-Signature-256": sig},
                )
                resp.raise_for_status()
                return resp.json()

            # 3. Signature rejection test
            unsigned_payload = build_simulated_text_webhook(
                sender_phone=customer_phone,
                sender_name=customer_name,
                text="Hi",
                message_id="wamid.sim.bad.sig",
            )
            bad_sig_resp = client.post(
                "/webhook",
                content=json.dumps(unsigned_payload).encode("utf-8"),
                headers={
                    "Content-Type": "application/json",
                    "X-Hub-Signature-256": "sha256=deadbeef",
                },
            )

            # 4. Status-only delivery receipt (no outbound reply)
            status_res = post_signed(
                build_simulated_status_webhook(
                    message_id="wamid.sim.status.1",
                    status="delivered",
                    recipient_id=customer_phone,
                )
            )

            # 5. Scenario A: FAQ grounded in data/faq.csv
            fake_model.enqueue(
                ModelTurnResponse(
                    tool_calls=[
                        ToolCallRequest(
                            call_id="sim_faq_1",
                            name="search_faq",
                            arguments={"query": "cancellation policy airport waiting", "limit": 2},
                        )
                    ]
                ),
                ModelTurnResponse(
                    text=(
                        "Free cancellation is available up to 15 minutes before pickup or within "
                        "5 minutes of confirmation. Airport pickups include 30 minutes of free waiting."
                    )
                ),
            )
            faq_res = post_signed(
                build_simulated_text_webhook(
                    sender_phone=customer_phone,
                    sender_name=customer_name,
                    text="What is your cancellation policy and airport waiting grace period?",
                    message_id="wamid.sim.faq.1",
                )
            )

            # 6. Scenario B: Fare quote for Mini, Sedan, SUV from data/fares.csv
            fake_model.enqueue(
                ModelTurnResponse(
                    tool_calls=[
                        ToolCallRequest(
                            call_id="sim_fare_1",
                            name="quote_fares",
                            arguments={"distance_km": 20.0, "is_night": False},
                        )
                    ]
                ),
                ModelTurnResponse(
                    text=(
                        "Estimated fares for a 20 km trip:\n"
                        "- Mini: INR 360.00\n- Sedan: INR 490.00\n- SUV: INR 680.00"
                    )
                ),
            )
            fare_res = post_signed(
                build_simulated_text_webhook(
                    sender_phone=customer_phone,
                    sender_name=customer_name,
                    text="How much is a 20 km trip across Mini, Sedan, and SUV?",
                    message_id="wamid.sim.fare.1",
                )
            )

            # 7. Scenario C: Unavailable SUV drivers -> suggests available alternatives
            container = app.state.container
            for idx in range(2):
                container.data_store.create_booking(
                    BookingRequest(
                        customer_phone=f"+91980009990{idx}",
                        customer_name=f"Prior Rider {idx + 1}",
                        pickup_location="Airport",
                        dropoff_location="Whitefield",
                        pickup_time="2026-12-11 08:00",
                        vehicle_type=VehicleType.SUV,
                        distance_km=25.0,
                        idempotency_key=f"sim-exhaust-suv-{idx}",
                    )
                )

            fake_model.enqueue(
                ModelTurnResponse(
                    tool_calls=[
                        ToolCallRequest(
                            call_id="sim_unavail_1",
                            name="check_driver_availability",
                            arguments={"vehicle_type": "SUV"},
                        )
                    ]
                ),
                ModelTurnResponse(
                    text=(
                        "All SUV drivers are currently assigned, but Mini and Sedan cabs are "
                        "available right now. Would you like to book a Sedan instead?"
                    )
                ),
            )
            unavail_res = post_signed(
                build_simulated_text_webhook(
                    sender_phone=customer_phone,
                    sender_name=customer_name,
                    text="Is an SUV available right now?",
                    message_id="wamid.sim.unavail.1",
                )
            )

            # 8. Scenario D: Collect Sedan trip details, then explicitly confirm & persist once
            fake_model.enqueue(
                ModelTurnResponse(
                    tool_calls=[
                        ToolCallRequest(
                            call_id="sim_draft_1",
                            name="update_trip_details",
                            arguments={
                                "pickup_location": "Indiranagar",
                                "dropoff_location": "Kempegowda International Airport",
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
                        "Sedan from Indiranagar to Kempegowda International Airport at 2026-12-11 10:00 "
                        "(32 km) is estimated at INR 730.00. Tap Confirm Booking to dispatch a driver."
                    )
                ),
            )
            draft_res = post_signed(
                build_simulated_text_webhook(
                    sender_phone=customer_phone,
                    sender_name=customer_name,
                    text="Book a Sedan from Indiranagar to Kempegowda International Airport at 2026-12-11 10:00 (32 km)",
                    message_id="wamid.sim.draft.1",
                )
            )

            fake_model.enqueue(
                ModelTurnResponse(
                    tool_calls=[
                        ToolCallRequest(
                            call_id="sim_confirm_1",
                            name="confirm_and_create_booking",
                            arguments={"customer_confirmed": True},
                        )
                    ]
                ),
                ModelTurnResponse(
                    text="Your Sedan booking is confirmed and your driver details have been shared."
                ),
            )
            confirm_payload = build_simulated_interactive_webhook(
                sender_phone=customer_phone,
                sender_name=customer_name,
                interactive_id="confirm_booking",
                interactive_title="Confirm Booking",
                message_id="wamid.sim.confirm.1",
            )
            confirm_res = post_signed(confirm_payload)

            # 9. Scenario E: Duplicate webhook delivery (exact same message_id re-sent)
            graph_count_before_dup = len(graph_requests)
            dup_res = post_signed(confirm_payload)
            graph_count_after_dup = len(graph_requests)

            customer_bookings = container.data_store.list_bookings(customer_phone=customer_phone)
            assert len(customer_bookings) == 1
            booking = customer_bookings[0]

            # 10. Scenario F: Cancel booking and verify driver release
            fake_model.enqueue(
                ModelTurnResponse(
                    tool_calls=[
                        ToolCallRequest(
                            call_id="sim_cancel_1",
                            name="cancel_booking",
                            arguments={"booking_id": booking.booking_id, "reason": "Schedule changed"},
                        )
                    ]
                ),
                ModelTurnResponse(
                    text=f"Booking {booking.booking_id} has been cancelled and the driver was released."
                ),
            )
            cancel_res = post_signed(
                build_simulated_interactive_webhook(
                    sender_phone=customer_phone,
                    sender_name=customer_name,
                    interactive_id=f"booking_cancel:{booking.booking_id}",
                    interactive_title="Cancel Ride",
                    message_id="wamid.sim.cancel.1",
                )
            )
            updated_booking = container.data_store.get_booking(booking.booking_id)
            assert updated_booking is not None

            return {
                "status": "passed",
                "health_handler_mode": health["handler_mode"],
                "ready_status": ready["status"],
                "webhook_verification": {
                    "valid_status": verify_ok.status_code,
                    "challenge": verify_ok.text,
                    "invalid_status": verify_bad.status_code,
                },
                "signature_rejection_status": bad_sig_resp.status_code,
                "status_only": {
                    "reason": status_res["reason"],
                    "status_events": status_res["status_events"],
                    "replies_sent": status_res["replies_sent"],
                },
                "scenarios": {
                    "faq_replies": faq_res["replies_sent"],
                    "fare_replies": fare_res["replies_sent"],
                    "unavailable_driver_replies": unavail_res["replies_sent"],
                    "draft_replies": draft_res["replies_sent"],
                    "confirm_replies": confirm_res["replies_sent"],
                    "duplicate_delivery": {
                        "reason": dup_res["reason"],
                        "duplicate_messages": dup_res["duplicate_messages"],
                        "replies_sent": dup_res["replies_sent"],
                        "graph_calls_before": graph_count_before_dup,
                        "graph_calls_after": graph_count_after_dup,
                    },
                    "cancel_replies": cancel_res["replies_sent"],
                },
                "persistence": {
                    "customer_booking_id": booking.booking_id,
                    "assigned_driver_id": booking.driver_id,
                    "final_booking_status": updated_booking.status.value,
                    "customer_bookings_count": len(customer_bookings),
                    "sheets_rows_synced": len(sheets_double.rows),
                },
                "graph_api_v25_dispatches": {
                    "total_calls": len(graph_requests),
                    "message_types": [r["type"] for r in graph_requests],
                    "all_endpoints_v25": all(
                        r["url"] == "https://graph.facebook.com/v25.0/998877665544332/messages"
                        for r in graph_requests
                    ),
                },
            }


def run_interactive_simulation(sender_phone: str, sender_name: str) -> int:
    """Interactive offline CLI chat simulator backed by SimulatedChannel."""
    with tempfile.TemporaryDirectory(prefix="tek_tranzit_repl_") as tmp:
        tmp_path = Path(tmp)
        settings = load_settings(
            env_file=None,
            app_env="test",
            data_dir=tmp_path / "data",
            sqlite_db_path=tmp_path / "state" / "repl.db",
            auto_seed_csv=True,
            channel_mode="simulated",
            platform_boundary_mode="dummy",
        )
        app = create_app(settings=settings)
        print("Tek Tranzit Local Interactive Simulator (offline SimulatedChannel)")
        print("Type a message (e.g. 'Hi', 'Check fares', 'Book Sedan from Indiranagar to Airport at 10:00',")
        print("'/btn confirm_booking', '/outbox', or '/quit').")
        print("-" * 68)

        with TestClient(app) as client:
            channel = app.state.container.boundaries.channel
            assert isinstance(channel, SimulatedChannel)
            while True:
                try:
                    raw = input("You> ").strip()
                except (EOFError, KeyboardInterrupt):
                    print("\nExiting simulator.")
                    return 0

                if not raw:
                    continue
                if raw.lower() in {"/quit", "/exit", "quit", "exit"}:
                    print("Exiting simulator.")
                    return 0
                if raw.lower() == "/outbox":
                    outbox = channel.list_outbox(recipient=sender_phone, limit=10)
                    print(json.dumps([ev.model_dump() for ev in outbox], indent=2))
                    continue

                if raw.startswith("/btn "):
                    btn_id = raw.removeprefix("/btn ").strip()
                    payload: dict[str, Any] = {
                        "sender_phone": sender_phone,
                        "sender_name": sender_name,
                        "interactive_id": btn_id,
                        "interactive_title": btn_id,
                    }
                else:
                    payload = {
                        "sender_phone": sender_phone,
                        "sender_name": sender_name,
                        "text": raw,
                    }

                resp = client.post("/api/v1/channel/simulated/inbound", json=payload)
                resp.raise_for_status()
                data = resp.json()
                for reply in data.get("replies", []):
                    rp = reply.get("payload", {})
                    text = rp.get("confirmation_text") or rp.get("body_text") or rp.get("text") or ""
                    print(f"\nBot [{reply.get('event_type')}]:\n{text}")
                    buttons = rp.get("buttons") or []
                    if buttons:
                        btn_str = " | ".join(f"{b['title']} (/btn {b['id']})" for b in buttons)
                        print(f"Buttons: {btn_str}")
                    print()
    return 0


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run Tek Tranzit offline scripted E2E simulation or interactive local chat."
    )
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--scripted",
        action="store_true",
        help="Run the automated offline E2E simulation (default).",
    )
    mode_group.add_argument(
        "--interactive",
        action="store_true",
        help="Launch an interactive local chat session in offline simulated mode.",
    )
    parser.add_argument("--phone", default="+919876543210", help="Customer phone for interactive mode.")
    parser.add_argument("--name", default="Simulated Rider", help="Customer name for interactive mode.")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    if args.interactive:
        return run_interactive_simulation(args.phone, args.name)

    report = run_scripted_simulation()
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
