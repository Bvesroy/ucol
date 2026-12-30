"""Shared pytest fixtures and test helpers for tests_agent."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

from agent_runtime.agents.schemas import (
    ExecutionPlan,
    LookupReview,
    ModelSelectionMetadata,
    PlanTask,
)
from agent_runtime.config import AgentRuntimeSettings
from agent_runtime.model_router.providers import (
    ChatMessage,
    LLMProvider,
    ProviderError,
    ProviderResponse,
)


class FakeLLMProvider(LLMProvider):
    """Programmable fake LLMProvider for unit tests."""

    def __init__(
        self,
        provider_name: str,
        responses: list[ProviderResponse | Exception] | None = None,
    ) -> None:
        self.provider_name = provider_name
        self._responses: list[ProviderResponse | Exception] = list(responses or [])
        self.calls: list[dict[str, Any]] = []

    def queue(self, *items: ProviderResponse | Exception) -> None:
        self._responses.extend(items)

    async def chat(
        self,
        messages: list[ChatMessage],
        model: str,
        json_schema: dict[str, Any] | None = None,
        timeout: float = 30.0,
    ) -> ProviderResponse:
        self.calls.append(
            {
                "messages": messages,
                "model": model,
                "json_schema": json_schema,
                "timeout": timeout,
            }
        )
        if not self._responses:
            raise ProviderError(
                self.provider_name,
                "No fake responses queued",
                retryable=False,
            )
        nxt = self._responses.pop(0)
        if isinstance(nxt, Exception):
            raise nxt
        return nxt


@pytest.fixture
def make_settings() -> Callable[..., AgentRuntimeSettings]:
    """Factory fixture returning AgentRuntimeSettings with safe test defaults."""

    def _make(**overrides: Any) -> AgentRuntimeSettings:
        defaults: dict[str, Any] = {
            "backend_url": "http://127.0.0.1:8000",
            "internal_api_token": "test-internal-api-token-secret",
            "telegram_bot_token": "123456:TEST_TELEGRAM_BOT_TOKEN_SECRET",
            "telegram_allowed_user_ids": [111222, 333444],
            "llm_provider": "ollama",
            "allow_remote_fallback": False,
            "ollama_base_url": "http://localhost:11434",
            "ollama_model": "qwen2.5:7b",
            "openrouter_api_key": "",
            "openrouter_model": "",
            "planner_model": "",
            "lookup_model": "",
            "request_timeout_seconds": 5.0,
            "max_retries": 2,
            "max_revision_cycles": 2,
            "max_json_correction_attempts": 1,
        }
        defaults.update(overrides)
        return AgentRuntimeSettings(**defaults)

    return _make


@pytest.fixture
def base_settings(make_settings: Callable[..., AgentRuntimeSettings]) -> AgentRuntimeSettings:
    """Default local-first AgentRuntimeSettings for tests."""
    return make_settings()


@pytest.fixture
def sample_plan() -> ExecutionPlan:
    """Valid ExecutionPlan fixture."""
    return ExecutionPlan(
        objective="Build a local health check endpoint",
        summary="Add /healthz endpoint and verify with pytest.",
        assumptions=["FastAPI app is already initialized"],
        tasks=[
            PlanTask(
                id="T1",
                title="Create health route",
                description="Add GET /healthz returning status ok.",
                dependencies=[],
                required_tools=["editor"],
                acceptance_criteria=["GET /healthz returns 200"],
            ),
            PlanTask(
                id="T2",
                title="Add unit test",
                description="Test GET /healthz with TestClient.",
                dependencies=["T1"],
                required_tools=["pytest"],
                acceptance_criteria=["pytest passes"],
            ),
        ],
        dependencies=["fastapi"],
        required_tools=["editor", "pytest"],
        risks=["Port conflict in local test"],
        acceptance_criteria=["Health endpoint responds 200 OK"],
    )


@pytest.fixture
def sample_approved_review() -> LookupReview:
    """Valid approved LookupReview fixture."""
    return LookupReview(
        verdict="approved",
        missing_requirements=[],
        risks=["Verify local port availability"],
        unverified_assumptions=["FastAPI app entrypoint location"],
        suggestions=["Include response schema validation"],
    )


@pytest.fixture
def sample_revision_review() -> LookupReview:
    """Valid revision_required LookupReview fixture."""
    return LookupReview(
        verdict="revision_required",
        missing_requirements=["Missing rollback or error handling step"],
        risks=["Unclear dependency version"],
        unverified_assumptions=[],
        suggestions=["Add explicit error handling task"],
    )


@pytest.fixture
def sample_blocked_review() -> LookupReview:
    """Valid blocked LookupReview fixture."""
    return LookupReview(
        verdict="blocked",
        missing_requirements=["Requires production credentials not available in Phase 1"],
        risks=["Destructive operation without approval"],
        unverified_assumptions=["Unverified external API"],
        suggestions=["Scope down to local read-only planning"],
    )


@pytest.fixture
def sample_model_metadata() -> list[ModelSelectionMetadata]:
    """Sample model selection metadata for planner and lookup."""
    return [
        ModelSelectionMetadata(
            stage="planner",
            provider="ollama",
            model="qwen2.5:7b",
            shared_model=True,
            fallback_used=False,
        ),
        ModelSelectionMetadata(
            stage="lookup",
            provider="ollama",
            model="qwen2.5:7b",
            shared_model=True,
            fallback_used=False,
        ),
    ]
