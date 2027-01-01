"""Non-destructive, idempotent migration script from single-DB cafi_finance.db to multi-tenant.

Usage:
    python scripts/migrate_to_multitenant.py
    python scripts/migrate_to_multitenant.py --source cafi_finance.db --data-dir data
    python scripts/migrate_to_multitenant.py --force
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date as date_type
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional
from urllib.parse import quote

# Ensure project root is importable when executed directly as `python scripts/migrate_to_multitenant.py`
PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from sqlalchemy import func  # noqa: E402
from sqlmodel import Session, SQLModel, select  # noqa: E402

from app.config import Settings, get_settings  # noqa: E402
from app.database import MASTER_TABLES, TENANT_TABLES, _create_sqlite_engine  # noqa: E402
from app.models import Budget, Transaction, User, UserRole, utc_now  # noqa: E402


@dataclass
class TenantMigrationResult:
    """Summary of migration work performed for a single tenant DB file."""

    telegram_user_id: int
    db_file: Path
    transactions_copied: int = 0
    budgets_copied: int = 0
    skipped: bool = False
    skip_reason: str = ""


@dataclass
class MigrationSummary:
    """Overall summary returned by migrate_to_multitenant()."""

    source_db: Path
    master_db: Path
    tenants_dir: Path
    users_created: list[User] = field(default_factory=list)
    users_existing: list[User] = field(default_factory=list)
    tenants: list[TenantMigrationResult] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def _resolve_default_source_db(settings: Settings) -> Path:
    """Infer default legacy SQLite path from DATABASE_URL or fallback to cafi_finance.db."""
    url = (settings.database_url or "").strip()
    if url.startswith("sqlite:///"):
        raw_path = url[len("sqlite:///") :]
        candidate = Path(raw_path)
        if candidate.exists():
            return candidate
    return PROJECT_ROOT / "cafi_finance.db"


def _open_source_readonly(source_db: Path) -> sqlite3.Connection:
    """Open legacy SQLite DB strictly read-only via SQLite URI (?mode=ro)."""
    resolved = source_db.resolve()
    if not resolved.exists():
        raise FileNotFoundError(f"File database sumber tidak ditemukan: {resolved}")
    encoded_path = quote(resolved.as_posix(), safe="/:")
    conn = sqlite3.connect(f"file:{encoded_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _get_table_columns(conn: sqlite3.Connection, table_name: str) -> list[str]:
    """Return list of column names for a SQLite table, or [] if the table does not exist."""
    exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (table_name,),
    ).fetchone()
    if not exists:
        return []
    rows = conn.execute(f"PRAGMA table_info({table_name})").fetchall()
    return [str(row["name"]) for row in rows]


def _parse_date(raw: Any) -> date_type:
    """Parse SQLite DATE value into Python date while preserving original date."""
    if isinstance(raw, date_type) and not isinstance(raw, datetime):
        return raw
    if isinstance(raw, datetime):
        return raw.date()
    text = str(raw or "").strip()
    if len(text) >= 10:
        return date_type.fromisoformat(text[:10])
    return date_type.today()


def _parse_datetime(raw: Any) -> datetime:
    """Parse SQLite DATETIME value into timezone-aware UTC datetime preserving original timestamp."""
    if isinstance(raw, datetime):
        return raw if raw.tzinfo is not None else raw.replace(tzinfo=timezone.utc)
    text = str(raw or "").strip()
    if not text:
        return utc_now()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
        return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)
    except ValueError:
        return utc_now()


def migrate_to_multitenant(
    source_db: Path | str,
    data_dir: Path | str,
    force: bool = False,
    settings: Optional[Settings] = None,
) -> MigrationSummary:
    """Migrate legacy single-DB cafi_finance.db into master.db + tenants/user_<id>.db.

    Strict guarantees:
    - Non-destructive: `source_db` is opened strictly read-only (`?mode=ro`) and never modified.
    - Idempotent: tenants whose `transactions` table already contains rows are skipped
      unless `force=True`.
    """
    cfg = settings or get_settings()
    src_path = Path(source_db)
    base_data_dir = Path(data_dir)
    master_db_path = base_data_dir / "master.db"
    tenants_dir = base_data_dir / "tenants"

    summary = MigrationSummary(
        source_db=src_path.resolve(),
        master_db=master_db_path.resolve(),
        tenants_dir=tenants_dir.resolve(),
    )

    # 1. Read legacy database strictly read-only
    src_conn = _open_source_readonly(src_path)
    tx_by_user: dict[int, list[dict[str, Any]]] = defaultdict(list)
    budgets_by_user: dict[int, list[dict[str, Any]]] = defaultdict(list)
    unscoped_budgets: list[dict[str, Any]] = []
    discovered_user_ids: list[int] = []
    seen_discovered: set[int] = set()

    try:
        tx_cols = _get_table_columns(src_conn, "transactions")
        if tx_cols:
            has_sheet_row_id = "sheet_row_id" in tx_cols
            has_created_at = "created_at" in tx_cols
            has_is_synced = "is_synced" in tx_cols
            has_notes = "notes" in tx_cols

            tx_rows = src_conn.execute("SELECT * FROM transactions ORDER BY id ASC").fetchall()
            for row in tx_rows:
                uid = int(row["telegram_user_id"])
                if uid not in seen_discovered:
                    seen_discovered.add(uid)
                    discovered_user_ids.append(uid)
                tx_by_user[uid].append(
                    {
                        "telegram_user_id": uid,
                        "date": _parse_date(row["date"]),
                        "type": str(row["type"]),
                        "category": str(row["category"]),
                        "amount": float(row["amount"]),
                        "notes": str(row["notes"]) if has_notes and row["notes"] is not None else "",
                        "is_synced": bool(row["is_synced"]) if has_is_synced else False,
                        "sheet_row_id": row["sheet_row_id"] if has_sheet_row_id else None,
                        "created_at": (
                            _parse_datetime(row["created_at"]) if has_created_at else utc_now()
                        ),
                    }
                )
        else:
            summary.warnings.append("Tabel 'transactions' tidak ditemukan di file sumber.")

        budget_cols = _get_table_columns(src_conn, "budgets")
        if budget_cols:
            has_budget_uid = "telegram_user_id" in budget_cols
            has_updated_at = "updated_at" in budget_cols
            budget_rows = src_conn.execute("SELECT * FROM budgets ORDER BY id ASC").fetchall()
            for row in budget_rows:
                item = {
                    "category": str(row["category"]),
                    "monthly_limit": float(row["monthly_limit"]),
                    "updated_at": (
                        _parse_datetime(row["updated_at"]) if has_updated_at else utc_now()
                    ),
                }
                if has_budget_uid:
                    uid = int(row["telegram_user_id"])
                    if uid not in seen_discovered:
                        seen_discovered.add(uid)
                        discovered_user_ids.append(uid)
                    item["telegram_user_id"] = uid
                    budgets_by_user[uid].append(item)
                else:
                    unscoped_budgets.append(item)
    finally:
        src_conn.close()

    # 2. Initialize data/master.db and data/tenants/
    base_data_dir.mkdir(parents=True, exist_ok=True)
    tenants_dir.mkdir(parents=True, exist_ok=True)

    master_engine = _create_sqlite_engine(master_db_path)
    try:
        SQLModel.metadata.create_all(master_engine, tables=MASTER_TABLES)

        admin_ids = cfg.admin_user_ids
        allowed_set = cfg.allowed_user_ids
        default_sheet_id = (cfg.google_spreadsheet_id or "").strip() or None
        default_sheet_name = (cfg.google_sheet_name or "Transaksi").strip() or "Transaksi"
        default_tz = (cfg.timezone or "Asia/Makassar").strip() or "Asia/Makassar"

        # Determine primary admin for unscoped legacy budgets (if budgets had no telegram_user_id)
        primary_admin_id: Optional[int] = None
        if admin_ids:
            primary_admin_id = admin_ids[0]
        elif discovered_user_ids:
            primary_admin_id = discovered_user_ids[0]

        if unscoped_budgets:
            if primary_admin_id is not None:
                for b in unscoped_budgets:
                    b_copy = dict(b)
                    b_copy["telegram_user_id"] = primary_admin_id
                    budgets_by_user[primary_admin_id].append(b_copy)
            else:
                summary.warnings.append(
                    "Ditemukan budget tanpa kolom telegram_user_id, namun tidak ada Admin ID "
                    "maupun user transaksi yang tersedia untuk menampungnya."
                )

        # 3. Register admins & discovered users in master.db
        all_target_user_ids: list[int] = []
        seen_targets: set[int] = set()

        with Session(master_engine) as master_session:
            # 3a. Admins from ADMIN_TELEGRAM_IDS (or fallback ALLOWED_TELEGRAM_IDS[0])
            for idx, aid in enumerate(admin_ids):
                if aid not in seen_targets:
                    seen_targets.add(aid)
                    all_target_user_ids.append(aid)

                existing = master_session.get(User, aid)
                if existing is not None:
                    summary.users_existing.append(User.model_validate(existing.model_dump()))
                else:
                    admin_name = "Admin" if len(admin_ids) == 1 else f"Admin {idx + 1}"
                    admin_user = User(
                        telegram_user_id=aid,
                        name=admin_name,
                        role=UserRole.ADMIN.value,
                        spreadsheet_id=default_sheet_id,
                        sheet_name=default_sheet_name,
                        timezone=default_tz,
                        is_active=True,
                        reminder_enabled=True,
                    )
                    master_session.add(admin_user)
                    master_session.commit()
                    master_session.refresh(admin_user)
                    summary.users_created.append(User.model_validate(admin_user.model_dump()))

            # 3b. Additional users found in legacy transactions / budgets
            for uid in discovered_user_ids:
                if uid not in seen_targets:
                    seen_targets.add(uid)
                    all_target_user_ids.append(uid)

                existing = master_session.get(User, uid)
                if existing is not None:
                    if not any(u.telegram_user_id == uid for u in summary.users_existing) and not any(
                        u.telegram_user_id == uid for u in summary.users_created
                    ):
                        summary.users_existing.append(User.model_validate(existing.model_dump()))
                else:
                    client_sheet = default_sheet_id if uid in allowed_set else None
                    client_user = User(
                        telegram_user_id=uid,
                        name=f"Client {uid}",
                        role=UserRole.CLIENT.value,
                        spreadsheet_id=client_sheet,
                        sheet_name=default_sheet_name,
                        timezone=default_tz,
                        is_active=True,
                        reminder_enabled=True,
                    )
                    master_session.add(client_user)
                    master_session.commit()
                    master_session.refresh(client_user)
                    summary.users_created.append(User.model_validate(client_user.model_dump()))
    finally:
        master_engine.dispose()

    # 4 & 5 & 6. Copy transactions and budgets per tenant DB with idempotency check
    for uid in all_target_user_ids:
        tenant_db_path = tenants_dir / f"user_{uid}.db"
        tenant_engine = _create_sqlite_engine(tenant_db_path)
        result = TenantMigrationResult(telegram_user_id=uid, db_file=tenant_db_path)

        try:
            SQLModel.metadata.create_all(tenant_engine, tables=TENANT_TABLES)
            user_txs = tx_by_user.get(uid, [])
            user_budgets = budgets_by_user.get(uid, [])

            with Session(tenant_engine) as tenant_session:
                existing_tx_count = int(
                    tenant_session.exec(select(func.count()).select_from(Transaction)).one()
                )
                existing_budget_count = int(
                    tenant_session.exec(select(func.count()).select_from(Budget)).one()
                )

                if not force and existing_tx_count > 0:
                    result.skipped = True
                    result.skip_reason = (
                        f"Tabel transactions sudah berisi {existing_tx_count} baris (gunakan --force untuk menimpa)."
                    )
                    summary.tenants.append(result)
                    continue

                if force:
                    # Cleanly replace tenant data when --force is specified
                    for old_tx in tenant_session.exec(select(Transaction)).all():
                        tenant_session.delete(old_tx)
                    for old_b in tenant_session.exec(select(Budget)).all():
                        tenant_session.delete(old_b)
                    tenant_session.flush()
                    existing_budget_count = 0

                if user_txs:
                    tx_models = [
                        Transaction(
                            telegram_user_id=uid,
                            date=item["date"],
                            type=item["type"],
                            category=item["category"],
                            amount=item["amount"],
                            notes=item["notes"],
                            is_synced=item["is_synced"],
                            sheet_row_id=item["sheet_row_id"],
                            created_at=item["created_at"],
                        )
                        for item in user_txs
                    ]
                    tenant_session.add_all(tx_models)
                    result.transactions_copied = len(tx_models)

                if user_budgets:
                    if existing_budget_count == 0 or force:
                        budget_models = [
                            Budget(
                                telegram_user_id=uid,
                                category=item["category"],
                                monthly_limit=item["monthly_limit"],
                                updated_at=item["updated_at"],
                            )
                            for item in user_budgets
                        ]
                        tenant_session.add_all(budget_models)
                        result.budgets_copied = len(budget_models)
                    else:
                        result.skipped = True
                        result.skip_reason = (
                            f"Tabel budgets sudah berisi {existing_budget_count} baris."
                        )

                tenant_session.commit()
        finally:
            tenant_engine.dispose()

        summary.tenants.append(result)

    return summary


def print_migration_summary(summary: MigrationSummary) -> None:
    """Print a clear, human-readable migration report to stdout."""
    print("=" * 68)
    print("CAFI MULTI-TENANT MIGRATION SUMMARY (NON-DESTRUCTIVE)")
    print("=" * 68)
    print(f"Sumber (read-only) : {summary.source_db}")
    print(f"Master DB          : {summary.master_db}")
    print(f"Folder Tenant DB   : {summary.tenants_dir}")
    print("-" * 68)

    print(f"User Baru Dibuat di master.db ({len(summary.users_created)}):")
    if not summary.users_created:
        print("  (tidak ada user baru)")
    for u in summary.users_created:
        sheet_info = f"{u.spreadsheet_id[:6]}..." if u.spreadsheet_id else "-"
        print(
            f"  + ID={u.telegram_user_id} | nama='{u.name}' | role={u.role} | "
            f"active={u.is_active} | sheet={sheet_info}"
        )

    if summary.users_existing:
        print(f"\nUser Sudah Ada di master.db ({len(summary.users_existing)}):")
        for u in summary.users_existing:
            print(f"  = ID={u.telegram_user_id} | nama='{u.name}' | role={u.role}")

    print("\nDetail Migrasi per Tenant DB:")
    total_tx = 0
    total_budgets = 0
    if not summary.tenants:
        print("  (tidak ada tenant yang diproses)")
    for t in summary.tenants:
        total_tx += t.transactions_copied
        total_budgets += t.budgets_copied
        if t.skipped:
            print(f"  [SKIP] {t.db_file.name} -> {t.skip_reason}")
        else:
            print(
                f"  [OK]   {t.db_file.name} -> "
                f"transactions={t.transactions_copied}, budgets={t.budgets_copied}"
            )

    if summary.warnings:
        print("\nPeringatan:")
        for w in summary.warnings:
            print(f"  ! {w}")

    print("-" * 68)
    print(
        f"Total disalin: {total_tx} transaksi, {total_budgets} budget "
        f"ke {len(summary.tenants)} file tenant DB."
    )
    print("File sumber cafi_finance.db TIDAK diubah atau dihapus.")
    print("=" * 68)


def main(argv: Optional[list[str]] = None) -> int:
    """CLI entrypoint for scripts/migrate_to_multitenant.py."""
    settings = get_settings()
    default_source = _resolve_default_source_db(settings)

    parser = argparse.ArgumentParser(
        description="Migrasi non-destruktif CAFI dari single-DB (cafi_finance.db) ke multi-tenant."
    )
    parser.add_argument(
        "--source",
        type=Path,
        default=default_source,
        help=f"Path ke file SQLite sumber lama (default: {default_source})",
    )
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=Path(settings.data_dir),
        help=f"Direktori target data multi-tenant (default: {settings.data_dir})",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Timpa data tenant yang sudah terisi (default: skip jika sudah ada data).",
    )
    args = parser.parse_args(argv)

    try:
        summary = migrate_to_multitenant(
            source_db=args.source,
            data_dir=args.data_dir,
            force=args.force,
            settings=settings,
        )
    except FileNotFoundError as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 1

    print_migration_summary(summary)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
