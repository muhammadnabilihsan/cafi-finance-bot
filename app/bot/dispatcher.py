"""Setup aiogram v3 Bot, Dispatcher, and access-control middleware."""

import logging
from typing import Any, Awaitable, Callable

from aiogram import BaseMiddleware, Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.types import CallbackQuery, Message, TelegramObject

from app.bot.handlers import router
from app.config import get_settings

logger = logging.getLogger(__name__)


class AllowedUserMiddleware(BaseMiddleware):
    """Restrict bot access to ALLOWED_TELEGRAM_IDS when configured in .env."""

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        settings = get_settings()
        allowed_ids = settings.allowed_user_ids

        if allowed_ids:
            user = getattr(event, "from_user", None)
            user_id = user.id if user else None
            if user_id not in allowed_ids:
                logger.warning("Unauthorized access attempt from telegram_user_id=%s", user_id)
                if isinstance(event, Message):
                    await event.answer(
                        "⛔ Akses ditolak. ID Telegram Anda belum terdaftar di CAFI."
                    )
                elif isinstance(event, CallbackQuery):
                    await event.answer("⛔ Akses ditolak.", show_alert=True)
                return None

        return await handler(event, data)


def create_bot() -> Bot:
    """Create configured aiogram Bot instance."""
    settings = get_settings()
    if not settings.telegram_bot_token:
        raise RuntimeError(
            "TELEGRAM_BOT_TOKEN belum diisi. Mohon lengkapi file .env terlebih dahulu."
        )
    return Bot(
        token=settings.telegram_bot_token,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )


def create_dispatcher() -> Dispatcher:
    """Create aiogram Dispatcher with middleware and routers registered."""
    dp = Dispatcher()
    auth_middleware = AllowedUserMiddleware()
    dp.message.middleware(auth_middleware)
    dp.callback_query.middleware(auth_middleware)
    dp.include_router(router)
    return dp
