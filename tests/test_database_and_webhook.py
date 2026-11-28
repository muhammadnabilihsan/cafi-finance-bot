"""Unit tests for SQLite repository, inline delete keyboard helper, and webhook auth."""

import asyncio
from datetime import date
from pathlib import Path

import pytest
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from fastapi import HTTPException
from sqlalchemy import event, text
from sqlmodel import SQLModel, create_engine

import app.database as db
import app.main as main_module
import app.services.sheets as sheets_module
from app.bot.handlers import _remove_deleted_button_from_markup
from app.models import Transaction


@pytest.fixture()
def isolated_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Create an isolated temporary SQLite database for each test."""
    db_file = tmp_path / "test_cafi.db"
    engine = create_engine(
        f"sqlite:///{db_file}",
        echo=False,
        connect_args={"check_same_thread": False},
    )
    event.listen(engine, "connect", db._configure_sqlite_pragmas)
    SQLModel.metadata.create_all(engine)
    monkeypatch.setattr(db, "_engine", engine)
    yield engine
    engine.dispose()


def test_database_crud_sync_and_user_isolation(isolated_db):
    """Verify atomic batch insert, monthly query, sync flag update, and user-scoped delete."""

    async def scenario():
        batch = [
            Transaction(
                telegram_user_id=111,
                date=date(2026, 11, 5),
                type="Pengeluaran",
                category="Makan",
                amount=25_000,
                notes="Kopi susu",
            ),
            Transaction(
                telegram_user_id=111,
                date=date(2026, 11, 5),
                type="Pengeluaran",
                category="Transport",
                amount=2_000,
                notes="Parkir",
            ),
            Transaction(
                telegram_user_id=222,
                date=date(2026, 11, 6),
                type="Pemasukan",
                category="Gaji",
                amount=5_000_000,
                notes="Gajian",
            ),
        ]

        saved = await db.create_transactions(batch)
        assert len(saved) == 3
        assert all(tx.id is not None for tx in saved)
        assert all(tx.is_synced is False for tx in saved)

        # Monthly query should only return user 111's transactions
        u1_nov = await db.get_transactions_by_month(111, 2026, 11)
        assert len(u1_nov) == 2

        # Unsynced query
        u1_unsynced = await db.get_unsynced_transactions(111)
        assert len(u1_unsynced) == 2

        # Mark first transaction synced with sheet_row_id=2
        first_id = saved[0].id
        assert first_id is not None
        updated = await db.mark_transactions_synced({first_id: 2})
        assert updated == 1

        u1_unsynced_after = await db.get_unsynced_transactions(111)
        assert len(u1_unsynced_after) == 1
        assert u1_unsynced_after[0].id == saved[1].id

        # User 222 cannot delete User 111's transaction
        cross_deleted = await db.delete_transactions([first_id], telegram_user_id=222)
        assert cross_deleted == []

        # User 111 can delete their own transaction
        own_deleted = await db.delete_transactions([first_id], telegram_user_id=111)
        assert len(own_deleted) == 1
        assert own_deleted[0].sheet_row_id == 2
        assert own_deleted[0].is_synced is True

        remaining = await db.get_transactions_by_month(111, 2026, 11)
        assert len(remaining) == 1

    asyncio.run(scenario())


def test_remove_deleted_button_from_markup():
    """Verify inline keyboard removes deleted item and cleans up delall when <=1 item remains."""
    markup = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="Hapus #1", callback_data="del:1")],
            [InlineKeyboardButton(text="Hapus #2", callback_data="del:2")],
            [InlineKeyboardButton(text="Hapus Semua", callback_data="delall:1,2")],
        ]
    )

    after_first = _remove_deleted_button_from_markup(markup, 1)
    assert after_first is not None
    assert len(after_first.inline_keyboard) == 1
    assert after_first.inline_keyboard[0][0].callback_data == "del:2"

    after_second = _remove_deleted_button_from_markup(after_first, 2)
    assert after_second is None


def test_webhook_rejects_invalid_secret_token(monkeypatch: pytest.MonkeyPatch):
    """Verify POST /webhook raises 403 when X-Telegram-Bot-Api-Secret-Token does not match."""
    monkeypatch.setattr(main_module.settings, "webhook_secret", "super-secret-token")

    class DummyRequest:
        async def json(self):
            return {"update_id": 1}

    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(
            main_module.telegram_webhook(
                request=DummyRequest(),  # type: ignore[arg-type]
                x_telegram_bot_api_secret_token="wrong-token",
            )
        )
    assert exc_info.value.status_code == 403

    with pytest.raises(HTTPException) as exc_missing:
        asyncio.run(
            main_module.telegram_webhook(
                request=DummyRequest(),  # type: ignore[arg-type]
                x_telegram_bot_api_secret_token=None,
            )
        )
    assert exc_missing.value.status_code == 403


def test_health_endpoint():
    """Verify GET /health returns expected status payload."""
    result = asyncio.run(main_module.health_check())
    assert result["status"] == "ok"
    assert result["app"] == "CAFI"


def test_sqlite_wal_mode_and_busy_timeout(isolated_db):
    """Verify SQLite connections use WAL journal mode and 5000ms busy_timeout."""
    with isolated_db.connect() as conn:
        journal_mode = conn.execute(text("PRAGMA journal_mode;")).scalar()
        busy_timeout = conn.execute(text("PRAGMA busy_timeout;")).scalar()
    assert str(journal_mode).lower() == "wal"
    assert int(busy_timeout) == 5000


def test_concurrent_sync_prevents_duplicate_sheet_writes(isolated_db, monkeypatch: pytest.MonkeyPatch):
    """Verify concurrent background sync + /sync never appends the same transaction twice."""
    append_calls: list[list[int]] = []

    def fake_append_sync(transactions: list[Transaction]):
        import time

        time.sleep(0.05)
        ids = [tx.id for tx in transactions if tx.id is not None]
        append_calls.append(ids)
        return {tx_id: idx + 2 for idx, tx_id in enumerate(ids)}

    monkeypatch.setattr(sheets_module, "_append_transactions_sync", fake_append_sync)

    async def scenario():
        saved = await db.create_transactions(
            [
                Transaction(
                    telegram_user_id=111,
                    date=date(2026, 11, 28),
                    type="Pengeluaran",
                    category="Makan",
                    amount=30_000,
                    notes="Makan siang",
                )
            ]
        )
        # Fire two overlapping syncs with the exact same unsynced transaction
        count1, count2 = await asyncio.gather(
            sheets_module.sync_transactions_to_sheets(saved),
            sheets_module.sync_transactions_to_sheets(saved),
        )
        assert count1 + count2 == 1
        assert len(append_calls) == 1

    asyncio.run(scenario())
