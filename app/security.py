"""Security helpers: admin route shielding, integration auth, and web chat rate limiting."""

from __future__ import annotations

import hashlib
import hmac
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass

from fastapi import Request

from app.config import Settings

# Explicitly intended public / authenticated external entry points that must remain
# accessible even when private administrative routes are shielded.
PUBLIC_ENTRY_PATHS: frozenset[str] = frozenset(
    {
        "/health",
        "/ready",
        "/webhook",
        "/chat",
        "/integration/events",
    }
)

# Private administrative and operational paths shielded behind admin auth.
PRIVATE_ADMIN_EXACT_PATHS: frozenset[str] = frozenset(
    {
        "/health/deep",
        "/docs",
        "/docs/oauth2-redirect",
        "/redoc",
        "/openapi.json",
    }
)
PRIVATE_ADMIN_PREFIXES: tuple[str, ...] = ("/api/v1/", "/admin/")

_PROXY_HEADER_NAMES: tuple[str, ...] = (
    "x-forwarded-for",
    "x-forwarded-host",
    "x-forwarded-proto",
    "forwarded",
    "x-real-ip",
    "x-original-host",
    "cf-connecting-ip",
)

_LOOPBACK_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "::1", "localhost"})


class IntegrationAuthError(RuntimeError):
    """Raised when an inbound /integration/events request fails authentication."""

    def __init__(self, detail: str, *, status_code: int = 401) -> None:
        super().__init__(detail)
        self.detail = detail
        self.status_code = status_code


class AdminAuthError(RuntimeError):
    """Raised when a shielded private administrative route is accessed without authorization."""

    def __init__(self, detail: str, *, status_code: int = 403) -> None:
        super().__init__(detail)
        self.detail = detail
        self.status_code = status_code


def is_private_admin_path(path: str) -> bool:
    """Return True if ``path`` belongs to a private administrative/operational route."""
    cleaned = path.rstrip("/") or "/"
    if cleaned in PUBLIC_ENTRY_PATHS:
        return False
    if cleaned in PRIVATE_ADMIN_EXACT_PATHS:
        return True
    return any(path.startswith(prefix) for prefix in PRIVATE_ADMIN_PREFIXES)


def _extract_bearer_token(request: Request) -> str:
    auth_header = (request.headers.get("authorization") or "").strip()
    if auth_header.lower().startswith("bearer "):
        return auth_header[7:].strip()
    return ""


def _is_direct_loopback_request(request: Request) -> bool:
    """Verify a request came directly from local loopback with zero proxy/tunnel headers."""
    for header in _PROXY_HEADER_NAMES:
        if request.headers.get(header):
            return False

    client_host = (request.client.host if request.client else "").strip().lower()
    if client_host not in _LOOPBACK_HOSTS:
        return False

    host_header = (request.headers.get("host") or "").strip().lower()
    if host_header:
        # Strip optional :port (handles IPv4/hostname and bracketed IPv6)
        if host_header.startswith("["):
            host_only = host_header.split("]", 1)[0].lstrip("[")
        else:
            host_only = host_header.split(":", 1)[0]
        if host_only not in _LOOPBACK_HOSTS:
            return False
    return True


def verify_admin_request(request: Request, settings: Settings) -> None:
    """Enforce admin shielding on private administrative routes (fail-closed)."""
    if not settings.effective_shield_admin_routes:
        return

    expected_key = settings.admin_api_key.get_secret_value().strip()
    provided_key = (
        (request.headers.get("x-admin-key") or "").strip() or _extract_bearer_token(request)
    )

    if expected_key:
        if provided_key and hmac.compare_digest(provided_key, expected_key):
            return
        if (
            not provided_key
            and settings.allow_localhost_admin
            and settings.app_env == "development"
            and _is_direct_loopback_request(request)
        ):
            return
        if not provided_key:
            raise AdminAuthError(
                "Administrative route requires valid X-Admin-Key or Bearer credentials.",
                status_code=401,
            )
        raise AdminAuthError("Invalid administrative credentials.", status_code=403)

    # No ADMIN_API_KEY configured: fail closed unless explicit dev direct-loopback is enabled.
    if (
        settings.allow_localhost_admin
        and settings.app_env == "development"
        and _is_direct_loopback_request(request)
    ):
        return

    raise AdminAuthError(
        "Private administrative route is shielded. Configure ADMIN_API_KEY to access.",
        status_code=403,
    )


