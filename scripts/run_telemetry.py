"""CLI entrypoint wrapper for the Tek Tranzit telemetry runner (§9).

Usage:
    python scripts/run_telemetry.py --verify-toggle
    python scripts/run_telemetry.py --db data/tek_tranzit_state.db --json
"""

from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from app.telemetry_runner import main

if __name__ == "__main__":
    raise SystemExit(main())
