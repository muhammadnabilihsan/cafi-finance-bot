"""Multi-tenant asyncio scheduler for per-user daily reminders and weekly summaries."""

import asyncio
import html
import logging
from collections import defaultdict
from datetime import date, datetime, timedelta
from typing import Callable, Optional
from zoneinfo import ZoneInfo

from aiogram import Bot

from app.config import get_settings
from app.database import get_active_reminder_users, get_transactions_by_date_range
from app.models import TransactionType, User

logger = logging.getLogger(__name__)

_WEEKDAY_MAP = {
    "mon": 0,
    "tue": 1,
    "wed": 2,
    "thu": 3,
    "fri": 4,
    "sat": 5,
    "sun": 6,
}


def _format_rupiah(amount: float) -> str:
    return f"Rp {int(round(amount)):,}".replace(",", ".")


def _parse_hhmm(raw: str) -> Optional[tuple[int, int]]:
    """Parse 'HH:MM' into (hour, minute) tuple, or None if disabled/invalid."""
    text = (raw or "").strip()
    if not text or ":" not in text:
        return None
    parts = text.split(":", maxsplit=1)
    if not (parts[0].isdigit() and parts[1].isdigit()):
        return None
    hour, minute = int(parts[0]), int(parts[1])
    if 0 <= hour <= 23 and 0 <= minute <= 59:
        return hour, minute
    return None


def _now_in_user_tz(tz_name: Optional[str]) -> datetime:
    """Return current datetime in the specified user timezone (fallback to settings/UTC)."""
    settings = get_settings()
    candidates = [
        (tz_name or "").strip(),
        (settings.timezone or "").strip(),
        "Asia/Makassar",
    ]
    for candidate in candidates:
        if not candidate:
            continue
        try:
            return datetime.now(ZoneInfo(candidate))
        except Exception:
            continue
    return datetime.now()


async def send_daily_reminder_for_user(bot: Bot, user: User, today: date) -> bool:
    """Send daily reminder or quick daily wrap-up to a single tenant user."""
    uid = user.telegram_user_id
    try:
        txs = await get_transactions_by_date_range(uid, today, today)
        if not txs:
            text = (
                "🔔 <b>Pengingat Harian CAFI</b>\n\n"
                "Belum ada transaksi yang tercatat hari ini.\n"
                "Ada pengeluaran atau pemasukan yang perlu dicatat? "
                "Cukup ketik, kirim foto struk, atau kirim voice note!"
            )
        else:
            expense = sum(
                tx.amount for tx in txs if tx.type == TransactionType.PENGELUARAN.value
            )
            income = sum(
                tx.amount for tx in txs if tx.type == TransactionType.PEMASUKAN.value
            )
            text = (
                f"🌙 <b>Ringkasan Hari Ini ({today.isoformat()})</b>\n\n"
                f"📝 Transaksi tercatat: <b>{len(txs)}</b>\n"
                f"🟢 Pemasukan  : <b>{_format_rupiah(income)}</b>\n"
                f"🔴 Pengeluaran: <b>{_format_rupiah(expense)}</b>\n\n"
                "<i>Ketik /rekap untuk ringkasan bulan berjalan.</i>"
            )
        await bot.send_message(chat_id=uid, text=text)
        return True
    except Exception as exc:
        logger.warning("Failed to send daily reminder to user %s: %s", uid, exc)
        return False


async def send_weekly_summary_for_user(bot: Bot, user: User, today: date) -> bool:
    """Send 7-day rolling financial summary to a single tenant user."""
    uid = user.telegram_user_id
    start_date = today - timedelta(days=6)
    try:
        txs = await get_transactions_by_date_range(uid, start_date, today)
        if not txs:
            text = (
                f"📅 <b>Rekap Mingguan ({start_date.isoformat()} s.d. {today.isoformat()})</b>\n\n"
                "Belum ada transaksi yang tercatat selama 7 hari terakhir."
            )
        else:
            income = 0.0
            expense = 0.0
            saving = 0.0
            expense_by_cat: dict[str, float] = defaultdict(float)

            for tx in txs:
                if tx.type == TransactionType.PEMASUKAN.value:
                    income += tx.amount
                elif tx.type == TransactionType.TABUNGAN.value:
                    saving += tx.amount
                else:
                    expense += tx.amount
                    expense_by_cat[tx.category] += tx.amount

            lines = [
                f"📅 <b>Rekap Mingguan ({start_date.isoformat()} s.d. {today.isoformat()})</b>",
                f"Total Transaksi: <b>{len(txs)}</b>\n",
                f"🟢 Pemasukan  : <b>{_format_rupiah(income)}</b>",
                f"🔴 Pengeluaran: <b>{_format_rupiah(expense)}</b>",
                f"🔵 Tabungan   : <b>{_format_rupiah(saving)}</b>",
            ]
            if expense_by_cat:
                top_cat, top_amt = max(expense_by_cat.items(), key=lambda kv: kv[1])
                lines.append(
                    f"\n🏆 Pengeluaran terbesar: <b>{html.escape(top_cat)}</b> "
                    f"({_format_rupiah(top_amt)})"
                )
            lines.append("\n<i>Gunakan /export untuk mengunduh laporan Excel lengkap.</i>")
            text = "\n".join(lines)

        await bot.send_message(chat_id=uid, text=text)
        return True
    except Exception as exc:
        logger.warning("Failed to send weekly summary to user %s: %s", uid, exc)
        return False


