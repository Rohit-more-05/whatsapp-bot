"""Comprehensive offline tests for the Gemini booking & FAQ engine using a fake model.

All tests run strictly offline with ``env_file=None`` and never inspect, copy, log,
or edit any real ``.env`` file.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from google.genai import types

from app.boundaries.platform import LivePlatformBoundaryBlockedError
from app.channels import SimulatedChannel
from app.config import Settings, load_settings
from app.container import build_container
from app.engine import (
    ConversationRequest,
    FakeGeminiModel,
    GeminiBookingFAQEngine,
    GeminiConfigurationError,
    GoogleGenAIClient,
    ModelTurnResponse,
    ToolCallRequest,
    build_genai_contents,
    build_genai_tools,
)
from app.main import create_app
from app.models import BookingRequest, DriverStatus, VehicleType


def _make_offline_settings(tmp_path: Path, **overrides: Any) -> Settings:
    defaults: dict[str, Any] = {
        "env_file": None,
        "app_env": "test",
        "data_dir": tmp_path / "data",
        "sqlite_db_path": tmp_path / "state" / "engine_test.db",
        "auto_seed_csv": True,
        "channel_mode": "simulated",
        "platform_boundary_mode": "dummy",
        "google_sheets_sync_enabled": False,
        "telemetry_enabled": True,
        "telemetry_store_in_sqlite": True,
    }
    defaults.update(overrides)
    return load_settings(**defaults)


def test_full_multiturn_conversation_faq_quote_availability_collect_confirm_once_and_restart(
    tmp_path: Path,
) -> None:
    """Verify full booking + FAQ journey, SQLite memory across restart, website events, and telemetry."""
    settings = _make_offline_settings(
        tmp_path,
        gemini_api_key="never-leak-this-gemini-secret",
        wa_token="never-leak-this-wa-secret",
    )
    fake_model = FakeGeminiModel()
    container = build_container(settings, gemini_client=fake_model)
    container.startup()
    engine = container.conversation_engine

    customer_phone = "+919876543210"
    session_id = f"web:{customer_phone}"

    # --- Turn 1: FAQ question grounded in data/faq.csv ---
    fake_model.enqueue(
        ModelTurnResponse(
            tool_calls=[
                ToolCallRequest(
                    call_id="c1",
                    name="search_faq",
                    arguments={"query": "cancellation policy airport waiting", "limit": 2},
                )
            ]
        ),
        ModelTurnResponse(
            text=(
                "Free cancellation is available up to 15 minutes before pickup or within "
                "5 minutes of confirmation. Airport pickups also include 30 minutes of free waiting."
            ),
            usage={"prompt_token_count": 120, "candidates_token_count": 32, "total_token_count": 152},
        ),
    )
    r1 = engine.handle_turn(
        ConversationRequest(
            customer_id=customer_phone,
            customer_name="Ananya Rao",
            channel="web",
            session_id=session_id,
            text="What is your cancellation policy and airport waiting grace time?",
            correlation_id="corr-turn-1",
        )
    )
    assert r1.fallback_used is False
    assert r1.intent == "faq"
    assert len(r1.tool_calls) == 1
    assert r1.tool_calls[0].name == "search_faq"
    assert r1.tool_calls[0].ok is True
    assert r1.tool_calls[0].result["match_count"] >= 1
    assert "Free cancellation" in r1.reply_text

    # --- Turn 2: Quote Mini, Sedan, and SUV fares ---
    fake_model.enqueue(
        ModelTurnResponse(
            tool_calls=[
                ToolCallRequest(
                    call_id="c2",
                    name="quote_fares",
                    arguments={"distance_km": 20.0, "is_night": False},
                )
            ]
        ),
        ModelTurnResponse(
            text=(
                "For a 20 km trip:\n"
                "- Mini: INR 360.00\n"
                "- Sedan: INR 490.00\n"
                "- SUV: INR 680.00\n"
                "Which cab category would you like?"
            )
        ),
    )
    r2 = engine.handle_turn(
        ConversationRequest(
            customer_id=customer_phone,
            customer_name="Ananya Rao",
            channel="web",
            session_id=session_id,
            text="Can you quote Mini, Sedan, and SUV fares for 20 km?",
            correlation_id="corr-turn-2",
        )
    )
    assert r2.intent == "fare_quote"
    assert {q.vehicle_type for q in r2.quotes} == {
        VehicleType.MINI,
        VehicleType.SEDAN,
        VehicleType.SUV,
    }
    quote_map = {q.vehicle_type.value: q.estimated_fare_inr for q in r2.quotes}
    # Mini: 60 + 20*12 + 40*1.5 = 360; Sedan: 90 + 20*16 + 40*2 = 490; SUV: 140 + 20*22 + 40*2.5 = 680
    assert quote_map == {"Mini": 360.0, "Sedan": 490.0, "SUV": 680.0}
    assert len(r2.suggested_actions) == 3

    # Verify Turn 2 received Turn 1's conversation memory from SQLite.
    turn2_messages = fake_model.recorded_calls[2]["messages"]
    assert any("cancellation policy" in str(m.get("text", "")).lower() for m in turn2_messages)
    assert any("free cancellation" in str(m.get("text", "")).lower() for m in turn2_messages)

    # --- Turn 3: Check driver availability & collect partial trip details ---
    fake_model.enqueue(
        ModelTurnResponse(
            tool_calls=[
                ToolCallRequest(
                    call_id="c3a",
                    name="check_driver_availability",
                    arguments={"vehicle_type": "Sedan", "zone": "Airport"},
                ),
                ToolCallRequest(
                    call_id="c3b",
                    name="update_trip_details",
                    arguments={
                        "pickup_location": "Indiranagar",
                        "dropoff_location": "Airport",
                        "vehicle_type": "Sedan",
                        "zone": "Airport",
                    },
                ),
            ]
        ),
        ModelTurnResponse(
            text=(
                "We have 2 Sedan drivers available near the Airport zone. "
                "To prepare your booking from Indiranagar to Airport, please share your "
                "pickup time and approximate trip distance in km."
            )
        ),
    )
    r3 = engine.handle_turn(
        ConversationRequest(
            customer_id=customer_phone,
            customer_name="Ananya Rao",
            channel="web",
            session_id=session_id,
            text="I need a Sedan from Indiranagar to Airport. Are drivers available?",
            correlation_id="corr-turn-3",
        )
    )
    assert r3.intent == "collect_details"
    assert r3.missing_fields == ["pickup_time", "distance_km"]
    avail_result = next(tc for tc in r3.tool_calls if tc.name == "check_driver_availability")
    assert avail_result.result["available"] is True
    assert avail_result.result["available_count"] == 2
    # Driver phone numbers must never be exposed prior to booking confirmation.
    assert "phone" not in str(avail_result.result["drivers"])
    assert len(container.data_store.list_bookings()) == 0

    # --- Turn 4: Collect remaining trip details -> ready for confirmation ---
    fake_model.enqueue(
        ModelTurnResponse(
            tool_calls=[
                ToolCallRequest(
                    call_id="c4",
                    name="update_trip_details",
                    arguments={
                        "pickup_time": "2026-12-11 08:30",
                        "distance_km": 32.0,
                        "notes": "Flight AI-502",
                    },
                )
            ]
        ),
        ModelTurnResponse(
            text=(
                "Here is your Sedan trip summary:\n"
                "Indiranagar -> Airport at 2026-12-11 08:30 (32 km)\n"
                "Estimated fare: INR 730.00.\n"
                "Reply 'confirm' to book this ride."
            )
        ),
    )
    r4 = engine.handle_turn(
        ConversationRequest(
            customer_id=customer_phone,
            customer_name="Ananya Rao",
            channel="web",
            session_id=session_id,
            text="Pickup at 2026-12-11 08:30, distance is about 32 km, Flight AI-502.",
            correlation_id="corr-turn-4",
        )
    )
    assert r4.intent == "booking_confirmation"
    assert r4.missing_fields == []
    assert r4.booking is None
    assert r4.suggested_actions[0].id == "confirm_booking"
    assert len(container.data_store.list_bookings()) == 0

    # --- Turn 5: Customer explicitly confirms -> persist booking ONCE ---
    fake_model.enqueue(
        ModelTurnResponse(
            tool_calls=[
                ToolCallRequest(
                    call_id="c5",
                    name="confirm_and_create_booking",
                    arguments={"customer_confirmed": True},
                )
            ]
        ),
        ModelTurnResponse(
            text="Your Sedan cab is confirmed! Driver Rohan Kulkarni has been assigned."
        ),
    )
    r5 = engine.handle_turn(
        ConversationRequest(
            customer_id=customer_phone,
            customer_name="Ananya Rao",
            channel="web",
            session_id=session_id,
            text="Yes, please confirm the booking.",
            correlation_id="corr-turn-5",
        )
    )
    assert r5.intent == "booking_confirmed"
    assert r5.booking is not None
    assert r5.booking_created is True
    assert r5.booking_deduplicated is False
    booking_id = r5.booking.booking_id
    assigned_driver_id = r5.booking.driver_id
    assert booking_id.startswith("TTB-")
    assert r5.booking.vehicle_type == VehicleType.SEDAN
    assert r5.booking.pickup_location == "Indiranagar"
    assert r5.booking.dropoff_location == "Airport"
    assert r5.booking.channel == "web"
    assert len(container.data_store.list_bookings()) == 1

    # --- Turn 6: Duplicate confirmation retry -> MUST NOT create a second booking ---
    fake_model.enqueue(
        ModelTurnResponse(
            tool_calls=[
                ToolCallRequest(
                    call_id="c6",
                    name="confirm_and_create_booking",
                    arguments={"customer_confirmed": True},
                )
            ]
        ),
        ModelTurnResponse(
            text=f"Your booking {booking_id} is already confirmed. No duplicate ride was created."
        ),
    )
    r6 = engine.handle_turn(
        ConversationRequest(
            customer_id=customer_phone,
            customer_name="Ananya Rao",
            channel="web",
            session_id=session_id,
            text="Confirm please!",
            correlation_id="corr-turn-6",
        )
    )
    assert r6.intent == "booking_confirmed"
    assert r6.booking is not None
    assert r6.booking.booking_id == booking_id
    assert r6.booking.driver_id == assigned_driver_id
    assert r6.booking_created is False
    assert r6.booking_deduplicated is True
    assert len(container.data_store.list_bookings()) == 1

    # Verify website integration events & dispatch boundary events (persisted strictly once for creation)
    website_events = container.state_store.list_platform_events(boundary="website_dummy", limit=50)
    website_types = [ev.event_type for ev in website_events]
    assert "conversation.faq_answered" in website_types
    assert "conversation.fare_quoted" in website_types
    assert "conversation.availability_checked" in website_types
    assert "conversation.trip_draft_updated" in website_types
    assert website_types.count("booking.created") == 1

    dispatch_events = container.state_store.list_platform_events(
        boundary="dispatch_dummy", limit=50
    )
    assert [ev.event_type for ev in dispatch_events].count("driver_assigned") == 1

    # Website events and telemetry must NEVER leak raw phone numbers or secrets.
    website_blob = str([ev.model_dump() for ev in website_events])
    assert customer_phone not in website_blob
    assert "never-leak-this-gemini-secret" not in website_blob
    assert "never-leak-this-wa-secret" not in website_blob

    telemetry_events = container.state_store.list_telemetry_events(limit=200)
    telemetry_names = {ev.event_name for ev in telemetry_events}
    assert {
        "engine.turn.completed",
        "engine.model.generate",
        "engine.tool.execute",
    }.issubset(telemetry_names)
    telemetry_blob = str([ev.model_dump() for ev in telemetry_events])
    assert customer_phone not in telemetry_blob
    assert "3210" in telemetry_blob
    assert "never-leak-this-gemini-secret" not in telemetry_blob
    assert "never-leak-this-wa-secret" not in telemetry_blob

    # --- Turn 7: Simulated process restart (fresh AppContainer on same SQLite + CSV files) ---
    restarted_model = FakeGeminiModel(
        steps=[
            ModelTurnResponse(
                tool_calls=[
                    ToolCallRequest(call_id="c7a", name="get_booking_status", arguments={}),
                    ToolCallRequest(
                        call_id="c7b",
                        name="cancel_booking",
                        arguments={"reason": "Plan changed"},
                    ),
                ]
            ),
            ModelTurnResponse(text=f"Booking {booking_id} has been cancelled."),
        ]
    )
    restarted_container = build_container(settings, gemini_client=restarted_model)
    restarted_container.startup()
    r7 = restarted_container.conversation_engine.handle_turn(
        ConversationRequest(
            customer_id=customer_phone,
            customer_name="Ananya Rao",
            channel="web",
            session_id=session_id,
            text="Please cancel my booking, my plan changed.",
            correlation_id="corr-turn-7",
        )
    )
    assert r7.intent == "booking_cancelled"
    assert r7.booking is not None
    assert r7.booking.booking_id == booking_id
    assert r7.booking.status.value == "cancelled"
    # Restarted model saw prior turns loaded from SQLite.
    assert len(restarted_model.recorded_calls[0]["messages"]) >= 10
    # Assigned driver was released back to available.
    released_driver = restarted_container.data_store.get_driver(assigned_driver_id)
    assert released_driver is not None
    assert released_driver.status == DriverStatus.AVAILABLE


def test_same_turn_double_confirm_persists_strictly_once(tmp_path: Path) -> None:
    """Even if Gemini emits two confirm_and_create_booking calls in one turn, persist once."""
    settings = _make_offline_settings(tmp_path)
    fake_model = FakeGeminiModel(
        steps=[
            ModelTurnResponse(
                tool_calls=[
                    ToolCallRequest(
                        call_id="dup1",
                        name="confirm_and_create_booking",
                        arguments={
                            "customer_confirmed": True,
                            "pickup_location": "MG Road",
                            "dropoff_location": "Whitefield",
                            "pickup_time": "2026-12-11 14:00",
                            "vehicle_type": "Mini",
                            "distance_km": 16.0,
                        },
                    ),
                    ToolCallRequest(
                        call_id="dup2",
                        name="confirm_and_create_booking",
                        arguments={"customer_confirmed": True},
                    ),
                ]
            ),
            ModelTurnResponse(text="Confirmed your Mini cab once!"),
        ]
    )
    container = build_container(settings, gemini_client=fake_model)
    container.startup()

    resp = container.conversation_engine.handle_turn(
        ConversationRequest(
            customer_id="+919800009999",
            customer_name="Kiran",
            channel="simulated",
            text="Confirm my Mini from MG Road to Whitefield at 14:00 (16 km)",
        )
    )
    assert resp.booking is not None
    assert resp.booking_created is True
    assert resp.booking_deduplicated is True
    assert resp.tool_calls[0].result["created"] is True
    assert resp.tool_calls[1].result["created"] is False
    assert resp.tool_calls[1].result["deduplicated"] is True
    assert len(container.data_store.list_bookings()) == 1


def test_confirmation_and_missing_details_guardrails(tmp_path: Path) -> None:
    """Engine refuses to persist bookings when confirmation is false or required fields are missing."""
    settings = _make_offline_settings(tmp_path)
    fake_model = FakeGeminiModel(
        steps=[
            # Attempt 1: premature booking without customer_confirmed=True
            ModelTurnResponse(
                tool_calls=[
                    ToolCallRequest(
                        call_id="g1",
                        name="confirm_and_create_booking",
                        arguments={
                            "customer_confirmed": False,
                            "pickup_location": "Koramangala",
                            "dropoff_location": "Airport",
                            "vehicle_type": "SUV",
                        },
                    )
                ]
            ),
            ModelTurnResponse(
                text="Please share your pickup time and distance, then confirm to book."
            ),
            # Attempt 2: customer_confirmed=True while pickup_time and distance_km are still missing
            ModelTurnResponse(
                tool_calls=[
                    ToolCallRequest(
                        call_id="g2",
                        name="confirm_and_create_booking",
                        arguments={"customer_confirmed": True},
                    )
                ]
            ),
            ModelTurnResponse(text="I still need your pickup time and distance in km."),
        ]
    )
    container = build_container(settings, gemini_client=fake_model)
    container.startup()

    r1 = container.conversation_engine.handle_turn(
        ConversationRequest(
            customer_id="+919811110001",
            text="SUV from Koramangala to Airport",
        )
    )
    assert r1.tool_calls[0].ok is False
    assert r1.tool_calls[0].error == "confirmation_required"
    assert r1.booking is None
    assert len(container.data_store.list_bookings()) == 0

    r2 = container.conversation_engine.handle_turn(
        ConversationRequest(
            customer_id="+919811110001",
            text="Yes confirm",
        )
    )
    assert r2.tool_calls[0].ok is False
    assert r2.tool_calls[0].error == "missing_trip_details"
    assert set(r2.tool_calls[0].result["missing_fields"]) == {"pickup_time", "distance_km"}
    assert r2.booking is None
    assert len(container.data_store.list_bookings()) == 0


def test_no_available_driver_failure_and_alternative_vehicle_recovery(tmp_path: Path) -> None:
    """When all Sedan drivers are busy, engine surfaces alternatives and lets customer switch to SUV."""
    settings = _make_offline_settings(tmp_path)
    fake_model = FakeGeminiModel()
    container = build_container(settings, gemini_client=fake_model)
    container.startup()

    # Book both available Sedan drivers so none remain.
    for idx in range(2):
        container.data_store.create_booking(
            BookingRequest(
                customer_phone=f"+91970000000{idx}",
                customer_name=f"Rider {idx}",
                pickup_location="Central",
                dropoff_location="Airport",
                pickup_time="2026-12-11 09:00",
                vehicle_type=VehicleType.SEDAN,
                distance_km=25.0,
                idempotency_key=f"exhaust-sedan-{idx}",
            )
        )

    fake_model.enqueue(
        ModelTurnResponse(
            tool_calls=[
                ToolCallRequest(
                    call_id="na1",
                    name="confirm_and_create_booking",
                    arguments={
                        "customer_confirmed": True,
                        "pickup_location": "HSR Layout",
                        "dropoff_location": "Airport",
                        "pickup_time": "2026-12-11 11:00",
                        "vehicle_type": "Sedan",
                        "distance_km": 35.0,
                    },
                )
            ]
        ),
        ModelTurnResponse(
            text="Sorry, no Sedan drivers are free right now. Mini and SUV are available—want an SUV?"
        ),
    )
    r1 = container.conversation_engine.handle_turn(
        ConversationRequest(
            customer_id="+919822220002",
            customer_name="Dev",
            text="Confirm Sedan from HSR Layout to Airport at 11:00 (35 km)",
        )
    )
    assert r1.booking is None
    assert r1.tool_calls[0].ok is False
    assert r1.tool_calls[0].error == "no_available_driver"
    assert set(r1.tool_calls[0].result["available_alternatives"]) == {"Mini", "SUV"}
    assert {a.id for a in r1.suggested_actions} == {"vehicle_mini", "vehicle_suv"}

    # Customer switches to SUV and succeeds.
    fake_model.enqueue(
        ModelTurnResponse(
            tool_calls=[
                ToolCallRequest(
                    call_id="na2",
                    name="confirm_and_create_booking",
                    arguments={"customer_confirmed": True, "vehicle_type": "SUV"},
                )
            ]
        ),
        ModelTurnResponse(text="Great, your SUV booking is confirmed!"),
    )
    r2 = container.conversation_engine.handle_turn(
        ConversationRequest(
            customer_id="+919822220002",
            customer_name="Dev",
            text="Yes, book the SUV instead.",
        )
    )
    assert r2.booking is not None
    assert r2.booking_created is True
    assert r2.booking.vehicle_type == VehicleType.SUV


def test_failure_paths_unknown_tool_invalid_args_timeout_error_empty_and_loop_guard(
    tmp_path: Path,
) -> None:
    """Verify every failure path degrades safely with telemetry and zero side-effect corruption."""
    settings = _make_offline_settings(tmp_path, gemini_max_tool_rounds=3)
    fake_model = FakeGeminiModel()
    container = build_container(settings, gemini_client=fake_model)
    container.startup()
    engine = container.conversation_engine

    # 1. Unknown tool + invalid tool args -> model receives structured error & recovers on round 2.
    fake_model.enqueue(
        ModelTurnResponse(
            tool_calls=[
                ToolCallRequest(call_id="u1", name="book_helicopter", arguments={}),
                ToolCallRequest(
                    call_id="u2",
                    name="quote_fares",
                    arguments={"distance_km": -5, "vehicle_type": "Rocket"},
                ),
            ]
        ),
        ModelTurnResponse(
            text="We only offer Mini, Sedan, and SUV cabs with positive trip distances."
        ),
    )
    r_recover = engine.handle_turn(
        ConversationRequest(customer_id="+919833330001", text="Quote a rocket for -5 km")
    )
    assert r_recover.fallback_used is False
    assert r_recover.tool_calls[0].ok is False
    assert r_recover.tool_calls[0].error == "unknown_tool"
    assert r_recover.tool_calls[1].ok is False
    assert r_recover.tool_calls[1].error == "validation_error"
    assert "Mini, Sedan, and SUV" in r_recover.reply_text

    # 2. Model timeout
    fake_model.enqueue(TimeoutError("Simulated Gemini timeout"))
    r_timeout = engine.handle_turn(
        ConversationRequest(customer_id="+919833330001", text="Hello?", correlation_id="corr-to")
    )
    assert r_timeout.fallback_used is True
    assert r_timeout.error_code == "model_timeout"
    assert r_timeout.intent == "fallback"
    assert r_timeout.reply_text

    # 3. Unexpected model runtime error
    fake_model.enqueue(RuntimeError("Simulated Gemini 503"))
    r_err = engine.handle_turn(
        ConversationRequest(customer_id="+919833330001", text="Try again", correlation_id="corr-503")
    )
    assert r_err.fallback_used is True
    assert r_err.error_code == "model_error"

    # 4. Empty model response
    fake_model.enqueue(ModelTurnResponse(text="   ", tool_calls=[]))
    r_empty = engine.handle_turn(
        ConversationRequest(customer_id="+919833330001", text="Anything there?")
    )
    assert r_empty.fallback_used is True
    assert r_empty.error_code == "empty_model_response"
    assert len(r_empty.reply_text) > 10

    # 5. Infinite tool-calling loop capped by gemini_max_tool_rounds=3
    for idx in range(5):
        fake_model.enqueue(
            ModelTurnResponse(
                tool_calls=[
                    ToolCallRequest(
                        call_id=f"loop_{idx}",
                        name="list_fare_cards",
                        arguments={},
                    )
                ]
            )
        )
    r_loop = engine.handle_turn(
        ConversationRequest(customer_id="+919833330002", text="Show fares forever")
    )
    assert r_loop.fallback_used is True
    assert r_loop.error_code == "max_tool_rounds_exceeded"
    assert len(r_loop.tool_calls) == 3

    # 6. Unsupported media type fast-path (does not invoke model)
    calls_before = len(fake_model.recorded_calls)
    r_media = engine.handle_turn(
        ConversationRequest(
            customer_id="+919833330002",
            message_type="image",
            text="",
        )
    )
    assert r_media.fallback_used is True
    assert r_media.error_code == "unsupported_media"
    assert len(fake_model.recorded_calls) == calls_before

    # Verify fallback telemetry events were recorded cleanly in SQLite.
    fallbacks = container.state_store.list_telemetry_events(
        event_name="engine.turn.fallback", limit=20
    )
    fallback_reasons = {ev.attributes["reason"] for ev in fallbacks}
    assert {
        "model_timeout",
        "model_error",
        "empty_model_response",
        "max_tool_rounds_exceeded",
    }.issubset(fallback_reasons)


def test_cross_customer_booking_isolation(tmp_path: Path) -> None:
    """A customer cannot inspect or cancel another customer's booking via tools."""
    settings = _make_offline_settings(tmp_path)
    fake_model = FakeGeminiModel()
    container = build_container(settings, gemini_client=fake_model)
    container.startup()

    created = container.data_store.create_booking(
        BookingRequest(
            customer_phone="+919811111111",
            customer_name="Alice",
            pickup_location="Indiranagar",
            dropoff_location="Airport",
            pickup_time="2026-12-11 10:00",
            vehicle_type=VehicleType.MINI,
            distance_km=20.0,
            idempotency_key="alice-ride-1",
        )
    ).booking

    fake_model.enqueue(
        ModelTurnResponse(
            tool_calls=[
                ToolCallRequest(
                    call_id="iso1",
                    name="get_booking_status",
                    arguments={"booking_id": created.booking_id},
                ),
                ToolCallRequest(
                    call_id="iso2",
                    name="cancel_booking",
                    arguments={"booking_id": created.booking_id, "reason": "Unauthorized"},
                ),
            ]
        ),
        ModelTurnResponse(text="I could not find that booking on your account."),
    )
    resp = container.conversation_engine.handle_turn(
        ConversationRequest(
            customer_id="+919822222222",
            customer_name="Bob",
            text=f"Cancel booking {created.booking_id}",
        )
    )
    assert resp.tool_calls[0].ok is False
    assert resp.tool_calls[0].error == "booking_not_found"
    assert resp.tool_calls[1].ok is False
    assert resp.tool_calls[1].error == "booking_not_found"
    still_confirmed = container.data_store.get_booking(created.booking_id)
    assert still_confirmed is not None
    assert still_confirmed.status.value == "confirmed"


