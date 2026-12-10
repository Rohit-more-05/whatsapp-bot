"""Static + runtime dummy scanner reconciling codebase stubs with the DummyRegistry (§8).

Run as CLI:
    python -m app.boundaries.scanner --json
    python -m app.boundaries.scanner --strict-live
"""

from __future__ import annotations

import argparse
import ast
import json
import re
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

from app.boundaries.registry import DummyRegistry, empty_registry

_DUMMY_CLASS_PREFIXES: tuple[str, ...] = ("Dummy", "Fake", "Simulated", "Stub", "Mock")
_DTO_SUFFIXES: tuple[str, ...] = ("Request", "Response", "Schema", "Record", "Entry", "Report", "Finding")
_MARKER_RE = re.compile(r"#\s*(DUMMY|TODO\s*\(\s*live\s*\)|FIXME\s*\(\s*live\s*\))\s*:?(.*)", re.IGNORECASE)


class DummyScanFinding(BaseModel):
    """Single dummy/stub finding discovered in codebase or runtime registry."""

    kind: Literal[
        "dummy_class",
        "dummy_flag",
        "marker",
        "not_implemented",
        "live_mode_violation",
    ]
    file_path: str
    line_number: int
    symbol: str
    severity: Literal["info", "warn", "error"]
    registered: bool
    message: str


class DummyScanReport(BaseModel):
    """Aggregated static + runtime dummy scan report."""

    scanned_files: int
    mode: str
    findings_count: int
    unregistered_count: int
    live_violations_count: int
    ok_for_current_mode: bool
    ready_for_production: bool
    registry_summary: dict[str, Any] = Field(default_factory=dict)
    findings: list[DummyScanFinding] = Field(default_factory=list)


def _default_app_root() -> Path:
    return Path(__file__).resolve().parents[1]


def _relative_posix(path: Path, base: Path) -> str:
    try:
        return path.resolve().relative_to(base.resolve()).as_posix()
    except ValueError:
        return path.as_posix()


def _has_is_dummy_true(node: ast.ClassDef) -> int | None:
    for stmt in node.body:
        if isinstance(stmt, ast.Assign):
            for target in stmt.targets:
                if (
                    isinstance(target, ast.Name)
                    and target.id == "is_dummy"
                    and isinstance(stmt.value, ast.Constant)
                    and stmt.value.value is True
                ):
                    return stmt.lineno
        elif (
            isinstance(stmt, ast.AnnAssign)
            and isinstance(stmt.target, ast.Name)
            and stmt.target.id == "is_dummy"
            and isinstance(stmt.value, ast.Constant)
            and stmt.value.value is True
        ):
            return stmt.lineno
    return None


