"""Windows-first ngrok tunnel starter and dry-run verifier for Tek Tranzit.

Dry-run offline verification (never reads .env and never opens network connections):
    python scripts/start_ngrok.py --dry-run --no-env-file

Live Windows startup (uses NGROK_AUTHTOKEN from local .env without printing it):
    python scripts/start_ngrok.py --port 8000
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from app.config import load_settings
from app.tunnel import build_dry_run_plan, start_ngrok_tunnel, stop_ngrok_tunnel


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Start or dry-run an HTTPS ngrok tunnel for the Tek Tranzit webhook."
    )
    parser.add_argument(
        "--port",
        type=int,
        default=None,
        help="Local FastAPI port to expose (default: PORT from settings, typically 8000).",
    )
    parser.add_argument(
        "--domain",
        default=None,
        help="Optional reserved static ngrok domain (defaults to NGROK_DOMAIN from .env).",
    )
    parser.add_argument(
        "--env-file",
        default=".env",
        help="Environment file to load (default: .env). Ignored with --no-env-file.",
    )
    parser.add_argument(
        "--no-env-file",
        action="store_true",
        help="Skip reading .env (for offline dry-runs and CI).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate configuration and print planned callback URL without opening a tunnel.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit tunnel plan as JSON.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    env_path = None if args.no_env_file else Path(args.env_file)
    overrides: dict[str, Any] = {}
    if args.port is not None:
        overrides["port"] = args.port
    settings = load_settings(env_file=env_path, **overrides)

    if args.dry_run:
        plan = build_dry_run_plan(settings, port=args.port, domain=args.domain)
        if args.json:
            print(json.dumps(plan.to_dict(), indent=2))
        else:
            print("Tek Tranzit ngrok Dry-Run Plan")
            print("=" * 48)
            print(f"Local FastAPI URL : {plan.local_url}")
            print(f"Health Endpoint   : {plan.health_url}")
            print(f"Ready Endpoint    : {plan.ready_url}")
            print(f"Webhook Callback  : {plan.webhook_callback_url}")
            print(f"Authtoken Present : {plan.authtoken_configured}")
            print("Note: No live tunnel was opened (--dry-run).")
        return 0

    plan = start_ngrok_tunnel(settings, port=args.port, domain=args.domain)
    if args.json:
        print(json.dumps(plan.to_dict(), indent=2), flush=True)
    else:
        print("Tek Tranzit ngrok Tunnel Active")
        print("=" * 48)
        print(f"Local FastAPI URL    : {plan.local_url}")
        print(f"Public HTTPS URL     : {plan.public_url}")
        print(f"Meta Callback URL    : {plan.webhook_callback_url}")
        print(f"Health Check         : {plan.health_url}")
        print("-" * 48)
        print("Next step in Meta App Dashboard -> WhatsApp -> Configuration:")
        print(f"  1. Set Callback URL to: {plan.webhook_callback_url}")
        print("  2. Enter your WA_VERIFY_TOKEN and click 'Verify and Save'.")
        print("  3. Subscribe to the 'messages' webhook field.")
        print("Press Ctrl+C to stop the ngrok tunnel.")

    try:
        while True:
            time.sleep(1.0)
    except KeyboardInterrupt:
        print("\nStopping ngrok tunnel...")
    finally:
        stop_ngrok_tunnel(plan.public_url)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
