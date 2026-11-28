"""Telegram command, text, receipt photo, and inline callback handlers for CAFI."""

import html
import logging
import re
from collections import defaultdict
from datetime import datetime
from io import BytesIO
from zoneinfo import ZoneInfo

from aiogram import Bot, F, Router
from aiogram.filters import Command, CommandObject
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from app.config import get_settings
from app.database import (
    create_sqlite_backup_bytes,
    create_transactions,
    delete_budget,
    delete_transactions,
    get_budgets,
    get_recent_transactions,
    get_transactions_by_month,
    get_unsynced_transactions,
    upsert_budget,
)
from app.models import Transaction, TransactionCategory, TransactionType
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
    schedule_background_sheet_delete,
    schedule_background_sync,
    sync_transactions_to_sheets,
)

logger = logging.getLogger(__name__)
router = Router(name="cafi-handlers")

_PERIOD_PATTERN = re.compile(r"^(\d{4})-(0[1-9]|1[0-2])$")


def _format_rupiah(amount: float) -> str:
    """Format numeric value into Indonesian Rupiah display string."""
    rounded = int(round(amount))
    return f"Rp {rounded:,}".replace(",", ".")


def _parse_period_arg(raw_arg: str | None) -> tuple[int, int] | None:
    """Parse optional YYYY-MM argument, defaulting to current month in configured TZ."""
    if not raw_arg or not raw_arg.strip():
        settings = get_settings()
        try:
            now = datetime.now(ZoneInfo(settings.timezone))
        except Exception:
            now = datetime.now()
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

    lines.append("<i>☁️ Sinkronisasi Google Sheets berjalan di latar belakang...</i>")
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
    parsed_items: list[ParsedTransactionItem],
    used_fallback: bool,
) -> None:
    """Save parsed items atomically to SQLite, reply immediately, then sync in background."""
    user_id = message.from_user.id if message.from_user else 0
    models_to_save = [
        Transaction(
            telegram_user_id=user_id,
            date=resolve_transaction_date(item.date),
            type=item.type,
            category=item.category,
            amount=item.amount,
            notes=item.notes.strip() or item.category,
            is_synced=False,
        )
        for item in parsed_items
    ]

    # 1. Atomic write to local SQLite first
    saved = await create_transactions(models_to_save)

    # 2. Check monthly budget warnings (non-blocking local SQLite read)
    budget_warnings = await _check_budget_warnings(user_id, saved)

    # 3. Fast confirmation reply with inline Delete button
    reply_text = _format_confirmation_message(saved, used_fallback)
    if budget_warnings:
        reply_text += "\n\n" + "\n".join(budget_warnings)
    keyboard = _build_delete_keyboard(saved)
    await message.answer(reply_text, reply_markup=keyboard)

    # 4. Fire-and-forget background sync to Google Sheets
    schedule_background_sync(saved)


@router.message(Command("start", "help"))
async def cmd_start_help(message: Message) -> None:
    """Display quick guide for using CAFI."""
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
        "• /backup — Unduh file backup database SQLite (.db)\n"
        "• /help — Tampilkan panduan ini\n\n"
        "💬 <i>Anda juga bisa langsung bertanya, mis. \"rincikan tabungan bulan ini apa saja?\"</i>\n"
        "<i>Kategori otomatis: Makan, Transport, Tagihan, Belanja, Gaji, Lainnya.</i>"
    )
    await message.answer(guide)


@router.message(Command("riwayat"))
async def cmd_riwayat(message: Message, command: CommandObject) -> None:
    """Show the N most recent transactions with inline Delete buttons."""
    limit = 5
    raw_arg = (command.args or "").strip()
    if raw_arg:
        if not raw_arg.isdigit() or not (1 <= int(raw_arg) <= 20):
            await message.answer(
                "⚠️ Masukkan angka antara 1 sampai 20, contoh: <code>/riwayat 10</code>"
            )
            return
        limit = int(raw_arg)

    user_id = message.from_user.id if message.from_user else 0
    recent = await get_recent_transactions(user_id, limit=limit)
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
async def cmd_budget(message: Message, command: CommandObject) -> None:
    """View, set, or delete monthly expense budgets per category or Total."""
    user_id = message.from_user.id if message.from_user else 0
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

    period = _parse_period_arg(None)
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
async def cmd_backup(message: Message) -> None:
    """Create a WAL-safe SQLite snapshot and send it directly to Telegram."""
    try:
        backup_bytes = await create_sqlite_backup_bytes()
    except Exception as exc:
        logger.error("Database backup failed: %s", exc)
        await message.answer(
            f"❌ Gagal membuat backup database: <code>{html.escape(str(exc)[:200])}</code>"
        )
        return

    settings = get_settings()
    try:
        now = datetime.now(ZoneInfo(settings.timezone))
    except Exception:
        now = datetime.now()

    filename = f"CAFI_Backup_{now.strftime('%Y%m%d_%H%M')}.db"
    document = BufferedInputFile(file=backup_bytes, filename=filename)
    await message.answer_document(
        document=document,
        caption=(
            f"💾 <b>Backup Database CAFI</b>\n"
            f"Waktu: <code>{now.strftime('%Y-%m-%d %H:%M')}</code>\n"
            f"Ukuran: <b>{len(backup_bytes) / 1024:.1f} KB</b>"
        ),
    )


