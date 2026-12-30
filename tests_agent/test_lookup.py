"""Tests for LookupAgent schema validation, verdicts, correction, and NullLookupSearchTool."""

from __future__ import annotations

from typing import Any

import pytest

from agent_runtime.agents.lookup import (
    LookupAgent,
    LookupError,
    LookupSearchTool,
    NullLookupSearchTool,
)
from agent_runtime.agents.schemas import ExecutionPlan, LookupReview
from agent_runtime.model_router.providers import ProviderError, ProviderResponse
from agent_runtime.model_router.router import ModelRouter
from tests_agent.conftest import FakeLLMProvider


@pytest.mark.asyncio
@pytest.mark.parametrize("verdict", ["approved", "revision_required", "blocked"])
async def test_lookup_verdicts_schema_validation(
    verdict: str,
    make_settings: Any,
    sample_plan: ExecutionPlan,
) -> None:
    settings = make_settings()
    payload = LookupReview(
        verdict=verdict,  # type: ignore[arg-type]
        missing_requirements=["req"] if verdict != "approved" else [],
        risks=["risk"],
        unverified_assumptions=["assumption"],
        suggestions=["suggestion"],
    ).model_dump_json()

    ollama = FakeLLMProvider(
        "ollama",
        responses=[ProviderResponse(content=payload, provider="ollama", model="qwen2.5:7b")],
    )
    router = ModelRouter(settings, ollama_provider=ollama, retry_backoff_seconds=0.0)
    lookup = LookupAgent(router=router, max_correction_attempts=1)

    review, meta = await lookup.review_plan("Build health endpoint", sample_plan)
    assert review.verdict == verdict
    assert meta.stage == "lookup"


@pytest.mark.asyncio
async def test_lookup_bounded_json_correction_and_failure(
    make_settings: Any,
    sample_plan: ExecutionPlan,
    sample_approved_review: LookupReview,
) -> None:
    settings = make_settings()

    # Succeeds after 1 correction
    ollama_ok = FakeLLMProvider(
        "ollama",
        responses=[
            ProviderResponse(content='{"verdict": "invalid_verdict"}', provider="ollama", model="qwen2.5:7b"),
            ProviderResponse(
                content=f"```json\n{sample_approved_review.model_dump_json()}\n```",
                provider="ollama",
                model="qwen2.5:7b",
            ),
        ],
    )
    router_ok = ModelRouter(settings, ollama_provider=ollama_ok, retry_backoff_seconds=0.0)
    lookup_ok = LookupAgent(router=router_ok, max_correction_attempts=1)
    review, _ = await lookup_ok.review_plan("Build health endpoint", sample_plan)
    assert review.verdict == "approved"
    assert len(ollama_ok.calls) == 2

    # Fails when correction also fails
    ollama_fail = FakeLLMProvider(
        "ollama",
        responses=[
            ProviderResponse(content="not json", provider="ollama", model="qwen2.5:7b"),
            ProviderResponse(content='{"verdict": "nope"}', provider="ollama", model="qwen2.5:7b"),
        ],
    )
    router_fail = ModelRouter(settings, ollama_provider=ollama_fail, retry_backoff_seconds=0.0)
    lookup_fail = LookupAgent(router=router_fail, max_correction_attempts=1)
    with pytest.raises(LookupError):
        await lookup_fail.review_plan("Build health endpoint", sample_plan)
    assert len(ollama_fail.calls) == 2


@pytest.mark.asyncio
async def test_lookup_provider_error_raises_lookup_error(
    make_settings: Any,
    sample_plan: ExecutionPlan,
) -> None:
    settings = make_settings(max_retries=0)
    ollama = FakeLLMProvider(
        "ollama",
        responses=[ProviderError("ollama", "timeout", retryable=False)],
    )
    router = ModelRouter(settings, ollama_provider=ollama, retry_backoff_seconds=0.0)
    lookup = LookupAgent(router=router)

    with pytest.raises(LookupError):
        await lookup.review_plan("Build health endpoint", sample_plan)


@pytest.mark.asyncio
async def test_null_lookup_search_tool_interface(
    make_settings: Any,
    sample_plan: ExecutionPlan,
    sample_approved_review: LookupReview,
) -> None:
    tool = NullLookupSearchTool()
    assert isinstance(tool, LookupSearchTool)
    assert await tool.search("fastapi healthcheck") == []

    # Verify LookupAgent invokes injected search_tool
    class RecordingSearchTool:
        def __init__(self) -> None:
            self.queries: list[str] = []

        async def search(self, query: str) -> list[dict[str, Any]]:
            self.queries.append(query)
            return [{"title": "Doc", "snippet": "Sample reference"}]

    recorder = RecordingSearchTool()
    assert isinstance(recorder, LookupSearchTool)

    settings = make_settings()
    ollama = FakeLLMProvider(
        "ollama",
        responses=[
            ProviderResponse(
                content=sample_approved_review.model_dump_json(),
                provider="ollama",
                model="qwen2.5:7b",
            )
        ],
    )
    router = ModelRouter(settings, ollama_provider=ollama, retry_backoff_seconds=0.0)
    lookup = LookupAgent(router=router, search_tool=recorder)

    review, _ = await lookup.review_plan("Build health endpoint", sample_plan)
    assert review.verdict == "approved"
    assert recorder.queries == ["Build health endpoint"]
