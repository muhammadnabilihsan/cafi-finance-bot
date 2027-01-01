"""Multi-tenant SQLite database layer (master.db + database-per-tenant with LRU engine cache)."""

import asyncio
import calendar
import sqlite3
import tempfile
import threading
from collections import OrderedDict
from datetime import date
from pathlib import Path
from typing import Iterable, Optional

from sqlalchemy import event
from sqlalchemy.engine import Engine
from sqlmodel import Session, SQLModel, create_engine, select

from app.config import get_settings
from app.models import Budget, Transaction, User, UserRole, utc_now

# Explicit table partitioning so master.db and tenant DBs never mix schemas
MASTER_TABLES = [User.__table__]
TENANT_TABLES = [Transaction.__table__, Budget.__table__]

# Bound cached tenant engines to conserve file descriptors on Linux VPS
MAX_TENANT_ENGINES = 100

_engine_lock = threading.Lock()
_active_data_dir: Optional[Path] = None
_master_engine: Optional[Engine] = None
_tenant_engines: OrderedDict[int, Engine] = OrderedDict()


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


def _create_sqlite_engine(db_path: Path) -> Engine:
    """Build a SQLAlchemy/SQLModel engine for a local SQLite file with WAL pragmas."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    sqlite_url = f"sqlite:///{db_path.resolve().as_posix()}"
    engine = create_engine(
        sqlite_url,
        echo=False,
        connect_args={"check_same_thread": False},
        pool_pre_ping=True,
    )
    event.listen(engine, "connect", _configure_sqlite_pragmas)
    return engine


def get_data_dir() -> Path:
    """Return configured base directory for master.db and tenant databases."""
    return Path(get_settings().data_dir)


def get_master_db_path() -> Path:
    """Return path to data/master.db."""
    return get_data_dir() / "master.db"


def get_tenants_dir() -> Path:
    """Return path to data/tenants/ directory."""
    return get_data_dir() / "tenants"


def get_tenant_db_path(telegram_user_id: int) -> Path:
    """Return path to data/tenants/user_<telegram_user_id>.db."""
    uid = int(telegram_user_id)
    return get_tenants_dir() / f"user_{uid}.db"


def _reset_if_data_dir_changed_locked() -> list[Engine]:
    """If DATA_DIR changed (e.g. between tests), detach stale engines for disposal."""
    global _active_data_dir, _master_engine
    resolved = get_data_dir().resolve()
    if _active_data_dir is not None and _active_data_dir != resolved:
        stale: list[Engine] = []
        if _master_engine is not None:
            stale.append(_master_engine)
            _master_engine = None
        while _tenant_engines:
            _, eng = _tenant_engines.popitem(last=False)
            stale.append(eng)
        _active_data_dir = resolved
        return stale
    if _active_data_dir is None:
        _active_data_dir = resolved
    return []


def dispose_all_engines() -> None:
    """Dispose master and all cached tenant engines cleanly."""
    global _master_engine, _active_data_dir
    to_dispose: list[Engine] = []
    with _engine_lock:
        if _master_engine is not None:
            to_dispose.append(_master_engine)
            _master_engine = None
        while _tenant_engines:
            _, eng = _tenant_engines.popitem(last=False)
            to_dispose.append(eng)
        _active_data_dir = None

    for eng in to_dispose:
        eng.dispose()


def get_master_engine() -> Engine:
    """Create or return the singleton Engine for data/master.db."""
    global _master_engine
    stale: list[Engine] = []
    with _engine_lock:
        stale = _reset_if_data_dir_changed_locked()
        if _master_engine is None:
            master_path = get_master_db_path()
            engine = _create_sqlite_engine(master_path)
            SQLModel.metadata.create_all(engine, tables=MASTER_TABLES)
            _master_engine = engine
        engine = _master_engine

    for eng in stale:
        eng.dispose()
    return engine


def init_master_db() -> None:
    """Initialize data/master.db (users table only) and ensure data/tenants/ exists."""
    get_data_dir().mkdir(parents=True, exist_ok=True)
    get_tenants_dir().mkdir(parents=True, exist_ok=True)
    engine = get_master_engine()
    SQLModel.metadata.create_all(engine, tables=MASTER_TABLES)


async def init_master_db_async() -> None:
    """Initialize master database without blocking the event loop."""
    await asyncio.to_thread(init_master_db)


def get_master_session() -> Session:
    """Open a SQLModel Session bound to data/master.db."""
    return Session(get_master_engine())


def get_tenant_engine(telegram_user_id: int) -> Engine:
    """Return a cached (LRU) Engine for data/tenants/user_<telegram_user_id>.db.

    Creates the tenant SQLite file and its `transactions` & `budgets` tables if needed.
    Evicts and disposes the least-recently-used engine when exceeding MAX_TENANT_ENGINES.
    """
    uid = int(telegram_user_id)
    evicted_engines: list[Engine] = []

    with _engine_lock:
        evicted_engines.extend(_reset_if_data_dir_changed_locked())
        if uid in _tenant_engines:
            _tenant_engines.move_to_end(uid)
            engine = _tenant_engines[uid]
        else:
            tenant_path = get_tenant_db_path(uid)
            engine = _create_sqlite_engine(tenant_path)
            SQLModel.metadata.create_all(engine, tables=TENANT_TABLES)
            _tenant_engines[uid] = engine

            while len(_tenant_engines) > MAX_TENANT_ENGINES:
                _, oldest_engine = _tenant_engines.popitem(last=False)
                evicted_engines.append(oldest_engine)

    for eng in evicted_engines:
        eng.dispose()

    return engine


def get_tenant_session(telegram_user_id: int) -> Session:
    """Open a SQLModel Session bound to data/tenants/user_<telegram_user_id>.db."""
    return Session(get_tenant_engine(telegram_user_id))


# =============================================================================
# Master DB (`users`) Repository Helpers
# =============================================================================


def seed_admin_users_sync() -> list[User]:
    """Auto-seed admin users from ADMIN_TELEGRAM_IDS if master.db `users` table is empty."""
    init_master_db()
    settings = get_settings()

    with get_master_session() as session:
        existing_any = session.exec(select(User)).first()
        if existing_any is not None:
            return []

        admin_ids = settings.admin_user_ids
        if not admin_ids:
            return []

        default_sheet_id = settings.google_spreadsheet_id.strip() or None
        default_sheet_name = settings.google_sheet_name.strip() or "Transaksi"
        default_tz = settings.timezone.strip() or "Asia/Makassar"

        seeded: list[User] = []
        for idx, admin_id in enumerate(admin_ids):
            admin_name = "Admin" if len(admin_ids) == 1 else f"Admin {idx + 1}"
            user = User(
                telegram_user_id=admin_id,
                name=admin_name,
                role=UserRole.ADMIN.value,
                spreadsheet_id=default_sheet_id,
                sheet_name=default_sheet_name,
                timezone=default_tz,
                is_active=True,
                reminder_enabled=True,
            )
            session.add(user)
            seeded.append(user)

        session.commit()
        detached: list[User] = []
        for user in seeded:
            session.refresh(user)
            detached.append(User.model_validate(user.model_dump()))

    # Initialize tenant DBs for seeded admins so /backup works immediately
    for user in detached:
        get_tenant_engine(user.telegram_user_id)

    return detached


async def seed_admin_users() -> list[User]:
    """Asynchronously run auto-seed of admin users when master.db is empty."""
    return await asyncio.to_thread(seed_admin_users_sync)


def get_user_sync(telegram_user_id: int) -> Optional[User]:
    """Fetch a single User record from master.db by Telegram user ID."""
    with get_master_session() as session:
        user = session.get(User, int(telegram_user_id))
        if user is None:
            return None
        return User.model_validate(user.model_dump())


async def get_user(telegram_user_id: int) -> Optional[User]:
    """Asynchronously fetch a User record from master.db."""
    return await asyncio.to_thread(get_user_sync, telegram_user_id)


def list_users_sync() -> list[User]:
    """Return all users registered in master.db ordered by creation time & ID."""
    with get_master_session() as session:
        statement = select(User).order_by(User.created_at.asc(), User.telegram_user_id.asc())
        rows = session.exec(statement).all()
        return [User.model_validate(u.model_dump()) for u in rows]


async def list_users() -> list[User]:
    """Asynchronously return all registered users from master.db."""
    return await asyncio.to_thread(list_users_sync)


def get_active_reminder_users_sync() -> list[User]:
    """Return all active users with reminders enabled from master.db."""
    with get_master_session() as session:
        statement = (
            select(User)
            .where(User.is_active == True)  # noqa: E712
            .where(User.reminder_enabled == True)  # noqa: E712
            .order_by(User.telegram_user_id.asc())
        )
        rows = session.exec(statement).all()
        return [User.model_validate(u.model_dump()) for u in rows]


async def get_active_reminder_users() -> list[User]:
    """Asynchronously fetch active users with reminder_enabled=True."""
    return await asyncio.to_thread(get_active_reminder_users_sync)


def upsert_client_sync(
    telegram_user_id: int,
    name: str,
    spreadsheet_id: Optional[str],
    role: str = UserRole.CLIENT.value,
    sheet_name: Optional[str] = None,
    timezone: Optional[str] = None,
    is_active: bool = True,
    reminder_enabled: bool = True,
) -> tuple[User, bool]:
    """Register a new client (or reactivate & update an existing one) and init their tenant DB.

    Returns:
        Tuple of (User, created_new).
    """
    uid = int(telegram_user_id)
    clean_sheet_id = (
        None if not spreadsheet_id or spreadsheet_id.strip() in ("", "-") else spreadsheet_id.strip()
    )

    with get_master_session() as session:
        existing = session.get(User, uid)
        if existing is not None:
            existing.name = name.strip()
            existing.spreadsheet_id = clean_sheet_id
            if sheet_name and sheet_name.strip():
                existing.sheet_name = sheet_name.strip()
            if timezone and timezone.strip():
                existing.timezone = timezone.strip()
            existing.is_active = is_active
            session.add(existing)
            session.commit()
            session.refresh(existing)
            result_user = User.model_validate(existing.model_dump())
            created = False
        else:
            user = User(
                telegram_user_id=uid,
                name=name.strip(),
                role=role,
                spreadsheet_id=clean_sheet_id,
                sheet_name=(sheet_name.strip() if sheet_name and sheet_name.strip() else "Transaksi"),
                timezone=(timezone.strip() if timezone and timezone.strip() else "Asia/Makassar"),
                is_active=is_active,
                reminder_enabled=reminder_enabled,
            )
            session.add(user)
            session.commit()
            session.refresh(user)
            result_user = User.model_validate(user.model_dump())
            created = True

    # Ensure tenant database file is initialized immediately
    get_tenant_engine(uid)
    return result_user, created


async def upsert_client(
    telegram_user_id: int,
    name: str,
    spreadsheet_id: Optional[str],
    role: str = UserRole.CLIENT.value,
    sheet_name: Optional[str] = None,
    timezone: Optional[str] = None,
    is_active: bool = True,
    reminder_enabled: bool = True,
) -> tuple[User, bool]:
    """Asynchronously register or reactivate a client and initialize their tenant DB."""
    return await asyncio.to_thread(
        upsert_client_sync,
        telegram_user_id,
        name,
        spreadsheet_id,
        role,
        sheet_name,
        timezone,
        is_active,
        reminder_enabled,
    )


def update_client_sheet_sync(
    telegram_user_id: int,
    spreadsheet_id: Optional[str],
    sheet_name: Optional[str] = None,
) -> Optional[User]:
    """Update a client's spreadsheet_id (and optional sheet_name) in master.db."""
    uid = int(telegram_user_id)
    clean_sheet_id = (
        None if not spreadsheet_id or spreadsheet_id.strip() in ("", "-") else spreadsheet_id.strip()
    )

    with get_master_session() as session:
        user = session.get(User, uid)
        if user is None:
            return None
        user.spreadsheet_id = clean_sheet_id
        if sheet_name is not None and sheet_name.strip():
            user.sheet_name = sheet_name.strip()
        session.add(user)
        session.commit()
        session.refresh(user)
        return User.model_validate(user.model_dump())


