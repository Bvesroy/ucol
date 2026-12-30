"""Tests for PlannerAgent schema validation, fence stripping, and bounded correction."""

from __future__ import annotations

import json
from typing import Any

import pytest

from agent_runtime.agents.planner import PlannerAgent, PlannerError
from agent_runtime.agents.schemas import ExecutionPlan, LookupReview
from agent_runtime.model_router.providers import ProviderError, ProviderResponse
from agent_runtime.model_router.router import ModelRouter
from tests_agent.conftest import FakeLLMProvider


@pytest.mark.asyncio
async def test_planner_valid_execution_plan(make_settings: Any, sample_plan: ExecutionPlan) -> None:
    settings = make_settings()
    ollama = FakeLLMProvider(
        "ollama",
        responses=[
            ProviderResponse(
                content=sample_plan.model_dump_json(),
                provider="ollama",
                model="qwen2.5:7b",
            )
        ],
    )
    router = ModelRouter(settings, ollama_provider=ollama, retry_backoff_seconds=0.0)
    planner = PlannerAgent(router=router, max_correction_attempts=1)

    plan, meta = await planner.create_plan("Build a health check endpoint")
    assert plan.objective == sample_plan.objective
    assert len(plan.tasks) == 2
    assert meta.stage == "planner"
    assert len(ollama.calls) == 1


@pytest.mark.asyncio
async def test_planner_strips_json_fences(make_settings: Any, sample_plan: ExecutionPlan) -> None:
    settings = make_settings()
    fenced = f"Here is the plan:\n```json\n{sample_plan.model_dump_json(indent=2)}\n```\nDone."
    ollama = FakeLLMProvider(
        "ollama",
        responses=[
            ProviderResponse(content=fenced, provider="ollama", model="qwen2.5:7b")
        ],
    )
    router = ModelRouter(settings, ollama_provider=ollama, retry_backoff_seconds=0.0)
    planner = PlannerAgent(router=router, max_correction_attempts=1)

    plan, _ = await planner.create_plan("Build a health check endpoint")
    assert plan.objective == sample_plan.objective
    assert len(ollama.calls) == 1


@pytest.mark.asyncio
async def test_planner_bounded_json_correction_succeeds(
    make_settings: Any,
    sample_plan: ExecutionPlan,
) -> None:
    settings = make_settings()
    # Invalid: tasks=[] violates min_length=1
    invalid_payload = json.dumps({"objective": "Test", "summary": "Short", "tasks": []})
    ollama = FakeLLMProvider(
        "ollama",
        responses=[
            ProviderResponse(content=invalid_payload, provider="ollama", model="qwen2.5:7b"),
            ProviderResponse(
                content=sample_plan.model_dump_json(),
                provider="ollama",
                model="qwen2.5:7b",
            ),
        ],
    )
    router = ModelRouter(settings, ollama_provider=ollama, retry_backoff_seconds=0.0)
    planner = PlannerAgent(router=router, max_correction_attempts=1)

    plan, _ = await planner.create_plan("Build a health check endpoint")
    assert plan.objective == sample_plan.objective
    assert len(ollama.calls) == 2


@pytest.mark.asyncio
async def test_planner_fails_when_correction_also_fails(make_settings: Any) -> None:
    settings = make_settings()
    ollama = FakeLLMProvider(
        "ollama",
        responses=[
            ProviderResponse(content="not json at all", provider="ollama", model="qwen2.5:7b"),
            ProviderResponse(content='{"objective": "still missing tasks"}', provider="ollama", model="qwen2.5:7b"),
            ProviderResponse(content="should not be reached", provider="ollama", model="qwen2.5:7b"),
        ],
    )
    router = ModelRouter(settings, ollama_provider=ollama, retry_backoff_seconds=0.0)
    planner = PlannerAgent(router=router, max_correction_attempts=1)

    with pytest.raises(PlannerError):
        await planner.create_plan("Build a health check endpoint")

    # 1 initial call + 1 bounded correction attempt = 2 calls
    assert len(ollama.calls) == 2


@pytest.mark.asyncio
async def test_planner_provider_error_raises_planner_error(make_settings: Any) -> None:
    settings = make_settings(max_retries=0)
    ollama = FakeLLMProvider(
        "ollama",
        responses=[ProviderError("ollama", "daemon unreachable", retryable=False)],
    )
    router = ModelRouter(settings, ollama_provider=ollama, retry_backoff_seconds=0.0)
    planner = PlannerAgent(router=router, max_correction_attempts=1)

    with pytest.raises(PlannerError):
        await planner.create_plan("Build something")


@pytest.mark.asyncio
async def test_planner_accepts_revision_feedback(
    make_settings: Any,
    sample_plan: ExecutionPlan,
    sample_revision_review: LookupReview,
) -> None:
    settings = make_settings()
    revised = sample_plan.model_copy(update={"summary": "Updated summary with error handling"})
    ollama = FakeLLMProvider(
        "ollama",
        responses=[
            ProviderResponse(content=revised.model_dump_json(), provider="ollama", model="qwen2.5:7b")
        ],
    )
    router = ModelRouter(settings, ollama_provider=ollama, retry_backoff_seconds=0.0)
    planner = PlannerAgent(router=router)

    plan, _ = await planner.create_plan(
        "Build a health check endpoint",
        revision_feedback=sample_revision_review,
        previous_plan=sample_plan,
    )
    assert "Updated summary" in plan.summary
    user_prompt = ollama.calls[0]["messages"][-1].content
    assert "Missing rollback or error handling step" in user_prompt
