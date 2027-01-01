"""Multi-tenant Telegram command, text, receipt photo, voice note, and admin handlers for CAFI."""

import html
import logging
import re
from collections import defaultdict
from datetime import datetime
from io import BytesIO
from typing import Any, Awaitable, Callable, Optional
from zoneinfo import ZoneInfo

from aiogram import BaseMiddleware, Bot, F, Router
from aiogram.filters import Command, CommandObject
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    TelegramObject,
)

from app.config import get_settings
from app.database import (
    backup_master_db_bytes,
    backup_tenant_db_bytes,
    create_transactions,
    delete_budget,
    delete_transactions,
    get_budgets,
    get_recent_transactions,
    get_transactions_by_month,
    get_unsynced_transactions,
    get_user,
    list_users,
    toggle_client_active,
    update_client_sheet,
    upsert_budget,
    upsert_client,
)
from app.models import Transaction, TransactionCategory, TransactionType, User, UserRole
from app.services.excel import generate_monthly_excel_async
from app.services.parser import (
    ParsedTransactionItem,
    answer_financial_question,
    is_financial_question,
    parse_receipt_transactions,
    parse_single_amount,
    parse_text_transactions,
    parse_voice_transactions,
    resolve_transaction_date,
)
from app.services.sheets import (
    pull_transactions_from_sheets,
    reset_sheets_cache,
    schedule_background_sheet_delete,
    schedule_background_sync,
    sync_transactions_to_sheets,
)

logger = logging.getLogger(__name__)
router = Router(name="cafi-handlers")

_PERIOD_PATTERN = re.compile(r"^(\d{4})-(0[1-9]|1[0-2])$")


# =============================================================================
# Centralized Multi-Tenant Authentication Middleware & Helpers
# =============================================================================


async def _reply_unauthorized(
    event: TelegramObject,
    user_id: int,
    is_inactive: bool = False,
) -> None:
    """Send polite rejection message displaying sender's Telegram ID for activation."""
    if isinstance(event, CallbackQuery):
        status_label = "nonaktif" if is_inactive else "belum terdaftar"
        await event.answer(
            f"⛔ Akun Anda {status_label} di CAFI. ID Telegram Anda: {user_id}",
            show_alert=True,
        )
        return

    if is_inactive:
        text = (
            "⛔ <b>Akun Nonaktif</b>\n\n"
            "Maaf, akun CAFI Anda saat ini sedang dinonaktifkan.\n"
            "Silakan hubungi Admin dan sertakan ID Telegram Anda di bawah ini untuk aktivasi kembali:\n\n"
            f"🆔 ID Telegram Anda: <code>{user_id}</code>"
        )
    else:
        text = (
            "⛔ <b>Akun Belum Terdaftar</b>\n\n"
            "Maaf, akun Telegram Anda belum terdaftar di layanan CAFI.\n"
            "Silakan kirimkan ID Telegram Anda di bawah ini kepada Admin untuk pendaftaran &amp; aktivasi:\n\n"
            f"🆔 ID Telegram Anda: <code>{user_id}</code>"
        )

    answer_fn = getattr(event, "answer", None)
    if callable(answer_fn):
        await answer_fn(text)


class TenantAuthMiddleware(BaseMiddleware):
    """Centralized access check against master.db (`users` table) by from_user.id."""

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        from_user = getattr(event, "from_user", None)
        user_id = from_user.id if from_user else None
        if user_id is None:
            return None

        user = await get_user(user_id)
        if user is None or not user.is_active:
            logger.warning(
                "Blocked access for telegram_user_id=%s (registered=%s, active=%s)",
                user_id,
                user is not None,
                user.is_active if user else False,
            )
            await _reply_unauthorized(event, user_id, is_inactive=(user is not None))
            return None

        data["current_user"] = user
        return await handler(event, data)


async def _require_active_user(
    event: Message | CallbackQuery,
    current_user: Optional[User] = None,
) -> Optional[User]:
    """Return active User from middleware context or master.db; reject politely if invalid."""
    user = current_user
    if user is None:
        from_user = getattr(event, "from_user", None)
        if from_user is None:
            return None
        user = await get_user(from_user.id)

    if user is None or not user.is_active:
        uid = event.from_user.id if event.from_user else 0
        await _reply_unauthorized(event, uid, is_inactive=(user is not None))
        return None
    return user


async def _require_admin_user(
    message: Message,
    current_user: Optional[User] = None,
) -> Optional[User]:
    """Return active Admin user, or reply with access denied message for non-admins."""
    user = await _require_active_user(message, current_user)
    if user is None:
        return None
    if user.role != UserRole.ADMIN.value:
        await message.answer(
            "⛔ <b>Akses Ditolak</b>\n"
            "Perintah ini hanya dapat digunakan oleh <b>Admin</b>."
        )
        return None
    return user


# =============================================================================
# Formatting & Utility Helpers
# =============================================================================


def _format_rupiah(amount: float) -> str:
    """Format numeric value into Indonesian Rupiah display string."""
    rounded = int(round(amount))
    return f"Rp {rounded:,}".replace(",", ".")


def _now_for_user(user_timezone: Optional[str] = None) -> datetime:
    """Return current datetime in the user's configured timezone."""
    settings = get_settings()
    for tz_candidate in (user_timezone, settings.timezone, "Asia/Makassar"):
        if tz_candidate and tz_candidate.strip():
            try:
                return datetime.now(ZoneInfo(tz_candidate.strip()))
            except Exception:
                continue
    return datetime.now()


def _parse_period_arg(
    raw_arg: str | None,
    user_timezone: Optional[str] = None,
) -> tuple[int, int] | None:
    """Parse optional YYYY-MM argument, defaulting to current month in user's TZ."""
    if not raw_arg or not raw_arg.strip():
        now = _now_for_user(user_timezone)
        return now.year, now.month

    match = _PERIOD_PATTERN.match(raw_arg.strip())
    if not match:
        return None
    return int(match.group(1)), int(match.group(2))


