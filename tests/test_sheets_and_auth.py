"""Unit tests for Google Sheets formatting helpers and multi-tenant auth middleware."""

import asyncio
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest

import app.database as db
from app.bot.dispatcher import AllowedUserMiddleware
from app.config import get_settings
from app.models import Transaction
from app.services.parser import (
    _fallback_answer_question,
    fallback_parse_text,
    is_financial_question,
)
from app.services.sheets import (
    _delete_transactions_from_sheet_sync,
    _extract_start_row,
    _format_transaction_row,
    _parse_sheet_amount,
    _parse_sheet_rows,
)


def test_extract_start_row_variants():
    """Verify A1 range parsing extracts the first row index accurately."""
    assert _extract_start_row("'Transaksi'!A2:E4") == 2
    assert _extract_start_row("Transaksi!A15:E18") == 15
    assert _extract_start_row("A7:E7") == 7
    assert _extract_start_row("") is None


def test_format_transaction_row_matches_5_column_layout():
    """Verify row formatting matches [Tanggal, Jenis, Kategori, Catatan, Nominal]."""
    tx = Transaction(
        id=10,
        telegram_user_id=999,
        date=date(2026, 11, 28),
        type="Pengeluaran",
        category="Makan",
        amount=35_000,
        notes="Nasi padang",
    )
    assert _format_transaction_row(tx) == [
        "2026-11-28",
        "Pengeluaran",
        "Makan",
        "Nasi padang",
        35_000,
    ]


def test_allowed_user_middleware_enforces_master_db(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """Verify TenantAuthMiddleware checks master.db and displays sender ID on rejection."""
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "data"))
    get_settings.cache_clear()
    db.dispose_all_engines()
    db.init_master_db()

    try:
        db.upsert_client_sync(123, "Active User", "sheet-123", is_active=True)
        db.upsert_client_sync(456, "Inactive User", None, is_active=False)

        middleware = AllowedUserMiddleware()
        called_with: list[int] = []

        async def dummy_handler(event, data):
            called_with.append(data["current_user"].telegram_user_id)
            return "OK"

        def make_event(user_id: int):
            replies: list[str] = []

            class StubEvent:
                from_user = SimpleNamespace(id=user_id)

                async def answer(self, text: str, **kwargs):
                    replies.append(text)

            return StubEvent(), replies

        active_event, active_replies = make_event(123)
        inactive_event, inactive_replies = make_event(456)
        unregistered_event, unregistered_replies = make_event(999)

        res_active = asyncio.run(middleware(dummy_handler, active_event, {}))  # type: ignore[arg-type]
        res_inactive = asyncio.run(middleware(dummy_handler, inactive_event, {}))  # type: ignore[arg-type]
        res_unreg = asyncio.run(middleware(dummy_handler, unregistered_event, {}))  # type: ignore[arg-type]

        assert res_active == "OK"
        assert active_replies == []
        assert res_inactive is None
        assert "456" in inactive_replies[0]
        assert res_unreg is None
        assert "999" in unregistered_replies[0]
        assert called_with == [123]
    finally:
        db.dispose_all_engines()
        get_settings.cache_clear()


def test_parse_sheet_rows_and_amounts():
    """Verify /pull parses Indonesian Rupiah formatted rows from Google Sheets."""
    assert _parse_sheet_amount("Rp 1.200.000") == 1_200_000
    assert _parse_sheet_amount("Rp 319.509") == 319_509
    assert _parse_sheet_amount("25000") == 25_000

    raw_rows = [
        ["2026-11-25", "Pemasukan", "Gaji", "Gaji freelanch", "Rp 1.200.000"],
        ["2026-11-25", "Tabungan", "Lainnya", "Tabungan dana darurat", "Rp 240.000"],
        ["", "", "", "", ""],  # blank row ignored
        ["invalid-date", "Pengeluaran", "Makan", "Bad row", "Rp 10.000"],  # skipped
    ]
    parsed, skipped = _parse_sheet_rows(raw_rows, telegram_user_id=777)
    assert len(parsed) == 2
    assert skipped == 1
    assert parsed[0].amount == 1_200_000
    assert parsed[0].sheet_row_id == 2
    assert parsed[1].type == "Tabungan"
    assert parsed[1].sheet_row_id == 3