@router.message(Command("rekap"))
async def cmd_rekap(message: Message, command: CommandObject) -> None:
    """Show monthly financial summary and category breakdown from local SQLite."""
    period = _parse_period_arg(command.args)
    if period is None:
        await message.answer(
            "⚠️ Format periode tidak valid. Gunakan format <code>YYYY-MM</code>, "
            "contoh: <code>/rekap 2026-11</code>"
        )
        return

    year, month = period
    period_label = f"{year:04d}-{month:02d}"
    user_id = message.from_user.id if message.from_user else 0

    transactions = await get_transactions_by_month(user_id, year, month)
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

    if unsynced_count > 0:
        lines.append(
            f"\n<i>⚠️ {unsynced_count} transaksi belum tersinkron ke Google Sheets. "
            "Jalankan /sync untuk mengirim ulang.</i>"
        )

    await message.answer("\n".join(lines))


@router.message(Command("export"))
async def cmd_export(message: Message, command: CommandObject) -> None:
    """Generate and send an in-memory .xlsx financial report via BufferedInputFile."""
    period = _parse_period_arg(command.args)
    if period is None:
        await message.answer(
            "⚠️ Format periode tidak valid. Gunakan format <code>YYYY-MM</code>, "
            "contoh: <code>/export 2026-11</code>"
        )
        return

    year, month = period
    period_label = f"{year:04d}-{month:02d}"
    user_id = message.from_user.id if message.from_user else 0

    transactions = await get_transactions_by_month(user_id, year, month)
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
async def cmd_pull(message: Message) -> None:
    """Pull all rows from Google Sheets and replace local SQLite data so both match 100%."""
    user_id = message.from_user.id if message.from_user else 0
    status_msg = await message.answer("⏳ Menarik data terbaru dari Google Sheets...")

    try:
        synced_count, skipped = await pull_transactions_from_sheets(user_id)
        extra = f"\n<i>ℹ️ {skipped} baris dilewati karena format tanggal/nominal tidak valid.</i>" if skipped else ""
        await status_msg.edit_text(
            f"✅ <b>Sinkronisasi dari Google Sheets berhasil!</b>\n"
            f"Total transaksi lokal kini sama persis dengan Google Sheets: "
            f"<b>{synced_count}</b> transaksi.{extra}\n\n"
            "<i>Silakan cek /rekap atau /riwayat untuk memverifikasi.</i>"
        )
    except Exception as exc:
        logger.error("Manual /pull failed for user %s: %s", user_id, exc)
        await status_msg.edit_text(
            "❌ <b>Gagal menarik data dari Google Sheets.</b>\n"
            f"Detail: <code>{html.escape(str(exc)[:200])}</code>"
        )


