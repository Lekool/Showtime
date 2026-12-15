"""Application configuration loaded from environment / .env."""

from __future__ import annotations

from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Runtime settings for CurtainCall."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Storage
    db_path: Path = Path("data/curtaincall.db")
    timezone: str = "America/New_York"

    # Security & HTTP
    app_secret_token: str = "dev-secret-change-me"
    webhook_secret: str = "dev-webhook-secret-change-me"
    public_base_url: str = "http://localhost:8000"
    host: str = "0.0.0.0"
    port: int = 8000

    # Primary push notification channel (ntfy)
    ntfy_url: str = "https://ntfy.sh"
    ntfy_topic: str = ""
    ntfy_token: str = ""

    # Optional secondary notification channels
    pushover_user_key: str = ""
    pushover_app_token: str = ""
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""
    twilio_account_sid: str = ""
    twilio_auth_token: str = ""
    twilio_from_number: str = ""
    twilio_to_number: str = ""
    generic_webhook_url: str = ""

    # Optional TLS IMAP watchdog
    imap_host: str = ""
    imap_port: int = 993
    imap_username: str = ""
    imap_password: str = ""
    imap_folder: str = "INBOX"
    imap_poll_seconds: int = 30

    # Background jobs & parsers
    enable_scheduler: bool = True
    enable_live_enrichers: bool = False
    http_timeout_seconds: float = 15.0

    # Optional remote MCP proxy target (when MCP runs locally against a VPS container)
    curtaincall_server_url: str = ""
    curtaincall_api_token: str = ""
