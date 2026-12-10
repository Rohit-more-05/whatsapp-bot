"""External platform boundary contracts, dummy registry, and scanner."""

from __future__ import annotations

from typing import Any

from app.boundaries.platform import (
    DispatchBoundary,
    DummyChannelBoundary,
    DummyDispatchBoundary,
    DummyWebsiteIntegrationBoundary,
    LivePlatformBoundaryBlockedError,
    OutboundChannelBoundary,
    PlatformBoundaries,
    WebsiteIntegrationBoundary,
    build_platform_boundaries,
)
from app.boundaries.registry import (
    DummyRegistry,
    DummyRegistryEntry,
    build_dummy_registry,
    empty_registry,
)

__all__ = [
    "DispatchBoundary",
    "DummyChannelBoundary",
    "DummyDispatchBoundary",
    "DummyRegistry",
    "DummyRegistryEntry",
    "DummyScanFinding",
    "DummyScanReport",
    "DummyWebsiteIntegrationBoundary",
    "LivePlatformBoundaryBlockedError",
    "OutboundChannelBoundary",
    "PlatformBoundaries",
    "WebsiteIntegrationBoundary",
    "build_dummy_registry",
    "build_platform_boundaries",
    "empty_registry",
    "scan_dummy_components",
]


def __getattr__(name: str) -> Any:
    if name in {"DummyScanFinding", "DummyScanReport", "scan_dummy_components"}:
        from app.boundaries import scanner

        return getattr(scanner, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
