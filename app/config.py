"""Настройки из окружения. Секреты приходят только через .env и каталог secrets."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=None, extra="ignore")

    bot_token: str = Field(default="", alias="BOT_TOKEN")
    owner_telegram_id: int = Field(default=0, alias="OWNER_TELEGRAM_ID")
    database_url: str = Field(
        default="postgresql+asyncpg://coach:coach@coach-db:5432/coach", alias="DATABASE_URL"
    )
    timezone: str = Field(default="Europe/Moscow", alias="COACH_TZ")

    secrets_dir: Path = Field(default=Path("/secrets"), alias="SECRETS_DIR")
    bootstrap_path: Path = Field(default=Path("/private/coach.bootstrap.yaml"), alias="BOOTSTRAP_PATH")

    # Стартовые флаги. Всё внешнее по умолчанию выключено; включается командой владельца
    # или переменной окружения и хранится в preferences.
    delivery_mode: str = Field(default="off", alias="DELIVERY_MODE")  # off | log | on
    model_enabled: bool = Field(default=False, alias="MODEL_ENABLED")
    garmin_enabled: bool = Field(default=False, alias="GARMIN_ENABLED")
    garmin_write_enabled: bool = Field(default=False, alias="GARMIN_WRITE_ENABLED")

    model_daily_budget: int = Field(default=30, alias="MODEL_DAILY_BUDGET")
    model_slug: str = Field(default="", alias="MODEL_SLUG")  # пусто — выбрать из /v1/models
    paid_api_enabled: bool = Field(default=False, alias="PAID_API_ENABLED")

    garmin_mcp_url: str = Field(default="https://garmin.geekist.co/mcp", alias="GARMIN_MCP_URL")

    @field_validator("owner_telegram_id", "model_daily_budget", "model_enabled", "garmin_enabled",
                     "garmin_write_enabled", "paid_api_enabled", "delivery_mode", mode="before")
    @classmethod
    def _empty_is_default(cls, v: object, info: object) -> object:
        """Пустая строка в .env (`OWNER_TELEGRAM_ID=`) означает «не задано», а не ошибку."""
        if isinstance(v, str) and not v.strip():
            defaults = {"owner_telegram_id": 0, "model_daily_budget": 30, "delivery_mode": "off"}
            return defaults.get(getattr(info, "field_name", ""), False)
        return v

    @property
    def openai_credentials_path(self) -> Path:
        return self.secrets_dir / "openai-credentials.json"

    @property
    def openai_host_id_path(self) -> Path:
        return self.secrets_dir / "openai-host-id"

    @property
    def garmin_credentials_path(self) -> Path:
        return self.secrets_dir / "geekist-credentials.json"


@lru_cache
def get_settings() -> Settings:
    return Settings()