def test_delete_transactions_from_sheet_bottom_up(monkeypatch: pytest.MonkeyPatch):
    """Verify sheet deletion finds matching rows and deletes in descending row order."""
    import app.services.sheets as sheets_module

    deleted_row_indices: list[int] = []
    seen_targets: list[tuple[str, str]] = []

    class FakeWorksheet:
        def get_all_values(self):
            return [
                ["Tanggal", "Jenis", "Kategori", "Catatan", "Nominal"],
                ["2026-11-25", "Pengeluaran", "Makan", "Kopi", "Rp 25.000"],
                ["2026-11-26", "Pengeluaran", "Transport", "Parkir", "Rp 3.000"],
                ["2026-11-27", "Tabungan", "Lainnya", "Dana darurat", "Rp 240.000"],
            ]

        def delete_rows(self, idx: int):
            deleted_row_indices.append(idx)

    def fake_get_worksheet(spreadsheet_id: str, sheet_name: str = "Transaksi", force_refresh: bool = False):
        seen_targets.append((spreadsheet_id, sheet_name))
        return FakeWorksheet()

    monkeypatch.setattr(sheets_module, "_get_worksheet_sync", fake_get_worksheet)

    tx1 = Transaction(
        id=1,
        telegram_user_id=777,
        date=date(2026, 11, 25),
        type="Pengeluaran",
        category="Makan",
        amount=25_000,
        notes="Kopi",
        sheet_row_id=None,  # forces fallback content match
    )
    tx3 = Transaction(
        id=3,
        telegram_user_id=777,
        date=date(2026, 11, 27),
        type="Tabungan",
        category="Lainnya",
        amount=240_000,
        notes="Dana darurat",
        sheet_row_id=4,
    )

    removed = _delete_transactions_from_sheet_sync(
        [tx1, tx3],
        spreadsheet_id="sheet-777",
        sheet_name="Transaksi",
    )
    assert removed == 2
    # Must delete row 4 BEFORE row 2 so index 2 doesn't shift
    assert deleted_row_indices == [4, 2]
    assert seen_targets == [("sheet-777", "Transaksi")]


def test_category_keyword_fix_and_financial_qa():
    """Verify 'air kelapa/mineral/keran' categorize properly and Q&A detects questions."""
    assert fallback_parse_text("Beli air kelapa 24rb").transactions[0].category == "Makan"
    assert fallback_parse_text("Bayar air mineral 6rb").transactions[0].category == "Makan"
    assert fallback_parse_text("Beli keran air 60rb").transactions[0].category == "Belanja"
    assert fallback_parse_text("Bayar PDAM 100rb").transactions[0].category == "Tagihan"

    assert is_financial_question("Dapatkah anda merincikan tabungan nya apa saja ?") is True
    assert is_financial_question("berapa total makan bulan ini") is True
    assert is_financial_question("beli kopi 25rb") is False

    sample_txs = [
        Transaction(
            telegram_user_id=1,
            date=date(2026, 11, 25),
            type="Tabungan",
            category="Lainnya",
            amount=240_000,
            notes="Tabungan dana darurat",
        ),
        Transaction(
            telegram_user_id=1,
            date=date(2026, 11, 28),
            type="Pengeluaran",
            category="Makan",
            amount=40_000,
            notes="Bayar bakso",
        ),
    ]
    ans = _fallback_answer_question(
        "Dapatkah anda merincikan tabungan nya apa saja ?",
        sample_txs,
        "2026-11",
    )
    assert "Tabungan dana darurat" in ans
    assert "Rp 240.000" in ans
    assert "Bayar bakso" not in ans
