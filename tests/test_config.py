"""Tests for typed configuration loading, secret redaction, and .env.example."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from app.config import load_settings


def test_default_offline_settings_without_env_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("PORT", raising=False)
    settings = load_settings(
        env_file=None,
        data_dir=tmp_path / "data",
        sqlite_db_path=tmp_path / "state.db",
    )
    assert settings.port == 8000
    assert settings.wa_api_version == "v25.0"
    assert settings.gemini_model == "gemini-2.5-flash"
    assert settings.channel_mode == "simulated"
    assert settings.platform_boundary_mode == "dummy"
    assert settings.is_dummy_boundary is True
    assert settings.google_sheets_sync_enabled is False
    assert settings.has_wa_credentials is False
    assert settings.has_gemini_credentials is False


def test_load_settings_from_isolated_temp_env_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("PORT", raising=False)
    temp_env = tmp_path / "sample.env"
    temp_env.write_text(
        (
            "PORT=9090\n"
            "WA_TOKEN=dummy_wa_secret_token_value\n"
            "WA_PHONE_NUMBER_ID=1234567890\n"
            "WA_VERIFY_TOKEN=dummy_verify_secret\n"
            "WA_API_VERSION=25.0\n"
            "GEMINI_API_KEY=dummy_gemini_secret_key\n"
            "GEMINI_MODEL=gemini-2.5-pro\n"
            "NGROK_AUTHTOKEN=dummy_ngrok_secret\n"
            "GOOGLE_SHEETS_SYNC_ENABLED=true\n"
            "GOOGLE_SHEETS_SPREADSHEET_ID=sheet-id-123"
        ),
        encoding="utf-8",
    )

    settings = load_settings(env_file=temp_env)
    assert settings.port == 9090
    assert settings.wa_api_version == "v25.0"
    assert settings.wa_phone_number_id == "1234567890"
    assert settings.wa_messages_url == "https://graph.facebook.com/v25.0/1234567890/messages"
    assert settings.gemini_model == "gemini-2.5-pro"
    assert settings.google_sheets_sync_enabled is True
    assert settings.google_sheets_spreadsheet_id == "sheet-id-123"
    assert settings.has_wa_credentials is True
    assert settings.has_gemini_credentials is True

    # Ensure SecretStr values never leak via repr/str or redacted_summary()
    summary_text = str(settings.redacted_summary())
    repr_text = repr(settings)
    for secret in (
        "dummy_wa_secret_token_value",
        "dummy_verify_secret",
        "dummy_gemini_secret_key",
        "dummy_ngrok_secret",
    ):
        assert secret not in summary_text
        assert secret not in repr_text


def test_invalid_port_rejected() -> None:
    with pytest.raises(ValidationError):
        load_settings(env_file=None, port=70000)


def test_env_example_contains_required_keys() -> None:
    env_example = Path(__file__).resolve().parent.parent / ".env.example"
    assert env_example.exists()
    content = env_example.read_text(encoding="utf-8")
    for required_key in (
        "WA_TOKEN=",
        "WA_PHONE_NUMBER_ID=",
        "WA_VERIFY_TOKEN=",
        "GEMINI_API_KEY=",
        "GEMINI_MODEL=",
        "NGROK_AUTHTOKEN=",
        "PORT=",
        "GOOGLE_SHEETS_SYNC_ENABLED=",
        "PLATFORM_BOUNDARY_MODE=",
    ):
        assert required_key in content
