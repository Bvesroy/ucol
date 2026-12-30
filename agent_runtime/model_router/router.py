from __future__ import annotations

import asyncio
import logging
from typing import Any, Literal

from agent_runtime.agents.schemas import ModelSelectionMetadata
from agent_runtime.config import AgentRuntimeSettings, redact_secrets
from agent_runtime.model_router.ollama import OllamaProvider
from agent_runtime.model_router.openrouter import OpenRouterProvider
from agent_runtime.model_router.providers import (
    ChatMessage,
    LLMProvider,
    ProviderError,
    ProviderResponse,
)

logger = logging.getLogger(__name__)


class ModelRouter:
    """Routes planner and lookup LLM calls with local-first preference and guarded fallback."""

    def __init__(
        self,
        settings: AgentRuntimeSettings,
        ollama_provider: LLMProvider | None = None,
        openrouter_provider: LLMProvider | None = None,
        retry_backoff_seconds: float = 0.05,
    ) -> None:
        self._settings = settings
        self._ollama_provider = ollama_provider or OllamaProvider(
            base_url=settings.ollama_base_url
        )
        self._openrouter_provider = openrouter_provider or OpenRouterProvider(
            api_key=settings.openrouter_api_key
        )
        self._retry_backoff_seconds = max(0.0, retry_backoff_seconds)

    async def generate(
        self,
        stage: Literal["planner", "lookup"],
        messages: list[ChatMessage],
        json_schema: dict[str, Any] | None = None,
    ) -> tuple[ProviderResponse, ModelSelectionMetadata]:
        """Generate a completion for the given stage, returning response and selection metadata."""
        mode = self._settings.llm_provider

        if mode == "openrouter":
            model = self._resolve_model(stage, provider="openrouter")
            response = await self._call_with_retries(
                provider=self._openrouter_provider,
                provider_name="openrouter",
                model=model,
                messages=messages,
                json_schema=json_schema,
            )
            metadata = ModelSelectionMetadata(
                stage=stage,
                provider="openrouter",
                model=model,
                shared_model=self._is_shared_model("openrouter"),
                fallback_used=False,
            )
            return response, metadata

        # Local-first for "ollama" and "auto"
        try:
            ollama_model = self._resolve_model(stage, provider="ollama")
            response = await self._call_with_retries(
                provider=self._ollama_provider,
                provider_name="ollama",
                model=ollama_model,
                messages=messages,
                json_schema=json_schema,
            )
            metadata = ModelSelectionMetadata(
                stage=stage,
                provider="ollama",
                model=ollama_model,
                shared_model=self._is_shared_model("ollama"),
                fallback_used=False,
            )
            return response, metadata
        except ProviderError as ollama_err:
            if not self._can_fallback_to_openrouter():
                raise ollama_err

            logger.warning(
                "Local Ollama failed for stage=%s (%s); falling back to OpenRouter",
                stage,
                redact_secrets(str(ollama_err), self._settings),
            )
            fallback_model = self._settings.openrouter_model.strip()
            response = await self._call_with_retries(
                provider=self._openrouter_provider,
                provider_name="openrouter",
                model=fallback_model,
                messages=messages,
                json_schema=json_schema,
            )
            metadata = ModelSelectionMetadata(
                stage=stage,
                provider="openrouter",
                model=fallback_model,
                shared_model=True,
                fallback_used=True,
            )
            return response, metadata

    def _resolve_model(
        self,
        stage: Literal["planner", "lookup"],
        provider: Literal["ollama", "openrouter"],
    ) -> str:
        stage_model = (
            self._settings.planner_model.strip()
            if stage == "planner"
            else self._settings.lookup_model.strip()
        )
        default_model = (
            self._settings.ollama_model.strip()
            if provider == "ollama"
            else self._settings.openrouter_model.strip()
        )
        resolved = stage_model or default_model
        if not resolved:
            env_hint = "OLLAMA_MODEL" if provider == "ollama" else "OPENROUTER_MODEL"
            raise ProviderError(
                provider,
                f"No model configured for stage '{stage}' (set PLANNER_MODEL/LOOKUP_MODEL or {env_hint})",
                retryable=False,
            )
        return resolved

    def _is_shared_model(self, provider: Literal["ollama", "openrouter"]) -> bool:
        default_model = (
            self._settings.ollama_model.strip()
            if provider == "ollama"
            else self._settings.openrouter_model.strip()
        )
        planner_model = self._settings.planner_model.strip() or default_model
        lookup_model = self._settings.lookup_model.strip() or default_model
        return bool(planner_model and planner_model == lookup_model)

    def _can_fallback_to_openrouter(self) -> bool:
        if not self._settings.allow_remote_fallback:
            return False
        if not self._settings.openrouter_api_key.strip():
            return False
        if not self._settings.openrouter_model.strip():
            return False
        return True

    async def _call_with_retries(
        self,
        provider: LLMProvider,
        provider_name: str,
        model: str,
        messages: list[ChatMessage],
        json_schema: dict[str, Any] | None,
    ) -> ProviderResponse:
        attempts = max(0, self._settings.max_retries) + 1
        last_error: ProviderError | None = None

        for attempt in range(attempts):
            try:
                return await provider.chat(
                    messages=messages,
                    model=model,
                    json_schema=json_schema,
                    timeout=self._settings.request_timeout_seconds,
                )
            except ProviderError as exc:
                last_error = exc
                safe_msg = redact_secrets(str(exc), self._settings)
                if not exc.retryable or attempt == attempts - 1:
                    logger.error(
                        "Provider %s failed for model=%s (attempt %d/%d, retryable=%s): %s",
                        provider_name,
                        model,
                        attempt + 1,
                        attempts,
                        exc.retryable,
                        safe_msg,
                    )
                    raise
                logger.warning(
                    "Retryable error from %s for model=%s (attempt %d/%d): %s",
                    provider_name,
                    model,
                    attempt + 1,
                    attempts,
                    safe_msg,
                )
                if self._retry_backoff_seconds > 0:
                    await asyncio.sleep(self._retry_backoff_seconds * (2**attempt))

        assert last_error is not None
        raise last_error
