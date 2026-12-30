"""Application configuration loaded from environment variables and .env."""

from functools import lru_cache
import json
from typing import Annotated, Any

from pydantic import field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict


class Settings(BaseSettings):
    """Runtime settings for the backend service."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_env: str = "development"
    app_host: str = "127.0.0.1"
    app_port: int = 8000
    database_url: str = "sqlite:///./data/agent.db"
    internal_api_token: str = "replace_me"
    cors_origins: Annotated[list[str], NoDecode] = [
        "http://localhost:3000",
        "http://127.0.0.1:3000",
    ]
    max_input_length: int = 10000
    max_message_length: int = 4000
    log_level: str = "INFO"

    @field_validator("cors_origins", mode="before")
    @classmethod
    def _parse_cors_origins(cls, value: Any) -> list[str]:
        if isinstance(value, list):
            return [str(item).strip() for item in value if str(item).strip()]
        if isinstance(value, str):
            raw = value.strip()
            if not raw:
                return []
            if raw.startswith("["):
                parsed = json.loads(raw)
                if isinstance(parsed, list):
                    return [str(item).strip() for item in parsed if str(item).strip()]
            return [origin.strip() for origin in raw.split(",") if origin.strip()]
        raise ValueError("cors_origins must be a list of strings or a comma-separated string")

    @property
    def APP_ENV(self) -> str:
        return self.app_env

    @property
    def APP_HOST(self) -> str:
        return self.app_host

    @property
    def APP_PORT(self) -> int:
        return self.app_port

    @property
    def DATABASE_URL(self) -> str:
        return self.database_url

    @property
    def INTERNAL_API_TOKEN(self) -> str:
        return self.internal_api_token

    @property
    def CORS_ORIGINS(self) -> list[str]:
        return self.cors_origins

    @property
    def MAX_INPUT_LENGTH(self) -> int:
        return self.max_input_length

    @property
    def MAX_MESSAGE_LENGTH(self) -> int:
        return self.max_message_length

    @property
    def LOG_LEVEL(self) -> str:
        return self.log_level


@lru_cache
def get_settings() -> Settings:
    """Return cached application settings."""
    return Settings()