def scan_dummy_components(
    *,
    source_root: Path | None = None,
    registry: DummyRegistry | None = None,
    mode: str | None = None,
) -> DummyScanReport:
    """Scan ``app/`` source files and reconcile discovered dummy adapters against ``DummyRegistry``."""
    resolved_root = source_root or _default_app_root()
    repo_root = resolved_root.parent
    active_registry = registry or empty_registry(boundary_mode=mode or "dummy")
    resolved_mode = mode or active_registry.boundary_mode
    known_dummies = active_registry.known_dummy_implementations()

    findings: list[DummyScanFinding] = []
    scanned_files = 0

    if resolved_root.exists():
        for py_file in sorted(resolved_root.rglob("*.py")):
            if "__pycache__" in py_file.parts:
                continue
            # Do not self-flag scanner pattern constants inside scanner.py or registry.py
            if py_file.name in {"scanner.py", "registry.py"} and py_file.parent.name == "boundaries":
                scanned_files += 1
                continue

            scanned_files += 1
            rel_path = _relative_posix(py_file, repo_root)
            try:
                source = py_file.read_text(encoding="utf-8")
            except OSError:
                continue

            # 1. Line-based explicit marker scan (# DUMMY: / # TODO(live):)
            for idx, line in enumerate(source.splitlines(), start=1):
                match = _MARKER_RE.search(line)
                if match:
                    tag = match.group(1).upper()
                    note = match.group(2).strip()
                    findings.append(
                        DummyScanFinding(
                            kind="marker",
                            file_path=rel_path,
                            line_number=idx,
                            symbol=tag,
                            severity="warn" if resolved_mode == "live" else "info",
                            registered=False,
                            message=f"Found {tag} marker: {note or line.strip()}",
                        )
                    )

            # 2. AST scan for Dummy/Fake/Simulated classes and is_dummy = True flags
            try:
                tree = ast.parse(source, filename=rel_path)
            except SyntaxError:
                continue

            for node in ast.walk(tree):
                if isinstance(node, ast.ClassDef):
                    is_dto = node.name.endswith(_DTO_SUFFIXES)
                    is_prefixed = node.name.startswith(_DUMMY_CLASS_PREFIXES) and not is_dto
                    dummy_flag_line = _has_is_dummy_true(node)
                    if is_prefixed or dummy_flag_line is not None:
                        registered = node.name in known_dummies
                        kind: Literal["dummy_class", "dummy_flag"] = (
                            "dummy_class" if is_prefixed else "dummy_flag"
                        )
                        findings.append(
                            DummyScanFinding(
                                kind=kind,
                                file_path=rel_path,
                                line_number=dummy_flag_line or node.lineno,
                                symbol=node.name,
                                severity="info" if registered else "warn",
                                registered=registered,
                                message=(
                                    f"Registered offline/dummy adapter '{node.name}'."
                                    if registered
                                    else f"Unregistered dummy/stub class '{node.name}' detected."
                                ),
                            )
                        )
                elif isinstance(node, ast.Raise) and isinstance(node.exc, ast.Call):
                    func = node.exc.func
                    if isinstance(func, ast.Name) and func.id == "NotImplementedError":
                        findings.append(
                            DummyScanFinding(
                                kind="not_implemented",
                                file_path=rel_path,
                                line_number=node.lineno,
                                symbol="NotImplementedError",
                                severity="warn",
                                registered=False,
                                message="NotImplementedError placeholder raised in runtime code.",
                            )
                        )

    # 3. Runtime registry live-mode violations
    for entry in active_registry.blocking_entries():
        findings.append(
            DummyScanFinding(
                kind="live_mode_violation",
                file_path=entry.module_path.replace(".", "/") + ".py",
                line_number=1,
                symbol=entry.implementation,
                severity="error",
                registered=True,
                message=(
                    f"Component '{entry.component_id}' is running dummy adapter "
                    f"'{entry.implementation}' in live mode; replace with {entry.replacement_target}."
                ),
            )
        )

    unregistered_count = sum(1 for f in findings if not f.registered)
    live_violations_count = sum(1 for f in findings if f.kind == "live_mode_violation")
    reg_summary = active_registry.summary()

    ok_for_current_mode = live_violations_count == 0 and (
        resolved_mode != "live" or unregistered_count == 0
    )
    ready_for_production = (
        live_violations_count == 0
        and unregistered_count == 0
        and reg_summary.get("dummy_count", 0) == 0
    )

    return DummyScanReport(
        scanned_files=scanned_files,
        mode=resolved_mode,
        findings_count=len(findings),
        unregistered_count=unregistered_count,
        live_violations_count=live_violations_count,
        ok_for_current_mode=ok_for_current_mode,
        ready_for_production=ready_for_production,
        registry_summary=reg_summary,
        findings=findings,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Scan Tek Tranzit source code and dummy registry for remaining stubs."
    )
    parser.add_argument(
        "--mode",
        choices=("dummy", "live"),
        default="dummy",
        help="Evaluation mode (dummy or live).",
    )
    parser.add_argument(
        "--strict-live",
        action="store_true",
        help="Exit non-zero if any live-mode violations or unregistered dummies exist.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Print JSON report.",
    )
    args = parser.parse_args(argv)

    report = scan_dummy_components(mode="live" if args.strict_live else args.mode)
    if args.json:
        print(json.dumps(report.model_dump(), indent=2))
    else:
        print(
            f"Dummy Scanner ({report.mode.upper()} mode): scanned {report.scanned_files} files, "
            f"findings={report.findings_count}, unregistered={report.unregistered_count}, "
            f"live_violations={report.live_violations_count}"
        )
        for item in report.findings:
            print(
                f"  [{item.severity.upper()}] {item.file_path}:{item.line_number} "
                f"({item.symbol}) - {item.message}"
            )
    if args.strict_live and not report.ok_for_current_mode:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
