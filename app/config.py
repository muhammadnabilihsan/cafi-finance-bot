"""Application configuration loaded from environment variables (.env)."""

from functools import lru_cache
from typing import Literal

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Application settings managed by pydantic-settings."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Telegram Bot
    telegram_bot_token: str = ""
    admin_telegram_ids: str = ""
    allowed_telegram_ids: str = ""
    bot_mode: Literal["polling", "webhook"] = "polling"

    # Webhook (used when BOT_MODE=webhook)
    webhook_url: str = ""
    webhook_path: str = "/webhook"
    webhook_secret: str = ""
    host: str = "0.0.0.0"
    port: int = 8000

    # Multi-Tenant Database Directory (master.db & tenants/user_<id>.db)
    data_dir: str = "data"
    # Legacy single-DB URL (kept for backwards compatibility & migration script default)
    database_url: str = "sqlite:///./cafi_finance.db"

    # Gemini AI (google-genai)
    gemini_api_key: str = ""
    gemini_model: str = "gemini-3.5-flash-lite"

    # Google Sheets (gspread Service Account)
    google_credentials_file: str = "credentials.json"
    google_spreadsheet_id: str = ""
    google_sheet_name: str = "Transaksi"

    # App preferences
    timezone: str = "Asia/Makassar"
    log_level: str = "INFO"

    # Automated Reminders & Weekly Summary Scheduler
    enable_scheduler: bool = True
    daily_reminder_time: str = "21:00"
    weekly_summary_day: str = "sun"
    weekly_summary_time: str = "20:00"

    @field_validator("bot_mode", mode="before")
    @classmethod
    def normalize_bot_mode(cls, value: str) -> str:
        if isinstance(value, str):
            return value.strip().lower()
        return value

    @staticmethod
    def _parse_id_list(raw_ids: str) -> list[int]:
        """Parse comma-separated Telegram user IDs preserving order without duplicates."""
        if not raw_ids or not raw_ids.strip():
            return []
        ids: list[int] = []
        seen: set[int] = set()
        for raw in raw_ids.split(","):
            item = raw.strip()
            if item.isdigit():
                uid = int(item)
                if uid not in seen:
                    seen.add(uid)
                    ids.append(uid)
        return ids

    @property
    def allowed_user_ids_ordered(self) -> list[int]:
        """Parse ALLOWED_TELEGRAM_IDS preserving original order."""
        return self._parse_id_list(self.allowed_telegram_ids)

    @property
    def allowed_user_ids(self) -> set[int]:
        """Parse comma-separated Telegram user IDs into a set of integers."""
        return set(self.allowed_user_ids_ordered)

    @property
    def admin_user_ids(self) -> list[int]:
        """Parse ADMIN_TELEGRAM_IDS; fallback to first ALLOWED_TELEGRAM_IDS if empty."""
        admins = self._parse_id_list(self.admin_telegram_ids)
        if admins:
            return admins
        allowed = self.allowed_user_ids_ordered
        return [allowed[0]] if allowed else []

    @property
    def full_webhook_url(self) -> str:
        """Return full webhook endpoint URL."""
        if not self.webhook_url:
            return ""
        base = self.webhook_url.rstrip("/")
        path = self.webhook_path if self.webhook_path.startswith("/") else f"/{self.webhook_path}"
        return f"{base}{path}"


@lru_cache
def get_settings() -> Settings:
    """Return cached Settings instance."""
    return Settings()
