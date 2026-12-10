"""Telemetry summary, privacy audit, export, and toggle verification runner (§9).

CLI usage:
    python -m app.telemetry_runner --verify-toggle
    python -m app.telemetry_runner --db data/tek_tranzit_state.db --json
    python -m app.telemetry_runner --db data/tek_tranzit_state.db --export telemetry_snapshot.jsonl
"""

from __future__ import annotations

import argparse
import json
import math
import re
import tempfile
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

from app.chat_logger import ChatLogger
from app.models import TelemetryEvent
from app.state.sqlite_store import SQLiteStateStore
from app.telemetry import TelemetryRecorder

_RAW_PHONE_AUDIT_RE = re.compile(r"(?<!\*)\+?\d{10,15}")
_RAW_SECRET_AUDIT_RE = re.compile(
    r"(?i)(?:bearer\s+[A-Za-z0-9._\-]{8,}|AIza[A-Za-z0-9_\-]{12,}|EAAG[A-Za-z0-9_\-]{10,})"
)


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = max(0, min(len(ordered) - 1, math.ceil((pct / 100.0) * len(ordered)) - 1))
    return round(ordered[idx], 3)


def summarize_telemetry_events(events: list[TelemetryEvent]) -> dict[str, Any]:
    """Compute counts, latency percentiles, and privacy/secret audit stats for telemetry events."""
    by_event: Counter[str] = Counter()
    by_component: Counter[str] = Counter()
    by_status: Counter[str] = Counter()
    by_level: Counter[str] = Counter()
    latencies: dict[str, list[float]] = defaultdict(list)
    privacy_warnings: list[dict[str, Any]] = []

    for ev in events:
        by_event[ev.event_name] += 1
        by_component[ev.component] += 1
        by_status[ev.status] += 1
        by_level[ev.level] += 1
        if ev.duration_ms is not None:
            latencies[ev.event_name].append(float(ev.duration_ms))

        attr_blob = json.dumps(ev.attributes, sort_keys=True, default=str)
        if _RAW_PHONE_AUDIT_RE.search(attr_blob) or _RAW_SECRET_AUDIT_RE.search(attr_blob):
            privacy_warnings.append(
                {
                    "event_id": ev.event_id,
                    "event_name": ev.event_name,
                    "component": ev.component,
                }
            )

    latency_summary: dict[str, dict[str, float | int]] = {}
    for event_name, samples in sorted(latencies.items()):
        latency_summary[event_name] = {
            "count": len(samples),
            "min_ms": round(min(samples), 3),
            "avg_ms": round(sum(samples) / len(samples), 3),
            "p50_ms": _percentile(samples, 50),
            "p95_ms": _percentile(samples, 95),
            "max_ms": round(max(samples), 3),
        }

    return {
        "total_events": len(events),
        "by_event_name": dict(sorted(by_event.items())),
        "by_component": dict(sorted(by_component.items())),
        "by_status": dict(sorted(by_status.items())),
        "by_level": dict(sorted(by_level.items())),
        "latency_ms": latency_summary,
        "privacy_audit": {
            "clean": len(privacy_warnings) == 0,
            "warnings_count": len(privacy_warnings),
            "warnings": privacy_warnings,
        },
    }


