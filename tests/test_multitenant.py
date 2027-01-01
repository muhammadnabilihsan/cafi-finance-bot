"""Comprehensive unit tests for CAFI Multi-Tenant Database-per-Tenant architecture."""

import asyncio
import hashlib
import sqlite3
import tempfile
from datetime import date, datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from aiogram.filters import CommandObject

import app.database as db
import app.services.scheduler as scheduler_module
import app.services.sheets as sheets_module
from app.bot import handlers
from app.config import Settings, get_settings
from app.models import Transaction, User
from scripts.migrate_to_multitenant import main as migrate_cli_main
from scripts.migrate_to_multitenant import migrate_to_multitenant


@pytest.fixture()
def multitenant_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Isolate DATA_DIR in tmp_path and clean up engines & settings cache after test."""
    data_dir = tmp_path / "data"
    monkeypatch.setenv("DATA_DIR", str(data_dir))
    monkeypatch.setenv("ADMIN_TELEGRAM_IDS", "1001")
    monkeypatch.setenv("ALLOWED_TELEGRAM_IDS", "1001,2002")
    monkeypatch.setenv("GOOGLE_SPREADSHEET_ID", "ADMIN_SHEET_123456789")
    monkeypatch.setenv("GOOGLE_SHEET_NAME", "Transaksi")
    monkeypatch.setenv("TIMEZONE", "Asia/Makassar")
    get_settings.cache_clear()
    db.dispose_all_engines()
    db.init_master_db()
    yield data_dir
    db.dispose_all_engines()
    get_settings.cache_clear()


class DummyMessage:
    """Lightweight aiogram Message stub capturing text & document replies."""

    def __init__(self, user_id: int, text: str = ""):
        self.from_user = SimpleNamespace(id=user_id)
        self.text = text
        self.answers: list[str] = []
        self.documents: list[tuple[Any, str]] = []

    async def answer(self, text: str, **kwargs):
        self.answers.append(text)
        return self

    async def answer_document(self, document: Any, caption: str = "", **kwargs):
        self.documents.append((document, caption))
        return self

    async def edit_text(self, text: str, **kwargs):
        self.answers.append(text)
        return self


def _make_command(name: str, args: str | None = None) -> CommandObject:
    return CommandObject(prefix="/", command=name, args=args)


def _list_sqlite_tables(db_path: Path) -> set[str]:
    conn = sqlite3.connect(str(db_path))
    try:
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
        return {row[0] for row in rows}
    finally:
        conn.close()


# =============================================================================
# 1. Physical Tenant Isolation, Schema Partitioning, LRU Eviction, & Backup
# =============================================================================


def test_physical_tenant_isolation_and_schema_partitioning(multitenant_env: Path):
    """Verify Client A and Client B have isolated physical SQLite DBs & strict schemas."""

    async def scenario():
        # Register Client A (with Sheet) and Client B (without Sheet)
        client_a, created_a = await db.upsert_client(111001, "Klien A", "SHEET_A_999999")
        client_b, created_b = await db.upsert_client(222002, "Klien B", None)
        assert created_a is True
        assert created_b is True
        assert client_a.spreadsheet_id == "SHEET_A_999999"
        assert client_b.spreadsheet_id is None

        master_path = multitenant_env / "master.db"
        path_a = multitenant_env / "tenants" / "user_111001.db"
        path_b = multitenant_env / "tenants" / "user_222002.db"
        assert master_path.exists()
        assert path_a.exists()
        assert path_b.exists()

        # Verify strict table partitioning (master has ONLY users; tenants ONLY transactions & budgets)
        assert _list_sqlite_tables(master_path) == {"users"}
        assert _list_sqlite_tables(path_a) == {"transactions", "budgets"}
        assert _list_sqlite_tables(path_b) == {"transactions", "budgets"}

        # Insert distinct transactions & budgets for Client A and Client B
        await db.create_transactions(
            111001,
            [
                Transaction(
                    telegram_user_id=111001,
                    date=date(2026, 11, 10),
                    type="Pengeluaran",
                    category="Makan",
                    amount=50_000,
                    notes="Rahasia Klien A",
                )
            ],
        )
        await db.upsert_budget(111001, "Makan", 1_000_000)

        await db.create_transactions(
            222002,
            [
                Transaction(
                    telegram_user_id=222002,
                    date=date(2026, 11, 10),
                    type="Pemasukan",
                    category="Gaji",
                    amount=8_000_000,
                    notes="Rahasia Klien B",
                )
            ],
        )
        await db.upsert_budget(222002, "Transport", 300_000)

        # Client A sees ONLY Client A's data
        txs_a = await db.get_transactions_by_month(111001, 2026, 11)
        budgets_a = await db.get_budgets(111001)
        assert len(txs_a) == 1
        assert txs_a[0].notes == "Rahasia Klien A"
        assert len(budgets_a) == 1
        assert budgets_a[0].category == "Makan"

        # Client B sees ONLY Client B's data
        txs_b = await db.get_transactions_by_month(222002, 2026, 11)
        budgets_b = await db.get_budgets(222002)
        assert len(txs_b) == 1
        assert txs_b[0].notes == "Rahasia Klien B"
        assert len(budgets_b) == 1
        assert budgets_b[0].category == "Transport"

        # Client B (no spreadsheet_id) syncing returns 0 safely and keeps is_synced=False
        synced_b = await sheets_module.sync_transactions_to_sheets(
            telegram_user_id=222002,
            transactions=txs_b,
            spreadsheet_id=client_b.spreadsheet_id,
            sheet_name=client_b.sheet_name,
        )
        assert synced_b == 0
        still_unsynced_b = await db.get_unsynced_transactions(222002)
        assert len(still_unsynced_b) == 1
        assert still_unsynced_b[0].is_synced is False

        # Tenant /backup for Client A only contains Client A's transaction
        msg_a = DummyMessage(111001)
        await handlers.cmd_backup(msg_a, current_user=client_a)  # type: ignore[arg-type]
        assert len(msg_a.documents) == 1
        backup_doc, _ = msg_a.documents[0]
        with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as tmp:
            tmp.write(backup_doc.data)
            tmp_path = Path(tmp.name)
        try:
            conn = sqlite3.connect(str(tmp_path))
            notes = [r[0] for r in conn.execute("SELECT notes FROM transactions").fetchall()]
            tables = {
                r[0]
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                ).fetchall()
            }
            conn.close()
            assert notes == ["Rahasia Klien A"]
            assert "users" not in tables
        finally:
            tmp_path.unlink(missing_ok=True)

    asyncio.run(scenario())


def test_tenant_engine_lru_eviction(multitenant_env: Path, monkeypatch: pytest.MonkeyPatch):
    """Verify _tenant_engines stays bounded by MAX_TENANT_ENGINES and disposes evicted engines."""
    monkeypatch.setattr(db, "MAX_TENANT_ENGINES", 3)
    disposed_urls: list[str] = []

    e1 = db.get_tenant_engine(1)
    orig_dispose = e1.dispose

    def tracked_dispose():
        disposed_urls.append(str(e1.url))
        orig_dispose()

    monkeypatch.setattr(e1, "dispose", tracked_dispose)

    db.get_tenant_engine(2)
    db.get_tenant_engine(3)
    # Touch user 2 so user 1 remains LRU
    db.get_tenant_engine(2)
    # Adding user 4 must evict user 1 and call dispose()
    db.get_tenant_engine(4)

    assert len(db._tenant_engines) == 3
    assert 1 not in db._tenant_engines
    assert list(db._tenant_engines.keys()) == [3, 2, 4]
    assert len(disposed_urls) == 1


# =============================================================================
# 2. Admin vs Client Access Control, Auto-Seed, Admin Commands, & Scheduler
# =============================================================================


def test_auto_seed_admin_and_fallback_from_allowed_ids(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Verify ADMIN_TELEGRAM_IDS fallback to first ALLOWED_TELEGRAM_IDS & startup auto-seed."""
    # Case A: ADMIN_TELEGRAM_IDS empty -> fallback to first ALLOWED_TELEGRAM_IDS
    cfg_fallback = Settings(
        _env_file=None,
        admin_telegram_ids="",
        allowed_telegram_ids="777111, 888222",
        google_spreadsheet_id="LEGACY_SHEET_ID",
        data_dir=str(tmp_path / "fallback_data"),
    )
    assert cfg_fallback.admin_user_ids == [777111]

    # Case B: ADMIN_TELEGRAM_IDS configured -> takes priority
    cfg_explicit = Settings(
        _env_file=None,
        admin_telegram_ids="555001, 555002",
        allowed_telegram_ids="777111",
        google_spreadsheet_id="ADMIN_SHEET_ID",
        data_dir=str(tmp_path / "explicit_data"),
    )
    assert cfg_explicit.admin_user_ids == [555001, 555002]

    # Verify seed_admin_users populates master.db once and does not duplicate on re-run
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "seed_data"))
    monkeypatch.setenv("ADMIN_TELEGRAM_IDS", "")
    monkeypatch.setenv("ALLOWED_TELEGRAM_IDS", "777111,888222")
    monkeypatch.setenv("GOOGLE_SPREADSHEET_ID", "SEED_SHEET_XYZ")
    get_settings.cache_clear()
    db.dispose_all_engines()

    try:
        seeded_first = db.seed_admin_users_sync()
        assert len(seeded_first) == 1
        assert seeded_first[0].telegram_user_id == 777111
        assert seeded_first[0].role == "admin"
        assert seeded_first[0].spreadsheet_id == "SEED_SHEET_XYZ"

        # Running seed again when table is non-empty is a no-op
        seeded_second = db.seed_admin_users_sync()
        assert seeded_second == []
    finally:
        db.dispose_all_engines()
        get_settings.cache_clear()