async def send_daily_reminders(bot: Bot, today: Optional[date] = None) -> int:
    """Send daily reminder or wrap-up to all active users with reminder_enabled=True."""
    users = await get_active_reminder_users()
    sent = 0
    for user in users:
        target_today = today or _now_in_user_tz(user.timezone).date()
        if await send_daily_reminder_for_user(bot, user, target_today):
            sent += 1
    return sent


async def send_weekly_summaries(bot: Bot, today: Optional[date] = None) -> int:
    """Send weekly summary to all active users with reminder_enabled=True."""
    users = await get_active_reminder_users()
    sent = 0
    for user in users:
        target_today = today or _now_in_user_tz(user.timezone).date()
        if await send_weekly_summary_for_user(bot, user, target_today):
            sent += 1
    return sent


async def run_scheduler_tick(
    bot: Bot,
    last_daily_sent: dict[int, date],
    last_weekly_sent: dict[int, date],
    now_provider: Optional[Callable[[Optional[str]], datetime]] = None,
) -> tuple[int, int]:
    """Evaluate per-user schedules for a single tick and send due reminders/summaries.

    Returns:
        Tuple of (daily_sent_count, weekly_sent_count).
    """
    settings = get_settings()
    daily_hm = _parse_hhmm(settings.daily_reminder_time)
    weekly_hm = _parse_hhmm(settings.weekly_summary_time)
    weekly_day = _WEEKDAY_MAP.get(settings.weekly_summary_day.strip().lower(), 6)
    clock = now_provider or _now_in_user_tz

    users = await get_active_reminder_users()
    daily_count = 0
    weekly_count = 0

    for user in users:
        uid = user.telegram_user_id
        user_now = clock(user.timezone)
        user_today = user_now.date()

        if daily_hm and (user_now.hour, user_now.minute) == daily_hm and last_daily_sent.get(uid) != user_today:
            last_daily_sent[uid] = user_today
            if await send_daily_reminder_for_user(bot, user, user_today):
                daily_count += 1

        if (
            weekly_hm
            and user_now.weekday() == weekly_day
            and (user_now.hour, user_now.minute) == weekly_hm
            and last_weekly_sent.get(uid) != user_today
        ):
            last_weekly_sent[uid] = user_today
            if await send_weekly_summary_for_user(bot, user, user_today):
                weekly_count += 1

    return daily_count, weekly_count


async def _scheduler_loop(bot: Bot) -> None:
    """Background loop waking every 30s to trigger per-user daily reminders & weekly summaries."""
    settings = get_settings()
    last_daily_sent: dict[int, date] = {}
    last_weekly_sent: dict[int, date] = {}

    logger.info(
        "Multi-tenant scheduler started (daily=%s, weekly=%s %s)",
        settings.daily_reminder_time or "off",
        settings.weekly_summary_day,
        settings.weekly_summary_time or "off",
    )

    while True:
        try:
            await run_scheduler_tick(bot, last_daily_sent, last_weekly_sent)
        except asyncio.CancelledError:
            logger.info("Scheduler loop cancelled cleanly.")
            raise
        except Exception as exc:
            logger.error("Unexpected error in scheduler loop: %s", exc)

        await asyncio.sleep(30)


def start_scheduler(bot: Bot) -> Optional[asyncio.Task]:
    """Start the background reminder/summary scheduler if enabled in settings."""
    settings = get_settings()
    if not settings.enable_scheduler:
        logger.info("Scheduler disabled via ENABLE_SCHEDULER=false.")
        return None
    return asyncio.create_task(_scheduler_loop(bot), name="cafi-scheduler")
