"""Windows-first ngrok tunnel management and dry-run startup helper for Tek Tranzit.

Never prints or logs ``NGROK_AUTHTOKEN`` or any other secret values.
"""

from __future__ import annotations

from contextlib import suppress
from dataclasses import asdict, dataclass
from typing import Any, Protocol

from app.config import Settings


class NgrokProviderProtocol(Protocol):
    """Minimal protocol wrapping pyngrok for offline testability."""

    def set_auth_token(self, token: str) -> None:
        ...

    def connect(self, addr: int, proto: str = "http", bind_tls: bool = True) -> Any:
        ...

    def disconnect(self, public_url: str) -> None:
        ...

    def kill(self) -> None:
        ...


@dataclass(frozen=True)
class TunnelPlan:
    """Dry-run or active ngrok tunnel details (secret-free)."""

    port: int
    local_url: str
    health_url: str
    ready_url: str
    public_url: str | None
    webhook_callback_url: str
    authtoken_configured: bool
    dry_run: bool

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def build_webhook_callback_url(public_url: str) -> str:
    """Join a public ngrok HTTPS base URL with the FastAPI ``/webhook`` path."""
    cleaned = public_url.strip().rstrip("/")
    if not cleaned:
        raise ValueError("public_url must not be empty.")
    return f"{cleaned}/webhook"


def build_dry_run_plan(
    settings: Settings,
    *,
    port: int | None = None,
    domain: str | None = None,
) -> TunnelPlan:
    """Build a secret-free ngrok startup plan without opening any network tunnel."""
    resolved_port = port if port is not None else settings.port
    resolved_domain = (
        domain.strip() if domain is not None else settings.ngrok_domain.strip()
    )
    local_base = f"http://127.0.0.1:{resolved_port}"
    planned_callback = (
        f"https://{resolved_domain}/webhook"
        if resolved_domain
        else "https://<your-ngrok-domain>.ngrok-free.app/webhook"
    )
    return TunnelPlan(
        port=resolved_port,
        local_url=local_base,
        health_url=f"{local_base}/health",
        ready_url=f"{local_base}/ready",
        public_url=f"https://{resolved_domain}" if resolved_domain else None,
        webhook_callback_url=planned_callback,
        authtoken_configured=bool(settings.ngrok_authtoken.get_secret_value().strip()),
        dry_run=True,
    )


def _load_pyngrok_provider() -> NgrokProviderProtocol:
    from pyngrok import ngrok

    return ngrok  # type: ignore[return-value]


def start_ngrok_tunnel(
    settings: Settings,
    *,
    port: int | None = None,
    domain: str | None = None,
    provider: NgrokProviderProtocol | None = None,
) -> TunnelPlan:
    """Start an HTTPS ngrok tunnel to the local FastAPI port and return its callback URL."""
    resolved_port = port if port is not None else settings.port
    resolved_domain = (
        domain.strip() if domain is not None else settings.ngrok_domain.strip()
    )
    ngrok_provider = provider if provider is not None else _load_pyngrok_provider()

    token = settings.ngrok_authtoken.get_secret_value().strip()
    if token:
        ngrok_provider.set_auth_token(token)

    if resolved_domain:
        tunnel = ngrok_provider.connect(
            resolved_port, proto="http", bind_tls=True, domain=resolved_domain
        )
    else:
        tunnel = ngrok_provider.connect(resolved_port, proto="http", bind_tls=True)
    raw_url = str(getattr(tunnel, "public_url", tunnel)).strip()
    if raw_url.startswith("http://"):
        raw_url = "https://" + raw_url.removeprefix("http://")

    local_base = f"http://127.0.0.1:{resolved_port}"
    return TunnelPlan(
        port=resolved_port,
        local_url=local_base,
        health_url=f"{local_base}/health",
        ready_url=f"{local_base}/ready",
        public_url=raw_url,
        webhook_callback_url=build_webhook_callback_url(raw_url),
        authtoken_configured=bool(token),
        dry_run=False,
    )


def stop_ngrok_tunnel(
    public_url: str | None = None,
    *,
    provider: NgrokProviderProtocol | None = None,
) -> None:
    """Gracefully disconnect and terminate active ngrok tunnels."""
    ngrok_provider = provider if provider is not None else _load_pyngrok_provider()
    if public_url:
        with suppress(Exception):
            ngrok_provider.disconnect(public_url)
    ngrok_provider.kill()
