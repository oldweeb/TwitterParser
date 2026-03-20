from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator


class MonitoredAccount(BaseModel):
    model_config = ConfigDict(extra="forbid")

    username: str
    target_chat_id: str
    keywords: list[str] = Field(default_factory=list)
    enabled: bool = True

    @field_validator("username")
    @classmethod
    def normalize_username(cls, value: str) -> str:
        normalized = value.strip().lstrip("@").lower()
        if not normalized:
            raise ValueError("Twitter username is required.")
        if not normalized.replace("_", "").isalnum():
            raise ValueError(
                "Twitter username may contain only letters, numbers, and underscores."
            )
        return normalized

    @field_validator("target_chat_id", mode="before")
    @classmethod
    def normalize_chat_id(cls, value: Any) -> str:
        text = str(value).strip()
        if not text:
            raise ValueError("Telegram target chat id is required.")
        return text

    @field_validator("keywords", mode="before")
    @classmethod
    def normalize_keywords(cls, value: Any) -> list[str]:
        if value in (None, "", []):
            return []
        if isinstance(value, str):
            items = [part.strip() for part in value.split(",")]
        elif isinstance(value, list):
            items = [str(part).strip() for part in value]
        else:
            raise ValueError("Keywords must be a comma-separated string or a list.")

        cleaned: list[str] = []
        seen: set[str] = set()
        for item in items:
            if not item:
                continue
            lowered = item.casefold()
            if lowered in seen:
                continue
            seen.add(lowered)
            cleaned.append(item)
        return cleaned


class TwitterUserProfile(BaseModel):
    model_config = ConfigDict(extra="forbid")

    user_id: str
    username: str
    display_name: str


class TweetPost(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    text: str
    username: str
    display_name: str
    created_at: datetime | None = None

    @property
    def url(self) -> str:
        return f"https://x.com/{self.username}/status/{self.id}"


class AppSection(BaseModel):
    model_config = ConfigDict(extra="forbid")

    polling_interval_seconds: int = 60
    log_level: str = "INFO"

    @field_validator("polling_interval_seconds")
    @classmethod
    def validate_polling_interval(cls, value: int) -> int:
        if value <= 0:
            raise ValueError("Polling interval must be greater than zero.")
        return value

    @field_validator("log_level")
    @classmethod
    def normalize_log_level(cls, value: str) -> str:
        level = value.strip().upper()
        if level not in {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}:
            raise ValueError("Invalid log level.")
        return level


class TelegramSection(BaseModel):
    model_config = ConfigDict(extra="forbid")

    bot_token: str
    admin_user_ids: list[int]
    admin_channel_id: str

    @field_validator("bot_token")
    @classmethod
    def validate_bot_token(cls, value: str) -> str:
        token = value.strip()
        if not token:
            raise ValueError("Telegram bot token is required.")
        return token

    @field_validator("admin_user_ids")
    @classmethod
    def validate_admin_user_ids(cls, value: list[int]) -> list[int]:
        if not value:
            raise ValueError("At least one Telegram admin user id is required.")
        return value

    @field_validator("admin_channel_id", mode="before")
    @classmethod
    def normalize_admin_channel_id(cls, value: Any) -> str:
        text = str(value).strip()
        if not text:
            raise ValueError("Telegram admin channel id is required.")
        return text


class TwitterSection(BaseModel):
    model_config = ConfigDict(extra="forbid")

    bearer_token: str
    base_url: str = "https://api.twitter.com"
    request_timeout_seconds: int = 30
    max_results_per_poll: int = 100
    repeated_failure_threshold: int = 3

    @field_validator("bearer_token")
    @classmethod
    def validate_bearer_token(cls, value: str) -> str:
        token = value.strip()
        if not token:
            raise ValueError("Twitter/X bearer token is required.")
        return token

    @field_validator("request_timeout_seconds")
    @classmethod
    def validate_request_timeout(cls, value: int) -> int:
        if value <= 0:
            raise ValueError("Twitter request timeout must be greater than zero.")
        return value

    @field_validator("max_results_per_poll")
    @classmethod
    def validate_max_results(cls, value: int) -> int:
        if value <= 0 or value > 500:
            raise ValueError("max_results_per_poll must be between 1 and 500.")
        return value

    @field_validator("repeated_failure_threshold")
    @classmethod
    def validate_failure_threshold(cls, value: int) -> int:
        if value <= 0:
            raise ValueError("repeated_failure_threshold must be greater than zero.")
        return value


class StorageSection(BaseModel):
    model_config = ConfigDict(extra="forbid")

    accounts_file: Path
    state_file: Path


class LoggingSection(BaseModel):
    model_config = ConfigDict(extra="forbid")

    log_dir: Path
    rotation: str = "1 day"
    retention: str = "2 days"


class AppConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    app: AppSection
    telegram: TelegramSection
    twitter: TwitterSection
    storage: StorageSection
    logging: LoggingSection

    def redacted_summary(self) -> dict[str, Any]:
        return {
            "polling_interval_seconds": self.app.polling_interval_seconds,
            "log_level": self.app.log_level,
            "telegram_admin_user_ids": self.telegram.admin_user_ids,
            "telegram_admin_channel_id": self.telegram.admin_channel_id,
            "twitter_base_url": self.twitter.base_url,
            "twitter_max_results_per_poll": self.twitter.max_results_per_poll,
            "accounts_file": str(self.storage.accounts_file),
            "state_file": str(self.storage.state_file),
            "log_dir": str(self.logging.log_dir),
        }