def test_dummy_boundary_blocks_live_gemini_and_sdk_adapter_works_with_offline_stub(
    tmp_path: Path,
) -> None:
    """Dummy boundary strictly blocks GoogleGenAIClient; live adapter builds valid google-genai payloads."""
    dummy_settings = _make_offline_settings(
        tmp_path,
        platform_boundary_mode="dummy",
        gemini_api_key="dummy-key-blocked-in-dummy-mode",
    )
    container = build_container(dummy_settings)
    container.startup()

    # Direct GoogleGenAIClient call in dummy mode raises LivePlatformBoundaryBlockedError.
    live_client = GoogleGenAIClient.from_settings(dummy_settings, boundaries=container.boundaries)
    with pytest.raises(LivePlatformBoundaryBlockedError):
        live_client.generate(
            system_instruction="test",
            messages=[{"role": "user", "text": "Hi"}],
            tools=container.conversation_engine.toolbox.tool_specs(),
        )

    # Through the engine, dummy boundary fails closed cleanly with telemetry.
    resp = container.conversation_engine.handle_turn(
        ConversationRequest(customer_id="+919844440000", text="Hi")
    )
    assert resp.fallback_used is True
    assert resp.error_code == "live_boundary_blocked"

    # Verify missing API key in live mode raises GeminiConfigurationError.
    live_no_key_settings = _make_offline_settings(
        tmp_path / "live_no_key",
        platform_boundary_mode="live",
        gemini_api_key="",
    )
    live_no_key_container = build_container(live_no_key_settings)
    live_no_key_container.startup()
    no_key_client = GoogleGenAIClient.from_settings(
        live_no_key_settings, boundaries=live_no_key_container.boundaries
    )
    with pytest.raises(GeminiConfigurationError):
        no_key_client.generate(
            system_instruction="test",
            messages=[{"role": "user", "text": "Hi"}],
            tools=[],
        )

    # Verify GoogleGenAIClient constructs real google.genai.types payloads using an offline SDK stub.
    captured_sdk_calls: list[dict[str, Any]] = []

    class FakeSDKModels:
        def generate_content(
            self, *, model: str, contents: list[types.Content], config: types.GenerateContentConfig
        ) -> Any:
            captured_sdk_calls.append({"model": model, "contents": contents, "config": config})
            if len(captured_sdk_calls) == 1:
                fn_part = types.Part.from_function_call(
                    name="quote_fares",
                    args={"distance_km": 10.0, "vehicle_type": "Mini"},
                )
                return SimpleNamespace(
                    candidates=[
                        SimpleNamespace(
                            finish_reason="STOP",
                            content=types.Content(role="model", parts=[fn_part]),
                        )
                    ],
                    usage_metadata=SimpleNamespace(
                        prompt_token_count=50, candidates_token_count=12, total_token_count=62
                    ),
                )
            text_part = types.Part.from_text(text="Mini fare for 10 km is INR 210.00.")
            return SimpleNamespace(
                candidates=[
                    SimpleNamespace(
                        finish_reason="STOP",
                        content=types.Content(role="model", parts=[text_part]),
                    )
                ],
                usage_metadata=SimpleNamespace(
                    prompt_token_count=80, candidates_token_count=15, total_token_count=95
                ),
            )

    fake_sdk_client = SimpleNamespace(models=FakeSDKModels())
    live_settings = _make_offline_settings(
        tmp_path / "live_stub",
        platform_boundary_mode="live",
        gemini_api_key="stub-key",
        gemini_model="gemini-2.5-flash",
    )
    live_container = build_container(live_settings)
    live_container.startup()
    sdk_adapter = GoogleGenAIClient.from_settings(
        live_settings,
        boundaries=live_container.boundaries,
        sdk_client=fake_sdk_client,
    )
    stub_engine = GeminiBookingFAQEngine(
        model=sdk_adapter,
        data_store=live_container.data_store,
        state_store=live_container.state_store,
        boundaries=live_container.boundaries,
        telemetry=live_container.telemetry,
    )
    sdk_resp = stub_engine.handle_turn(
        ConversationRequest(customer_id="+919855550000", text="Mini fare for 10 km?")
    )
    assert sdk_resp.fallback_used is False
    assert "INR 210.00" in sdk_resp.reply_text
    assert len(captured_sdk_calls) == 2
    first_cfg: types.GenerateContentConfig = captured_sdk_calls[0]["config"]
    assert first_cfg.automatic_function_calling is not None
    assert first_cfg.automatic_function_calling.disable is True
    assert first_cfg.tools is not None
    declared_names = {fd.name for fd in first_cfg.tools[0].function_declarations}
    assert {
        "search_faq",
        "list_fare_cards",
        "quote_fares",
        "check_driver_availability",
        "update_trip_details",
        "confirm_and_create_booking",
        "get_booking_status",
        "cancel_booking",
    }.issubset(declared_names)
    # Verify helper conversions directly
    built_tools = build_genai_tools(stub_engine.toolbox.tool_specs())
    assert len(built_tools) == 1
    built_contents = build_genai_contents(
        [
            {"role": "user", "text": "Hi"},
            {"role": "model", "tool_calls": [{"name": "list_fare_cards", "arguments": {}}]},
            {"role": "tool", "tool_responses": [{"name": "list_fare_cards", "response": {"ok": True}}]},
        ]
    )
    assert len(built_contents) == 3


