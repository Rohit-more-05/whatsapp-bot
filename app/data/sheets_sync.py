"""Optional, separately enabled Google Sheets sync service for Tek Tranzit bookings.

Disabled by default (``GOOGLE_SHEETS_SYNC_ENABLED=false``). All primary persistence
lives in local CSV files and SQLite; Google Sheets sync is strictly opt-in, best-effort,
and supports injecting an offline double client in tests.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Protocol

from app.config import Settings
from app.data.seed import BOOKINGS_HEADERS
from app.models import BookingRecord, SyncResult
from app.telemetry import TelemetryRecorder


def booking_to_sheet_row(booking: BookingRecord) -> list[Any]:
    """Serialize a BookingRecord into a flat row matching BOOKINGS_HEADERS."""
    data = booking.model_dump(mode="json")
    return [data.get(field, "") for field in BOOKINGS_HEADERS]


class SheetsClientProtocol(Protocol):
    """Minimal transport protocol for appending rows to a Google Sheet."""

    def append_rows(
        self,
        spreadsheet_id: str,
        range_name: str,
        values: list[list[Any]],
    ) -> dict[str, Any]:
        ...


SheetsSyncClient = SheetsClientProtocol


class GoogleApiSheetsClient:
    """Lazy Google Sheets API v4 client (only instantiated in live sync mode)."""

    SCOPES = ("https://www.googleapis.com/auth/spreadsheets",)

    def __init__(self, credentials_file: str | Path) -> None:
        self._credentials_file = Path(credentials_file)
        self._service: Any = None

    def _get_service(self) -> Any:
        if self._service is None:
            from google.oauth2 import service_account
            from googleapiclient.discovery import build

            creds = service_account.Credentials.from_service_account_file(
                str(self._credentials_file),
                scopes=list(self.SCOPES),
            )
            self._service = build("sheets", "v4", credentials=creds, cache_discovery=False)
        return self._service

    def append_rows(
        self,
        spreadsheet_id: str,
        range_name: str,
        values: list[list[Any]],
    ) -> dict[str, Any]:
        service = self._get_service()
        request = (
            service.spreadsheets()
            .values()
            .append(
                spreadsheetId=spreadsheet_id,
                range=range_name,
                valueInputOption="USER_ENTERED",
                insertDataOption="INSERT_ROWS",
                body={"values": values},
            )
        )
        return dict(request.execute())


class SheetsSyncService:
    """Separately enabled booking sync service for Google Sheets."""

    def __init__(
        self,
        *,
        enabled: bool = False,
        spreadsheet_id: str = "",
        credentials_file: str = "",
        bookings_range: str = "bookings!A1",
        platform_boundary_mode: str = "dummy",
        client: SheetsClientProtocol | None = None,
        telemetry: TelemetryRecorder | None = None,
    ) -> None:
        self.enabled = enabled
        self.spreadsheet_id = spreadsheet_id.strip()
        self.credentials_file = credentials_file.strip()
        self.bookings_range = bookings_range.strip() or "bookings!A1"
        self.platform_boundary_mode = platform_boundary_mode
        self._client = client
        self._telemetry = telemetry

    @classmethod
    def from_settings(
        cls,
        settings: Settings,
        *,
        client: SheetsClientProtocol | None = None,
        telemetry: TelemetryRecorder | None = None,
    ) -> SheetsSyncService:
        """Create a SheetsSyncService from typed application settings."""
        return cls(
            enabled=settings.google_sheets_sync_enabled,
            spreadsheet_id=settings.google_sheets_spreadsheet_id,
            credentials_file=settings.google_sheets_credentials_file,
            bookings_range=settings.google_sheets_bookings_range,
            platform_boundary_mode=settings.platform_boundary_mode,
            client=client,
            telemetry=telemetry,
        )

    def _resolve_client(self) -> tuple[SheetsClientProtocol | None, SyncResult | None]:
        if not self.enabled:
            return None, SyncResult(
                enabled=False,
                synced=False,
                rows_synced=0,
                reason="disabled",
            )

        if not self.spreadsheet_id:
            return None, SyncResult(
                enabled=True,
                synced=False,
                rows_synced=0,
                reason="misconfigured",
                error="GOOGLE_SHEETS_SPREADSHEET_ID is not configured.",
            )

        if self._client is not None:
            return self._client, None

        if self.platform_boundary_mode == "dummy":
            return None, SyncResult(
                enabled=True,
                synced=False,
                rows_synced=0,
                reason="blocked_by_dummy_boundary",
                error=(
                    "Live Google Sheets sync is blocked while PLATFORM_BOUNDARY_MODE=dummy. "
                    "Inject an offline SheetsClientProtocol double for tests or switch to live mode."
                ),
            )

        if not self.credentials_file:
            return None, SyncResult(
                enabled=True,
                synced=False,
                rows_synced=0,
                reason="misconfigured",
                error="GOOGLE_SHEETS_CREDENTIALS_FILE is not configured.",
            )

        creds_path = Path(self.credentials_file)
        if not creds_path.exists():
            return None, SyncResult(
                enabled=True,
                synced=False,
                rows_synced=0,
                reason="misconfigured",
                error=f"Google Sheets credentials file does not exist: {creds_path.name}",
            )

        self._client = GoogleApiSheetsClient(creds_path)
        return self._client, None

    def sync_booking(
        self,
        booking: BookingRecord,
        *,
        correlation_id: str | None = None,
    ) -> SyncResult:
        """Sync a single booking record to Google Sheets when enabled."""
        return self.sync_bookings([booking], correlation_id=correlation_id)

    def sync_bookings(
        self,
        bookings: list[BookingRecord],
        *,
        correlation_id: str | None = None,
    ) -> SyncResult:
        """Sync one or more bookings to Google Sheets when enabled.

        Never raises on external transport errors; failures are returned in ``SyncResult``
        so primary CSV/SQLite persistence remains unaffected.
        """
        if not bookings:
            return SyncResult(
                enabled=self.enabled,
                synced=self.enabled,
                rows_synced=0,
                reason="no_rows" if self.enabled else "disabled",
            )

        client, early_result = self._resolve_client()
        if early_result is not None:
            if self._telemetry is not None:
                self._telemetry.emit(
                    "sheets.sync.skipped",
                    component="data.sheets_sync",
                    status="ok" if not self.enabled else "warn",
                    level="INFO" if not self.enabled else "WARNING",
                    correlation_id=correlation_id,
                    attributes={
                        "enabled": self.enabled,
                        "reason": early_result.reason,
                        "booking_count": len(bookings),
                    },
                )
            return early_result

        assert client is not None
        rows = [booking_to_sheet_row(item) for item in bookings]
        try:
            client.append_rows(
                spreadsheet_id=self.spreadsheet_id,
                range_name=self.bookings_range,
                values=rows,
            )
        except Exception as exc:  # noqa: BLE001 — optional sync must never break primary CSV writes
            result = SyncResult(
                enabled=True,
                synced=False,
                rows_synced=0,
                reason="sync_error",
                error=f"{type(exc).__name__}: {exc}",
            )
            if self._telemetry is not None:
                self._telemetry.emit(
                    "sheets.sync.failed",
                    component="data.sheets_sync",
                    status="error",
                    level="ERROR",
                    correlation_id=correlation_id,
                    attributes={
                        "booking_ids": [b.booking_id for b in bookings],
                        "error_type": type(exc).__name__,
                        "error_message": str(exc),
                    },
                )
            return result

        result = SyncResult(
            enabled=True,
            synced=True,
            rows_synced=len(rows),
            reason="synced",
        )
        if self._telemetry is not None:
            self._telemetry.emit(
                "sheets.sync.completed",
                component="data.sheets_sync",
                status="ok",
                correlation_id=correlation_id,
                attributes={
                    "booking_ids": [b.booking_id for b in bookings],
                    "rows_synced": len(rows),
                    "range": self.bookings_range,
                },
            )
        return result


GoogleSheetsSyncAdapter = SheetsSyncService


def build_sheets_sync(
    settings: Settings,
    *,
    telemetry: TelemetryRecorder | None = None,
    client: SheetsClientProtocol | None = None,
) -> SheetsSyncService:
    """Create a SheetsSyncService from typed application settings."""
    return SheetsSyncService.from_settings(
        settings=settings,
        client=client,
        telemetry=telemetry,
    )