async def update_client_sheet(
    telegram_user_id: int,
    spreadsheet_id: Optional[str],
    sheet_name: Optional[str] = None,
) -> Optional[User]:
    """Asynchronously update a client's Google Sheets configuration."""
    return await asyncio.to_thread(
        update_client_sheet_sync,
        telegram_user_id,
        spreadsheet_id,
        sheet_name,
    )


def toggle_client_active_sync(telegram_user_id: int) -> Optional[User]:
    """Toggle a client's is_active flag (True <-> False) without deleting their tenant DB."""
    uid = int(telegram_user_id)
    with get_master_session() as session:
        user = session.get(User, uid)
        if user is None:
            return None
        user.is_active = not user.is_active
        session.add(user)
        session.commit()
        session.refresh(user)
        return User.model_validate(user.model_dump())


async def toggle_client_active(telegram_user_id: int) -> Optional[User]:
    """Asynchronously toggle a client's is_active flag."""
    return await asyncio.to_thread(toggle_client_active_sync, telegram_user_id)


# =============================================================================
# Tenant DB (`transactions`, `budgets`) Repository Helpers
# =============================================================================


def _create_transactions_sync(
    telegram_user_id: int,
    transactions: list[Transaction],
) -> list[Transaction]:
    """Atomically insert one or more transactions into the user's isolated tenant DB."""
    if not transactions:
        return []
    uid = int(telegram_user_id)
    with get_tenant_session(uid) as session:
        for tx in transactions:
            tx.telegram_user_id = uid
        session.add_all(transactions)
        session.commit()
        for tx in transactions:
            session.refresh(tx)
        return [Transaction.model_validate(tx.model_dump()) for tx in transactions]