def test_fastapi_conversation_endpoint_and_simulated_channel_webhook_with_fake_model(
    tmp_path: Path,
) -> None:
    """Verify channel-neutral HTTP endpoint AND SimulatedChannel webhook handler with FakeGeminiModel."""
    settings = _make_offline_settings(tmp_path)
    fake_model = FakeGeminiModel(
        steps=[
            # 1. Direct channel-neutral POST /api/v1/conversation/turn (FAQ)
            ModelTurnResponse(
                tool_calls=[
                    ToolCallRequest(call_id="api1", name="search_faq", arguments={"query": "payment"})
                ]
            ),
            ModelTurnResponse(text="We accept UPI, cards, corporate billing, and cash."),
            # 2. Simulated channel inbound -> quote + ready for confirmation
            ModelTurnResponse(
                tool_calls=[
                    ToolCallRequest(
                        call_id="sim1",
                        name="update_trip_details",
                        arguments={
                            "pickup_location": "Jayanagar",
                            "dropoff_location": "Airport",
                            "pickup_time": "Tomorrow 07:00",
                            "vehicle_type": "Sedan",
                            "distance_km": 36.0,
                        },
                    )
                ]
            ),
            ModelTurnResponse(
                text="Sedan from Jayanagar to Airport (36 km) is INR 810.00. Confirm?"
            ),
            # 3. Simulated channel interactive confirm button -> booking persisted once + confirmation card
            ModelTurnResponse(
                tool_calls=[
                    ToolCallRequest(
                        call_id="sim2",
                        name="confirm_and_create_booking",
                        arguments={"customer_confirmed": True},
                    )
                ]
            ),
            ModelTurnResponse(text="Booking confirmed!"),
        ]
    )
    app = create_app(settings=settings, gemini_client=fake_model)

    with TestClient(app) as client:
        # 1. Channel-neutral HTTP endpoint
        turn_resp = client.post(
            "/api/v1/conversation/turn",
            json={
                "customer_id": "+919866660001",
                "customer_name": "Meera",
                "channel": "web",
                "text": "What payment methods do you take?",
            },
            headers={"X-Correlation-ID": "corr-http-1"},
        )
        assert turn_resp.status_code == 200
        turn_data = turn_resp.json()
        assert turn_data["intent"] == "faq"
        assert "UPI" in turn_data["reply_text"]
        assert turn_data["correlation_id"] == "corr-http-1"

        session_resp = client.get("/api/v1/conversation/sessions/web:+919866660001")
        assert session_resp.status_code == 200
        assert session_resp.json()["turn_count"] == 2

        # 2. Simulated WhatsApp inbound routed through GeminiInboundMessageHandler
        sim_quote = client.post(
            "/api/v1/channel/simulated/inbound",
            json={
                "sender_phone": "+919866660002",
                "sender_name": "Rohan",
                "text": "Book Sedan from Jayanagar to Airport tomorrow 07:00 36 km",
                "message_id": "wamid.gemini.001",
            },
        )
        assert sim_quote.status_code == 200
        sim_quote_data = sim_quote.json()
        assert sim_quote_data["result"]["replies_sent"] == 1
        assert sim_quote_data["replies"][0]["event_type"] == "outbound_interactive"

        # 3. Duplicate webhook message_id must be deduplicated BEFORE calling Gemini again.
        calls_before_dup = len(fake_model.recorded_calls)
        sim_dup = client.post(
            "/api/v1/channel/simulated/inbound",
            json={
                "sender_phone": "+919866660002",
                "sender_name": "Rohan",
                "text": "Book Sedan from Jayanagar to Airport tomorrow 07:00 36 km",
                "message_id": "wamid.gemini.001",
            },
        )
        assert sim_dup.status_code == 200
        assert sim_dup.json()["result"]["duplicate_messages"] == 1
        assert len(fake_model.recorded_calls) == calls_before_dup

        # 4. Interactive confirmation button creates booking and dispatches booking_confirmation
        sim_confirm = client.post(
            "/api/v1/channel/simulated/inbound",
            json={
                "sender_phone": "+919866660002",
                "sender_name": "Rohan",
                "interactive_id": "confirm_booking",
                "interactive_title": "Confirm Booking",
                "message_id": "wamid.gemini.002",
            },
        )
        assert sim_confirm.status_code == 200
        confirm_replies = sim_confirm.json()["replies"]
        assert len(confirm_replies) == 1
        assert confirm_replies[0]["event_type"] == "booking_confirmation"
        booking_id = confirm_replies[0]["payload"]["booking_id"]
        assert booking_id.startswith("TTB-")

        channel = app.state.container.boundaries.channel
        assert isinstance(channel, SimulatedChannel)
        assert len(channel.sent_messages) == 2
        assert len(app.state.container.data_store.list_bookings()) == 1


