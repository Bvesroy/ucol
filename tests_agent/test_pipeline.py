"""Tests for BackendClient (locked Agent 1 contract) and TaskOrchestrationPipeline."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from agent_runtime.agents.lookup import LookupAgent
from agent_runtime.agents.planner import PlannerAgent
from agent_runtime.agents.schemas import ExecutionPlan, LookupReview
from agent_runtime.api_client.backend_client import BackendClient, BackendClientError
from agent_runtime.model_router.providers import ProviderError, ProviderResponse
from agent_runtime.model_router.router import ModelRouter
from agent_runtime.orchestration.pipeline import TaskOrchestrationPipeline
from tests_agent.conftest import FakeLLMProvider


@pytest.mark.asyncio
async def test_backend_client_all_endpoints_contract() -> None:
    calls: list[tuple[str, str, dict[str, Any] | None, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8")) if request.content else None
        calls.append(
            (
                request.method,
                request.url.path + (f"?{request.url.query.decode()}" if request.url.query else ""),
                body,
                request.headers.get("Authorization"),
            )
        )
        path = request.url.path
        if request.method == "POST" and path == "/api/v1/tasks":
            return httpx.Response(201, json={"id": "task-101", "status": "received"})
        if request.method == "GET" and path == "/api/v1/tasks/task-101":
            return httpx.Response(200, json={"id": "task-101", "status": "received"})
        if request.method == "GET" and path == "/api/v1/tasks":
            return httpx.Response(
                200,
                json={"tasks": [{"id": "task-101", "status": "received"}], "count": 1},
            )
        if request.method == "POST" and path == "/api/v1/tasks/task-101/transition":
            return httpx.Response(200, json={"id": "task-101", "status": body["to_status"]})
        if request.method == "POST" and path == "/api/v1/tasks/task-101/plan":
            return httpx.Response(200, json={"id": "task-101", "status": "planned"})
        if request.method == "POST" and path == "/api/v1/tasks/task-101/events":
            return httpx.Response(201, json={"id": "evt-1", "event_type": body["event_type"]})
        if request.method == "GET" and path == "/api/v1/tasks/task-101/events":
            return httpx.Response(200, json={"events": [{"id": "evt-1", "event_type": "plan_created"}]})
        if request.method == "POST" and path == "/api/v1/tasks/task-101/fail":
            return httpx.Response(200, json={"id": "task-101", "status": "failed"})
        return httpx.Response(404, json={"detail": "not found"})

    async with BackendClient(
        "http://127.0.0.1:8000",
        internal_api_token="secret-backend-token",
        transport=httpx.MockTransport(handler),
        retry_backoff_seconds=0.0,
    ) as client:
        created = await client.create_task(
            external_user_id="111222",
            input_text="Plan a backup script",
            idempotency_key="tg:1:1",
            source="telegram",
        )
        assert created["id"] == "task-101"

        fetched = await client.get_task("task-101")
        assert fetched["status"] == "received"

        recent = await client.list_recent_tasks(external_user_id="111222", limit=5)
        assert len(recent) == 1
        assert recent[0]["id"] == "task-101"

        trans = await client.transition_task("task-101", "planning", reason="start")
        assert trans["status"] == "planning"

        saved = await client.save_plan(
            "task-101",
            {"plan": {"objective": "Backup"}, "review": {"verdict": "approved"}},
        )
        assert saved["status"] == "planned"

        evt = await client.record_event("task-101", "plan_created", payload={"step": 1})
        assert evt["event_type"] == "plan_created"

        events = await client.get_events("task-101")
        assert len(events) == 1

        failed = await client.fail_task(
            "task-101",
            "Planner failed",
            details={"error_code": "PLANNER_ERROR"},
        )
        assert failed["status"] == "failed"

    # Verify Bearer auth and locked payload shapes
    assert all(auth == "Bearer secret-backend-token" for _, _, _, auth in calls)
    assert calls[0][2] == {
        "source": "telegram",
        "external_user_id": "111222",
        "input_text": "Plan a backup script",
        "idempotency_key": "tg:1:1",
    }
    assert calls[4][2] == {"plan": {"objective": "Backup"}, "review": {"verdict": "approved"}}
    assert calls[7][2] == {"error_code": "PLANNER_ERROR", "message": "Planner failed"}


@pytest.mark.asyncio
async def test_backend_client_error_timeout_and_redaction() -> None:
    secret = "secret-backend-token-leak-test"
    attempts = 0

    def handler_503(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(503, json={"detail": f"Unavailable with {secret}"})

    async with BackendClient(
        "http://127.0.0.1:8000",
        internal_api_token=secret,
        max_retries=2,
        retry_backoff_seconds=0.0,
        transport=httpx.MockTransport(handler_503),
    ) as client:
        with pytest.raises(BackendClientError) as exc_info:
            await client.get_task("task-1")
        assert exc_info.value.status_code == 503
        assert secret not in exc_info.value.message
        assert "[REDACTED]" in exc_info.value.message
        assert attempts == 3

    def handler_timeout(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out", request=request)

    async with BackendClient(
        "http://127.0.0.1:8000",
        internal_api_token=secret,
        max_retries=1,
        retry_backoff_seconds=0.0,
        transport=httpx.MockTransport(handler_timeout),
    ) as client:
        with pytest.raises(BackendClientError) as exc_info:
            await client.get_task("task-1")
        assert exc_info.value.status_code is None
        assert "timed out" in exc_info.value.message.lower()


@pytest.mark.asyncio
async def test_pipeline_full_success(
    make_settings: Any,
    sample_plan: ExecutionPlan,
    sample_approved_review: LookupReview,
) -> None:
    transitions: list[str] = []
    saved_payloads: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8")) if request.content else {}
        path = request.url.path
        if request.method == "POST" and path == "/api/v1/tasks":
            return httpx.Response(201, json={"id": "task-200", "status": "received"})
        if request.method == "POST" and path.endswith("/transition"):
            transitions.append(body["to_status"])
            return httpx.Response(200, json={"id": "task-200", "status": body["to_status"]})
        if request.method == "POST" and path.endswith("/plan"):
            saved_payloads.append(body)
            return httpx.Response(200, json={"id": "task-200", "status": "planned"})
        if request.method == "POST" and path.endswith("/events"):
            return httpx.Response(201, json={"id": "evt-1"})
        return httpx.Response(404)

    settings = make_settings()
    ollama = FakeLLMProvider(
        "ollama",
        responses=[
            ProviderResponse(content=sample_plan.model_dump_json(), provider="ollama", model="qwen2.5:7b"),
            ProviderResponse(content=sample_approved_review.model_dump_json(), provider="ollama", model="qwen2.5:7b"),
        ],
    )
    router = ModelRouter(settings, ollama_provider=ollama, retry_backoff_seconds=0.0)
    planner = PlannerAgent(router=router)
    lookup = LookupAgent(router=router)

    async with BackendClient(
        settings.backend_url,
        internal_api_token=settings.internal_api_token,
        transport=httpx.MockTransport(handler),
        retry_backoff_seconds=0.0,
    ) as client:
        pipeline = TaskOrchestrationPipeline(settings, client, planner, lookup)
        result = await pipeline.run(
            external_user_id="111222",
            user_request="Build a local health check endpoint",
            idempotency_key="tg:1:200",
        )

    assert result.task_id == "task-200"
    assert result.status == "planned"
    assert result.revision_count == 0
    assert result.plan is not None
    assert result.review is not None and result.review.verdict == "approved"
    assert len(result.model_usage) == 2
    assert transitions == ["planning", "reviewing"]
    assert len(saved_payloads) == 1
    assert saved_payloads[0]["review"]["verdict"] == "approved"


@pytest.mark.asyncio
async def test_pipeline_revision_cycle_approved_and_max_2_cycles(
    make_settings: Any,
    sample_plan: ExecutionPlan,
    sample_revision_review: LookupReview,
    sample_approved_review: LookupReview,
) -> None:
    def make_backend_handler(fail_calls: list[dict[str, Any]]) -> httpx.MockTransport:
        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8")) if request.content else {}
            path = request.url.path
            if request.method == "POST" and path == "/api/v1/tasks":
                return httpx.Response(201, json={"id": "task-rev", "status": "received"})
            if request.method == "POST" and path.endswith("/transition"):
                return httpx.Response(200, json={"id": "task-rev", "status": body["to_status"]})
            if request.method == "POST" and path.endswith("/plan"):
                return httpx.Response(200, json={"id": "task-rev", "status": "planned"})
            if request.method == "POST" and path.endswith("/events"):
                return httpx.Response(201, json={"id": "evt-1"})
            if request.method == "POST" and path.endswith("/fail"):
                fail_calls.append(body)
                return httpx.Response(200, json={"id": "task-rev", "status": "failed"})
            return httpx.Response(404)

        return httpx.MockTransport(handler)

    settings = make_settings(max_revision_cycles=2)

    # Case 1: revision_required -> revise -> approved
    ollama_rev_ok = FakeLLMProvider(
        "ollama",
        responses=[
            ProviderResponse(content=sample_plan.model_dump_json(), provider="ollama", model="qwen2.5:7b"),
            ProviderResponse(content=sample_revision_review.model_dump_json(), provider="ollama", model="qwen2.5:7b"),
            ProviderResponse(content=sample_plan.model_dump_json(), provider="ollama", model="qwen2.5:7b"),
            ProviderResponse(content=sample_approved_review.model_dump_json(), provider="ollama", model="qwen2.5:7b"),
        ],
    )
    router_ok = ModelRouter(settings, ollama_provider=ollama_rev_ok, retry_backoff_seconds=0.0)
    fail_calls_1: list[dict[str, Any]] = []
    async with BackendClient(
        settings.backend_url,
        transport=make_backend_handler(fail_calls_1),
        retry_backoff_seconds=0.0,
    ) as client:
        pipeline = TaskOrchestrationPipeline(
            settings,
            client,
            PlannerAgent(router_ok),
            LookupAgent(router_ok),
        )
        res_ok = await pipeline.run(
            external_user_id="111222",
            user_request="Build health endpoint",
            idempotency_key="tg:1:201",
        )
    assert res_ok.status == "planned"
    assert res_ok.revision_count == 1
    assert fail_calls_1 == []

    # Case 2: exceeds max 2 revision cycles -> calls fail_task and preserves task_id
    ollama_rev_exhausted = FakeLLMProvider(
        "ollama",
        responses=[
            ProviderResponse(content=sample_plan.model_dump_json(), provider="ollama", model="qwen2.5:7b"),
            ProviderResponse(content=sample_revision_review.model_dump_json(), provider="ollama", model="qwen2.5:7b"),
            ProviderResponse(content=sample_plan.model_dump_json(), provider="ollama", model="qwen2.5:7b"),
            ProviderResponse(content=sample_revision_review.model_dump_json(), provider="ollama", model="qwen2.5:7b"),
            ProviderResponse(content=sample_plan.model_dump_json(), provider="ollama", model="qwen2.5:7b"),
            ProviderResponse(content=sample_revision_review.model_dump_json(), provider="ollama", model="qwen2.5:7b"),
        ],
    )
    router_ex = ModelRouter(settings, ollama_provider=ollama_rev_exhausted, retry_backoff_seconds=0.0)
    fail_calls_2: list[dict[str, Any]] = []
    async with BackendClient(
        settings.backend_url,
        transport=make_backend_handler(fail_calls_2),
        retry_backoff_seconds=0.0,
    ) as client:
        pipeline = TaskOrchestrationPipeline(
            settings,
            client,
            PlannerAgent(router_ex),
            LookupAgent(router_ex),
        )
        res_ex = await pipeline.run(
            external_user_id="111222",
            user_request="Build health endpoint",
            idempotency_key="tg:1:202",
        )
    assert res_ex.task_id == "task-rev"
    assert res_ex.status == "failed"
    assert res_ex.revision_count == 2
    assert len(fail_calls_2) == 1
    assert fail_calls_2[0]["error_code"] == "MAX_REVISIONS_EXCEEDED"


@pytest.mark.asyncio
async def test_pipeline_blocked_and_provider_failure_calls_fail_task(
    make_settings: Any,
    sample_plan: ExecutionPlan,
    sample_blocked_review: LookupReview,
) -> None:
    fail_calls: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8")) if request.content else {}
        path = request.url.path
        if request.method == "POST" and path == "/api/v1/tasks":
            return httpx.Response(201, json={"id": "task-blk", "status": "received"})
        if request.method == "POST" and path.endswith("/transition"):
            return httpx.Response(200, json={"id": "task-blk", "status": body["to_status"]})
        if request.method == "POST" and path.endswith("/events"):
            return httpx.Response(201, json={"id": "evt-1"})
        if request.method == "POST" and path.endswith("/fail"):
            fail_calls.append(body)
            return httpx.Response(200, json={"id": "task-blk", "status": "failed"})
        return httpx.Response(404)

    settings = make_settings(max_retries=0)

    # Blocked verdict
    ollama_blocked = FakeLLMProvider(
        "ollama",
        responses=[
            ProviderResponse(content=sample_plan.model_dump_json(), provider="ollama", model="qwen2.5:7b"),
            ProviderResponse(content=sample_blocked_review.model_dump_json(), provider="ollama", model="qwen2.5:7b"),
        ],
    )
    router_blk = ModelRouter(settings, ollama_provider=ollama_blocked, retry_backoff_seconds=0.0)
    async with BackendClient(
        settings.backend_url,
        transport=httpx.MockTransport(handler),
        retry_backoff_seconds=0.0,
    ) as client:
        pipeline = TaskOrchestrationPipeline(
            settings,
            client,
            PlannerAgent(router_blk),
            LookupAgent(router_blk),
        )
        res_blk = await pipeline.run(
            external_user_id="111222",
            user_request="Delete prod database",
            idempotency_key="tg:1:203",
        )
    assert res_blk.task_id == "task-blk"
    assert res_blk.status == "failed"
    assert fail_calls[-1]["error_code"] == "PLAN_BLOCKED"

    # Provider failure during Planner
    ollama_err = FakeLLMProvider(
        "ollama",
        responses=[ProviderError("ollama", "model offline", retryable=False)],
    )
    router_err = ModelRouter(settings, ollama_provider=ollama_err, retry_backoff_seconds=0.0)
    async with BackendClient(
        settings.backend_url,
        transport=httpx.MockTransport(handler),
        retry_backoff_seconds=0.0,
    ) as client:
        pipeline = TaskOrchestrationPipeline(
            settings,
            client,
            PlannerAgent(router_err),
            LookupAgent(router_err),
        )
        res_err = await pipeline.run(
            external_user_id="111222",
            user_request="Plan anything",
            idempotency_key="tg:1:204",
        )
    assert res_err.task_id == "task-blk"
    assert res_err.status == "failed"
    assert fail_calls[-1]["error_code"] == "PLANNER_ERROR"


@pytest.mark.asyncio
async def test_pipeline_save_plan_failure_never_claims_planned(
    make_settings: Any,
    sample_plan: ExecutionPlan,
    sample_approved_review: LookupReview,
) -> None:
    fail_calls: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8")) if request.content else {}
        path = request.url.path
        if request.method == "POST" and path == "/api/v1/tasks":
            return httpx.Response(201, json={"id": "task-save-fail", "status": "received"})
        if request.method == "POST" and path.endswith("/transition"):
            return httpx.Response(200, json={"id": "task-save-fail", "status": body["to_status"]})
        if request.method == "POST" and path.endswith("/plan"):
            return httpx.Response(500, json={"detail": "database write failed"})
        if request.method == "POST" and path.endswith("/events"):
            return httpx.Response(201, json={"id": "evt-1"})
        if request.method == "POST" and path.endswith("/fail"):
            fail_calls.append(body)
            return httpx.Response(200, json={"id": "task-save-fail", "status": "failed"})
        return httpx.Response(404)

    settings = make_settings(max_retries=0)
    ollama = FakeLLMProvider(
        "ollama",
        responses=[
            ProviderResponse(content=sample_plan.model_dump_json(), provider="ollama", model="qwen2.5:7b"),
            ProviderResponse(content=sample_approved_review.model_dump_json(), provider="ollama", model="qwen2.5:7b"),
        ],
    )
    router = ModelRouter(settings, ollama_provider=ollama, retry_backoff_seconds=0.0)

    async with BackendClient(
        settings.backend_url,
        transport=httpx.MockTransport(handler),
        retry_backoff_seconds=0.0,
    ) as client:
        pipeline = TaskOrchestrationPipeline(
            settings,
            client,
            PlannerAgent(router),
            LookupAgent(router),
        )
        result = await pipeline.run(
            external_user_id="111222",
            user_request="Build health endpoint",
            idempotency_key="tg:1:205",
        )

    assert result.task_id == "task-save-fail"
    assert result.status == "failed"
    assert result.status != "planned"
    assert len(fail_calls) == 1
    assert fail_calls[0]["error_code"] == "BACKEND_ERROR"
