"""Unit tests for /riwayat, /budget + alerts, /backup snapshot, amount parser, and scheduler."""

import asyncio
import sqlite3
import tempfile
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import event
from sqlmodel import SQLModel, create_engine

import app.database as db
import app.services.scheduler as scheduler_module
from app.bot.handlers import _check_budget_warnings
from app.models import Transaction
from app.services.parser import parse_single_amount


@pytest.fixture()
def isolated_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Create an isolated temporary SQLite database for each test."""
    db_file = tmp_path / "test_features.db"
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


def test_parse_single_amount_variants():
    """Verify Indonesian shorthand amounts parse accurately for /budget."""
    assert parse_single_amount("1.5jt") == 1_500_000
    assert parse_single_amount("500rb") == 500_000
    assert parse_single_amount("250.000") == 250_000
    assert parse_single_amount("Rp 75k") == 75_000
    assert parse_single_amount("abc") is None


def test_recent_transactions_and_sqlite_backup(isolated_db):
    """Verify /riwayat ordering and WAL-safe /backup snapshot integrity."""

    async def scenario():
        await db.create_transactions(
            [
                Transaction(
                    telegram_user_id=100,
                    date=date(2026, 11, 20),
                    type="Pengeluaran",
                    category="Makan",
                    amount=20_000,
                    notes="Bakso",
                ),
                Transaction(
                    telegram_user_id=100,
                    date=date(2026, 11, 25),
                    type="Pengeluaran",
                    category="Transport",
                    amount=15_000,
                    notes="Ojek",
                ),
                Transaction(
                    telegram_user_id=100,
                    date=date(2026, 11, 28),
                    type="Pemasukan",
                    category="Gaji",
                    amount=5_000_000,
                    notes="Gajian",
                ),
            ]
        )

        recent = await db.get_recent_transactions(100, limit=2)
        assert len(recent) == 2
        assert recent[0].notes == "Gajian"
        assert recent[1].notes == "Ojek"

        backup_bytes = await db.create_sqlite_backup_bytes()
        assert backup_bytes.startswith(b"SQLite format 3\x00")

        # Verify the backup snapshot is a valid readable SQLite DB with all 3 rows
        with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as tmp:
            tmp.write(backup_bytes)
            tmp_path = Path(tmp.name)
        try:
            conn = sqlite3.connect(str(tmp_path))
            count = conn.execute("SELECT COUNT(*) FROM transactions").fetchone()[0]
            conn.close()
            assert count == 3
        finally:
            tmp_path.unlink(missing_ok=True)

    asyncio.run(scenario())


def test_budget_crud_and_threshold_warnings(isolated_db):
    """Verify /budget CRUD and automatic 80% & 100% expense warnings."""

    async def scenario():
        b_makan = await db.upsert_budget(100, "Makan", 100_000)
        assert b_makan.monthly_limit == 100_000

        # Update existing budget
        b_makan_updated = await db.upsert_budget(100, "Makan", 100_000)
        await db.upsert_budget(100, "Total", 200_000)
        assert len(await db.get_budgets(100)) == 2
        assert b_makan_updated.id == b_makan.id

        # Spend 85,000 on Makan -> triggers 80% warning for Makan
        saved_1 = await db.create_transactions(
            [
                Transaction(
                    telegram_user_id=100,
                    date=date(2026, 11, 28),
                    type="Pengeluaran",
                    category="Makan",
                    amount=85_000,
                    notes="Makan malam",
                )
            ]
        )
        warnings_1 = await _check_budget_warnings(100, saved_1)
        assert any("hampir habis" in w and "Makan" in w for w in warnings_1)

        # Spend another 25,000 on Makan -> total 110,000 (>=100% Makan)
        saved_2 = await db.create_transactions(
            [
                Transaction(
                    telegram_user_id=100,
                    date=date(2026, 11, 28),
                    type="Pengeluaran",
                    category="Makan",
                    amount=25_000,
                    notes="Kopi",
                )
            ]
        )
        warnings_2 = await _check_budget_warnings(100, saved_2)
        assert any("Melebihi Budget Makan" in w for w in warnings_2)

        assert await db.delete_budget(100, "Makan") is True
        assert await db.delete_budget(100, "Makan") is False

    asyncio.run(scenario())


def test_scheduler_daily_reminder_and_weekly_summary(isolated_db, monkeypatch: pytest.MonkeyPatch):
    """Verify daily reminder and weekly summary send properly formatted messages."""
    sent_messages: list[tuple[int, str]] = []

    class FakeBot:
        async def send_message(self, chat_id: int, text: str, **kwargs):
            sent_messages.append((chat_id, text))

    monkeypatch.setattr(
        scheduler_module,
        "get_settings",
        lambda: SimpleNamespace(allowed_user_ids={100}),
    )

    async def scenario():
        bot = FakeBot()
        today = date(2026, 11, 28)

        # No transactions yet -> sends reminder
        count_daily_1 = await scheduler_module.send_daily_reminders(bot, today)  # type: ignore[arg-type]
        assert count_daily_1 == 1
        assert "Pengingat Harian CAFI" in sent_messages[-1][1]

        # Add transactions -> daily wrap-up + weekly summary
        await db.create_transactions(
            [
                Transaction(
                    telegram_user_id=100,
                    date=today,
                    type="Pengeluaran",
                    category="Makan",
                    amount=45_000,
                    notes="Makan siang",
                )
            ]
        )

        count_daily_2 = await scheduler_module.send_daily_reminders(bot, today)  # type: ignore[arg-type]
        assert count_daily_2 == 1
        assert "Ringkasan Hari Ini" in sent_messages[-1][1]

        count_weekly = await scheduler_module.send_weekly_summaries(bot, today)  # type: ignore[arg-type]
        assert count_weekly == 1
        assert "Rekap Mingguan" in sent_messages[-1][1]
        assert "Makan" in sent_messages[-1][1]

    asyncio.run(scenario())