def test_sdk_adapter_filters_thought_parts_and_maps_httpx_timeout(tmp_path: Path) -> None:
    """Thinking parts must not leak to customer text; httpx timeouts map to model_timeout."""
    live_settings = _make_offline_settings(
        tmp_path,
        platform_boundary_mode="live",
        gemini_api_key="stub-key-never-leak",
        gemini_model="gemini-2.5-flash",
    )
    container = build_container(live_settings)
    container.startup()

    class ThinkingAndTimeoutSDKModels:
        def __init__(self) -> None:
            self.calls = 0

        def generate_content(
            self, *, model: str, contents: list[types.Content], config: types.GenerateContentConfig
        ) -> Any:
            del model, contents, config
            self.calls += 1
            if self.calls == 1:
                thought_part = types.Part(text="INTERNAL_CHAIN_OF_THOUGHT", thought=True)
                answer_part = types.Part.from_text(text="Mini starts at INR 60 base fare.")
                return SimpleNamespace(
                    candidates=[
                        SimpleNamespace(
                            finish_reason="STOP",
                            content=types.Content(role="model", parts=[thought_part, answer_part]),
                        )
                    ]
                )
            raise httpx.ReadTimeout("timeout with ?key=stub-key-never-leak")

    sdk_adapter = GoogleGenAIClient.from_settings(
        live_settings,
        boundaries=container.boundaries,
        sdk_client=SimpleNamespace(models=ThinkingAndTimeoutSDKModels()),
    )
    engine = GeminiBookingFAQEngine(
        model=sdk_adapter,
        data_store=container.data_store,
        state_store=container.state_store,
        boundaries=container.boundaries,
        telemetry=container.telemetry,
    )

    r1 = engine.handle_turn(
        ConversationRequest(customer_id="+919877770001", text="What is Mini base fare?")
    )
    assert r1.fallback_used is False
    assert r1.reply_text == "Mini starts at INR 60 base fare."
    assert "INTERNAL_CHAIN_OF_THOUGHT" not in r1.reply_text

    r2 = engine.handle_turn(
        ConversationRequest(customer_id="+919877770001", text="And Sedan?")
    )
    assert r2.fallback_used is True
    assert r2.error_code == "model_timeout"
    telemetry_blob = str(
        [ev.model_dump() for ev in container.state_store.list_telemetry_events(limit=50)]
    )
    assert "stub-key-never-leak" not in telemetry_blob


