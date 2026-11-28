"""Unit tests for Google Sheets formatting helpers and Telegram auth middleware."""

import asyncio
from datetime import date
from types import SimpleNamespace

import pytest
from aiogram.types import Message

import app.bot.dispatcher as dispatcher_module
from app.bot.dispatcher import AllowedUserMiddleware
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


def test_allowed_user_middleware_enforces_whitelist(monkeypatch: pytest.MonkeyPatch):
    """Verify AllowedUserMiddleware allows whitelisted users and blocks unauthorized ones."""
    middleware = AllowedUserMiddleware()
    called_with: list[int] = []

    async def dummy_handler(event, data):
        called_with.append(event.from_user.id)
        return "OK"

    class FakeMessage(Message):
        """Lightweight stub to satisfy isinstance(event, Message)."""

        pass

    # Build minimal dummy event without full Telegram payload validation
    def make_event(user_id: int):
        replies: list[str] = []

        class StubEvent:
            from_user = SimpleNamespace(id=user_id)

            async def answer(self, text: str, **kwargs):
                replies.append(text)

        return StubEvent(), replies

    # 1. Restricted whitelist: only user 123 allowed
    monkeypatch.setattr(
        dispatcher_module,
        "get_settings",
        lambda: SimpleNamespace(allowed_user_ids={123}),
    )

    allowed_event, _ = make_event(123)
    denied_event, _ = make_event(999)

    res_allowed = asyncio.run(middleware(dummy_handler, allowed_event, {}))  # type: ignore[arg-type]
    res_denied = asyncio.run(middleware(dummy_handler, denied_event, {}))  # type: ignore[arg-type]

    assert res_allowed == "OK"
    assert res_denied is None
    assert called_with == [123]

    # 2. Empty whitelist: all users allowed
    monkeypatch.setattr(
        dispatcher_module,
        "get_settings",
        lambda: SimpleNamespace(allowed_user_ids=set()),
    )
    res_open = asyncio.run(middleware(dummy_handler, denied_event, {}))  # type: ignore[arg-type]
    assert res_open == "OK"
    assert called_with == [123, 999]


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

    monkeypatch.setattr(sheets_module, "_get_worksheet_sync", lambda force_refresh=False: FakeWorksheet())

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

    removed = _delete_transactions_from_sheet_sync([tx1, tx3])
    assert removed == 2
    # Must delete row 4 BEFORE row 2 so index 2 doesn't shift
    assert deleted_row_indices == [4, 2]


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
