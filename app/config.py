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
    allowed_telegram_ids: str = ""
    bot_mode: Literal["polling", "webhook"] = "polling"

    # Webhook (used when BOT_MODE=webhook)
    webhook_url: str = ""
    webhook_path: str = "/webhook"
    webhook_secret: str = ""
    host: str = "0.0.0.0"
    port: int = 8000

    # Database (SQLite by default, ready for PostgreSQL URL)
    database_url: str = "sqlite:///./cafi_finance.db"

    # Gemini AI (google-genai)
    gemini_api_key: str = ""
    gemini_model: str = "gemini-2.5-flash"

    # Google Sheets (gspread Service Account)
    google_credentials_file: str = "credentials.json"
    google_spreadsheet_id: str = ""
    google_sheet_name: str = "Transaksi"

    # App preferences
    timezone: str = "Asia/Jakarta"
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

    @property
    def allowed_user_ids(self) -> set[int]:
        """Parse comma-separated Telegram user IDs into a set of integers."""
        if not self.allowed_telegram_ids.strip():
            return set()
        ids: set[int] = set()
        for raw in self.allowed_telegram_ids.split(","):
            item = raw.strip()
            if item.isdigit():
                ids.add(int(item))
        return ids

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