def export_telemetry_jsonl(events: list[TelemetryEvent], output_path: Path) -> int:
    """Write telemetry events to a JSONL file and return the exported count."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with output_path.open("w", encoding="utf-8") as fh:
        for ev in events:
            fh.write(json.dumps(ev.model_dump(), sort_keys=True) + "\n")
    return len(events)


def run_telemetry_report(
    db_path: Path,
    *,
    limit: int = 500,
    export_path: Path | None = None,
) -> dict[str, Any]:
    """Load telemetry events from SQLite, compute summary, and optionally export JSONL."""
    store = SQLiteStateStore(db_path)
    store.initialize()
    events = store.list_telemetry_events(limit=limit)
    chat_logs = store.list_chat_logs(limit=limit)
    summary = summarize_telemetry_events(events)

    exported_count = 0
    if export_path is not None:
        exported_count = export_telemetry_jsonl(events, export_path)

    return {
        "db_path": str(db_path),
        "telemetry": summary,
        "separate_chat_logs_count": len(chat_logs),
        "exported_path": str(export_path) if export_path is not None else None,
        "exported_count": exported_count,
    }


def run_telemetry_toggle_verification() -> dict[str, Any]:
    """Run an isolated offline self-check of telemetry toggling and separate chat logging."""
    with tempfile.TemporaryDirectory(prefix="tek_tranzit_telemetry_runner_") as tmp:
        tmp_path = Path(tmp)
        store = SQLiteStateStore(tmp_path / "telemetry_check.db")
        store.initialize()

        telemetry_jsonl = tmp_path / "logs" / "telemetry.jsonl"
        chat_jsonl = tmp_path / "logs" / "chat_transcripts.jsonl"

        recorder = TelemetryRecorder(
            enabled=True,
            store_in_sqlite=True,
            state_store=store,
            write_jsonl=True,
            jsonl_path=telemetry_jsonl,
        )
        chat_logger = ChatLogger(
            enabled=True,
            log_path=chat_jsonl,
            store_in_sqlite=True,
            state_store=store,
            redact_pii=True,
        )

        # 1. Active telemetry records event
        ev1 = recorder.emit(
            "runner.probe.enabled",
            component="telemetry.runner",
            attributes={"customer_phone": "+919876543210", "wa_token": "secret-token-value"},
        )
        # 2. Toggle telemetry OFF -> subsequent events dropped while chat logging keeps running
        recorder.set_enabled(False, reason="runner_toggle_check")
        ev_dropped = recorder.emit("runner.probe.dropped", component="telemetry.runner")
        chat_entry = chat_logger.log_message(
            session_id="web:runner-sess-1",
            channel="web",
            direction="inbound",
            role="user",
            sender_id="web:runner-sess-1",
            content="Check fares for +919876543210",
            intent="fare_quote",
        )
        # 3. Toggle telemetry back ON -> recording resumes
        recorder.set_enabled(True, reason="runner_resume_check")
        ev2 = recorder.emit("runner.probe.resumed", component="telemetry.runner")

        persisted_telemetry = store.list_telemetry_events(limit=50)
        persisted_chat = store.list_chat_logs(limit=50)
        summary = summarize_telemetry_events(persisted_telemetry)

        tel_lines = telemetry_jsonl.read_text(encoding="utf-8").splitlines()
        chat_lines = chat_jsonl.read_text(encoding="utf-8").splitlines()

        checks = {
            "recorded_when_enabled": ev1 is not None,
            "dropped_when_disabled": ev_dropped is None
            and recorder.dropped_while_disabled_count == 1,
            "resumed_when_reenabled": ev2 is not None,
            "chat_logged_while_telemetry_disabled": chat_entry is not None
            and len(persisted_chat) == 1,
            "separate_files_created": telemetry_jsonl != chat_jsonl
            and len(tel_lines) >= 3
            and len(chat_lines) == 1,
            "chat_pii_redacted": "+919876543210" not in chat_lines[0],
            "telemetry_privacy_clean": summary["privacy_audit"]["clean"]
            and "secret-token-value" not in telemetry_jsonl.read_text(encoding="utf-8"),
        }
        return {
            "ok": all(checks.values()),
            "checks": checks,
            "telemetry_status": recorder.status(),
            "chat_logger_status": chat_logger.status(),
            "telemetry_summary": summary,
        }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Tek Tranzit telemetry runner: summarize, audit, export, and verify toggle."
    )
    parser.add_argument(
        "--db",
        default="data/tek_tranzit_state.db",
        help="Path to SQLite state database (ignored when --verify-toggle is set).",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=500,
        help="Maximum telemetry events to inspect.",
    )
    parser.add_argument(
        "--export",
        default=None,
        help="Optional output path to export telemetry events as JSONL.",
    )
    parser.add_argument(
        "--verify-toggle",
        action="store_true",
        help="Run isolated offline verification of telemetry toggle and separate chat logging.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON output.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.verify_toggle:
        result = run_telemetry_toggle_verification()
        if args.json:
            print(json.dumps(result, indent=2))
        else:
            print("Tek Tranzit Telemetry Toggle & Separate Chat Log Verification")
            print("=" * 62)
            for name, passed in result["checks"].items():
                badge = "[PASS]" if passed else "[FAIL]"
                print(f"{badge} {name}")
            print("-" * 62)
            print(f"Result: {'OK' if result['ok'] else 'FAILED'}")
        return 0 if result["ok"] else 1

    export_path = Path(args.export) if args.export else None
    report = run_telemetry_report(Path(args.db), limit=args.limit, export_path=export_path)
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        tel = report["telemetry"]
        print(f"Tek Tranzit Telemetry Report ({report['db_path']})")
        print(f"  Total telemetry events  : {tel['total_events']}")
        print(f"  Separate chat log rows  : {report['separate_chat_logs_count']}")
        print(f"  Privacy audit clean     : {tel['privacy_audit']['clean']}")
        if report["exported_path"]:
            print(f"  Exported JSONL          : {report['exported_path']} ({report['exported_count']} rows)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
