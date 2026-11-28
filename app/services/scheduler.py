"""Lightweight asyncio scheduler for daily reminders and weekly financial summaries."""

import asyncio
import html
import logging
from collections import defaultdict
from datetime import date, datetime, timedelta
from typing import Optional
from zoneinfo import ZoneInfo

from aiogram import Bot

from app.config import get_settings
from app.database import get_distinct_user_ids, get_transactions_by_date_range
from app.models import TransactionType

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


def _now_in_tz() -> datetime:
    settings = get_settings()
    try:
        return datetime.now(ZoneInfo(settings.timezone))
    except Exception:
        return datetime.now()


async def _resolve_target_user_ids() -> list[int]:
    """Return allowed Telegram user IDs, or distinct DB user IDs if whitelist is empty."""
    settings = get_settings()
    if settings.allowed_user_ids:
        return sorted(settings.allowed_user_ids)
    return await get_distinct_user_ids()


async def send_daily_reminders(bot: Bot, today: date) -> int:
    """Send daily reminder or quick daily wrap-up to all target users."""
    user_ids = await _resolve_target_user_ids()
    sent = 0
    for uid in user_ids:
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
            sent += 1
        except Exception as exc:
            logger.warning("Failed to send daily reminder to user %s: %s", uid, exc)
    return sent


async def send_weekly_summaries(bot: Bot, today: date) -> int:
    """Send 7-day rolling financial summary to all target users."""
    user_ids = await _resolve_target_user_ids()
    start_date = today - timedelta(days=6)
    sent = 0

    for uid in user_ids:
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
            sent += 1
        except Exception as exc:
            logger.warning("Failed to send weekly summary to user %s: %s", uid, exc)
    return sent


async def _scheduler_loop(bot: Bot) -> None:
    """Background loop waking every 30s to trigger daily reminders and weekly summaries."""
    settings = get_settings()
    daily_hm = _parse_hhmm(settings.daily_reminder_time)
    weekly_hm = _parse_hhmm(settings.weekly_summary_time)
    weekly_day = _WEEKDAY_MAP.get(settings.weekly_summary_day.strip().lower(), 6)

    last_daily_date: Optional[date] = None
    last_weekly_date: Optional[date] = None

    logger.info(
        "Scheduler started (TZ=%s, daily=%s, weekly=%s %s)",
        settings.timezone,
        settings.daily_reminder_time or "off",
        settings.weekly_summary_day,
        settings.weekly_summary_time or "off",
    )

    while True:
        try:
            now = _now_in_tz()
            today = now.date()

            if daily_hm and (now.hour, now.minute) == daily_hm and last_daily_date != today:
                last_daily_date = today
                await send_daily_reminders(bot, today)

            if (
                weekly_hm
                and now.weekday() == weekly_day
                and (now.hour, now.minute) == weekly_hm
                and last_weekly_date != today
            ):
                last_weekly_date = today
                await send_weekly_summaries(bot, today)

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
