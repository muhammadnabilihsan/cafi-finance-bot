"""Unit tests for Google Sheets formatting helpers and Telegram auth middleware."""

import asyncio
from datetime import date
from types import SimpleNamespace

import pytest
from aiogram.types import Message

import app.bot.dispatcher as dispatcher_module
from app.bot.dispatcher import AllowedUserMiddleware
from app.models import Transaction
from app.services.sheets import _extract_start_row, _format_transaction_row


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