def compute_integration_signature(raw_body: bytes, secret: str) -> str:
    """Compute HMAC-SHA256 signature header value (`sha256=<hex>`) for integration events."""
    digest = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def verify_integration_request(
    *,
    raw_body: bytes,
    headers: dict[str, str],
    settings: Settings,
) -> str:
    """Authenticate an inbound ``POST /integration/events`` request.

    Supports:
    - ``X-Integration-Signature`` / ``X-Signature-256`` HMAC-SHA256 verification
      against ``INTEGRATION_WEBHOOK_SECRET``.
    - ``X-Integration-Key`` or ``Authorization: Bearer <key>`` verification
      against ``INTEGRATION_API_KEY``.

    Fails closed whenever ``INTEGRATION_REQUIRE_AUTH=true`` (the default).
    Returns the authentication method label used (e.g., ``"api_key"``, ``"hmac"``,
    ``"api_key+hmac"``, or ``"disabled"``).
    """
    if not settings.integration_require_auth:
        return "disabled"

    lowered = {k.lower(): v for k, v in headers.items()}
    api_key_expected = settings.integration_api_key.get_secret_value().strip()
    hmac_secret_expected = settings.integration_webhook_secret.get_secret_value().strip()

    auth_header = (lowered.get("authorization") or "").strip()
    bearer_key = auth_header[7:].strip() if auth_header.lower().startswith("bearer ") else ""
    provided_key = (lowered.get("x-integration-key") or "").strip() or bearer_key
    provided_sig = (
        (lowered.get("x-integration-signature") or "").strip()
        or (lowered.get("x-signature-256") or "").strip()
    )

    if not api_key_expected and not hmac_secret_expected:
        if not provided_key and not provided_sig:
            raise IntegrationAuthError(
                "Integration authentication required: missing credentials.",
                status_code=401,
            )
        raise IntegrationAuthError(
            "Integration authentication is not configured on the server.",
            status_code=401,
        )

    methods_used: list[str] = []

    if api_key_expected:
        if not provided_key:
            raise IntegrationAuthError(
                "Missing integration API key (provide Authorization: Bearer or X-Integration-Key).",
                status_code=401,
            )
        if not hmac.compare_digest(provided_key, api_key_expected):
            raise IntegrationAuthError("Invalid integration API key.", status_code=401)
        methods_used.append("api_key")

    if hmac_secret_expected:
        if not provided_sig:
            raise IntegrationAuthError(
                "Missing X-Integration-Signature header.",
                status_code=401,
            )
        expected_sig = compute_integration_signature(raw_body, hmac_secret_expected)
        if not provided_sig.startswith("sha256=") or not hmac.compare_digest(
            provided_sig, expected_sig
        ):
            raise IntegrationAuthError("Invalid X-Integration-Signature header.", status_code=403)
        methods_used.append("hmac")

    return "+".join(methods_used)


@dataclass(frozen=True)
class RateLimitDecision:
    """Outcome of a sliding-window rate-limit check."""

    allowed: bool
    limit: int
    remaining: int
    reset_after_seconds: int
    scope: str


class SlidingWindowRateLimiter:
    """Thread-safe in-memory sliding-window rate limiter with injectable clock."""

    def __init__(
        self,
        *,
        enabled: bool = True,
        ip_limit: int = 20,
        session_limit: int = 12,
        window_seconds: int = 60,
        time_fn: Callable[[], float] | None = None,
    ) -> None:
        self.enabled = enabled
        self.ip_limit = max(1, ip_limit)
        self.session_limit = max(1, session_limit)
        self.window_seconds = max(1, window_seconds)
        self._time_fn = time_fn or time.monotonic
        self._lock = threading.RLock()
        self._buckets: dict[str, deque[float]] = {}

    def _prune(self, bucket: deque[float], now: float) -> None:
        cutoff = now - self.window_seconds
        while bucket and bucket[0] <= cutoff:
            bucket.popleft()

    def check_and_consume(self, *, client_ip: str, session_id: str) -> RateLimitDecision:
        """Atomically enforce both per-IP and per-session rate limits."""
        if not self.enabled:
            return RateLimitDecision(
                allowed=True,
                limit=self.ip_limit,
                remaining=self.ip_limit,
                reset_after_seconds=0,
                scope="disabled",
            )

        now = self._time_fn()
        ip_key = f"ip:{client_ip}"
        session_key = f"sess:{session_id}"

        with self._lock:
            ip_bucket = self._buckets.setdefault(ip_key, deque())
            sess_bucket = self._buckets.setdefault(session_key, deque())
            self._prune(ip_bucket, now)
            self._prune(sess_bucket, now)

            if len(ip_bucket) >= self.ip_limit:
                reset_s = max(1, int(self.window_seconds - (now - ip_bucket[0])) + 1)
                return RateLimitDecision(
                    allowed=False,
                    limit=self.ip_limit,
                    remaining=0,
                    reset_after_seconds=reset_s,
                    scope="ip",
                )

            if len(sess_bucket) >= self.session_limit:
                reset_s = max(1, int(self.window_seconds - (now - sess_bucket[0])) + 1)
                return RateLimitDecision(
                    allowed=False,
                    limit=self.session_limit,
                    remaining=0,
                    reset_after_seconds=reset_s,
                    scope="session",
                )

            ip_bucket.append(now)
            sess_bucket.append(now)

            ip_remaining = max(0, self.ip_limit - len(ip_bucket))
            sess_remaining = max(0, self.session_limit - len(sess_bucket))
            if sess_remaining <= ip_remaining:
                return RateLimitDecision(
                    allowed=True,
                    limit=self.session_limit,
                    remaining=sess_remaining,
                    reset_after_seconds=self.window_seconds,
                    scope="session",
                )
            return RateLimitDecision(
                allowed=True,
                limit=self.ip_limit,
                remaining=ip_remaining,
                reset_after_seconds=self.window_seconds,
                scope="ip",
            )

    def reset(self) -> None:
        with self._lock:
            self._buckets.clear()

    def stats(self) -> dict[str, int | bool]:
        with self._lock:
            return {
                "enabled": self.enabled,
                "ip_limit": self.ip_limit,
                "session_limit": self.session_limit,
                "window_seconds": self.window_seconds,
                "active_buckets": len(self._buckets),
            }


def resolve_client_ip(request: Request, *, trust_proxy_headers: bool = False) -> str:
    """Resolve client IP address safely for rate limiting."""
    if trust_proxy_headers:
        xff = (request.headers.get("x-forwarded-for") or "").strip()
        if xff:
            first_hop = xff.split(",", 1)[0].strip()
            if first_hop:
                return first_hop
    if request.client and request.client.host:
        return request.client.host
    return "unknown"
