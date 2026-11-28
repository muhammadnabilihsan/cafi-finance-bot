"""Google Sheets synchronization service using gspread and Service Account."""

import asyncio
import logging
import os
import re
import threading
import weakref
from typing import Optional

import gspread
from google.oauth2.service_account import Credentials

from app.config import get_settings
from app.database import get_unsynced_by_ids, mark_transactions_synced
from app.models import Transaction

logger = logging.getLogger(__name__)

SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive",
]

SHEET_HEADERS = [
    "Tanggal",
    "Jenis",
    "Kategori",
    "Catatan",
    "Nominal",
]

COLUMN_WIDTHS_PX = [
    120,  # A: Tanggal
    130,  # B: Jenis
    130,  # C: Kategori
    300,  # D: Catatan
    150,  # E: Nominal
]

# Keep strong references to background sync tasks so GC cannot cancel them mid-flight
_background_tasks: set[asyncio.Task] = set()

# Per-event-loop async lock to prevent duplicate Google Sheets writes between background sync and /sync
_sync_locks: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = (
    weakref.WeakKeyDictionary()
)


def _get_sync_lock() -> asyncio.Lock:
    """Return an asyncio.Lock bound to the current running event loop."""
    loop = asyncio.get_running_loop()
    lock = _sync_locks.get(loop)
    if lock is None:
        lock = asyncio.Lock()
        _sync_locks[loop] = lock
    return lock

# Thread-safe cache for gspread worksheet to avoid re-authenticating on every sync
_sheet_lock = threading.Lock()
_cached_worksheet: Optional[gspread.Worksheet] = None


def reset_sheets_cache() -> None:
    """Clear cached gspread worksheet so the next sync re-authenticates."""
    global _cached_worksheet
    with _sheet_lock:
        _cached_worksheet = None


def _extract_start_row(updated_range: str) -> Optional[int]:
    """Parse starting row number from Google Sheets A1 range (e.g. 'Transaksi'!A2:E4 -> 2)."""
    match = re.search(r"![A-Za-z]+(\d+)", updated_range)
    if match:
        return int(match.group(1))
    match_fallback = re.search(r"[A-Za-z]+(\d+)", updated_range)
    if match_fallback:
        return int(match_fallback.group(1))
    return None


def _apply_sheet_styling_sync(worksheet: gspread.Worksheet) -> None:
    """Apply clean header styling, column widths, freeze header, and number/date formats."""
    sheet_id = worksheet.id
    requests: list[dict] = [
        # Freeze top header row
        {
            "updateSheetProperties": {
                "properties": {
                    "sheetId": sheet_id,
                    "gridProperties": {"frozenRowCount": 1},
                },
                "fields": "gridProperties.frozenRowCount",
            }
        },
        # Header row height = 32px
        {
            "updateDimensionProperties": {
                "range": {
                    "sheetId": sheet_id,
                    "dimension": "ROWS",
                    "startIndex": 0,
                    "endIndex": 1,
                },
                "properties": {"pixelSize": 32},
                "fields": "pixelSize",
            }
        },
    ]

    # Set clean column widths for columns A..E
    for idx, width_px in enumerate(COLUMN_WIDTHS_PX):
        requests.append(
            {
                "updateDimensionProperties": {
                    "range": {
                        "sheetId": sheet_id,
                        "dimension": "COLUMNS",
                        "startIndex": idx,
                        "endIndex": idx + 1,
                    },
                    "properties": {"pixelSize": width_px},
                    "fields": "pixelSize",
                }
            }
        )

    worksheet.spreadsheet.batch_update({"requests": requests})

    # Style header row A1:E1 (navy #111827, bold white, centered)
    worksheet.format(
        "A1:E1",
        {
            "backgroundColor": {"red": 17 / 255, "green": 24 / 255, "blue": 39 / 255},
            "horizontalAlignment": "CENTER",
            "verticalAlignment": "MIDDLE",
            "textFormat": {
                "foregroundColor": {"red": 1.0, "green": 1.0, "blue": 1.0},
                "bold": True,
                "fontSize": 10,
            },
        },
    )

    # Data columns formatting using open-ended ranges (no 1000-row limit)
    worksheet.format(
        "A2:A",
        {
            "numberFormat": {"type": "DATE", "pattern": "yyyy-mm-dd"},
            "horizontalAlignment": "CENTER",
            "verticalAlignment": "MIDDLE",
        },
    )
    worksheet.format(
        "B2:C",
        {
            "horizontalAlignment": "CENTER",
            "verticalAlignment": "MIDDLE",
        },
    )
    worksheet.format(
        "D2:D",
        {
            "horizontalAlignment": "LEFT",
            "verticalAlignment": "MIDDLE",
            "wrapStrategy": "WRAP",
        },
    )
    worksheet.format(
        "E2:E",
        {
            "numberFormat": {"type": "CURRENCY", "pattern": '"Rp "#,##0'},
            "horizontalAlignment": "RIGHT",
            "verticalAlignment": "MIDDLE",
        },
    )