@router.message(Command("detail"))
async def cmd_detail(message: Message, command: CommandObject) -> None:
    """Show itemized transactions filtered by type, category, or keyword for current month."""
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

    period = _parse_period_arg(None)
    assert period is not None
    year, month = period
    period_label = f"{year:04d}-{month:02d}"
    user_id = message.from_user.id if message.from_user else 0

    monthly_txs = await get_transactions_by_month(user_id, year, month)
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
async def cmd_sync(message: Message) -> None:
    """Batch-sync all unsynced local transactions to Google Sheets."""
    user_id = message.from_user.id if message.from_user else 0
    unsynced = await get_unsynced_transactions(telegram_user_id=user_id)

    if not unsynced:
        await message.answer("✅ Semua transaksi Anda sudah tersinkronisasi dengan Google Sheets.")
        return

    status_msg = await message.answer(
        f"⏳ Menyinkronkan <b>{len(unsynced)}</b> transaksi ke Google Sheets..."
    )

    try:
        synced_count = await sync_transactions_to_sheets(unsynced)
        await status_msg.edit_text(
            f"✅ Berhasil menyinkronkan <b>{synced_count}</b> dari "
            f"<b>{len(unsynced)}</b> transaksi ke Google Sheets."
        )
    except Exception as exc:
        logger.error("Manual /sync failed for user %s: %s", user_id, exc)
        await status_msg.edit_text(
            "❌ <b>Sinkronisasi gagal.</b>\n"
            "Pastikan koneksi internet, <code>credentials.json</code>, dan "
            "<code>GOOGLE_SPREADSHEET_ID</code> sudah dikonfigurasi dengan benar.\n"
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
async def cb_delete_single(callback: CallbackQuery) -> None:
    """Delete a single transaction from local SQLite via inline button."""
    raw_id = (callback.data or "").split(":", maxsplit=1)[1]
    if not raw_id.isdigit():
        await callback.answer("ID transaksi tidak valid.", show_alert=True)
        return

    tx_id = int(raw_id)
    user_id = callback.from_user.id
    deleted = await delete_transactions([tx_id], user_id)

    if not deleted:
        await callback.answer("Transaksi tidak ditemukan atau sudah dihapus.", show_alert=True)
        return

    tx = deleted[0]
    schedule_background_sheet_delete([tx])
    await callback.answer("Transaksi dihapus.")
    if callback.message:
        try:
            updated_markup = _remove_deleted_button_from_markup(
                callback.message.reply_markup, tx_id
            )
            await callback.message.edit_reply_markup(reply_markup=updated_markup)
        except Exception as exc:
            logger.debug("Could not update inline keyboard after delete: %s", exc)

        await callback.message.answer(
            f"🗑️ Transaksi <code>#{tx.id}</code> "
            f"(<b>{html.escape(tx.notes or tx.category)}</b> — {_format_rupiah(tx.amount)}) "
            "telah dihapus dari database lokal & sedang dihapus di Google Sheets."
        )


@router.callback_query(F.data.startswith("delall:"))
async def cb_delete_batch(callback: CallbackQuery) -> None:
    """Delete multiple transactions created from the same message."""
    raw_ids = (callback.data or "").split(":", maxsplit=1)[1]
    ids = [int(item) for item in raw_ids.split(",") if item.isdigit()]
    if not ids:
        await callback.answer("ID transaksi tidak valid.", show_alert=True)
        return

    user_id = callback.from_user.id
    deleted = await delete_transactions(ids, user_id)
    if not deleted:
        await callback.answer("Semua transaksi tersebut sudah dihapus.", show_alert=True)
        return

    schedule_background_sheet_delete(deleted)
    await callback.answer(f"{len(deleted)} transaksi dihapus.")
    if callback.message:
        try:
            await callback.message.edit_reply_markup(reply_markup=None)
        except Exception as exc:
            logger.debug("Could not clear inline keyboard after batch delete: %s", exc)

        await callback.message.answer(
            f"🗑️ Berhasil menghapus <b>{len(deleted)}</b> transaksi dari database lokal "
            "& sedang dihapus di Google Sheets."
        )


@router.message(F.photo)
async def handle_receipt_photo(message: Message, bot: Bot) -> None:
    """Download receipt photo, parse with Gemini Vision OCR, save locally, and sync."""
    if not message.photo:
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
    )

    if not parsed_items:
        await message.answer(
            "⚠️ Struk tidak dapat dibaca atau layanan OCR sedang tidak tersedia.\n"
            "Silakan kirim ulang foto yang lebih jelas atau ketik transaksi secara manual "
            "(contoh: <code>belanja indomaret 45rb</code>)."
        )
        return

    await _persist_and_confirm(message, parsed_items, used_fallback)


@router.message(F.voice | F.audio)
async def handle_voice_note(message: Message, bot: Bot) -> None:
    """Download Telegram voice note / audio and parse transactions with Gemini 2.5 Flash."""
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
    )

    if not parsed_items:
        await message.answer(
            "⚠️ Pesan suara tidak mengandung transaksi yang jelas atau layanan AI sedang tidak tersedia.\n"
            "Coba ucapkan lebih jelas (mis. <i>\"beli kopi 25 ribu dan parkir 2 ribu\"</i>) "
            "atau ketik transaksi secara manual."
        )
        return

    await _persist_and_confirm(message, parsed_items, used_fallback=False)


@router.message(F.text & ~F.text.startswith("/"))
async def handle_free_text(message: Message) -> None:
    """Handle natural financial questions or parse free-form transaction messages."""
    text = (message.text or "").strip()
    if not text:
        return

    # If the user asks a question about their finances, answer from local SQLite data
    if is_financial_question(text):
        period = _parse_period_arg(None)
        assert period is not None
        year, month = period
        period_label = f"{year:04d}-{month:02d}"
        user_id = message.from_user.id if message.from_user else 0
        monthly_txs = await get_transactions_by_month(user_id, year, month)
        answer = await answer_financial_question(text, monthly_txs, period_label)
        await message.answer(html.escape(answer))
        return

    parsed_items, used_fallback = await parse_text_transactions(text)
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

    await _persist_and_confirm(message, parsed_items, used_fallback)
