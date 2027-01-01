"""FastAPI application and dual-mode (polling / webhook) entrypoint for CAFI."""

import asyncio
import hmac
import logging
from contextlib import asynccontextmanager
from typing import Optional

import uvicorn
from aiogram import Bot, Dispatcher
from aiogram.types import Update
from fastapi import FastAPI, Header, HTTPException, Request, status

from app.bot.dispatcher import create_bot, create_dispatcher
from app.config import get_settings
from app.database import dispose_all_engines, init_master_db, seed_admin_users
from app.services.scheduler import start_scheduler

settings = get_settings()

logging.basicConfig(
    level=getattr(logging, settings.log_level.upper(), logging.INFO),
    format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
)
logger = logging.getLogger("cafi.main")

_bot: Optional[Bot] = None
_dp: Optional[Dispatcher] = None


def _get_bot_and_dp() -> tuple[Bot, Dispatcher]:
    """Lazily initialize singleton Bot and Dispatcher instances."""
    global _bot, _dp
    if _bot is None:
        _bot = create_bot()
    if _dp is None:
        _dp = create_dispatcher()
    return _bot, _dp


async def _startup_databases() -> None:
    """Initialize master.db and auto-seed admin user(s) when users table is empty."""
    await asyncio.to_thread(init_master_db)
    seeded = await seed_admin_users()
    if seeded:
        admin_ids = [u.telegram_user_id for u in seeded]
        logger.info("Master DB initialized & auto-seeded %d admin(s): %s", len(seeded), admin_ids)
    else:
        logger.info("Master DB initialized (existing users retained).")


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Manage FastAPI startup and shutdown lifecycle (DB init, seed, scheduler & webhook)."""
    await _startup_databases()

    bot: Optional[Bot] = None
    scheduler_task: Optional[asyncio.Task] = None
    if settings.bot_mode == "webhook":
        bot, _ = _get_bot_and_dp()
        webhook_url = settings.full_webhook_url
        if webhook_url:
            await bot.set_webhook(
                url=webhook_url,
                secret_token=settings.webhook_secret or None,
                drop_pending_updates=False,
            )
            logger.info("Telegram webhook registered at %s", webhook_url)
        else:
            logger.warning("BOT_MODE=webhook but WEBHOOK_URL is empty; skipping set_webhook.")
        scheduler_task = start_scheduler(bot)

    try:
        yield
    finally:
        if scheduler_task is not None:
            scheduler_task.cancel()
            try:
                await scheduler_task
            except asyncio.CancelledError:
                pass
        if bot is not None:
            await bot.session.close()
            logger.info("Telegram bot session closed.")
        dispose_all_engines()


app = FastAPI(
    title="CAFI - Catatan Finansial Bot API",
    version="2.0.0",
    lifespan=lifespan,
)


@app.get("/health")
async def health_check() -> dict[str, str]:
    """Health check endpoint for monitoring and container probes."""
    return {
        "status": "ok",
        "app": "CAFI",
        "bot_mode": settings.bot_mode,
    }


_webhook_route = (
    settings.webhook_path
    if settings.webhook_path.startswith("/")
    else f"/{settings.webhook_path}"
)


@app.post(_webhook_route)
async def telegram_webhook(
    request: Request,
    x_telegram_bot_api_secret_token: Optional[str] = Header(default=None),
) -> dict[str, bool]:
    """Receive and process incoming Telegram updates via webhook."""
    expected_secret = settings.webhook_secret
    if expected_secret:
        if not x_telegram_bot_api_secret_token or not hmac.compare_digest(
            x_telegram_bot_api_secret_token, expected_secret
        ):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Invalid Telegram webhook secret token.",
            )

    payload = await request.json()
    bot, dp = _get_bot_and_dp()
    update = Update.model_validate(payload, context={"bot": bot})
    await dp.feed_webhook_update(bot, update)
    return {"ok": True}


async def run_polling() -> None:
    """Start the bot in long-polling mode for local development."""
    await _startup_databases()
    bot, dp = _get_bot_and_dp()
    scheduler_task = start_scheduler(bot)
    try:
        await bot.delete_webhook(drop_pending_updates=False)
        logger.info("Starting CAFI Telegram Bot in POLLING mode...")
        await dp.start_polling(bot)
    finally:
        if scheduler_task is not None:
            scheduler_task.cancel()
            try:
                await scheduler_task
            except asyncio.CancelledError:
                pass
        await bot.session.close()
        dispose_all_engines()
        logger.info("Polling stopped and bot session closed.")


def main() -> None:
    """Entrypoint selector based on BOT_MODE environment variable."""
    if settings.bot_mode == "webhook":
        logger.info(
            "Starting CAFI in WEBHOOK mode on %s:%s",
            settings.host,
            settings.port,
        )
        uvicorn.run(
            "app.main:app",
            host=settings.host,
            port=settings.port,
            reload=False,
        )
    else:
        asyncio.run(run_polling())


if __name__ == "__main__":
    main()
