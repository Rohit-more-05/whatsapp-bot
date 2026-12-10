"""External platform boundary contracts and offline dummy implementations."""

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

__all__ = [
    "DispatchBoundary",
    "DummyChannelBoundary",
    "DummyDispatchBoundary",
    "DummyWebsiteIntegrationBoundary",
    "LivePlatformBoundaryBlockedError",
    "OutboundChannelBoundary",
    "PlatformBoundaries",
    "WebsiteIntegrationBoundary",
    "build_platform_boundaries",
]