def _build_delete_keyboard(saved_transactions: list[Transaction]) -> InlineKeyboardMarkup:
    """Build inline keyboard with Delete button(s) for saved transactions."""
    rows: list[list[InlineKeyboardButton]] = []
    if len(saved_transactions) == 1:
        tx = saved_transactions[0]
        rows.append(
            [
                InlineKeyboardButton(
                    text="🗑️ Hapus",
                    callback_data=f"del:{tx.id}",
                )
            ]
        )
    else:
        for tx in saved_transactions:
            short_note = (tx.notes or tx.category)[:20]
            rows.append(
                [
                    InlineKeyboardButton(
                        text=f"🗑️ Hapus #{tx.id} ({short_note})",
                        callback_data=f"del:{tx.id}",
                    )
                ]
            )
        all_ids = ",".join(str(tx.id) for tx in saved_transactions if tx.id is not None)
        if all_ids and len(f"delall:{all_ids}") <= 64:
            rows.append(
                [
                    InlineKeyboardButton(
                        text="🗑️ Hapus Semua",
                        callback_data=f"delall:{all_ids}",
                    )
                ]
            )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _format_confirmation_message(
    saved_transactions: list[Transaction],
    used_fallback: bool,
    has_spreadsheet: bool = True,
) -> str:
    """Format confirmation reply for one or more newly recorded transactions."""
    type_emoji = {
        TransactionType.PEMASUKAN.value: "🟢",
        TransactionType.PENGELUARAN.value: "🔴",
        TransactionType.TABUNGAN.value: "🔵",
    }

    lines = [f"✅ <b>{len(saved_transactions)} Transaksi Tercatat</b>\n"]
    total_amount = 0.0
    for idx, tx in enumerate(saved_transactions, start=1):
        emoji = type_emoji.get(tx.type, "⚪")
        note_safe = html.escape(tx.notes or "-")
        total_amount += tx.amount
        lines.append(
            f"{idx}. {emoji} <b>{html.escape(tx.type)}</b> | {html.escape(tx.category)}\n"
            f"   💰 <b>{_format_rupiah(tx.amount)}</b> — {note_safe}\n"
            f"   📅 {tx.date.isoformat()}  |  ID: <code>#{tx.id}</code>"
        )

    if len(saved_transactions) > 1:
        lines.append(f"\n🧮 <b>Total Nominal:</b> {_format_rupiah(total_amount)}")

    if used_fallback:
        lines.append("\n<i>ℹ️ Diproses menggunakan parser lokal (mode offline).</i>")

    if has_spreadsheet:
        lines.append("<i>☁️ Sinkronisasi Google Sheets berjalan di latar belakang...</i>")
    else:
        lines.append("<i>💾 Tersimpan di database lokal (Google Sheets belum ditautkan).</i>")
    return "\n".join(lines)


_BUDGET_CATEGORIES: dict[str, str] = {
    c.value.lower(): c.value for c in TransactionCategory
}
_BUDGET_CATEGORIES["total"] = "Total"


def _progress_bar(ratio: float, width: int = 10) -> str:
    """Render a compact Unicode progress bar for budget usage."""
    filled = min(max(int(round(ratio * width)), 0), width)
    return "█" * filled + "░" * (width - filled)


async def _check_budget_warnings(
    user_id: int,
    saved_transactions: list[Transaction],
) -> list[str]:
    """Check if newly recorded expenses hit >=80% or >=100% of any monthly budget."""
    expense_txs = [
        tx for tx in saved_transactions if tx.type == TransactionType.PENGELUARAN.value
    ]
    if not expense_txs:
        return []

    budgets = await get_budgets(user_id)
    if not budgets:
        return []

    budget_map = {b.category: b.monthly_limit for b in budgets}
    ref_date = expense_txs[0].date
    monthly_txs = await get_transactions_by_month(user_id, ref_date.year, ref_date.month)

    spent_by_cat: dict[str, float] = defaultdict(float)
    total_spent = 0.0
    for tx in monthly_txs:
        if tx.type == TransactionType.PENGELUARAN.value:
            spent_by_cat[tx.category] += tx.amount
            total_spent += tx.amount

    affected_categories = {tx.category for tx in expense_txs}
    warnings: list[str] = []

    for cat in sorted(affected_categories):
        limit = budget_map.get(cat)
        if not limit:
            continue
        spent = spent_by_cat[cat]
        pct = (spent / limit) * 100
        if pct >= 100:
            warnings.append(
                f"🚨 <b>Melebihi Budget {html.escape(cat)}!</b> "
                f"({_format_rupiah(spent)} / {_format_rupiah(limit)} — {pct:.0f}%)"
            )
        elif pct >= 80:
            warnings.append(
                f"⚠️ <b>Budget {html.escape(cat)} hampir habis:</b> "
                f"{_format_rupiah(spent)} / {_format_rupiah(limit)} ({pct:.0f}%)"
            )

    total_limit = budget_map.get("Total")
    if total_limit:
        pct_total = (total_spent / total_limit) * 100
        if pct_total >= 100:
            warnings.append(
                f"🚨 <b>Melebihi Total Budget Bulanan!</b> "
                f"({_format_rupiah(total_spent)} / {_format_rupiah(total_limit)} — {pct_total:.0f}%)"
            )
        elif pct_total >= 80:
            warnings.append(
                f"⚠️ <b>Total Budget Bulanan hampir habis:</b> "
                f"{_format_rupiah(total_spent)} / {_format_rupiah(total_limit)} ({pct_total:.0f}%)"
            )

    return warnings


async def _persist_and_confirm(
    message: Message,
    user: User,
    parsed_items: list[ParsedTransactionItem],
    used_fallback: bool,
) -> None:
    """Save parsed items atomically to tenant SQLite, reply immediately, then sync in background."""
    user_id = user.telegram_user_id
    models_to_save = [
        Transaction(
            telegram_user_id=user_id,
            date=resolve_transaction_date(item.date, tz_name=user.timezone),
            type=item.type,
            category=item.category,
            amount=item.amount,
            notes=item.notes.strip() or item.category,
            is_synced=False,
        )
        for item in parsed_items
    ]

    # 1. Atomic write to the user's isolated tenant SQLite DB
    saved = await create_transactions(user_id, models_to_save)

    # 2. Check monthly budget warnings from the user's tenant DB
    budget_warnings = await _check_budget_warnings(user_id, saved)

    # 3. Fast confirmation reply with inline Delete button
    has_sheet = bool(user.spreadsheet_id and user.spreadsheet_id.strip())
    reply_text = _format_confirmation_message(saved, used_fallback, has_spreadsheet=has_sheet)
    if budget_warnings:
        reply_text += "\n\n" + "\n".join(budget_warnings)
    keyboard = _build_delete_keyboard(saved)
    await message.answer(reply_text, reply_markup=keyboard)

    # 4. Fire-and-forget background sync to the user's own Google Sheet (skipped safely if None)
    if has_sheet:
        schedule_background_sync(
            telegram_user_id=user_id,
            transactions=saved,
            spreadsheet_id=user.spreadsheet_id,
            sheet_name=user.sheet_name,
        )


