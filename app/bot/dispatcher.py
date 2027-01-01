"""Setup aiogram v3 Bot, Dispatcher, and centralized multi-tenant auth middleware."""

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode

from app.bot.handlers import TenantAuthMiddleware, router
from app.config import get_settings

# Backwards-compatible alias
AllowedUserMiddleware = TenantAuthMiddleware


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
    """Create aiogram Dispatcher with multi-tenant auth middleware and routers registered."""
    dp = Dispatcher()
    auth_middleware = TenantAuthMiddleware()
    dp.message.middleware(auth_middleware)
    dp.callback_query.middleware(auth_middleware)
    dp.include_router(router)
    return dp