def test_admin_commands_and_client_rejection(multitenant_env: Path):
    """Verify all admin commands work for role='admin' and are rejected for role='client'."""

    async def scenario():
        # Seed Admin (1001) and add a regular Client (2002)
        seeded = await db.seed_admin_users()
        assert len(seeded) == 1
        admin_user = seeded[0]

        client_user, _ = await db.upsert_client(2002, "Budi Client", None, role="client")
        assert client_user.role == "client"

        # --- Client MUST be rejected on every admin command ---
        for cmd_fn, cmd_obj in (
            (handlers.cmd_addclient, _make_command("addclient", "3003 - Siti")),
            (handlers.cmd_setclient, _make_command("setclient", "2002 SHEET_X")),
            (handlers.cmd_toggleclient, _make_command("toggleclient", "2002")),
        ):
            msg = DummyMessage(2002)
            await cmd_fn(msg, cmd_obj, current_user=client_user)  # type: ignore[arg-type]
            assert any("Akses Ditolak" in ans for ans in msg.answers)

        for simple_fn in (handlers.cmd_listclients, handlers.cmd_backup_master):
            msg = DummyMessage(2002)
            await simple_fn(msg, current_user=client_user)  # type: ignore[arg-type]
            assert any("Akses Ditolak" in ans for ans in msg.answers)
            assert msg.documents == []

        # Ensure client 3003 was NOT created by rejected client call
        assert await db.get_user(3003) is None

        # --- Admin CAN execute all 5 admin commands ---
        # 1. /addclient with '-' (no sheet yet)
        msg_add = DummyMessage(1001)
        await handlers.cmd_addclient(
            msg_add,
            _make_command("addclient", "3003 - Siti Aminah"),
            current_user=admin_user,
        )  # type: ignore[arg-type]
        assert any("Klien Baru Didaftarkan" in a for a in msg_add.answers)
        siti = await db.get_user(3003)
        assert siti is not None
        assert siti.name == "Siti Aminah"
        assert siti.spreadsheet_id is None
        assert (multitenant_env / "tenants" / "user_3003.db").exists()

        # 2. /setclient updates spreadsheet_id and optional sheet_name
        msg_set = DummyMessage(1001)
        await handlers.cmd_setclient(
            msg_set,
            _make_command("setclient", "3003 1AbCdEfGhIjKlMnOpQr Keuangan 2026"),
            current_user=admin_user,
        )  # type: ignore[arg-type]
        siti_updated = await db.get_user(3003)
        assert siti_updated is not None
        assert siti_updated.spreadsheet_id == "1AbCdEfGhIjKlMnOpQr"
        assert siti_updated.sheet_name == "Keuangan 2026"

        # 3. /toggleclient rejects self-deactivation by admin, and flips client without deleting DB
        msg_self_toggle = DummyMessage(1001)
        await handlers.cmd_toggleclient(
            msg_self_toggle,
            _make_command("toggleclient", "1001"),
            current_user=admin_user,
        )  # type: ignore[arg-type]
        assert any("tidak dapat menonaktifkan" in a for a in msg_self_toggle.answers)
        admin_still_on = await db.get_user(1001)
        assert admin_still_on is not None and admin_still_on.is_active is True

        msg_toggle = DummyMessage(1001)
        await handlers.cmd_toggleclient(
            msg_toggle,
            _make_command("toggleclient", "3003"),
            current_user=admin_user,
        )  # type: ignore[arg-type]
        siti_off = await db.get_user(3003)
        assert siti_off is not None and siti_off.is_active is False
        assert (multitenant_env / "tenants" / "user_3003.db").exists()

        # Inactive user trying to use a normal command gets polite rejection with their ID
        msg_blocked = DummyMessage(3003)
        await handlers.cmd_rekap(msg_blocked, _make_command("rekap", None))  # type: ignore[arg-type]
        assert any("3003" in a and "Nonaktif" in a for a in msg_blocked.answers)

        # Toggle back ON
        await handlers.cmd_toggleclient(
            DummyMessage(1001),
            _make_command("toggleclient", "3003"),
            current_user=admin_user,
        )  # type: ignore[arg-type]
        siti_on = await db.get_user(3003)
        assert siti_on is not None and siti_on.is_active is True

        # 4. /listclients shows Name, ID, Role, Active status, and first 6 chars of Spreadsheet ID
        msg_list = DummyMessage(1001)
        await handlers.cmd_listclients(msg_list, current_user=admin_user)  # type: ignore[arg-type]
        list_text = "\n".join(msg_list.answers)
        assert "Siti Aminah" in list_text
        assert "3003" in list_text
        assert "1AbCdE..." in list_text
        assert "admin" in list_text
        assert "client" in list_text

        # 5. /backup_master sends valid SQLite snapshot containing users table
        msg_bm = DummyMessage(1001)
        await handlers.cmd_backup_master(msg_bm, current_user=admin_user)  # type: ignore[arg-type]
        assert len(msg_bm.documents) == 1
        master_doc, _ = msg_bm.documents[0]
        assert master_doc.data.startswith(b"SQLite format 3\x00")
        with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as tmp:
            tmp.write(master_doc.data)
            tmp_path = Path(tmp.name)
        try:
            conn = sqlite3.connect(str(tmp_path))
            user_count = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
            conn.close()
            assert user_count == 3
        finally:
            tmp_path.unlink(missing_ok=True)

    asyncio.run(scenario())