# =============================================================================
# Admin-Only Commands (role == "admin")
# =============================================================================


@router.message(Command("addclient"))
async def cmd_addclient(
    message: Message,
    command: CommandObject,
    current_user: Optional[User] = None,
) -> None:
    """Admin command: register a new client or reactivate existing one and init tenant DB."""
    admin = await _require_admin_user(message, current_user)
    if admin is None:
        return

    raw_args = (command.args or "").strip()
    parts = raw_args.split(maxsplit=2)
    if len(parts) < 3 or not parts[0].isdigit() or int(parts[0]) <= 0 or not parts[2].strip():
        await message.answer(
            "⚠️ Format tidak valid.\n"
            "Gunakan: <code>/addclient &lt;telegram_id&gt; &lt;spreadsheet_id|-&gt; &lt;nama lengkap&gt;</code>\n\n"
            "Contoh:\n"
            "• <code>/addclient 987654321 1BxiMVs0XRA5nFMdKvBdBZjgmUUqptlbs74OgvE2upms Budi Santoso</code>\n"
            "• <code>/addclient 987654321 - Budi Santoso</code> <i>(jika belum punya Sheet)</i>"
        )
        return

    target_id = int(parts[0])
    raw_sheet_id = parts[1].strip()
    spreadsheet_id = None if raw_sheet_id == "-" else raw_sheet_id
    full_name = parts[2].strip()

    client, created = await upsert_client(
        telegram_user_id=target_id,
        name=full_name,
        spreadsheet_id=spreadsheet_id,
    )

    action_label = "Klien Baru Didaftarkan" if created else "Klien Diaktifkan Ulang & Diperbarui"
    sheet_display = (
        f"<code>{html.escape(client.spreadsheet_id)}</code>"
        if client.spreadsheet_id
        else "<i>Belum ditautkan (lokal saja)</i>"
    )
    await message.answer(
        f"✅ <b>{action_label}</b>\n\n"
        f"👤 Nama: <b>{html.escape(client.name)}</b>\n"
        f"🆔 Telegram ID: <code>{client.telegram_user_id}</code>\n"
        f"🔑 Role: <code>{html.escape(client.role)}</code>\n"
        f"📊 Spreadsheet: {sheet_display}\n"
        f"📄 Sheet: <code>{html.escape(client.sheet_name)}</code>\n"
        f"🗄️ Database tenant: <code>user_{client.telegram_user_id}.db</code> siap digunakan."
    )


@router.message(Command("setclient"))
async def cmd_setclient(
    message: Message,
    command: CommandObject,
    current_user: Optional[User] = None,
) -> None:
    """Admin command: update a client's spreadsheet_id and optional sheet_name."""
    admin = await _require_admin_user(message, current_user)
    if admin is None:
        return

    raw_args = (command.args or "").strip()
    parts = raw_args.split(maxsplit=2)
    if len(parts) < 2 or not parts[0].isdigit() or int(parts[0]) <= 0:
        await message.answer(
            "⚠️ Format tidak valid.\n"
            "Gunakan: <code>/setclient &lt;telegram_id&gt; &lt;spreadsheet_id|-&gt; [sheet_name]</code>\n\n"
            "Contoh:\n"
            "• <code>/setclient 987654321 1BxiMVs0XRA5... Transaksi</code>\n"
            "• <code>/setclient 987654321 -</code> <i>(lepaskan tautan Sheet)</i>"
        )
        return

    target_id = int(parts[0])
    raw_sheet_id = parts[1].strip()
    spreadsheet_id = None if raw_sheet_id == "-" else raw_sheet_id
    sheet_name = parts[2].strip() if len(parts) == 3 and parts[2].strip() else None

    old_user = await get_user(target_id)
    updated = await update_client_sheet(
        telegram_user_id=target_id,
        spreadsheet_id=spreadsheet_id,
        sheet_name=sheet_name,
    )
    if updated is None:
        await message.answer(
            f"❌ Klien dengan ID <code>{target_id}</code> tidak ditemukan di <code>master.db</code>."
        )
        return

    if old_user and old_user.spreadsheet_id:
        reset_sheets_cache(old_user.spreadsheet_id)
    if updated.spreadsheet_id:
        reset_sheets_cache(updated.spreadsheet_id)

    sheet_display = (
        f"<code>{html.escape(updated.spreadsheet_id)}</code>"
        if updated.spreadsheet_id
        else "<i>Belum ditautkan (lokal saja)</i>"
    )
    await message.answer(
        f"✅ <b>Konfigurasi Sheet Klien Diperbarui</b>\n\n"
        f"👤 Nama: <b>{html.escape(updated.name)}</b>\n"
        f"🆔 Telegram ID: <code>{updated.telegram_user_id}</code>\n"
        f"📊 Spreadsheet: {sheet_display}\n"
        f"📄 Sheet: <code>{html.escape(updated.sheet_name)}</code>"
    )


@router.message(Command("toggleclient"))
async def cmd_toggleclient(
    message: Message,
    command: CommandObject,
    current_user: Optional[User] = None,
) -> None:
    """Admin command: toggle client is_active status without deleting their tenant DB."""
    admin = await _require_admin_user(message, current_user)
    if admin is None:
        return

    raw_arg = (command.args or "").strip()
    if not raw_arg.isdigit() or int(raw_arg) <= 0:
        await message.answer(
            "⚠️ Format tidak valid.\n"
            "Gunakan: <code>/toggleclient &lt;telegram_id&gt;</code>"
        )
        return

    target_id = int(raw_arg)
    if target_id == admin.telegram_user_id:
        await message.answer(
            "⚠️ Anda tidak dapat menonaktifkan akun Admin Anda sendiri."
        )
        return

    updated = await toggle_client_active(target_id)
    if updated is None:
        await message.answer(
            f"❌ Klien dengan ID <code>{target_id}</code> tidak ditemukan di <code>master.db</code>."
        )
        return

    status_badge = "✅ Aktif" if updated.is_active else "⛔ Nonaktif"
    await message.answer(
        f"🔄 <b>Status Klien Diubah</b>\n\n"
        f"👤 Nama: <b>{html.escape(updated.name)}</b>\n"
        f"🆔 Telegram ID: <code>{updated.telegram_user_id}</code>\n"
        f"📌 Status Baru: <b>{status_badge}</b>\n"
        f"<i>ℹ️ File database <code>user_{updated.telegram_user_id}.db</code> tetap aman dan tidak dihapus.</i>"
    )


