"""Offline fixture-driven demonstration of WhatsApp webhook and Graph API v25.0 replies.

Run with:
    python -m app.channels.demo

Uses an isolated temporary directory and ``env_file=None`` so the real ``.env`` file
and workspace CSV data are never inspected, logged, or modified.
"""

from __future__ import annotations

import json
import tempfile
from pathlib import Path
from typing import Any

import httpx
from fastapi.testclient import TestClient

from app.channels import SimulatedChannel, compute_meta_signature
from app.config import load_settings
from app.main import create_app

DEFAULT_FIXTURES_DIR = Path(__file__).resolve().parents[2] / "tests" / "fixtures" / "whatsapp"


def _load_fixture(fixtures_dir: Path, name: str) -> dict[str, Any]:
    return json.loads((fixtures_dir / name).read_text(encoding="utf-8"))


def run_offline_fixture_demo(fixtures_dir: Path | None = None) -> dict[str, Any]:
    """Execute an end-to-end offline demonstration across simulated and mock Graph API v25.0."""
    resolved_dir = fixtures_dir or DEFAULT_FIXTURES_DIR
    verify_token = "demo-verify-token"
    app_secret = "demo-app-secret"

    with tempfile.TemporaryDirectory(prefix="tek_tranzit_demo_") as tmp:
        tmp_path = Path(tmp)

        # 1. Offline SimulatedChannel demonstration
        sim_settings = load_settings(
            env_file=None,
            app_env="test",
            data_dir=tmp_path / "sim_data",
            sqlite_db_path=tmp_path / "sim_state.db",
            auto_seed_csv=True,
            channel_mode="simulated",
            platform_boundary_mode="dummy",
            wa_verify_token=verify_token,
            wa_app_secret=app_secret,
            wa_api_version="v25.0",
        )
        sim_app = create_app(settings=sim_settings)

        with TestClient(sim_app) as client:
            verify_ok = client.get(
                "/webhook",
                params={
                    "hub.mode": "subscribe",
                    "hub.verify_token": verify_token,
                    "hub.challenge": "demo-challenge-2026",
                },
            )
            verify_bad = client.get(
                "/webhook",
                params={
                    "hub.mode": "subscribe",
                    "hub.verify_token": "wrong-token",
                    "hub.challenge": "demo-challenge-2026",
                },
            )

            greeting_bytes = json.dumps(
                _load_fixture(resolved_dir, "text_greeting.json")
            ).encode("utf-8")
            bad_sig = client.post(
                "/webhook",
                content=greeting_bytes,
                headers={
                    "Content-Type": "application/json",
                    "X-Hub-Signature-256": "sha256=invalid",
                },
            )

            def signed_post(fixture_name: str) -> dict[str, Any]:
                raw = json.dumps(_load_fixture(resolved_dir, fixture_name)).encode("utf-8")
                sig = compute_meta_signature(raw, app_secret)
                resp = client.post(
                    "/webhook",
                    content=raw,
                    headers={
                        "Content-Type": "application/json",
                        "X-Hub-Signature-256": sig,
                    },
                )
                resp.raise_for_status()
                return resp.json()

            greeting_res = signed_post("text_greeting.json")
            duplicate_res = signed_post("text_greeting.json")
            status_only_res = signed_post("status_only_delivered.json")
            fares_res = signed_post("interactive_button_fares.json")
            route_res = signed_post("text_route_booking.json")
            confirm_res = signed_post("interactive_button_confirm.json")

            channel = sim_app.state.container.boundaries.channel
            assert isinstance(channel, SimulatedChannel)
            outbox = channel.list_outbox(limit=20)
            booking_id = next(
                (
                    ev.payload.get("booking_id")
                    for ev in outbox
                    if ev.event_type == "booking_confirmation"
                ),
                None,
            )

        # 2. Offline Graph API v25.0 MockTransport demonstration
        captured_graph_calls: list[dict[str, Any]] = []
        success_body = _load_fixture(resolved_dir, "graph_api_send_success.json")

        def mock_graph_handler(request: httpx.Request) -> httpx.Response:
            captured_graph_calls.append(
                {
                    "url": str(request.url),
                    "payload": json.loads(request.content.decode("utf-8")),
                }
            )
            return httpx.Response(200, json=success_body)

        live_mock_settings = load_settings(
            env_file=None,
            app_env="test",
            data_dir=tmp_path / "live_data",
            sqlite_db_path=tmp_path / "live_state.db",
            auto_seed_csv=True,
            channel_mode="whatsapp",
            platform_boundary_mode="live",
            wa_token="offline-mock-token",
            wa_phone_number_id="998877665544332",
            wa_verify_token=verify_token,
            wa_app_secret=app_secret,
            wa_api_version="v25.0",
        )
        live_mock_app = create_app(
            settings=live_mock_settings,
            whatsapp_transport=httpx.MockTransport(mock_graph_handler),
        )

        with TestClient(live_mock_app) as client:
            for fixture_name in ("text_route_booking.json", "interactive_button_confirm.json"):
                raw = json.dumps(_load_fixture(resolved_dir, fixture_name)).encode("utf-8")
                sig = compute_meta_signature(raw, app_secret)
                resp = client.post(
                    "/webhook",
                    content=raw,
                    headers={
                        "Content-Type": "application/json",
                        "X-Hub-Signature-256": sig,
                    },
                )
                resp.raise_for_status()

        return {
            "webhook_verify": {
                "valid_status": verify_ok.status_code,
                "valid_challenge": verify_ok.text,
                "invalid_status": verify_bad.status_code,
            },
            "signature_validation": {
                "invalid_status": bad_sig.status_code,
                "valid_processed": greeting_res["processed_messages"],
                "signature_validated": greeting_res["signature_validated"],
            },
            "deduplication": {
                "reason": duplicate_res["reason"],
                "duplicate_messages": duplicate_res["duplicate_messages"],
                "replies_sent": duplicate_res["replies_sent"],
            },
            "status_only": {
                "reason": status_only_res["reason"],
                "status_events": status_only_res["status_events"],
                "replies_sent": status_only_res["replies_sent"],
            },
            "simulated_journey": {
                "fares_replies": fares_res["replies_sent"],
                "route_replies": route_res["replies_sent"],
                "confirm_replies": confirm_res["replies_sent"],
                "outbox_count": len(outbox),
                "outbox_event_types": [ev.event_type for ev in outbox],
                "booking_id": booking_id,
            },
            "graph_api_v25_mock": {
                "calls_captured": len(captured_graph_calls),
                "endpoints": [c["url"] for c in captured_graph_calls],
                "message_types": [c["payload"]["type"] for c in captured_graph_calls],
            },
        }


def main() -> None:
    report = run_offline_fixture_demo()
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
