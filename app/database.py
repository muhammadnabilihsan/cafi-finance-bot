"""Database engine, initialization, and non-blocking async repository helpers."""

import asyncio
import calendar
import sqlite3
import tempfile
from datetime import date, timedelta
from pathlib import Path
from typing import Iterable, Optional

from sqlalchemy import event
from sqlalchemy.engine import Engine
from sqlmodel import Session, SQLModel, create_engine, select

from app.config import get_settings
from app.models import Budget, Transaction, utc_now

_engine: Optional[Engine] = None


def _configure_sqlite_pragmas(dbapi_connection, _connection_record) -> None:
    """Configure SQLite for safe concurrent access in production (WAL + busy_timeout)."""
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute("PRAGMA journal_mode=WAL;")
        cursor.execute("PRAGMA synchronous=NORMAL;")
        cursor.execute("PRAGMA busy_timeout=5000;")
        cursor.execute("PRAGMA foreign_keys=ON;")
    finally:
        cursor.close()


def get_engine() -> Engine:
    """Create or return the singleton SQLAlchemy/SQLModel engine."""
    global _engine
    if _engine is None:
        settings = get_settings()
        is_sqlite = settings.database_url.startswith("sqlite")
        connect_args = {"check_same_thread": False} if is_sqlite else {}
        engine = create_engine(
            settings.database_url,
            echo=False,
            connect_args=connect_args,
            pool_pre_ping=True,
        )
        if is_sqlite:
            event.listen(engine, "connect", _configure_sqlite_pragmas)
        _engine = engine
    return _engine


def init_db_sync() -> None:
    """Synchronously create all SQLModel tables."""
    SQLModel.metadata.create_all(get_engine())


async def init_db() -> None:
    """Initialize database schema without blocking the event loop."""
    await asyncio.to_thread(init_db_sync)


def _create_transactions_sync(transactions: list[Transaction]) -> list[Transaction]:
    """Atomically insert one or more transactions in a single DB transaction."""
    with Session(get_engine()) as session:
        session.add_all(transactions)
        session.commit()
        for tx in transactions:
            session.refresh(tx)
        # Detach fresh instances safely for cross-thread usage
        return [Transaction.model_validate(tx.model_dump()) for tx in transactions]


async def create_transactions(transactions: list[Transaction]) -> list[Transaction]:
    """Asynchronously persist a batch of transactions atomically."""
    return await asyncio.to_thread(_create_transactions_sync, transactions)


def _get_transactions_by_month_sync(
    telegram_user_id: int,
    year: int,
    month: int,
) -> list[Transaction]:
    """Fetch all transactions for a user within a given year and month."""
    start_date = date(year, month, 1)
    last_day = calendar.monthrange(year, month)[1]
    end_date = date(year, month, last_day)

    with Session(get_engine()) as session:
        statement = (
            select(Transaction)
            .where(Transaction.telegram_user_id == telegram_user_id)
            .where(Transaction.date >= start_date)
            .where(Transaction.date <= end_date)
            .order_by(Transaction.date.asc(), Transaction.id.asc())
        )
        rows = session.exec(statement).all()
        return [Transaction.model_validate(tx.model_dump()) for tx in rows]


async def get_transactions_by_month(
    telegram_user_id: int,
    year: int,
    month: int,
) -> list[Transaction]:
    """Asynchronously fetch monthly transactions for a user."""
    return await asyncio.to_thread(
        _get_transactions_by_month_sync,
        telegram_user_id,
        year,
        month,
    )


def _get_unsynced_transactions_sync(
    telegram_user_id: Optional[int] = None,
) -> list[Transaction]:
    """Fetch transactions with is_synced=False."""
    with Session(get_engine()) as session:
        statement = select(Transaction).where(Transaction.is_synced == False)  # noqa: E712
        if telegram_user_id is not None:
            statement = statement.where(Transaction.telegram_user_id == telegram_user_id)
        statement = statement.order_by(Transaction.created_at.asc(), Transaction.id.asc())
        rows = session.exec(statement).all()
        return [Transaction.model_validate(tx.model_dump()) for tx in rows]


async def get_unsynced_transactions(
    telegram_user_id: Optional[int] = None,
) -> list[Transaction]:
    """Asynchronously fetch unsynced transactions."""
    return await asyncio.to_thread(_get_unsynced_transactions_sync, telegram_user_id)