@router.message(Command("listclients"))
async def cmd_listclients(
    message: Message,
    current_user: Optional[User] = None,
) -> None:
    """Admin command: list all users in master.db."""
    admin = await _require_admin_user(message, current_user)
    if admin is None:
        return

    users = await list_users()
    if not users:
        await message.answer("📭 Belum ada pengguna terdaftar di <code>master.db</code>.")
        return

    lines = [f"👥 <b>Daftar Pengguna CAFI ({len(users)})</b>\n"]
    for idx, u in enumerate(users, start=1):
        status_badge = "✅ Aktif" if u.is_active else "⛔ Nonaktif"
        role_badge = "👑 admin" if u.role == UserRole.ADMIN.value else "👤 client"
        if u.spreadsheet_id:
            sheet_prefix = (
                f"{u.spreadsheet_id[:6]}..."
                if len(u.spreadsheet_id) > 6
                else u.spreadsheet_id
            )
            sheet_str = f"<code>{html.escape(sheet_prefix)}</code>"
        else:
            sheet_str = "-"
        lines.append(
            f"{idx}. <b>{html.escape(u.name or '-')}</b>\n"
            f"   🆔 <code>{u.telegram_user_id}</code> | {role_badge} | {status_badge}\n"
            f"   📊 Sheet ID: {sheet_str} (<code>{html.escape(u.sheet_name)}</code>)"
        )

    await message.answer("\n".join(lines))


@router.message(Command("backup_master"))
async def cmd_backup_master(
    message: Message,
    current_user: Optional[User] = None,
) -> None:
    """Admin command: create WAL-safe backup of data/master.db and send to Admin chat."""
    admin = await _require_admin_user(message, current_user)
    if admin is None:
        return

    try:
        backup_bytes = await backup_master_db_bytes()
    except Exception as exc:
        logger.error("Master DB backup failed: %s", exc)
        await message.answer(
            f"❌ Gagal membuat backup master database: <code>{html.escape(str(exc)[:200])}</code>"
        )
        return

    now = _now_for_user(admin.timezone)
    filename = f"CAFI_Master_Backup_{now.strftime('%Y%m%d_%H%M')}.db"
    document = BufferedInputFile(file=backup_bytes, filename=filename)
    await message.answer_document(
        document=document,
        caption=(
            f"🗄️ <b>Backup Master Database CAFI</b>\n"
            f"Waktu: <code>{now.strftime('%Y-%m-%d %H:%M')}</code>\n"
            f"Ukuran: <b>{len(backup_bytes) / 1024:.1f} KB</b>"
        ),
    )


# =============================================================================
# User / Client Commands & Handlers (Tenant-Isolated)
# =============================================================================


@router.message(Command("start", "help"))
async def cmd_start_help(
    message: Message,
    current_user: Optional[User] = None,
) -> None:
    """Display quick guide for using CAFI."""
    user = await _require_active_user(message, current_user)
    if user is None:
        return

    guide = (
        "👋 <b>Selamat datang di CAFI (Catatan Finansial)</b>\n\n"
        "Catat keuangan pribadimu dengan cepat lewat chat bebas, foto struk, atau voice note!\n\n"
        "📝 <b>Cara Mencatat Transaksi:</b>\n"
        "• <b>Teks bebas (bisa multi-item):</b>\n"
        "  <code>beli kopi 25rb dan parkir 2rb</code>\n"
        "  <code>gajian 5jt</code>\n"
        "  <code>nabung dana darurat 500rb</code>\n"
        "• <b>Foto Struk:</b> Kirim foto struk belanja (boleh ditambah caption).\n"
        "• <b>Voice Note:</b> Kirim pesan suara, mis. <i>\"beli bensin 50 ribu dan makan 25 ribu\"</i>.\n\n"
        "📌 <b>Daftar Perintah:</b>\n"
        "• /riwayat <code>[N]</code> — Lihat N transaksi terakhir (default 5) + tombol hapus\n"
        "• /rekap <code>[YYYY-MM]</code> — Ringkasan pemasukan, pengeluaran & kategori\n"
        "• /detail <code>&lt;Tipe/Kategori&gt;</code> — Rincian item (mis. <code>/detail Tabungan</code>)\n"
        "• /budget <code>[Kategori nominal]</code> — Atur & pantau budget bulanan\n"
        "• /export <code>[YYYY-MM]</code> — Unduh laporan Excel (.xlsx) rapi dengan rumus\n"
        "• /sync — Kirim ulang transaksi lokal ke Google Sheets\n"
        "• /pull — Tarik & samakan data dari Google Sheets ke database lokal\n"
        "• /backup — Unduh file backup database SQLite milik Anda (.db)\n"
        "• /help — Tampilkan panduan ini\n\n"
        "💬 <i>Anda juga bisa langsung bertanya, mis. \"rincikan tabungan bulan ini apa saja?\"</i>\n"
        "<i>Kategori otomatis: Makan, Transport, Tagihan, Belanja, Gaji, Lainnya.</i>"
    )

    if user.role == UserRole.ADMIN.value:
        guide += (
            "\n\n👑 <b>Perintah Khusus Admin:</b>\n"
            "• /addclient <code>&lt;id&gt; &lt;sheet_id|-&gt; &lt;nama&gt;</code> — Tambah/aktifkan klien\n"
            "• /setclient <code>&lt;id&gt; &lt;sheet_id|-&gt; [sheet_name]</code> — Ubah Sheet klien\n"
            "• /toggleclient <code>&lt;id&gt;</code> — Aktifkan/nonaktifkan klien\n"
            "• /listclients — Lihat daftar seluruh klien\n"
            "• /backup_master — Unduh backup <code>master.db</code>"
        )

    await message.answer(guide)


