"""Typed configuration loader for the Tek Tranzit cab booking bot."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Literal

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Application settings loaded from environment variables and optional .env."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # Server & runtime
    app_name: str = Field(default="Tek Tranzit Bot")
    app_env: Literal["development", "test", "production"] = Field(default="development")
    host: str = Field(default="0.0.0.0")
    port: int = Field(default=8000, ge=1, le=65535)
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = Field(default="INFO")

    # Meta WhatsApp Cloud API
    wa_token: SecretStr = Field(default=SecretStr(""))
    wa_phone_number_id: str = Field(default="")
    wa_verify_token: SecretStr = Field(default=SecretStr(""))
    wa_app_secret: SecretStr = Field(default=SecretStr(""))
    wa_api_version: str = Field(default="v25.0")

    # Gemini AI
    gemini_api_key: SecretStr = Field(default=SecretStr(""))
    gemini_model: str = Field(default="gemini-2.5-flash")
    gemini_temperature: float = Field(default=0.2, ge=0.0, le=2.0)
    gemini_max_tool_rounds: int = Field(default=6, ge=1, le=15)
    conversation_history_limit: int = Field(default=20, ge=2, le=100)

    # Local tunneling
    ngrok_authtoken: SecretStr = Field(default=SecretStr(""))
    ngrok_domain: str = Field(default="")

    # Storage & SQLite state
    data_dir: Path = Field(default=Path("data"))
    sqlite_db_path: Path = Field(default=Path("data/tek_tranzit_state.db"))
    auto_seed_csv: bool = Field(default=True)
    delivery_claim_timeout_seconds: float = Field(default=60.0, ge=0.0, le=86400.0)

    # Platform & channel boundaries (offline/dummy by default)
    channel_mode: Literal["simulated", "whatsapp"] = Field(default="simulated")
    platform_boundary_mode: Literal["dummy", "live"] = Field(default="dummy")

    # Separately enabled Google Sheets sync option (disabled by default)
    google_sheets_sync_enabled: bool = Field(default=False)
    google_sheets_spreadsheet_id: str = Field(default="")
    google_sheets_credentials_file: str = Field(default="")
    google_sheets_bookings_range: str = Field(default="bookings!A1")

    # Telemetry (§9)
    telemetry_enabled: bool = Field(default=True)
    telemetry_store_in_sqlite: bool = Field(default=True)
    telemetry_write_jsonl: bool = Field(default=False)
    telemetry_log_path: Path | None = Field(default=None)

    # Separate Chat Logging (§9)
    chat_logging_enabled: bool = Field(default=True)
    chat_log_store_in_sqlite: bool = Field(default=True)
    chat_log_path: Path | None = Field(default=None)
    chat_log_redact_pii: bool = Field(default=True)

    # Authenticated Integration Events (§7.8)
    integration_api_key: SecretStr = Field(default=SecretStr(""))
    integration_webhook_secret: SecretStr = Field(default=SecretStr(""))
    integration_require_auth: bool = Field(default=True)

    # Web Chat Identity Restrictions & Rate Limiting (§7.9)
    chat_rate_limit_enabled: bool = Field(default=True)
    chat_rate_limit_requests: int = Field(default=20, ge=1, le=10000)
    chat_rate_limit_session_requests: int = Field(default=12, ge=1, le=10000)
    chat_rate_limit_window_seconds: int = Field(default=60, ge=1, le=86400)
    trust_proxy_headers: bool = Field(default=False)

    # Private Administrative Route Shielding
    admin_api_key: SecretStr = Field(default=SecretStr(""))
    shield_admin_routes: bool | None = Field(default=None)
    allow_localhost_admin: bool = Field(default=False)

    @field_validator("log_level", mode="before")
    @classmethod
    def _normalize_log_level(cls, value: Any) -> Any:
        if isinstance(value, str):
            return value.strip().upper()
        return value

    @field_validator("wa_api_version")
    @classmethod
    def _validate_wa_api_version(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned.startswith("v"):
            cleaned = f"v{cleaned}"
        return cleaned

    @property
    def fares_csv_path(self) -> Path:
        return self.data_dir / "fares.csv"

    @property
    def drivers_csv_path(self) -> Path:
        return self.data_dir / "drivers.csv"

    @property
    def faq_csv_path(self) -> Path:
        return self.data_dir / "faq.csv"

    @property
    def bookings_csv_path(self) -> Path:
        return self.data_dir / "bookings.csv"

    @property
    def wa_messages_url(self) -> str:
        return f"https://graph.facebook.com/{self.wa_api_version}/{self.wa_phone_number_id}/messages"

    @property
    def is_dummy_boundary(self) -> bool:
        return self.platform_boundary_mode == "dummy"

    @property
    def has_wa_credentials(self) -> bool:
        return bool(self.wa_token.get_secret_value().strip() and self.wa_phone_number_id.strip())

    @property
    def has_gemini_credentials(self) -> bool:
        return bool(self.gemini_api_key.get_secret_value().strip())

    @property
    def has_sheets_configuration(self) -> bool:
        return bool(self.google_sheets_spreadsheet_id.strip())

    @property
    def has_integration_auth(self) -> bool:
        return bool(
            self.integration_api_key.get_secret_value().strip()
            or self.integration_webhook_secret.get_secret_value().strip()
        )

    @property
    def has_admin_api_key(self) -> bool:
        return bool(self.admin_api_key.get_secret_value().strip())

    @property
    def effective_shield_admin_routes(self) -> bool:
        """Shield private administrative routes in non-test environments or whenever configured."""
        if self.shield_admin_routes is not None:
            return self.shield_admin_routes
        return self.app_env != "test" or self.has_admin_api_key

    @property
    def resolved_telemetry_log_path(self) -> Path:
        if self.telemetry_log_path is not None:
            return self.telemetry_log_path
        return self.data_dir / "logs" / "telemetry.jsonl"

    @property
    def resolved_chat_log_path(self) -> Path:
        if self.chat_log_path is not None:
            return self.chat_log_path
        return self.data_dir / "logs" / "chat_transcripts.jsonl"

    def redacted_summary(self) -> dict[str, Any]:
        """Return a safe, secret-free configuration summary for diagnostics and telemetry."""
        return {
            "app_name": self.app_name,
            "app_env": self.app_env,
            "host": self.host,
            "port": self.port,
            "log_level": self.log_level,
            "wa_api_version": self.wa_api_version,
            "gemini_model": self.gemini_model,
            "gemini_temperature": self.gemini_temperature,
            "gemini_max_tool_rounds": self.gemini_max_tool_rounds,
            "conversation_history_limit": self.conversation_history_limit,
            "data_dir": str(self.data_dir),
            "sqlite_db_path": str(self.sqlite_db_path),
            "auto_seed_csv": self.auto_seed_csv,
            "delivery_claim_timeout_seconds": self.delivery_claim_timeout_seconds,
            "channel_mode": self.channel_mode,
            "platform_boundary_mode": self.platform_boundary_mode,
            "google_sheets_sync_enabled": self.google_sheets_sync_enabled,
            "google_sheets_configured": self.has_sheets_configuration,
            "telemetry_enabled": self.telemetry_enabled,
            "telemetry_store_in_sqlite": self.telemetry_store_in_sqlite,
            "telemetry_write_jsonl": self.telemetry_write_jsonl,
            "chat_logging_enabled": self.chat_logging_enabled,
            "chat_log_store_in_sqlite": self.chat_log_store_in_sqlite,
            "chat_log_redact_pii": self.chat_log_redact_pii,
            "integration_require_auth": self.integration_require_auth,
            "chat_rate_limit_enabled": self.chat_rate_limit_enabled,
            "chat_rate_limit_requests": self.chat_rate_limit_requests,
            "chat_rate_limit_session_requests": self.chat_rate_limit_session_requests,
            "chat_rate_limit_window_seconds": self.chat_rate_limit_window_seconds,
            "admin_routes_shielded": self.effective_shield_admin_routes,
            "allow_localhost_admin": self.allow_localhost_admin,
            "credentials_present": {
                "wa_token": bool(self.wa_token.get_secret_value().strip()),
                "wa_phone_number_id": bool(self.wa_phone_number_id.strip()),
                "wa_verify_token": bool(self.wa_verify_token.get_secret_value().strip()),
                "wa_app_secret": bool(self.wa_app_secret.get_secret_value().strip()),
                "gemini_api_key": bool(self.gemini_api_key.get_secret_value().strip()),
                "ngrok_authtoken": bool(self.ngrok_authtoken.get_secret_value().strip()),
                "integration_api_key": bool(self.integration_api_key.get_secret_value().strip()),
                "integration_webhook_secret": bool(
                    self.integration_webhook_secret.get_secret_value().strip()
                ),
                "admin_api_key": self.has_admin_api_key,
            },
        }


def load_settings(env_file: str | Path | None = ".env", **overrides: Any) -> Settings:
    """Create a typed Settings instance.

    Pass ``env_file=None`` in tests to prevent reading any local ``.env`` file.
    """
    return Settings(_env_file=env_file, **overrides)