def test_multitenant_scheduler_respects_timezone_and_flags(
    multitenant_env: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """Verify scheduler checks per-user timezone, is_active, and reminder_enabled."""
    monkeypatch.setenv("DAILY_REMINDER_TIME", "21:00")
    monkeypatch.setenv("WEEKLY_SUMMARY_DAY", "sun")
    monkeypatch.setenv("WEEKLY_SUMMARY_TIME", "20:00")
    get_settings.cache_clear()

    # Client 1: Asia/Makassar (WITA), active + reminder ON
    db.upsert_client_sync(101, "WITA User", None, timezone="Asia/Makassar", is_active=True, reminder_enabled=True)
    # Client 2: Asia/Jakarta (WIB), active + reminder ON
    db.upsert_client_sync(102, "WIB User", None, timezone="Asia/Jakarta", is_active=True, reminder_enabled=True)
    # Client 3: active=False -> must never receive
    db.upsert_client_sync(103, "Inactive User", None, timezone="Asia/Makassar", is_active=False, reminder_enabled=True)
    # Client 4: reminder_enabled=False -> must never receive
    db.upsert_client_sync(104, "Muted User", None, timezone="Asia/Makassar", is_active=True, reminder_enabled=False)

    sent: list[tuple[int, str]] = []

    class FakeBot:
        async def send_message(self, chat_id: int, text: str, **kwargs):
            sent.append((chat_id, text))

    # Simulate exact instant: 2026-11-29 13:00 UTC -> 21:00 in Asia/Makassar, 20:00 (Sunday) in Asia/Jakarta!
    fixed_utc = datetime(2026, 11, 29, 13, 0, tzinfo=timezone.utc)

    def fake_clock(tz_name: str | None) -> datetime:
        from zoneinfo import ZoneInfo

        return fixed_utc.astimezone(ZoneInfo(tz_name or "Asia/Makassar"))

    async def scenario():
        last_daily: dict[int, date] = {}
        last_weekly: dict[int, date] = {}
        daily_sent, weekly_sent = await scheduler_module.run_scheduler_tick(
            FakeBot(),  # type: ignore[arg-type]
            last_daily,
            last_weekly,
            now_provider=fake_clock,
        )
        # WITA user (101) gets daily at 21:00; WIB user (102) gets Sunday weekly at 20:00!
        assert daily_sent == 1
        assert weekly_sent == 1
        recipients = {uid for uid, _ in sent}
        assert recipients == {101, 102}

        # Running same tick again must NOT duplicate sends
        daily_sent_2, weekly_sent_2 = await scheduler_module.run_scheduler_tick(
            FakeBot(),  # type: ignore[arg-type]
            last_daily,
            last_weekly,
            now_provider=fake_clock,
        )
        assert daily_sent_2 == 0
        assert weekly_sent_2 == 0

    asyncio.run(scenario())


# =============================================================================
# 3. Non-Destructive & Idempotent Migration Script Simulation
# =============================================================================


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _create_dummy_legacy_db(db_path: Path, budgets_have_user_id: bool = True) -> None:
    """Create a realistic legacy single-DB cafi_finance.db for migration testing."""
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            """
            CREATE TABLE transactions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                telegram_user_id INTEGER NOT NULL,
                date DATE NOT NULL,
                type VARCHAR(32) NOT NULL,
                category VARCHAR(64) NOT NULL,
                amount FLOAT NOT NULL,
                notes VARCHAR(500) NOT NULL,
                is_synced BOOLEAN NOT NULL,
                sheet_row_id INTEGER,
                created_at DATETIME NOT NULL
            )
            """
        )
        if budgets_have_user_id:
            conn.execute(
                """
                CREATE TABLE budgets (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    telegram_user_id INTEGER NOT NULL,
                    category VARCHAR(64) NOT NULL,
                    monthly_limit FLOAT NOT NULL,
                    updated_at DATETIME NOT NULL
                )
                """
            )
        else:
            conn.execute(
                """
                CREATE TABLE budgets (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    category VARCHAR(64) NOT NULL,
                    monthly_limit FLOAT NOT NULL,
                    updated_at DATETIME NOT NULL
                )
                """
            )

        # Transactions for Admin (1001), Allowed Client (2002), and Extra Client (3003)
        conn.executemany(
            """
            INSERT INTO transactions
                (telegram_user_id, date, type, category, amount, notes, is_synced, sheet_row_id, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (1001, "2026-10-01", "Pemasukan", "Gaji", 7500000.0, "Gaji Oktober", 1, 2, "2026-10-01 08:15:00"),
                (1001, "2026-10-02", "Pengeluaran", "Makan", 45000.0, "Soto ayam", 0, None, "2026-10-02 12:30:00"),
                (2002, "2026-10-03", "Pengeluaran", "Transport", 20000.0, "Gojek", 1, 5, "2026-10-03 09:00:00"),
                (3003, "2026-10-04", "Tabungan", "Lainnya", 500000.0, "Dana darurat", 0, None, "2026-10-04 19:45:00"),
            ],
        )

        if budgets_have_user_id:
            conn.executemany(
                """
                INSERT INTO budgets (telegram_user_id, category, monthly_limit, updated_at)
                VALUES (?, ?, ?, ?)
                """,
                [
                    (1001, "Makan", 1500000.0, "2026-10-01 08:00:00"),
                    (2002, "Transport", 400000.0, "2026-10-03 08:00:00"),
                ],
            )
        else:
            conn.executemany(
                """
                INSERT INTO budgets (category, monthly_limit, updated_at)
                VALUES (?, ?, ?)
                """,
                [
                    ("Makan", 1200000.0, "2026-10-01 08:00:00"),
                    ("Total", 3500000.0, "2026-10-01 08:05:00"),
                ],
            )

        conn.commit()
    finally:
        conn.close()


def test_migration_non_destructive_complete_and_idempotent(tmp_path: Path):
    """Verify migrate_to_multitenant preserves all data, never alters source DB, and is idempotent."""
    legacy_db = tmp_path / "cafi_finance.db"
    target_data = tmp_path / "data_migrated"
    _create_dummy_legacy_db(legacy_db, budgets_have_user_id=True)

    hash_before = _sha256_file(legacy_db)
    size_before = legacy_db.stat().st_size

    cfg = Settings(
        _env_file=None,
        admin_telegram_ids="1001",
        allowed_telegram_ids="1001,2002",
        google_spreadsheet_id="DEFAULT_SHEET_ABC123",
        google_sheet_name="Transaksi",
        timezone="Asia/Makassar",
        data_dir=str(target_data),
    )

    # First run
    summary_1 = migrate_to_multitenant(
        source_db=legacy_db,
        data_dir=target_data,
        force=False,
        settings=cfg,
    )

    # 1. Source file MUST be byte-for-byte identical (non-destructive)
    assert _sha256_file(legacy_db) == hash_before
    assert legacy_db.stat().st_size == size_before

    # 2. Check master.db users & spreadsheet mapping rules
    assert len(summary_1.users_created) == 3
    master_conn = sqlite3.connect(str(target_data / "master.db"))
    master_conn.row_factory = sqlite3.Row
    try:
        users = {r["telegram_user_id"]: dict(r) for r in master_conn.execute("SELECT * FROM users").fetchall()}
    finally:
        master_conn.close()

    assert set(users.keys()) == {1001, 2002, 3003}
    assert users[1001]["role"] == "admin"
    assert users[1001]["spreadsheet_id"] == "DEFAULT_SHEET_ABC123"
    assert users[2002]["role"] == "client"
    assert users[2002]["spreadsheet_id"] == "DEFAULT_SHEET_ABC123"  # in ALLOWED_TELEGRAM_IDS
    assert users[3003]["role"] == "client"
    assert users[3003]["spreadsheet_id"] is None  # NOT in ALLOWED_TELEGRAM_IDS

    # 3. Verify original values preserved in each tenant DB
    conn_1001 = sqlite3.connect(str(target_data / "tenants" / "user_1001.db"))
    conn_1001.row_factory = sqlite3.Row
    try:
        txs_1001 = [dict(r) for r in conn_1001.execute("SELECT * FROM transactions ORDER BY id").fetchall()]
        budgets_1001 = [dict(r) for r in conn_1001.execute("SELECT * FROM budgets").fetchall()]
    finally:
        conn_1001.close()

    assert len(txs_1001) == 2
    assert txs_1001[0]["date"] == "2026-10-01"
    assert txs_1001[0]["type"] == "Pemasukan"
    assert txs_1001[0]["category"] == "Gaji"
    assert txs_1001[0]["amount"] == 7500000.0
    assert txs_1001[0]["notes"] == "Gaji Oktober"
    assert bool(txs_1001[0]["is_synced"]) is True
    assert str(txs_1001[0]["created_at"]).startswith("2026-10-01 08:15:00")
    assert txs_1001[1]["notes"] == "Soto ayam"
    assert bool(txs_1001[1]["is_synced"]) is False
    assert len(budgets_1001) == 1
    assert budgets_1001[0]["category"] == "Makan"
    assert budgets_1001[0]["monthly_limit"] == 1500000.0

    # Verify tenant 2002 and 3003 counts
    for uid, expected_tx, expected_b in ((2002, 1, 1), (3003, 1, 0)):
        c = sqlite3.connect(str(target_data / "tenants" / f"user_{uid}.db"))
        try:
            assert c.execute("SELECT COUNT(*) FROM transactions").fetchone()[0] == expected_tx
            assert c.execute("SELECT COUNT(*) FROM budgets").fetchone()[0] == expected_b
        finally:
            c.close()

    # 4. Run migration a SECOND time (without --force) -> must skip all populated tenants (zero duplicates!)
    summary_2 = migrate_to_multitenant(
        source_db=legacy_db,
        data_dir=target_data,
        force=False,
        settings=cfg,
    )
    assert summary_2.users_created == []
    assert all(t.skipped for t in summary_2.tenants)
    assert _sha256_file(legacy_db) == hash_before

    # Counts remain identical (no duplicates)
    c1001 = sqlite3.connect(str(target_data / "tenants" / "user_1001.db"))
    try:
        assert c1001.execute("SELECT COUNT(*) FROM transactions").fetchone()[0] == 2
        assert c1001.execute("SELECT COUNT(*) FROM budgets").fetchone()[0] == 1
    finally:
        c1001.close()

    # 5. Run with --force -> cleanly replaces without duplicates
    summary_force = migrate_to_multitenant(
        source_db=legacy_db,
        data_dir=target_data,
        force=True,
        settings=cfg,
    )
    assert all(not t.skipped for t in summary_force.tenants)
    c1001 = sqlite3.connect(str(target_data / "tenants" / "user_1001.db"))
    try:
        assert c1001.execute("SELECT COUNT(*) FROM transactions").fetchone()[0] == 2
        assert c1001.execute("SELECT COUNT(*) FROM budgets").fetchone()[0] == 1
    finally:
        c1001.close()


def test_migration_budgets_without_telegram_user_id_assigned_to_primary_admin(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """Verify legacy budgets table lacking telegram_user_id is copied to primary Admin tenant DB."""
    legacy_db = tmp_path / "legacy_old_budgets.db"
    target_data = tmp_path / "data_old_budgets"
    _create_dummy_legacy_db(legacy_db, budgets_have_user_id=False)

    monkeypatch.setenv("ADMIN_TELEGRAM_IDS", "1001,9999")
    monkeypatch.setenv("ALLOWED_TELEGRAM_IDS", "1001")
    monkeypatch.setenv("GOOGLE_SPREADSHEET_ID", "PRIMARY_SHEET_001")
    monkeypatch.setenv("DATA_DIR", str(target_data))
    get_settings.cache_clear()

    try:
        exit_code = migrate_cli_main(["--source", str(legacy_db), "--data-dir", str(target_data)])
        assert exit_code == 0

        # Primary Admin (1001) gets both unscoped budgets; secondary admin (9999) gets 0
        c_primary = sqlite3.connect(str(target_data / "tenants" / "user_1001.db"))
        try:
            cats = sorted(r[0] for r in c_primary.execute("SELECT category FROM budgets").fetchall())
            assert cats == ["Makan", "Total"]
        finally:
            c_primary.close()

        c_second = sqlite3.connect(str(target_data / "tenants" / "user_9999.db"))
        try:
            assert c_second.execute("SELECT COUNT(*) FROM budgets").fetchone()[0] == 0
        finally:
            c_second.close()
    finally:
        get_settings.cache_clear()