@router.message(Command("riwayat"))
async def cmd_riwayat(
    message: Message,
    command: CommandObject,
    current_user: Optional[User] = None,
) -> None:
    """Show the N most recent transactions with inline Delete buttons."""
    user = await _require_active_user(message, current_user)
    if user is None:
        return

    limit = 5
    raw_arg = (command.args or "").strip()
    if raw_arg:
        if not raw_arg.isdigit() or not (1 <= int(raw_arg) <= 20):
            await message.answer(
                "⚠️ Masukkan angka antara 1 sampai 20, contoh: <code>/riwayat 10</code>"
            )
            return
        limit = int(raw_arg)

    recent = await get_recent_transactions(user.telegram_user_id, limit=limit)
    if not recent:
        await message.answer("📭 Belum ada riwayat transaksi yang tercatat.")
        return

    type_emoji = {
        TransactionType.PEMASUKAN.value: "🟢",
        TransactionType.PENGELUARAN.value: "🔴",
        TransactionType.TABUNGAN.value: "🔵",
    }

    lines = [f"🧾 <b>{len(recent)} Transaksi Terakhir</b>\n"]
    buttons: list[list[InlineKeyboardButton]] = []
    for idx, tx in enumerate(recent, start=1):
        emoji = type_emoji.get(tx.type, "⚪")
        sync_badge = "☁️" if tx.is_synced else "💾"
        note_safe = html.escape(tx.notes or "-")
        lines.append(
            f"{idx}. {emoji} <b>{_format_rupiah(tx.amount)}</b> — {note_safe}\n"
            f"   📂 {html.escape(tx.category)} | 📅 {tx.date.isoformat()} | "
            f"ID <code>#{tx.id}</code> {sync_badge}"
        )
        short_note = (tx.notes or tx.category)[:18]
        buttons.append(
            [
                InlineKeyboardButton(
                    text=f"🗑️ Hapus #{tx.id} ({short_note})",
                    callback_data=f"del:{tx.id}",
                )
            ]
        )

    lines.append("\n<i>Keterangan: ☁️ Tersinkron Sheets | 💾 Lokal saja</i>")
    await message.answer(
        "\n".join(lines),
        reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
    )


@router.message(Command("budget"))
async def cmd_budget(
    message: Message,
    command: CommandObject,
    current_user: Optional[User] = None,
) -> None:
    """View, set, or delete monthly expense budgets per category or Total."""
    user = await _require_active_user(message, current_user)
    if user is None:
        return

    user_id = user.telegram_user_id
    raw_args = (command.args or "").strip()

    # Subcommand: /budget hapus <Kategori|Total>
    if raw_args.lower().startswith("hapus "):
        target_raw = raw_args[6:].strip().lower()
        canonical = _BUDGET_CATEGORIES.get(target_raw)
        if not canonical:
            await message.answer(
                "⚠️ Kategori tidak dikenali. Pilihan: <code>Makan, Transport, Tagihan, Belanja, Gaji, Lainnya, Total</code>"
            )
            return
        deleted = await delete_budget(user_id, canonical)
        if deleted:
            await message.answer(f"🗑️ Budget bulanan untuk <b>{canonical}</b> telah dihapus.")
        else:
            await message.answer(f"ℹ️ Belum ada budget yang diatur untuk <b>{canonical}</b>.")
        return

    # Subcommand: /budget <Kategori|Total> <nominal>
    if raw_args:
        parts = raw_args.split(maxsplit=1)
        if len(parts) != 2:
            await message.answer(
                "⚠️ Format tidak valid.\n"
                "Contoh:\n"
                "• <code>/budget Makan 1.5jt</code>\n"
                "• <code>/budget Total 4jt</code>\n"
                "• <code>/budget hapus Makan</code>"
            )
            return

        canonical = _BUDGET_CATEGORIES.get(parts[0].strip().lower())
        if not canonical:
            await message.answer(
                "⚠️ Kategori tidak dikenali. Pilihan: <code>Makan, Transport, Tagihan, Belanja, Gaji, Lainnya, Total</code>"
            )
            return

        amount = parse_single_amount(parts[1])
        if amount is None or amount <= 0:
            await message.answer(
                "⚠️ Nominal tidak valid. Contoh: <code>/budget Makan 1.5jt</code> atau <code>/budget Transport 500rb</code>"
            )
            return

        saved_budget = await upsert_budget(user_id, canonical, amount)
        await message.answer(
            f"✅ Budget bulanan <b>{html.escape(saved_budget.category)}</b> "
            f"diatur menjadi <b>{_format_rupiah(saved_budget.monthly_limit)}</b>.\n"
            "<i>Bot akan otomatis mengingatkan saat pemakaian mencapai 80% dan 100%.</i>"
        )
        return

    # Default: /budget -> display current monthly budget status
    budgets = await get_budgets(user_id)
    if not budgets:
        await message.answer(
            "🎯 <b>Budget Bulanan</b>\n\n"
            "Belum ada budget yang diatur.\n"
            "Contoh cara mengatur:\n"
            "• <code>/budget Makan 1.5jt</code>\n"
            "• <code>/budget Transport 500rb</code>\n"
            "• <code>/budget Total 4jt</code>"
        )
        return

    period = _parse_period_arg(None, user_timezone=user.timezone)
    assert period is not None
    year, month = period
    period_label = f"{year:04d}-{month:02d}"
    monthly_txs = await get_transactions_by_month(user_id, year, month)

    spent_by_cat: dict[str, float] = defaultdict(float)
    total_spent = 0.0
    for tx in monthly_txs:
        if tx.type == TransactionType.PENGELUARAN.value:
            spent_by_cat[tx.category] += tx.amount
            total_spent += tx.amount

    lines = [f"🎯 <b>Status Budget Bulanan ({period_label})</b>\n"]
    for b in budgets:
        spent = total_spent if b.category == "Total" else spent_by_cat[b.category]
        ratio = spent / b.monthly_limit if b.monthly_limit > 0 else 0.0
        pct = ratio * 100
        status_icon = "🚨" if pct >= 100 else ("⚠️" if pct >= 80 else "✅")
        bar = _progress_bar(ratio)
        lines.append(
            f"{status_icon} <b>{html.escape(b.category)}</b> ({pct:.0f}%)\n"
            f"   <code>[{bar}]</code>\n"
            f"   {_format_rupiah(spent)} / {_format_rupiah(b.monthly_limit)}"
        )

    lines.append("\n<i>Ubah: <code>/budget Makan 2jt</code> | Hapus: <code>/budget hapus Makan</code></i>")
    await message.answer("\n".join(lines))


