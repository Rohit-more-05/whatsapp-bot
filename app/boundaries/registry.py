"""Runtime dummy component registry tracking offline/dummy boundaries vs live adapters (§8)."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel

from app.boundaries.platform import PlatformBoundaries
from app.config import Settings


class DummyRegistryEntry(BaseModel):
    """Metadata describing a single platform boundary or external dependency adapter."""

    component_id: str
    category: Literal["channel", "integration", "dispatch", "ai", "storage", "tunnel", "other"]
    implementation: str
    is_dummy: bool
    mode: Literal["dummy", "live", "disabled"]
    live_ready: bool
    blocking_for_live: bool = False
    replacement_target: str
    module_path: str
    notes: str = ""


class DummyRegistry:
    """Authoritative registry of dummy and live external boundaries wired in the container."""

    def __init__(self, *, boundary_mode: str = "dummy") -> None:
        self.boundary_mode = boundary_mode
        self._entries: dict[str, DummyRegistryEntry] = {}

    def register(self, entry: DummyRegistryEntry) -> None:
        self._entries[entry.component_id] = entry

    def get(self, component_id: str) -> DummyRegistryEntry | None:
        return self._entries.get(component_id)

    def entries(self) -> list[DummyRegistryEntry]:
        return list(self._entries.values())

    def dummy_entries(self) -> list[DummyRegistryEntry]:
        return [e for e in self._entries.values() if e.is_dummy]

    def live_entries(self) -> list[DummyRegistryEntry]:
        return [e for e in self._entries.values() if e.mode == "live" and not e.is_dummy]

    def blocking_entries(self) -> list[DummyRegistryEntry]:
        return [e for e in self._entries.values() if e.blocking_for_live]

    def known_dummy_implementations(self) -> set[str]:
        """Return class names of all known offline/dummy adapters tracked by this registry."""
        known = {e.implementation for e in self._entries.values() if e.is_dummy}
        known.update(
            {
                "DummyChannelBoundary",
                "DummyWebsiteIntegrationBoundary",
                "DummyDispatchBoundary",
                "SimulatedChannel",
                "FakeGeminiModel",
            }
        )
        return known

    def summary(self) -> dict[str, Any]:
        all_entries = self.entries()
        dummies = self.dummy_entries()
        lives = self.live_entries()
        disabled = [e for e in all_entries if e.mode == "disabled"]
        blocking = self.blocking_entries()
        return {
            "boundary_mode": self.boundary_mode,
            "total": len(all_entries),
            "dummy_count": len(dummies),
            "live_count": len(lives),
            "disabled_count": len(disabled),
            "blocking_for_live_count": len(blocking),
            "all_live_ready": len(dummies) == 0 and len(blocking) == 0,
            "ok_for_current_mode": len(blocking) == 0,
            "entries": [e.model_dump() for e in all_entries],
        }


def _module_of(obj: Any) -> str:
    return str(getattr(type(obj), "__module__", "unknown"))


def build_dummy_registry(
    *,
    settings: Settings,
    boundaries: PlatformBoundaries,
    model: Any,
    sheets_sync: Any,
) -> DummyRegistry:
    """Inspect active runtime components and populate the DummyRegistry."""
    registry = DummyRegistry(boundary_mode=settings.platform_boundary_mode)
    is_live_mode = settings.platform_boundary_mode == "live"

    # 1. Outbound messaging channel
    channel_is_dummy = bool(getattr(boundaries.channel, "is_dummy", True))
    channel_impl = type(boundaries.channel).__name__
    registry.register(
        DummyRegistryEntry(
            component_id="channel.outbound",
            category="channel",
            implementation=channel_impl,
            is_dummy=channel_is_dummy,
            mode="dummy" if channel_is_dummy else "live",
            live_ready=(not channel_is_dummy) and settings.has_wa_credentials,
            blocking_for_live=is_live_mode and channel_is_dummy,
            replacement_target="WhatsAppCloudAPISender (Meta Graph API v25.0)",
            module_path=_module_of(boundaries.channel),
            notes=(
                "Offline SimulatedChannel/DummyChannelBoundary active."
                if channel_is_dummy
                else f"Graph API {settings.wa_api_version} sender wired."
            ),
        )
    )

    # 2. Outbound Website Integration Publisher
    website_is_dummy = bool(getattr(boundaries.website, "is_dummy", True))
    registry.register(
        DummyRegistryEntry(
            component_id="website.integration",
            category="integration",
            implementation=type(boundaries.website).__name__,
            is_dummy=website_is_dummy,
            mode="dummy" if website_is_dummy else "live",
            live_ready=not website_is_dummy,
            blocking_for_live=False,
            replacement_target="Live Tek Tranzit Website Webhook Publisher",
            module_path=_module_of(boundaries.website),
            notes=(
                "Records website events locally in SQLite platform_events (inbound "
                "POST /integration/events is live and authenticated)."
            ),
        )
    )

    # 3. Fleet Dispatch Boundary
    dispatch_is_dummy = bool(getattr(boundaries.dispatch, "is_dummy", True))
    registry.register(
        DummyRegistryEntry(
            component_id="fleet.dispatch",
            category="dispatch",
            implementation=type(boundaries.dispatch).__name__,
            is_dummy=dispatch_is_dummy,
            mode="dummy" if dispatch_is_dummy else "live",
            live_ready=not dispatch_is_dummy,
            blocking_for_live=False,
            replacement_target="Live Fleet Driver Dispatch Adapter",
            module_path=_module_of(boundaries.dispatch),
            notes="Records driver dispatch notifications locally in SQLite platform_events.",
        )
    )

    # 4. Gemini AI Model Client
    model_is_live = bool(getattr(model, "is_live", False))
    model_is_dummy = not model_is_live
    registry.register(
        DummyRegistryEntry(
            component_id="ai.gemini_model",
            category="ai",
            implementation=type(model).__name__,
            is_dummy=model_is_dummy,
            mode="live" if model_is_live else "dummy",
            live_ready=model_is_live and settings.has_gemini_credentials,
            blocking_for_live=False,
            replacement_target=f"GoogleGenAIClient ({settings.gemini_model})",
            module_path=_module_of(model),
            notes=(
                "Offline FakeGeminiModel test double active."
                if model_is_dummy
                else f"google-genai SDK client configured for {settings.gemini_model}."
            ),
        )
    )

    # 5. Optional Google Sheets Sync
    sheets_enabled = bool(getattr(sheets_sync, "enabled", False))
    sheets_client = getattr(sheets_sync, "_client", None)
    sheets_client_name = type(sheets_client).__name__ if sheets_client is not None else "Disabled"
    sheets_is_dummy = sheets_enabled and sheets_client_name.lower().startswith(("fake", "dummy"))
    registry.register(
        DummyRegistryEntry(
            component_id="storage.google_sheets",
            category="storage",
            implementation=sheets_client_name if sheets_enabled else "SheetsSyncService(disabled)",
            is_dummy=sheets_is_dummy,
            mode="disabled" if not sheets_enabled else ("dummy" if sheets_is_dummy else "live"),
            live_ready=(not sheets_enabled) or (not sheets_is_dummy and settings.has_sheets_configuration),
            blocking_for_live=is_live_mode and sheets_is_dummy,
            replacement_target="GoogleSheetsAPIClient (opt-in append-only mirror)",
            module_path=_module_of(sheets_sync),
            notes=(
                "Disabled by default; CSV + SQLite is the primary operational store."
                if not sheets_enabled
                else "Google Sheets mirror sync enabled."
            ),
        )
    )

    return registry


def empty_registry(boundary_mode: str = "dummy") -> DummyRegistry:
    """Return an empty registry for standalone static scans."""
    return DummyRegistry(boundary_mode=boundary_mode)