def _get_unsynced_by_ids_sync(transaction_ids: Iterable[int]) -> list[Transaction]:
    """Fetch only transactions from the given IDs that are still unsynced."""
    ids = list(transaction_ids)
    if not ids:
        return []
    with Session(get_engine()) as session:
        statement = (
            select(Transaction)
            .where(Transaction.id.in_(ids))
            .where(Transaction.is_synced == False)  # noqa: E712
            .order_by(Transaction.created_at.asc(), Transaction.id.asc())
        )
        rows = session.exec(statement).all()
        return [Transaction.model_validate(tx.model_dump()) for tx in rows]


async def get_unsynced_by_ids(transaction_ids: Iterable[int]) -> list[Transaction]:
    """Asynchronously re-check which transaction IDs still need syncing."""
    return await asyncio.to_thread(_get_unsynced_by_ids_sync, transaction_ids)


def _mark_transactions_synced_sync(
    row_mapping: dict[int, Optional[int]],
) -> int:
    """Update is_synced=True and optional sheet_row_id for synced transaction IDs."""
    if not row_mapping:
        return 0
    updated_count = 0
    with Session(get_engine()) as session:
        statement = select(Transaction).where(Transaction.id.in_(list(row_mapping.keys())))
        rows = session.exec(statement).all()
        for tx in rows:
            if tx.id is None:
                continue
            tx.is_synced = True
            if row_mapping.get(tx.id) is not None:
                tx.sheet_row_id = row_mapping[tx.id]
            session.add(tx)
            updated_count += 1
        session.commit()
    return updated_count


async def mark_transactions_synced(row_mapping: dict[int, Optional[int]]) -> int:
    """Asynchronously mark transactions as synced in local database."""
    return await asyncio.to_thread(_mark_transactions_synced_sync, row_mapping)


def _delete_transactions_sync(
    transaction_ids: Iterable[int],
    telegram_user_id: int,
) -> list[Transaction]:
    """Delete transactions owned by a specific Telegram user."""
    ids = list(transaction_ids)
    if not ids:
        return []
    deleted: list[Transaction] = []
    with Session(get_engine()) as session:
        statement = (
            select(Transaction)
            .where(Transaction.id.in_(ids))
            .where(Transaction.telegram_user_id == telegram_user_id)
        )
        rows = session.exec(statement).all()
        for tx in rows:
            deleted.append(Transaction.model_validate(tx.model_dump()))
            session.delete(tx)
        session.commit()
    return deleted


async def delete_transactions(
    transaction_ids: Iterable[int],
    telegram_user_id: int,
) -> list[Transaction]:
    """Asynchronously delete one or more transactions owned by the user."""
    return await asyncio.to_thread(_delete_transactions_sync, transaction_ids, telegram_user_id)


def _replace_user_transactions_sync(
    telegram_user_id: int,
    new_transactions: list[Transaction],
) -> int:
    """Atomically replace all transactions for a user with rows pulled from Google Sheets."""
    with Session(get_engine()) as session:
        existing = session.exec(
            select(Transaction).where(Transaction.telegram_user_id == telegram_user_id)
        ).all()
        for tx in existing:
            session.delete(tx)
        session.flush()
        session.add_all(new_transactions)
        session.commit()
    return len(new_transactions)


async def replace_user_transactions(
    telegram_user_id: int,
    new_transactions: list[Transaction],
) -> int:
    """Asynchronously replace a user's local transactions atomically from Google Sheets."""
    return await asyncio.to_thread(
        _replace_user_transactions_sync,
        telegram_user_id,
        new_transactions,
    )


def _get_recent_transactions_sync(
    telegram_user_id: int,
    limit: int = 5,
) -> list[Transaction]:
    """Fetch the N most recent transactions for a user."""
    with Session(get_engine()) as session:
        statement = (
            select(Transaction)
            .where(Transaction.telegram_user_id == telegram_user_id)
            .order_by(Transaction.date.desc(), Transaction.id.desc())
            .limit(limit)
        )
        rows = session.exec(statement).all()
        return [Transaction.model_validate(tx.model_dump()) for tx in rows]


async def get_recent_transactions(
    telegram_user_id: int,
    limit: int = 5,
) -> list[Transaction]:
    """Asynchronously fetch the most recent transactions for a user."""
    return await asyncio.to_thread(_get_recent_transactions_sync, telegram_user_id, limit)


def _get_transactions_by_date_range_sync(
    telegram_user_id: int,
    start_date: date,
    end_date: date,
) -> list[Transaction]:
    """Fetch transactions for a user between start_date and end_date (inclusive)."""
    with Session(get_engine()) as session:
        statement = (
            select(Transaction)
            .where(Transaction.telegram_user_id == telegram_user_id)
            .where(Transaction.date >= start_date)
            .where(Transaction.date <= end_date)
            .order_by(Transaction.date.asc(), Transaction.id.asc())
        )
        rows = session.exec(statement).all()
        return [Transaction.model_validate(tx.model_dump()) for tx in rows]