@router.message(Command("backup"))
async def cmd_backup(
    message: Message,
    current_user: Optional[User] = None,
) -> None:
    """Create a WAL-safe snapshot of the user's own tenant DB and send it to Telegram."""
    user = await _require_active_user(message, current_user)
    if user is None:
        return

    try:
        backup_bytes = await backup_tenant_db_bytes(user.telegram_user_id)
    except Exception as exc:
        logger.error("Tenant database backup failed for user %s: %s", user.telegram_user_id, exc)
        await message.answer(
            f"❌ Gagal membuat backup database: <code>{html.escape(str(exc)[:200])}</code>"
        )
        return

    now = _now_for_user(user.timezone)
    filename = f"CAFI_Backup_user_{user.telegram_user_id}_{now.strftime('%Y%m%d_%H%M')}.db"
    document = BufferedInputFile(file=backup_bytes, filename=filename)
    await message.answer_document(
        document=document,
        caption=(
            f"💾 <b>Backup Database Pribadi CAFI</b>\n"
            f"File: <code>user_{user.telegram_user_id}.db</code>\n"
            f"Waktu: <code>{now.strftime('%Y-%m-%d %H:%M')}</code>\n"
            f"Ukuran: <b>{len(backup_bytes) / 1024:.1f} KB</b>"
        ),
    )


@router.message(Command("rekap"))
async def cmd_rekap(
    message: Message,
    command: CommandObject,
    current_user: Optional[User] = None,
) -> None:
    """Show monthly financial summary and category breakdown from tenant SQLite."""
    user = await _require_active_user(message, current_user)
    if user is None:
        return

    period = _parse_period_arg(command.args, user_timezone=user.timezone)
    if period is None:
        await message.answer(
            "⚠️ Format periode tidak valid. Gunakan format <code>YYYY-MM</code>, "
            "contoh: <code>/rekap 2026-11</code>"
        )
        return

    year, month = period
    period_label = f"{year:04d}-{month:02d}"

    transactions = await get_transactions_by_month(user.telegram_user_id, year, month)
    if not transactions:
        await message.answer(
            f"📊 <b>Rekap Keuangan {period_label}</b>\n\n"
            "Belum ada transaksi yang tercatat pada periode ini."
        )
        return

    total_income = 0.0
    total_expense = 0.0
    total_saving = 0.0
    unsynced_count = 0
    category_totals: dict[tuple[str, str], float] = defaultdict(float)

    for tx in transactions:
        if not tx.is_synced:
            unsynced_count += 1
        if tx.type == TransactionType.PEMASUKAN.value:
            total_income += tx.amount
        elif tx.type == TransactionType.TABUNGAN.value:
            total_saving += tx.amount
        else:
            total_expense += tx.amount
        category_totals[(tx.type, tx.category)] += tx.amount

    net_balance = total_income - total_expense

    lines = [
        f"📊 <b>Rekap Keuangan {period_label}</b>",
        f"Total Transaksi: <b>{len(transactions)}</b>\n",
        f"🟢 Pemasukan  : <b>{_format_rupiah(total_income)}</b>",
        f"🔴 Pengeluaran: <b>{_format_rupiah(total_expense)}</b>",
        f"🔵 Tabungan   : <b>{_format_rupiah(total_saving)}</b>",
        "━━━━━━━━━━━━━━━━━━━━",
        f"💵 <b>Saldo Bersih: {_format_rupiah(net_balance)}</b>\n",
        "📂 <b>Rincian per Kategori:</b>",
    ]

    sorted_cats = sorted(category_totals.items(), key=lambda kv: (-kv[1], kv[0]))
    for (tx_type, category), amount in sorted_cats:
        badge = "🟢" if tx_type == "Pemasukan" else ("🔵" if tx_type == "Tabungan" else "🔴")
        lines.append(
            f"• {badge} {html.escape(category)} ({html.escape(tx_type)}): "
            f"<b>{_format_rupiah(amount)}</b>"
        )

    if unsynced_count > 0 and user.spreadsheet_id:
        lines.append(
            f"\n<i>⚠️ {unsynced_count} transaksi belum tersinkron ke Google Sheets. "
            "Jalankan /sync untuk mengirim ulang.</i>"
        )

    await message.answer("\n".join(lines))


@router.message(Command("export"))
async def cmd_export(
    message: Message,
    command: CommandObject,
    current_user: Optional[User] = None,
) -> None:
    """Generate and send an in-memory .xlsx financial report via BufferedInputFile."""
    user = await _require_active_user(message, current_user)
    if user is None:
        return

    period = _parse_period_arg(command.args, user_timezone=user.timezone)
    if period is None:
        await message.answer(
            "⚠️ Format periode tidak valid. Gunakan format <code>YYYY-MM</code>, "
            "contoh: <code>/export 2026-11</code>"
        )
        return

    year, month = period
    period_label = f"{year:04d}-{month:02d}"

    transactions = await get_transactions_by_month(user.telegram_user_id, year, month)
    if not transactions:
        await message.answer(
            f"📁 Tidak ada transaksi pada periode <b>{period_label}</b> untuk diekspor."
        )
        return

    excel_buffer = await generate_monthly_excel_async(transactions, period_label)
    filename = f"CAFI_Rekap_{period_label}.xlsx"
    document = BufferedInputFile(file=excel_buffer.getvalue(), filename=filename)

    await message.answer_document(
        document=document,
        caption=(
            f"📊 <b>Laporan Keuangan CAFI ({period_label})</b>\n"
            f"Jumlah transaksi: <b>{len(transactions)}</b>"
        ),
    )


@router.message(Command("pull"))
async def cmd_pull(
    message: Message,
    current_user: Optional[User] = None,
) -> None:
    """Pull all rows from the user's Google Sheet and replace their tenant SQLite data."""
    user = await _require_active_user(message, current_user)
    if user is None:
        return

    if not user.spreadsheet_id or not user.spreadsheet_id.strip():
        await message.answer(
            "ℹ️ Akun Anda belum ditautkan dengan Google Sheets.\n"
            "Hubungi Admin untuk mengatur Spreadsheet ID akun Anda."
        )
        return

    status_msg = await message.answer("⏳ Menarik data terbaru dari Google Sheets...")

    try:
        synced_count, skipped = await pull_transactions_from_sheets(
            telegram_user_id=user.telegram_user_id,
            spreadsheet_id=user.spreadsheet_id,
            sheet_name=user.sheet_name,
        )
        extra = (
            f"\n<i>ℹ️ {skipped} baris dilewati karena format tanggal/nominal tidak valid.</i>"
            if skipped
            else ""
        )
        await status_msg.edit_text(
            f"✅ <b>Sinkronisasi dari Google Sheets berhasil!</b>\n"
            f"Total transaksi lokal kini sama persis dengan Google Sheets: "
            f"<b>{synced_count}</b> transaksi.{extra}\n\n"
            "<i>Silakan cek /rekap atau /riwayat untuk memverifikasi.</i>"
        )
    except Exception as exc:
        logger.error("Manual /pull failed for user %s: %s", user.telegram_user_id, exc)
        await status_msg.edit_text(
            "❌ <b>Gagal menarik data dari Google Sheets.</b>\n"
            f"Detail: <code>{html.escape(str(exc)[:200])}</code>"
        )