async def create_transactions(
    telegram_user_id: int,
    transactions: list[Transaction],
) -> list[Transaction]:
    """Asynchronously persist a batch of transactions into the user's tenant DB."""
    return await asyncio.to_thread(_create_transactions_sync, telegram_user_id, transactions)


def _get_transactions_by_month_sync(
    telegram_user_id: int,
    year: int,
    month: int,
) -> list[Transaction]:
    """Fetch all transactions for a user within a given year and month."""
    start_date = date(year, month, 1)
    last_day = calendar.monthrange(year, month)[1]
    end_date = date(year, month, last_day)

    with get_tenant_session(telegram_user_id) as session:
        statement = (
            select(Transaction)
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
    """Asynchronously fetch monthly transactions from the user's tenant DB."""
    return await asyncio.to_thread(
        _get_transactions_by_month_sync,
        telegram_user_id,
        year,
        month,
    )


def _get_unsynced_transactions_sync(telegram_user_id: int) -> list[Transaction]:
    """Fetch transactions with is_synced=False from the user's tenant DB."""
    with get_tenant_session(telegram_user_id) as session:
        statement = (
            select(Transaction)
            .where(Transaction.is_synced == False)  # noqa: E712
            .order_by(Transaction.created_at.asc(), Transaction.id.asc())
        )
        rows = session.exec(statement).all()
        return [Transaction.model_validate(tx.model_dump()) for tx in rows]


async def get_unsynced_transactions(telegram_user_id: int) -> list[Transaction]:
    """Asynchronously fetch unsynced transactions for a user."""
    return await asyncio.to_thread(_get_unsynced_transactions_sync, telegram_user_id)


def _get_unsynced_by_ids_sync(
    telegram_user_id: int,
    transaction_ids: Iterable[int],
) -> list[Transaction]:
    """Fetch only transactions from the given IDs that are still unsynced in the tenant DB."""
    ids = list(transaction_ids)
    if not ids:
        return []
    with get_tenant_session(telegram_user_id) as session:
        statement = (
            select(Transaction)
            .where(Transaction.id.in_(ids))
            .where(Transaction.is_synced == False)  # noqa: E712
            .order_by(Transaction.created_at.asc(), Transaction.id.asc())
        )
        rows = session.exec(statement).all()
        return [Transaction.model_validate(tx.model_dump()) for tx in rows]


async def get_unsynced_by_ids(
    telegram_user_id: int,
    transaction_ids: Iterable[int],
) -> list[Transaction]:
    """Asynchronously re-check which transaction IDs still need syncing."""
    return await asyncio.to_thread(_get_unsynced_by_ids_sync, telegram_user_id, transaction_ids)


def _mark_transactions_synced_sync(
    telegram_user_id: int,
    row_mapping: dict[int, Optional[int]],
) -> int:
    """Update is_synced=True and optional sheet_row_id for synced transaction IDs."""
    if not row_mapping:
        return 0
    updated_count = 0
    with get_tenant_session(telegram_user_id) as session:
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


async def mark_transactions_synced(
    telegram_user_id: int,
    row_mapping: dict[int, Optional[int]],
) -> int:
    """Asynchronously mark transactions as synced in the user's tenant database."""
    return await asyncio.to_thread(_mark_transactions_synced_sync, telegram_user_id, row_mapping)


def _delete_transactions_sync(
    transaction_ids: Iterable[int],
    telegram_user_id: int,
) -> list[Transaction]:
    """Delete transactions from the user's isolated tenant DB."""
    ids = list(transaction_ids)
    if not ids:
        return []
    deleted: list[Transaction] = []
    with get_tenant_session(telegram_user_id) as session:
        statement = (
            select(Transaction)
            .where(Transaction.id.in_(ids))
            .where(Transaction.telegram_user_id == int(telegram_user_id))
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
    """Asynchronously delete one or more transactions from the user's tenant DB."""
    return await asyncio.to_thread(_delete_transactions_sync, transaction_ids, telegram_user_id)


def _replace_user_transactions_sync(
    telegram_user_id: int,
    new_transactions: list[Transaction],
) -> int:
    """Atomically replace all transactions in the user's tenant DB from Google Sheets."""
    uid = int(telegram_user_id)
    with get_tenant_session(uid) as session:
        existing = session.exec(select(Transaction)).all()
        for tx in existing:
            session.delete(tx)
        session.flush()
        for tx in new_transactions:
            tx.telegram_user_id = uid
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
    """Fetch the N most recent transactions from the user's tenant DB."""
    with get_tenant_session(telegram_user_id) as session:
        statement = (
            select(Transaction)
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
    """Fetch transactions between start_date and end_date (inclusive) from the tenant DB."""
    with get_tenant_session(telegram_user_id) as session:
        statement = (
            select(Transaction)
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


# --- Budget CRUD helpers (tenant-scoped) ---


def _upsert_budget_sync(
    telegram_user_id: int,
    category: str,
    monthly_limit: float,
) -> Budget:
    """Create or update a monthly budget for a user and category in their tenant DB."""
    uid = int(telegram_user_id)
    with get_tenant_session(uid) as session:
        statement = select(Budget).where(Budget.category == category)
        existing = session.exec(statement).first()
        if existing is not None:
            existing.monthly_limit = monthly_limit
            existing.updated_at = utc_now()
            session.add(existing)
            session.commit()
            session.refresh(existing)
            return Budget.model_validate(existing.model_dump())

        budget = Budget(
            telegram_user_id=uid,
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
    """Asynchronously create or update a monthly budget in the user's tenant DB."""
    return await asyncio.to_thread(_upsert_budget_sync, telegram_user_id, category, monthly_limit)


def _get_budgets_sync(telegram_user_id: int) -> list[Budget]:
    """Fetch all configured budgets from the user's tenant DB."""
    with get_tenant_session(telegram_user_id) as session:
        statement = select(Budget).order_by(Budget.category.asc())
        rows = session.exec(statement).all()
        return [Budget.model_validate(b.model_dump()) for b in rows]


async def get_budgets(telegram_user_id: int) -> list[Budget]:
    """Asynchronously fetch all configured budgets for a user."""
    return await asyncio.to_thread(_get_budgets_sync, telegram_user_id)


def _delete_budget_sync(telegram_user_id: int, category: str) -> bool:
    """Delete a budget entry from the user's tenant DB. Returns True if deleted."""
    with get_tenant_session(telegram_user_id) as session:
        statement = select(Budget).where(Budget.category == category)
        existing = session.exec(statement).first()
        if existing is None:
            return False
        session.delete(existing)
        session.commit()
        return True


async def delete_budget(telegram_user_id: int, category: str) -> bool:
    """Asynchronously delete a budget entry from the user's tenant DB."""
    return await asyncio.to_thread(_delete_budget_sync, telegram_user_id, category)


# =============================================================================
# Safe SQLite Snapshot Backup (WAL-safe via sqlite3.Connection.backup)
# =============================================================================


def backup_sqlite_file(db_path: Path | str) -> bytes:
    """Create a consistent, WAL-safe snapshot of a SQLite file as raw bytes."""
    source_path = Path(db_path)
    if not source_path.exists():
        raise FileNotFoundError(f"File database tidak ditemukan: {source_path}")

    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as tmp:
        tmp_path = Path(tmp.name)

    try:
        src_conn = sqlite3.connect(str(source_path), timeout=5.0)
        dst_conn = sqlite3.connect(str(tmp_path), timeout=5.0)
        try:
            src_conn.backup(dst_conn)
        finally:
            dst_conn.close()
            src_conn.close()
        return tmp_path.read_bytes()
    finally:
        tmp_path.unlink(missing_ok=True)


async def backup_sqlite_file_async(db_path: Path | str) -> bytes:
    """Asynchronously create a consistent SQLite backup snapshot in bytes."""
    return await asyncio.to_thread(backup_sqlite_file, db_path)


def _backup_tenant_db_bytes_sync(telegram_user_id: int) -> bytes:
    """Ensure tenant DB exists, then create a WAL-safe backup snapshot."""
    get_tenant_engine(telegram_user_id)
    return backup_sqlite_file(get_tenant_db_path(telegram_user_id))


async def backup_tenant_db_bytes(telegram_user_id: int) -> bytes:
    """Asynchronously back up a single user's tenant SQLite database."""
    return await asyncio.to_thread(_backup_tenant_db_bytes_sync, telegram_user_id)


def _backup_master_db_bytes_sync() -> bytes:
    """Ensure master DB exists, then create a WAL-safe backup snapshot."""
    init_master_db()
    return backup_sqlite_file(get_master_db_path())


async def backup_master_db_bytes() -> bytes:
    """Asynchronously back up data/master.db."""
    return await asyncio.to_thread(_backup_master_db_bytes_sync)
