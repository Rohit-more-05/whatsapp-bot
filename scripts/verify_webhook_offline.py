"""Offline fixture demonstration for Meta WhatsApp webhooks, Graph API v25.0 replies, and simulated channel.

Run from the repository root:
    python scripts/verify_webhook_offline.py

Never reads ``.env`` and never makes live external network calls.
"""

from __future__ import annotations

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

from app.channels import compute_meta_signature
from app.config import load_settings
from app.main import create_app

FIXTURES_DIR = REPO_ROOT / "tests" / "fixtures" / "whatsapp"


def _load_fixture(name: str) -> dict[str, Any]:
    return json.loads((FIXTURES_DIR / name).read_text(encoding="utf-8"))


def main() -> None:
    app_secret = "offline-demo-app-secret"
    verify_token = "offline-demo-verify-token"
    graph_success = _load_fixture("graph_api_send_success.json")
    graph_calls: list[dict[str, Any]] = []

    def mock_graph_transport(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        graph_calls.append({"url": str(request.url), "type": body.get("type"), "to": body.get("to")})
        return httpx.Response(200, json=graph_success)

    with tempfile.TemporaryDirectory(prefix="tek_tranzit_demo_") as tmp:
        tmp_path = Path(tmp)

        # 1. Offline Graph API v25.0 webhook + reply sender demo (mocked HTTP transport)
        live_mock_settings = load_settings(
            env_file=None,
            app_env="test",
            data_dir=tmp_path / "live_mock_data",
            sqlite_db_path=tmp_path / "live_mock.db",
            channel_mode="whatsapp",
            platform_boundary_mode="live",
            wa_token="offline-mock-token",
            wa_phone_number_id="998877665544332",
            wa_verify_token=verify_token,
            wa_app_secret=app_secret,
            wa_api_version="v25.0",
        )
        app = create_app(
            settings=live_mock_settings,
            whatsapp_transport=httpx.MockTransport(mock_graph_transport),
        )

        with TestClient(app) as client:
            verify_resp = client.get(
                "/webhook",
                params={
                    "hub.mode": "subscribe",
                    "hub.verify_token": verify_token,
                    "hub.challenge": "demo-challenge-25",
                },
            )
            assert verify_resp.status_code == 200 and verify_resp.text == "demo-challenge-25"
            print(f"[GET /webhook] Verified challenge={verify_resp.text!r}")

            def post_signed(fixture_name: str) -> dict[str, Any]:
                raw = json.dumps(_load_fixture(fixture_name)).encode("utf-8")
                sig = compute_meta_signature(raw, app_secret)
                resp = client.post(
                    "/webhook",
                    content=raw,
                    headers={"Content-Type": "application/json", "X-Hub-Signature-256": sig},
                )
                assert resp.status_code == 200, resp.text
                return resp.json()

            status_res = post_signed("status_only_delivered.json")
            print(
                f"[POST /webhook status_only] status_events={status_res['status_events']} "
                f"replies_sent={status_res['replies_sent']} reason={status_res['reason']}"
            )

            greet_1 = post_signed("text_greeting.json")
            greet_dup = post_signed("text_greeting.json")
            print(
                f"[POST /webhook dedup] first_replies={greet_1['replies_sent']} "
                f"duplicate_replies={greet_dup['replies_sent']} "
                f"duplicates={greet_dup['duplicate_messages']}"
            )

            route_res = post_signed("text_route_booking.json")
            confirm_res = post_signed("interactive_button_confirm.json")
            print(
                f"[POST /webhook booking] quote_replies={route_res['replies_sent']} "
                f"confirmation_replies={confirm_res['replies_sent']}"
            )
            print(f"[Graph API v25.0 Mock] Dispatched {len(graph_calls)} outbound payloads:")
            for idx, call in enumerate(graph_calls, start=1):
                print(f"  {idx}. POST {call['url']} type={call['type']} to={call['to']}")

        # 2. Simulated offline channel API demo
        sim_settings = load_settings(
            env_file=None,
            app_env="test",
            data_dir=tmp_path / "sim_data",
            sqlite_db_path=tmp_path / "sim.db",
            channel_mode="simulated",
            platform_boundary_mode="dummy",
        )
        sim_app = create_app(settings=sim_settings)
        with TestClient(sim_app) as client:
            r1 = client.post(
                "/api/v1/channel/simulated/inbound",
                json={"sender_phone": "+919876501111", "text": "Hi"},
            )
            r2 = client.post(
                "/api/v1/channel/simulated/inbound",
                json={
                    "sender_phone": "+919876501111",
                    "interactive_id": "action_fares",
                    "interactive_title": "Check Fares",
                },
            )
            outbox = client.get(
                "/api/v1/channel/simulated/outbox",
                params={"recipient": "+919876501111"},
            ).json()
            assert r1.status_code == 200 and r2.status_code == 200
            print(
                f"[Simulated Channel] Recorded {outbox['count']} offline outbound replies "
                f"(boundary={outbox['boundary_name']})"
            )


if __name__ == "__main__":
    main()