@router.message(Command("detail"))
async def cmd_detail(
    message: Message,
    command: CommandObject,
    current_user: Optional[User] = None,
) -> None:
    """Show itemized transactions filtered by type, category, or keyword for current month."""
    user = await _require_active_user(message, current_user)
    if user is None:
        return

    query = (command.args or "").strip()
    if not query:
        await message.answer(
            "ℹ️ Gunakan: <code>/detail &lt;Tipe/Kategori/Kata Kunci&gt;</code>\n"
            "Contoh:\n"
            "• <code>/detail Tabungan</code>\n"
            "• <code>/detail Pemasukan</code>\n"
            "• <code>/detail Makan</code>\n"
            "• <code>/detail kopi</code>"
        )
        return

    period = _parse_period_arg(None, user_timezone=user.timezone)
    assert period is not None
    year, month = period
    period_label = f"{year:04d}-{month:02d}"

    monthly_txs = await get_transactions_by_month(user.telegram_user_id, year, month)
    q_lower = query.lower()
    matched = [
        tx
        for tx in monthly_txs
        if (
            tx.type.lower() == q_lower
            or tx.category.lower() == q_lower
            or q_lower in (tx.notes or "").lower()
        )
    ]

    if not matched:
        await message.answer(
            f"📭 Tidak ada transaksi yang cocok dengan <b>{html.escape(query)}</b> "
            f"pada periode <b>{period_label}</b>."
        )
        return

    total = sum(tx.amount for tx in matched)
    lines = [f"🔎 <b>Rincian '{html.escape(query)}' ({period_label})</b>\n"]
    for idx, tx in enumerate(matched, start=1):
        lines.append(
            f"{idx}. 📅 {tx.date.isoformat()} | <b>{_format_rupiah(tx.amount)}</b>\n"
            f"   {html.escape(tx.notes or '-')} <i>({html.escape(tx.type)} · {html.escape(tx.category)})</i>"
        )
    lines.append(f"\n🧮 <b>Total ({len(matched)} transaksi): {_format_rupiah(total)}</b>")
    await message.answer("\n".join(lines))


@router.message(Command("sync"))
async def cmd_sync(
    message: Message,
    current_user: Optional[User] = None,
) -> None:
    """Batch-sync all unsynced local transactions to the user's Google Sheet."""
    user = await _require_active_user(message, current_user)
    if user is None:
        return

    if not user.spreadsheet_id or not user.spreadsheet_id.strip():
        await message.answer(
            "ℹ️ Akun Anda belum ditautkan dengan Google Sheets.\n"
            "Semua transaksi tetap tersimpan aman di database lokal Anda. "
            "Hubungi Admin jika ingin menautkan Google Sheets."
        )
        return

    unsynced = await get_unsynced_transactions(telegram_user_id=user.telegram_user_id)
    if not unsynced:
        await message.answer("✅ Semua transaksi Anda sudah tersinkronisasi dengan Google Sheets.")
        return

    status_msg = await message.answer(
        f"⏳ Menyinkronkan <b>{len(unsynced)}</b> transaksi ke Google Sheets..."
    )

    try:
        synced_count = await sync_transactions_to_sheets(
            telegram_user_id=user.telegram_user_id,
            transactions=unsynced,
            spreadsheet_id=user.spreadsheet_id,
            sheet_name=user.sheet_name,
        )
        await status_msg.edit_text(
            f"✅ Berhasil menyinkronkan <b>{synced_count}</b> dari "
            f"<b>{len(unsynced)}</b> transaksi ke Google Sheets."
        )
    except Exception as exc:
        logger.error("Manual /sync failed for user %s: %s", user.telegram_user_id, exc)
        await status_msg.edit_text(
            "❌ <b>Sinkronisasi gagal.</b>\n"
            "Pastikan koneksi internet, <code>credentials.json</code>, dan akses "
            "Editor Service Account ke Google Spreadsheet Anda sudah benar.\n"
            f"Detail: <code>{html.escape(str(exc)[:200])}</code>"
        )


def _remove_deleted_button_from_markup(
    markup: InlineKeyboardMarkup | None,
    deleted_tx_id: int,
) -> InlineKeyboardMarkup | None:
    """Return updated inline keyboard with the deleted transaction button removed."""
    if not markup or not markup.inline_keyboard:
        return None

    remaining_single_rows: list[list[InlineKeyboardButton]] = []
    remaining_ids: list[str] = []

    for row in markup.inline_keyboard:
        new_row: list[InlineKeyboardButton] = []
        for btn in row:
            cb = btn.callback_data or ""
            if cb == f"del:{deleted_tx_id}":
                continue
            if cb.startswith("delall:"):
                continue
            if cb.startswith("del:"):
                remaining_ids.append(cb.split(":", maxsplit=1)[1])
            new_row.append(btn)
        if new_row:
            remaining_single_rows.append(new_row)

    if not remaining_single_rows:
        return None

    if len(remaining_ids) > 1:
        all_ids = ",".join(remaining_ids)
        if len(f"delall:{all_ids}") <= 64:
            remaining_single_rows.append(
                [
                    InlineKeyboardButton(
                        text="🗑️ Hapus Semua",
                        callback_data=f"delall:{all_ids}",
                    )
                ]
            )

    return InlineKeyboardMarkup(inline_keyboard=remaining_single_rows)