def _get_worksheet_sync(force_refresh: bool = False) -> gspread.Worksheet:
    """Authenticate with Service Account and return cached target Google Worksheet."""
    global _cached_worksheet
    with _sheet_lock:
        if _cached_worksheet is not None and not force_refresh:
            return _cached_worksheet

        settings = get_settings()
        if not settings.google_spreadsheet_id:
            raise RuntimeError("GOOGLE_SPREADSHEET_ID is not configured")
        if not os.path.exists(settings.google_credentials_file):
            raise FileNotFoundError(
                f"Google credentials file not found: {settings.google_credentials_file}"
            )

        credentials = Credentials.from_service_account_file(
            settings.google_credentials_file,
            scopes=SCOPES,
        )
        client = gspread.authorize(credentials)
        spreadsheet = client.open_by_key(settings.google_spreadsheet_id)

        try:
            worksheet = spreadsheet.worksheet(settings.google_sheet_name)
        except gspread.WorksheetNotFound:
            worksheet = spreadsheet.add_worksheet(
                title=settings.google_sheet_name,
                rows=1000,
                cols=len(SHEET_HEADERS),
            )

        # Ensure header row matches expected 5-column layout
        existing_header = worksheet.row_values(1)
        if not existing_header:
            worksheet.update(
                range_name="A1:E1",
                values=[SHEET_HEADERS],
                value_input_option="USER_ENTERED",
            )
            _apply_sheet_styling_sync(worksheet)

        _cached_worksheet = worksheet
        return worksheet


def _format_transaction_row(tx: Transaction) -> list:
    """Format a Transaction model into a clean 5-column Google Sheets row."""
    return [
        tx.date.isoformat(),
        tx.type,
        tx.category,
        tx.notes or "-",
        tx.amount,
    ]


def rebuild_sheet_sync(transactions: list[Transaction]) -> dict[int, Optional[int]]:
    """Clear worksheet, write styled headers and all transactions cleanly from scratch."""
    reset_sheets_cache()
    worksheet = _get_worksheet_sync(force_refresh=True)
    worksheet.clear()

    all_rows: list[list] = [SHEET_HEADERS]
    for tx in transactions:
        all_rows.append(_format_transaction_row(tx))

    worksheet.update(
        range_name=f"A1:E{len(all_rows)}",
        values=all_rows,
        value_input_option="USER_ENTERED",
    )
    _apply_sheet_styling_sync(worksheet)

    mapping: dict[int, Optional[int]] = {}
    for index, tx in enumerate(transactions, start=2):
        if tx.id is not None:
            mapping[tx.id] = index
    return mapping


def _append_transactions_sync(transactions: list[Transaction]) -> dict[int, Optional[int]]:
    """Synchronously append a batch of transactions to Google Sheets.

    Retries once with a fresh gspread session if the cached connection fails.

    Returns:
        Mapping of {transaction.id: sheet_row_id}.
    """
    if not transactions:
        return {}

    rows = [_format_transaction_row(tx) for tx in transactions]

    try:
        worksheet = _get_worksheet_sync(force_refresh=False)
        response = worksheet.append_rows(
            rows,
            value_input_option="USER_ENTERED",
            table_range="A1",
        )
    except Exception as first_exc:
        logger.warning("Cached gspread append failed (%s); refreshing session and retrying once.", first_exc)
        reset_sheets_cache()
        worksheet = _get_worksheet_sync(force_refresh=True)
        response = worksheet.append_rows(
            rows,
            value_input_option="USER_ENTERED",
            table_range="A1",
        )

    updated_range = ""
    if isinstance(response, dict):
        updated_range = response.get("updates", {}).get("updatedRange", "")
    start_row = _extract_start_row(updated_range)

    mapping: dict[int, Optional[int]] = {}
    for index, tx in enumerate(transactions):
        if tx.id is not None:
            mapping[tx.id] = (start_row + index) if start_row is not None else None
    return mapping


async def sync_transactions_to_sheets(transactions: list[Transaction]) -> int:
    """Sync transactions to Google Sheets safely under an async lock to prevent duplicates.

    Re-checks SQLite inside the lock so transactions already synced by a concurrent
    background task or /sync command are skipped.

    Returns:
        Number of transactions successfully synced and updated in DB.
    """
    if not transactions:
        return 0

    async with _get_sync_lock():
        ids = [tx.id for tx in transactions if tx.id is not None]
        if ids:
            pending = await get_unsynced_by_ids(ids)
        else:
            pending = transactions

        if not pending:
            return 0

        row_mapping = await asyncio.to_thread(_append_transactions_sync, pending)
        if not row_mapping:
            return 0
        return await mark_transactions_synced(row_mapping)


async def _background_sync_worker(transactions: list[Transaction]) -> None:
    """Fault-tolerant background task that syncs transactions without crashing the bot."""
    try:
        synced_count = await sync_transactions_to_sheets(transactions)
        logger.info("Background Google Sheets sync succeeded for %d transaction(s).", synced_count)
    except Exception as exc:
        logger.error("Background Google Sheets sync failed (will retry via /sync): %s", exc)


def schedule_background_sync(transactions: list[Transaction]) -> None:
    """Fire-and-forget asynchronous Google Sheets sync for newly created transactions."""
    if not transactions:
        return
    task = asyncio.create_task(_background_sync_worker(transactions))
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)