async def get_transactions_by_date_range(
    telegram_user_id: int,
    start_date: date,
    end_date: date,
) -> list[Transaction]:
    """Asynchronously fetch transactions within an inclusive date range."""
    return await asyncio.to_thread(
        _get_transactions_by_date_range_sync,
        telegram_user_id,
        start_date,
        end_date,
    )


def _get_distinct_user_ids_sync() -> list[int]:
    """Return distinct Telegram user IDs that have recorded transactions."""
    with Session(get_engine()) as session:
        rows = session.exec(select(Transaction.telegram_user_id).distinct()).all()
        return [int(uid) for uid in rows if uid]


async def get_distinct_user_ids() -> list[int]:
    """Asynchronously fetch distinct Telegram user IDs from local database."""
    return await asyncio.to_thread(_get_distinct_user_ids_sync)


# --- Budget CRUD helpers ---


def _upsert_budget_sync(
    telegram_user_id: int,
    category: str,
    monthly_limit: float,
) -> Budget:
    """Create or update a monthly budget for a user and category."""
    with Session(get_engine()) as session:
        statement = (
            select(Budget)
            .where(Budget.telegram_user_id == telegram_user_id)
            .where(Budget.category == category)
        )
        existing = session.exec(statement).first()
        if existing is not None:
            existing.monthly_limit = monthly_limit
            existing.updated_at = utc_now()
            session.add(existing)
            session.commit()
            session.refresh(existing)
            return Budget.model_validate(existing.model_dump())

        budget = Budget(
            telegram_user_id=telegram_user_id,
            category=category,
            monthly_limit=monthly_limit,
        )
        session.add(budget)
        session.commit()
        session.refresh(budget)
        return Budget.model_validate(budget.model_dump())


async def upsert_budget(
    telegram_user_id: int,
    category: str,
    monthly_limit: float,
) -> Budget:
    """Asynchronously create or update a monthly budget."""
    return await asyncio.to_thread(_upsert_budget_sync, telegram_user_id, category, monthly_limit)


def _get_budgets_sync(telegram_user_id: int) -> list[Budget]:
    """Fetch all configured budgets for a user."""
    with Session(get_engine()) as session:
        statement = (
            select(Budget)
            .where(Budget.telegram_user_id == telegram_user_id)
            .order_by(Budget.category.asc())
        )
        rows = session.exec(statement).all()
        return [Budget.model_validate(b.model_dump()) for b in rows]


async def get_budgets(telegram_user_id: int) -> list[Budget]:
    """Asynchronously fetch all configured budgets for a user."""
    return await asyncio.to_thread(_get_budgets_sync, telegram_user_id)


def _delete_budget_sync(telegram_user_id: int, category: str) -> bool:
    """Delete a budget entry for a user and category. Returns True if deleted."""
    with Session(get_engine()) as session:
        statement = (
            select(Budget)
            .where(Budget.telegram_user_id == telegram_user_id)
            .where(Budget.category == category)
        )
        existing = session.exec(statement).first()
        if existing is None:
            return False
        session.delete(existing)
        session.commit()
        return True


async def delete_budget(telegram_user_id: int, category: str) -> bool:
    """Asynchronously delete a budget entry."""
    return await asyncio.to_thread(_delete_budget_sync, telegram_user_id, category)


# --- Safe SQLite Snapshot Backup ---


def _create_sqlite_backup_bytes_sync() -> bytes:
    """Create a consistent, WAL-safe snapshot of the SQLite database as raw bytes."""
    engine = get_engine()
    if engine.url.get_backend_name() != "sqlite":
        raise RuntimeError("Backup file otomatis hanya tersedia untuk database SQLite.")

    db_path = engine.url.database
    if not db_path or db_path == ":memory:":
        raise RuntimeError("Database SQLite in-memory tidak dapat di-backup ke file.")

    source_path = Path(db_path)
    if not source_path.exists():
        raise FileNotFoundError(f"File database tidak ditemukan: {source_path}")

    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as tmp:
        tmp_path = Path(tmp.name)

    try:
        src_conn = sqlite3.connect(str(source_path))
        dst_conn = sqlite3.connect(str(tmp_path))
        try:
            src_conn.backup(dst_conn)
        finally:
            dst_conn.close()
            src_conn.close()
        return tmp_path.read_bytes()
    finally:
        tmp_path.unlink(missing_ok=True)


async def create_sqlite_backup_bytes() -> bytes:
    """Asynchronously create a consistent SQLite backup snapshot in bytes."""
    return await asyncio.to_thread(_create_sqlite_backup_bytes_sync)