@router.callback_query(F.data.startswith("del:"))
async def cb_delete_single(
    callback: CallbackQuery,
    current_user: Optional[User] = None,
) -> None:
    """Delete a single transaction from the user's tenant SQLite DB via inline button."""
    user = await _require_active_user(callback, current_user)
    if user is None:
        return

    raw_id = (callback.data or "").split(":", maxsplit=1)[1]
    if not raw_id.isdigit():
        await callback.answer("ID transaksi tidak valid.", show_alert=True)
        return

    tx_id = int(raw_id)
    deleted = await delete_transactions([tx_id], user.telegram_user_id)

    if not deleted:
        await callback.answer("Transaksi tidak ditemukan atau sudah dihapus.", show_alert=True)
        return

    tx = deleted[0]
    has_sheet = bool(user.spreadsheet_id and user.spreadsheet_id.strip())
    if has_sheet:
        schedule_background_sheet_delete(
            [tx],
            spreadsheet_id=user.spreadsheet_id,
            sheet_name=user.sheet_name,
        )

    await callback.answer("Transaksi dihapus.")
    if callback.message:
        try:
            updated_markup = _remove_deleted_button_from_markup(
                callback.message.reply_markup, tx_id
            )
            await callback.message.edit_reply_markup(reply_markup=updated_markup)
        except Exception as exc:
            logger.debug("Could not update inline keyboard after delete: %s", exc)

        suffix = (
            "telah dihapus dari database lokal & sedang dihapus di Google Sheets."
            if has_sheet
            else "telah dihapus dari database lokal."
        )
        await callback.message.answer(
            f"🗑️ Transaksi <code>#{tx.id}</code> "
            f"(<b>{html.escape(tx.notes or tx.category)}</b> — {_format_rupiah(tx.amount)}) "
            f"{suffix}"
        )


@router.callback_query(F.data.startswith("delall:"))
async def cb_delete_batch(
    callback: CallbackQuery,
    current_user: Optional[User] = None,
) -> None:
    """Delete multiple transactions created from the same message."""
    user = await _require_active_user(callback, current_user)
    if user is None:
        return

    raw_ids = (callback.data or "").split(":", maxsplit=1)[1]
    ids = [int(item) for item in raw_ids.split(",") if item.isdigit()]
    if not ids:
        await callback.answer("ID transaksi tidak valid.", show_alert=True)
        return

    deleted = await delete_transactions(ids, user.telegram_user_id)
    if not deleted:
        await callback.answer("Semua transaksi tersebut sudah dihapus.", show_alert=True)
        return

    has_sheet = bool(user.spreadsheet_id and user.spreadsheet_id.strip())
    if has_sheet:
        schedule_background_sheet_delete(
            deleted,
            spreadsheet_id=user.spreadsheet_id,
            sheet_name=user.sheet_name,
        )

    await callback.answer(f"{len(deleted)} transaksi dihapus.")
    if callback.message:
        try:
            await callback.message.edit_reply_markup(reply_markup=None)
        except Exception as exc:
            logger.debug("Could not clear inline keyboard after batch delete: %s", exc)

        suffix = (
            "dari database lokal & sedang dihapus di Google Sheets."
            if has_sheet
            else "dari database lokal."
        )
        await callback.message.answer(
            f"🗑️ Berhasil menghapus <b>{len(deleted)}</b> transaksi {suffix}"
        )


@router.message(F.photo)
async def handle_receipt_photo(
    message: Message,
    bot: Bot,
    current_user: Optional[User] = None,
) -> None:
    """Download receipt photo, parse with Gemini Vision OCR, save to tenant DB, and sync."""
    user = await _require_active_user(message, current_user)
    if user is None or not message.photo:
        return

    largest_photo = message.photo[-1]
    buffer = BytesIO()
    await bot.download(largest_photo, destination=buffer)
    image_bytes = buffer.getvalue()
    caption = message.caption or ""

    parsed_items, used_fallback = await parse_receipt_transactions(
        image_bytes=image_bytes,
        mime_type="image/jpeg",
        caption=caption,
        tz_name=user.timezone,
    )

    if not parsed_items:
        await message.answer(
            "⚠️ Struk tidak dapat dibaca atau layanan OCR sedang tidak tersedia.\n"
            "Silakan kirim ulang foto yang lebih jelas atau ketik transaksi secara manual "
            "(contoh: <code>belanja indomaret 45rb</code>)."
        )
        return

    await _persist_and_confirm(message, user, parsed_items, used_fallback)


@router.message(F.voice | F.audio)
async def handle_voice_note(
    message: Message,
    bot: Bot,
    current_user: Optional[User] = None,
) -> None:
    """Download Telegram voice note / audio and parse transactions with Gemini 2.5 Flash."""
    user = await _require_active_user(message, current_user)
    if user is None:
        return

    media = message.voice or message.audio
    if media is None:
        return

    buffer = BytesIO()
    await bot.download(media, destination=buffer)
    audio_bytes = buffer.getvalue()
    mime_type = getattr(media, "mime_type", None) or "audio/ogg"

    parsed_items, _ = await parse_voice_transactions(
        audio_bytes=audio_bytes,
        mime_type=mime_type,
        tz_name=user.timezone,
    )

    if not parsed_items:
        await message.answer(
            "⚠️ Pesan suara tidak mengandung transaksi yang jelas atau layanan AI sedang tidak tersedia.\n"
            "Coba ucapkan lebih jelas (mis. <i>\"beli kopi 25 ribu dan parkir 2 ribu\"</i>) "
            "atau ketik transaksi secara manual."
        )
        return

    await _persist_and_confirm(message, user, parsed_items, used_fallback=False)


@router.message(F.text & ~F.text.startswith("/"))
async def handle_free_text(
    message: Message,
    current_user: Optional[User] = None,
) -> None:
    """Handle natural financial questions or parse free-form transaction messages."""
    user = await _require_active_user(message, current_user)
    if user is None:
        return

    text = (message.text or "").strip()
    if not text:
        return

    # If the user asks a question about their finances, answer from their tenant SQLite DB
    if is_financial_question(text):
        period = _parse_period_arg(None, user_timezone=user.timezone)
        assert period is not None
        year, month = period
        period_label = f"{year:04d}-{month:02d}"
        monthly_txs = await get_transactions_by_month(user.telegram_user_id, year, month)
        answer = await answer_financial_question(text, monthly_txs, period_label)
        await message.answer(html.escape(answer))
        return

    parsed_items, used_fallback = await parse_text_transactions(text, tz_name=user.timezone)
    if not parsed_items:
        await message.answer(
            "🤔 Tidak ditemukan nominal transaksi pada pesan tersebut.\n"
            "Contoh format:\n"
            "• <code>beli kopi 25rb dan parkir 2rb</code>\n"
            "• <code>gajian 5jt</code>\n"
            "• <code>nabung 500rb</code>\n\n"
            "Atau ketik pertanyaan seperti: <i>\"rincikan tabungan bulan ini apa saja?\"</i>"
        )
        return

    await _persist_and_confirm(message, user, parsed_items, used_fallback)