def test_new_trip_after_confirmed_booking_resets_stale_draft_and_odd_history_starts_with_user(
    tmp_path: Path,
) -> None:
    """Starting a second booking clears stale trip fields; odd history slices stay user-led."""
    settings = _make_offline_settings(tmp_path, conversation_history_limit=3)
    fake_model = FakeGeminiModel(
        steps=[
            # Trip 1: complete + confirm
            ModelTurnResponse(
                tool_calls=[
                    ToolCallRequest(
                        call_id="t1",
                        name="confirm_and_create_booking",
                        arguments={
                            "customer_confirmed": True,
                            "pickup_location": "Indiranagar",
                            "dropoff_location": "Airport",
                            "pickup_time": "2026-12-11 08:30",
                            "vehicle_type": "Mini",
                            "distance_km": 32.0,
                            "notes": "Flight AI-502",
                        },
                    )
                ]
            ),
            ModelTurnResponse(text="First ride confirmed!"),
            # Turn 2: casual FAQ so history grows past 3 turns
            ModelTurnResponse(text="Yes, GST invoices are available."),
            # Turn 3: start a brand-new trip with only pickup & dropoff -> stale fields must clear
            ModelTurnResponse(
                tool_calls=[
                    ToolCallRequest(
                        call_id="t3",
                        name="update_trip_details",
                        arguments={
                            "pickup_location": "Koramangala",
                            "dropoff_location": "MG Road",
                        },
                    )
                ]
            ),
            ModelTurnResponse(
                text="Got it! What pickup time, cab type, and distance for Koramangala to MG Road?"
            ),
        ]
    )
    container = build_container(settings, gemini_client=fake_model)
    container.startup()
    engine = container.conversation_engine

    r1 = engine.handle_turn(
        ConversationRequest(
            customer_id="+919888880001",
            text="Confirm Mini from Indiranagar to Airport at 08:30, 32 km",
        )
    )
    assert r1.booking_created is True
    assert r1.booking is not None

    engine.handle_turn(
        ConversationRequest(customer_id="+919888880001", text="Do you give GST invoices?")
    )

    r3 = engine.handle_turn(
        ConversationRequest(
            customer_id="+919888880001",
            text="Now I want another cab from Koramangala to MG Road",
        )
    )
    assert r3.intent == "collect_details"
    assert r3.missing_fields == ["pickup_time", "vehicle_type", "distance_km"]
    assert r3.trip_draft["pickup_location"] == "Koramangala"
    assert r3.trip_draft["dropoff_location"] == "MG Road"
    assert r3.trip_draft["pickup_time"] is None
    assert r3.trip_draft["distance_km"] is None
    assert r3.trip_draft["notes"] == ""
    assert r3.trip_draft["confirmed_booking_id"] is None

    # Turn 3 had 4 prior turns sliced with history_limit=3 -> leading model turn must be trimmed.
    turn3_messages = fake_model.recorded_calls[3]["messages"]
    assert turn3_messages[0]["role"] == "user"
