"""SQLModel database models and domain enums for CAFI."""

from datetime import date as date_type
from datetime import datetime, timezone
from enum import Enum
from typing import Optional

from sqlalchemy import BigInteger, Column
from sqlmodel import Field, SQLModel


class UserRole(str, Enum):
    """Supported multi-tenant user roles."""

    ADMIN = "admin"
    CLIENT = "client"


class TransactionType(str, Enum):
    """Supported financial transaction types."""

    PEMASUKAN = "Pemasukan"
    PENGELUARAN = "Pengeluaran"
    TABUNGAN = "Tabungan"


class TransactionCategory(str, Enum):
    """Standard transaction categories."""

    MAKAN = "Makan"
    TRANSPORT = "Transport"
    TAGIHAN = "Tagihan"
    BELANJA = "Belanja"
    GAJI = "Gaji"
    LAINNYA = "Lainnya"


def utc_now() -> datetime:
    """Return current timezone-aware UTC datetime."""
    return datetime.now(timezone.utc)


class User(SQLModel, table=True):
    """Master database user record for multi-tenant access control & Google Sheets mapping."""

    __tablename__ = "users"

    telegram_user_id: int = Field(
        sa_column=Column(BigInteger, primary_key=True, autoincrement=False),
    )
    name: str = Field(default="", max_length=255)
    role: str = Field(default=UserRole.CLIENT.value, max_length=32)
    spreadsheet_id: Optional[str] = Field(default=None, max_length=255)
    sheet_name: str = Field(default="Transaksi", max_length=128)
    timezone: str = Field(default="Asia/Makassar", max_length=64)
    is_active: bool = Field(default=True, index=True)
    reminder_enabled: bool = Field(default=True)
    created_at: datetime = Field(default_factory=utc_now)


class Transaction(SQLModel, table=True):
    """Local transaction record with hybrid Google Sheets sync metadata."""

    __tablename__ = "transactions"

    id: Optional[int] = Field(default=None, primary_key=True)
    telegram_user_id: int = Field(index=True)
    date: date_type = Field(default_factory=date_type.today, index=True)
    type: str = Field(default=TransactionType.PENGELUARAN.value, max_length=32, index=True)
    category: str = Field(default=TransactionCategory.LAINNYA.value, max_length=64, index=True)
    amount: float = Field(ge=0)
    notes: str = Field(default="", max_length=500)
    is_synced: bool = Field(default=False, index=True)
    sheet_row_id: Optional[int] = Field(default=None, index=True)
    created_at: datetime = Field(default_factory=utc_now)


class Budget(SQLModel, table=True):
    """Monthly expense budget per category (or 'Total') for a Telegram user."""

    __tablename__ = "budgets"

    id: Optional[int] = Field(default=None, primary_key=True)
    telegram_user_id: int = Field(index=True)
    category: str = Field(max_length=64, index=True)
    monthly_limit: float = Field(gt=0)
    updated_at: datetime = Field(default_factory=utc_now)
