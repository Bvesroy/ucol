"""Configuration, secret redaction, and logging setup for the agent runtime."""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any, Literal

from dotenv import load_dotenv
from pydantic import BaseModel, Field, field_validator

_TRUE_VALUES = {"1", "true", "yes", "on"}
_FALSE_VALUES = {"0", "false", "no", "off", ""}


def _parse_bool(value: Any, *, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return bool(value)
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in _TRUE_VALUES:
            return True
        if normalized in _FALSE_VALUES:
            return False
    raise ValueError(f"Invalid boolean value: {value!r}")


class AgentRuntimeSettings(BaseModel):
    """Runtime settings for the Phase 1 agent runtime and Telegram gateway."""

    backend_url: str = "http://127.0.0.1:8000"
    internal_api_token: str = ""
    telegram_bot_token: str = ""
    telegram_allowed_user_ids: list[int] = Field(default_factory=list)
    telegram_user_roles: dict[int, str] = Field(default_factory=dict)

    llm_provider: Literal["ollama", "openrouter", "auto"] = "ollama"
    allow_remote_fallback: bool = False

    ollama_base_url: str = "http://localhost:11434"
    ollama_model: str = ""
    openrouter_api_key: str = ""
    openrouter_model: str = ""

    planner_model: str = ""
    lookup_model: str = ""

    request_timeout_seconds: float = Field(default=30.0, gt=0)
    max_retries: int = Field(default=2, ge=0)
    max_revision_cycles: int = Field(default=2, ge=0)
    max_json_correction_attempts: int = Field(default=1, ge=0)
    log_level: str = "INFO"

    # Phase 2 execution & orchestration settings
    orchestrator_db_path: str = "data/orchestrator.db"
    max_concurrent_executions: int = Field(default=3, ge=1)
    watchdog_heartbeat_timeout_sec: float = Field(default=30.0, gt=0)
    watchdog_task_timeout_sec: float = Field(default=300.0, gt=0)
    max_execution_retries: int = Field(default=2, ge=0)
    retry_base_delay_sec: float = Field(default=1.0, ge=0)
    max_replan_cycles: int = Field(default=2, ge=0)
    rate_limit_per_minute: int = Field(default=30, ge=1)
    plane_enabled: bool = False
    n8n_enabled: bool = False

    # Phase 3 repository workspace, queue, outbox, Plane & n8n settings
    plane_api_url: str = ""
    plane_api_token: str = ""
    plane_workspace_slug: str = ""
    plane_project_id: str = ""
    n8n_webhook_url: str = ""
    n8n_api_key: str = ""
    github_default_owner: str = ""
    approval_ttl_seconds: int = Field(default=3600, gt=0)
    queue_db_path: str = "data/queue.db"
    queue_lease_seconds: float = Field(default=60.0, gt=0)
    outbox_lease_seconds: float = Field(default=30.0, gt=0)
    queue_poll_interval_sec: float = Field(default=1.0, gt=0)
    outbox_max_retries: int = Field(default=3, ge=0)
    max_concurrent_runs: int = Field(default=3, ge=1)

    @field_validator("backend_url", "ollama_base_url", "plane_api_url", "n8n_webhook_url", mode="before")
    @classmethod
    def _strip_trailing_slash(cls, value: Any) -> str:
        if value is None:
            return ""
        return str(value).strip().rstrip("/")

    @field_validator("telegram_allowed_user_ids", mode="before")
    @classmethod
    def _parse_allowed_user_ids(cls, value: Any) -> list[int]:
        if value is None or value == "":
            return []
        if isinstance(value, str):
            raw_items = [part.strip() for part in value.split(",")]
            return [int(part) for part in raw_items if part]
        if isinstance(value, (list, tuple, set)):
            result: list[int] = []
            for item in value:
                if item is None or (isinstance(item, str) and not item.strip()):
                    continue
                result.append(int(item))
            return result
        raise ValueError(
            "telegram_allowed_user_ids must be a comma-separated string or list of integers"
        )

    @field_validator("telegram_user_roles", mode="before")
    @classmethod
    def _parse_user_roles(cls, value: Any) -> dict[int, str]:
        if value is None or value == "":
            return {}
        if isinstance(value, dict):
            return {
                int(k): str(v).strip().lower()
                for k, v in value.items()
                if str(k).strip() and str(v).strip()
            }
        if isinstance(value, str):
            roles: dict[int, str] = {}
            for part in value.split(","):
                item = part.strip()
                if not item:
                    continue
                if ":" not in item:
                    raise ValueError(
                        f"Invalid telegram_user_roles entry {item!r}; expected '<user_id>:<role>'"
                    )
                raw_uid, raw_role = item.split(":", 1)
                uid_str = raw_uid.strip()
                role_str = raw_role.strip().lower()
                if not uid_str or not role_str:
                    raise ValueError(
                        f"Invalid telegram_user_roles entry {item!r}; expected '<user_id>:<role>'"
                    )
                roles[int(uid_str)] = role_str
            return roles
        raise ValueError(
            "telegram_user_roles must be a comma-separated 'user_id:role' string or dict"
        )

    @field_validator("llm_provider", mode="before")
    @classmethod
    def _normalize_llm_provider(cls, value: Any) -> str:
        if value is None or str(value).strip() == "":
            return "ollama"
        return str(value).strip().lower()

    @field_validator("allow_remote_fallback", "plane_enabled", "n8n_enabled", mode="before")
    @classmethod
    def _parse_bool_flags(cls, value: Any) -> bool:
        return _parse_bool(value, default=False)


def load_settings(
    env_file: str | Path | None = None,
    *,
    load_dotenv_file: bool = True,
) -> AgentRuntimeSettings:
    """Load AgentRuntimeSettings from environment variables (and optional .env file)."""
    if load_dotenv_file:
        if env_file is not None:
            load_dotenv(dotenv_path=env_file, override=False)
        else:
            for candidate in (Path(".env.agent"), Path(".env")):
                if candidate.is_file():
                    load_dotenv(dotenv_path=candidate, override=False)
                    break

    raw: dict[str, Any] = {}
    env_mapping = {
        "BACKEND_URL": "backend_url",
        "INTERNAL_API_TOKEN": "internal_api_token",
        "TELEGRAM_BOT_TOKEN": "telegram_bot_token",
        "TELEGRAM_ALLOWED_USER_IDS": "telegram_allowed_user_ids",
        "TELEGRAM_USER_ROLES": "telegram_user_roles",
        "LLM_PROVIDER": "llm_provider",
        "ALLOW_REMOTE_FALLBACK": "allow_remote_fallback",
        "OLLAMA_BASE_URL": "ollama_base_url",
        "OLLAMA_MODEL": "ollama_model",
        "OPENROUTER_API_KEY": "openrouter_api_key",
        "OPENROUTER_MODEL": "openrouter_model",
        "PLANNER_MODEL": "planner_model",
        "LOOKUP_MODEL": "lookup_model",
        "REQUEST_TIMEOUT_SECONDS": "request_timeout_seconds",
        "MAX_RETRIES": "max_retries",
        "MAX_REVISION_CYCLES": "max_revision_cycles",
        "MAX_JSON_CORRECTION_ATTEMPTS": "max_json_correction_attempts",
        "LOG_LEVEL": "log_level",
        "ORCHESTRATOR_DB_PATH": "orchestrator_db_path",
        "MAX_CONCURRENT_EXECUTIONS": "max_concurrent_executions",
        "WATCHDOG_HEARTBEAT_TIMEOUT_SEC": "watchdog_heartbeat_timeout_sec",
        "WATCHDOG_TASK_TIMEOUT_SEC": "watchdog_task_timeout_sec",
        "MAX_EXECUTION_RETRIES": "max_execution_retries",
        "RETRY_BASE_DELAY_SEC": "retry_base_delay_sec",
        "MAX_REPLAN_CYCLES": "max_replan_cycles",
        "RATE_LIMIT_PER_MINUTE": "rate_limit_per_minute",
        "PLANE_ENABLED": "plane_enabled",
        "N8N_ENABLED": "n8n_enabled",
        "PLANE_API_URL": "plane_api_url",
        "PLANE_API_TOKEN": "plane_api_token",
        "PLANE_WORKSPACE_SLUG": "plane_workspace_slug",
        "PLANE_PROJECT_ID": "plane_project_id",
        "N8N_WEBHOOK_URL": "n8n_webhook_url",
        "N8N_API_KEY": "n8n_api_key",
        "GITHUB_DEFAULT_OWNER": "github_default_owner",
        "APPROVAL_TTL_SECONDS": "approval_ttl_seconds",
        "QUEUE_DB_PATH": "queue_db_path",
        "QUEUE_LEASE_SECONDS": "queue_lease_seconds",
        "OUTBOX_LEASE_SECONDS": "outbox_lease_seconds",
        "QUEUE_POLL_INTERVAL_SEC": "queue_poll_interval_sec",
        "OUTBOX_MAX_RETRIES": "outbox_max_retries",
        "MAX_CONCURRENT_RUNS": "max_concurrent_runs",
    }

    for env_key, field_name in env_mapping.items():
        if env_key in os.environ:
            raw[field_name] = os.environ[env_key]

    return AgentRuntimeSettings(**raw)


def redact_secrets(text: str, settings: AgentRuntimeSettings | None = None) -> str:
    """Replace configured secret tokens in text with '[REDACTED]'."""
    if not text or settings is None:
        return text

    secrets = [
        settings.internal_api_token,
        settings.telegram_bot_token,
        settings.openrouter_api_key,
        settings.plane_api_token,
        settings.n8n_api_key,
    ]
    # Replace longest secrets first to avoid partial-match artifacts.
    unique_secrets = sorted({s for s in secrets if s}, key=len, reverse=True)
    redacted = text
    for secret in unique_secrets:
        redacted = redacted.replace(secret, "[REDACTED]")
    return redacted


class _SecretRedactionFilter(logging.Filter):
    """Logging filter that redacts configured secrets from log messages."""

    def __init__(self, settings: AgentRuntimeSettings) -> None:
        super().__init__()
        self._settings = settings

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            rendered = record.getMessage()
        except Exception:
            rendered = str(record.msg)
        redacted = redact_secrets(rendered, self._settings)
        if redacted != rendered:
            record.msg = redacted
            record.args = ()
        return True


def configure_logging(
    level: str | int | None = None,
    settings: AgentRuntimeSettings | None = None,
) -> None:
    """Configure structured runtime logging with safe defaults and secret redaction."""
    resolved_level: str | int = level if level is not None else (
        settings.log_level if settings is not None else "INFO"
    )
    if isinstance(resolved_level, str):
        resolved_level = getattr(logging, resolved_level.upper(), logging.INFO)

    logging.basicConfig(
        level=resolved_level,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
        force=True,
    )

    # Prevent HTTP client libraries from logging Authorization headers or bot-token URLs.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)

    if settings is not None:
        root_logger = logging.getLogger()
        redaction_filter = _SecretRedactionFilter(settings)
        for handler in root_logger.handlers:
            handler.addFilter(redaction_filter)
