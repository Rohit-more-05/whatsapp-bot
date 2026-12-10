"""Shared offline fixtures and doubles for Tek Tranzit tests.

All tests pass ``env_file=None`` to ``load_settings`` so the real ``.env`` file is
never inspected or read during test runs.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from app.config import Settings, load_settings
from app.container import AppContainer, build_container
from app.data import CSVDataStore, SheetsSyncService, build_sheets_sync
from app.state import SQLiteStateStore
from app.telemetry import TelemetryRecorder


class FakeSheetsClient:
    """Offline test double implementing SheetsClientProtocol without network I/O."""

    def __init__(self, *, fail_times: int = 0) -> None:
        self.calls: list[dict[str, Any]] = []
        self.rows: list[list[Any]] = []
        self.fail_times = fail_times

    def append_rows(
        self,
        spreadsheet_id: str,
        range_name: str,
        values: list[list[Any]],
    ) -> dict[str, Any]:
        self.calls.append(
            {
                "spreadsheet_id": spreadsheet_id,
                "range_name": range_name,
                "row_count": len(values),
            }
        )
        if self.fail_times > 0:
            self.fail_times -= 1
            raise ConnectionError("Simulated offline Google Sheets failure")
        self.rows.extend(values)
        return {"updates": {"updatedRows": len(values)}}


@pytest.fixture()
def offline_settings(tmp_path: Path) -> Settings:
    """Return isolated offline Settings pointing strictly inside tmp_path."""
    return load_settings(
        env_file=None,
        app_env="test",
        data_dir=tmp_path / "data",
        sqlite_db_path=tmp_path / "state" / "tek_tranzit_test.db",
        auto_seed_csv=True,
        channel_mode="simulated",
        platform_boundary_mode="dummy",
        google_sheets_sync_enabled=False,
        google_sheets_spreadsheet_id="",
        google_sheets_credentials_file="",
        telemetry_enabled=True,
        telemetry_store_in_sqlite=True,
    )


@pytest.fixture()
def app_container(offline_settings: Settings) -> AppContainer:
    """Return a started offline AppContainer backed by tmp_path."""
    container = build_container(offline_settings)
    container.startup()
    return container


@pytest.fixture()
def sqlite_store(offline_settings: Settings) -> SQLiteStateStore:
    store = SQLiteStateStore(offline_settings.sqlite_db_path)
    store.initialize()
    return store


@pytest.fixture()
def telemetry_recorder(sqlite_store: SQLiteStateStore) -> TelemetryRecorder:
    return TelemetryRecorder(
        enabled=True,
        store_in_sqlite=True,
        state_store=sqlite_store,
    )


@pytest.fixture()
def fake_sheets_client() -> FakeSheetsClient:
    return FakeSheetsClient()


@pytest.fixture()
def csv_store(
    offline_settings: Settings,
    sqlite_store: SQLiteStateStore,
    telemetry_recorder: TelemetryRecorder,
) -> CSVDataStore:
    sheets_sync: SheetsSyncService = build_sheets_sync(
        offline_settings,
        telemetry=telemetry_recorder,
    )
    store = CSVDataStore(
        offline_settings.data_dir,
        state_store=sqlite_store,
        sheets_sync=sheets_sync,
        telemetry=telemetry_recorder,
        auto_seed=True,
    )
    store.ensure_seeded(force=False)
    return store
