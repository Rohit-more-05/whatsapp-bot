"""Failed-send recovery tests (VIB-7): identical redelivery recovers without duplicates."""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from app.channels import SimulatedChannel
from app.config import load_settings
from app.main import create_app
from app.models import BookingRequest, BookingStatus, VehicleType

FIXTURE = Path(__file__).parent / "fixtures" / "whatsapp" / "text_greeting.json"
SEND_METHODS = ("send_text", "send_interactive", "send_interactive_list")


def _settings(tmp_path: Path, **extra: Any):
    return load_settings(
        env_file=None,
        app_env="test",
        data_dir=tmp_path / "data",
        sqlite_db_path=tmp_path / "state.db",
        channel_mode="simulated",
        platform_boundary_mode="dummy",
        **extra,
    )


def _fail_sends(channel: SimulatedChannel, remaining: list[int]) -> None:
    """Make the next ``remaining[0]`` send attempts raise; then delegate."""
    for name in SEND_METHODS:
        original = getattr(channel, name)

        def wrapper(*a: Any, _orig=original, **kw: Any):
            if remaining[0] > 0:
                remaining[0] -= 1
                raise RuntimeError("simulated definite send failure")
            return _orig(*a, **kw)

        setattr(channel, name, wrapper)


def _post(client: TestClient, payload: dict[str, Any]):
    return client.post(
        "/webhook",
        content=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
    )


def test_webhook_first_send_failure_recovers_on_identical_redelivery_and_restart(
    tmp_path: Path,
) -> None:
    settings = _settings(tmp_path)
    payload = json.loads(FIXTURE.read_text(encoding="utf-8"))

    app = create_app(settings=settings)
    with TestClient(app, raise_server_exceptions=False) as client:
        channel = app.state.container.boundaries.channel
        assert isinstance(channel, SimulatedChannel)
        _fail_sends(channel, [1])
        first = _post(client, payload)
        assert first.status_code >= 400
        assert len(channel.sent_messages) == 0

    # Restart, then identical redelivery must be reprocessed (no permanent duplicate marker).
    app2 = create_app(settings=settings)
    with TestClient(app2, raise_server_exceptions=False) as client2:
        channel2 = app2.state.container.boundaries.channel
        second = _post(client2, payload)
        assert second.status_code == 200
        assert second.json()["processed_messages"] == 1
        sent_after_recovery = len(channel2.sent_messages)
        assert sent_after_recovery >= 1

        third = _post(client2, payload)
        assert third.status_code == 200
        assert third.json()["duplicate_messages"] == 1
        assert len(channel2.sent_messages) == sent_after_recovery


def test_webhook_overlapping_deliveries_send_once(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    payload = json.loads(FIXTURE.read_text(encoding="utf-8"))
    app = create_app(settings=settings)
    with TestClient(app, raise_server_exceptions=False) as client:
        channel = app.state.container.boundaries.channel
        assert isinstance(channel, SimulatedChannel)
        results: list[int] = []

        def worker() -> None:
            results.append(_post(client, payload).status_code)

        threads = [threading.Thread(target=worker) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        baseline = len(channel.sent_messages)
        assert baseline >= 1
        assert 200 in results
        _post(client, payload)
        assert len(channel.sent_messages) == baseline


def test_integration_event_delivery_failed_recovers_on_same_event_redelivery(
    tmp_path: Path,
) -> None:
    api_key = "int-key-recovery"
    settings = _settings(tmp_path, integration_api_key=api_key)
    headers = {"X-Integration-Key": api_key}
    app = create_app(settings=settings)

    with TestClient(app, raise_server_exceptions=False) as client:
        container = app.state.container
        channel = container.boundaries.channel
        assert isinstance(channel, SimulatedChannel)
        booking = container.data_store.create_booking(
            BookingRequest(
                customer_phone="+919876543210",
                customer_name="Ananya Rao",
                pickup_location="Indiranagar",
                dropoff_location="Kempegowda Airport",
                pickup_time="2026-12-11 08:00",
                vehicle_type=VehicleType.SEDAN,
                distance_km=32.0,
                idempotency_key="recovery-booking-1",
            )
        ).booking
        body = {
            "event_id": "evt-recover-1",
            "event_type": "booking.completed",
            "source": "website",
            "booking_id": booking.booking_id,
        }
        _fail_sends(channel, [1])
        client.post("/integration/events", headers=headers, json=body)
        assert len(channel.sent_messages) == 0
        # Booking mutation preserved even though the send failed.
        mid = container.data_store.get_booking(booking.booking_id)
        assert mid is not None and mid.status == BookingStatus.COMPLETED

        r2 = client.post("/integration/events", headers=headers, json=body)
        assert r2.status_code == 200
        assert r2.json()["thank_you_sent"] is True
        assert len(channel.sent_messages) == 1

        r3 = client.post("/integration/events", headers=headers, json=body)
        assert r3.status_code == 200
        assert r3.json()["thank_you_sent"] is False
        assert len(channel.sent_messages) == 1
        final = container.data_store.get_booking(booking.booking_id)
        assert final is not None and final.status == BookingStatus.COMPLETED
