"""Tests for OllamaProvider, OpenRouterProvider, and ModelRouter."""

from __future__ import annotations

import json
import logging
from typing import Any

import httpx
import pytest

from agent_runtime.model_router.ollama import OllamaProvider
from agent_runtime.model_router.openrouter import OpenRouterProvider
from agent_runtime.model_router.providers import (
    ChatMessage,
    ProviderError,
    ProviderResponse,
)
from agent_runtime.model_router.router import ModelRouter
from tests_agent.conftest import FakeLLMProvider


def _messages() -> list[ChatMessage]:
    return [
        ChatMessage(role="system", content="You are a planner."),
        ChatMessage(role="user", content="Plan a task."),
    ]


@pytest.mark.asyncio
async def test_ollama_provider_success_and_schema_format() -> None:
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["body"] = json.loads(request.content.decode("utf-8"))
        return httpx.Response(
            200,
            json={
                "model": "qwen2.5:7b",
                "message": {"role": "assistant", "content": '{"ok": true}'},
            },
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    provider = OllamaProvider(base_url="http://localhost:11434/", client=client)
    schema = {"type": "object", "properties": {"ok": {"type": "boolean"}}}

    resp = await provider.chat(_messages(), model="qwen2.5:7b", json_schema=schema, timeout=10.0)
    await client.aclose()

    assert captured["url"] == "http://localhost:11434/api/chat"
    assert captured["body"]["stream"] is False
    assert captured["body"]["model"] == "qwen2.5:7b"
    assert captured["body"]["format"] == schema
    assert resp.provider == "ollama"
    assert resp.model == "qwen2.5:7b"
    assert resp.content == '{"ok": true}'


@pytest.mark.asyncio
async def test_ollama_provider_errors() -> None:
    # 500 -> retryable=True
    def handler_500(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, json={"error": "model crashed"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler_500)) as client:
        provider = OllamaProvider(client=client)
        with pytest.raises(ProviderError) as exc_info:
            await provider.chat(_messages(), model="qwen2.5:7b")
        assert exc_info.value.retryable is True
        assert "500" in exc_info.value.message

    # 400 -> retryable=False
    def handler_400(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"error": "bad request"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler_400)) as client:
        provider = OllamaProvider(client=client)
        with pytest.raises(ProviderError) as exc_info:
            await provider.chat(_messages(), model="qwen2.5:7b")
        assert exc_info.value.retryable is False

    # Timeout -> retryable=True
    def handler_timeout(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler_timeout)) as client:
        provider = OllamaProvider(client=client)
        with pytest.raises(ProviderError) as exc_info:
            await provider.chat(_messages(), model="qwen2.5:7b", timeout=1.5)
        assert exc_info.value.retryable is True

    # Empty model -> retryable=False
    provider_no_model = OllamaProvider()
    with pytest.raises(ProviderError) as exc_info:
        await provider_no_model.chat(_messages(), model="   ")
    assert exc_info.value.retryable is False


@pytest.mark.asyncio
async def test_openrouter_provider_success_and_no_secret_leakage() -> None:
    secret_key = "sk-or-v1-super-secret-key-999"
    captured: dict[str, Any] = {}

    def handler_ok(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["auth"] = request.headers.get("Authorization")
        captured["body"] = json.loads(request.content.decode("utf-8"))
        return httpx.Response(
            200,
            json={
                "model": "openai/gpt-4o-mini",
                "choices": [{"message": {"role": "assistant", "content": '{"ok": true}'}}],
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler_ok)) as client:
        provider = OpenRouterProvider(api_key=secret_key, client=client)
        resp = await provider.chat(
            _messages(),
            model="openai/gpt-4o-mini",
            json_schema={"type": "object"},
        )

    assert captured["url"] == "https://openrouter.ai/api/v1/chat/completions"
    assert captured["auth"] == f"Bearer {secret_key}"
    assert captured["body"]["response_format"] == {"type": "json_object"}
    assert resp.provider == "openrouter"
    assert resp.model == "openai/gpt-4o-mini"

    # Error response echoing secret must be sanitized
    def handler_leak(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            401,
            json={"error": {"message": f"Invalid key {secret_key} supplied"}},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler_leak)) as client:
        provider = OpenRouterProvider(api_key=secret_key, client=client)
        with pytest.raises(ProviderError) as exc_info:
            await provider.chat(_messages(), model="openai/gpt-4o-mini")
        assert secret_key not in str(exc_info.value)
        assert "[REDACTED]" in exc_info.value.message

    # Missing API key
    empty_key_provider = OpenRouterProvider(api_key="")
    with pytest.raises(ProviderError) as exc_info:
        await empty_key_provider.chat(_messages(), model="openai/gpt-4o-mini")
    assert exc_info.value.retryable is False


@pytest.mark.asyncio
async def test_router_model_selection_and_shared_model_flag(make_settings: Any) -> None:
    # Shared model (both use ollama_model)
    settings_shared = make_settings(ollama_model="llama3.1:8b", planner_model="", lookup_model="")
    ollama_fake = FakeLLMProvider(
        "ollama",
        responses=[
            ProviderResponse(content="{}", provider="ollama", model="llama3.1:8b"),
            ProviderResponse(content="{}", provider="ollama", model="llama3.1:8b"),
        ],
    )
    router_shared = ModelRouter(settings_shared, ollama_provider=ollama_fake, retry_backoff_seconds=0.0)
    _, meta_p = await router_shared.generate("planner", _messages())
    _, meta_l = await router_shared.generate("lookup", _messages())

    assert meta_p.model == "llama3.1:8b"
    assert meta_p.shared_model is True
    assert meta_l.model == "llama3.1:8b"
    assert meta_l.shared_model is True

    # Distinct PLANNER_MODEL and LOOKUP_MODEL
    settings_split = make_settings(
        ollama_model="llama3.1:8b",
        planner_model="qwen2.5-coder:14b",
        lookup_model="qwen2.5:7b",
    )
    ollama_split = FakeLLMProvider(
        "ollama",
        responses=[
            ProviderResponse(content="{}", provider="ollama", model="qwen2.5-coder:14b"),
            ProviderResponse(content="{}", provider="ollama", model="qwen2.5:7b"),
        ],
    )
    router_split = ModelRouter(settings_split, ollama_provider=ollama_split, retry_backoff_seconds=0.0)
    _, meta_p2 = await router_split.generate("planner", _messages())
    _, meta_l2 = await router_split.generate("lookup", _messages())

    assert meta_p2.model == "qwen2.5-coder:14b"
    assert meta_p2.shared_model is False
    assert meta_l2.model == "qwen2.5:7b"
    assert meta_l2.shared_model is False


@pytest.mark.asyncio
async def test_router_remote_fallback_disabled_by_default(make_settings: Any) -> None:
    settings = make_settings(
        llm_provider="auto",
        allow_remote_fallback=False,
        openrouter_api_key="sk-or-secret-should-not-be-used",
        openrouter_model="openai/gpt-4o-mini",
        max_retries=0,
    )
    ollama_fake = FakeLLMProvider(
        "ollama",
        responses=[ProviderError("ollama", "connection refused", retryable=False)],
    )
    openrouter_fake = FakeLLMProvider(
        "openrouter",
        responses=[ProviderResponse(content="{}", provider="openrouter", model="openai/gpt-4o-mini")],
    )
    router = ModelRouter(
        settings,
        ollama_provider=ollama_fake,
        openrouter_provider=openrouter_fake,
        retry_backoff_seconds=0.0,
    )

    with pytest.raises(ProviderError):
        await router.generate("planner", _messages())

    assert len(ollama_fake.calls) == 1
    assert len(openrouter_fake.calls) == 0


@pytest.mark.asyncio
async def test_router_remote_fallback_enabled_when_explicitly_set(make_settings: Any) -> None:
    settings = make_settings(
        llm_provider="auto",
        allow_remote_fallback=True,
        openrouter_api_key="sk-or-valid-secret-key",
        openrouter_model="openai/gpt-4o-mini",
        max_retries=0,
    )
    ollama_fake = FakeLLMProvider(
        "ollama",
        responses=[ProviderError("ollama", "local daemon down", retryable=True)],
    )
    openrouter_fake = FakeLLMProvider(
        "openrouter",
        responses=[ProviderResponse(content='{"ok": true}', provider="openrouter", model="openai/gpt-4o-mini")],
    )
    router = ModelRouter(
        settings,
        ollama_provider=ollama_fake,
        openrouter_provider=openrouter_fake,
        retry_backoff_seconds=0.0,
    )

    resp, meta = await router.generate("planner", _messages())
    assert resp.provider == "openrouter"
    assert meta.provider == "openrouter"
    assert meta.model == "openai/gpt-4o-mini"
    assert meta.fallback_used is True
    assert len(openrouter_fake.calls) == 1


@pytest.mark.asyncio
async def test_router_bounded_retries_and_no_secret_leakage_in_logs(
    make_settings: Any,
    caplog: pytest.LogCaptureFixture,
) -> None:
    secret = "sk-or-very-secret-token-xyz"
    settings = make_settings(
        llm_provider="openrouter",
        openrouter_api_key=secret,
        openrouter_model="openai/gpt-4o-mini",
        max_retries=2,
    )

    # Succeeds on 3rd attempt (2 retries)
    openrouter_ok = FakeLLMProvider(
        "openrouter",
        responses=[
            ProviderError("openrouter", f"transient 503 with {secret}", retryable=True),
            ProviderError("openrouter", "transient timeout", retryable=True),
            ProviderResponse(content="{}", provider="openrouter", model="openai/gpt-4o-mini"),
        ],
    )
    router = ModelRouter(settings, openrouter_provider=openrouter_ok, retry_backoff_seconds=0.0)
    with caplog.at_level(logging.WARNING):
        resp, meta = await router.generate("planner", _messages())
    assert resp.content == "{}"
    assert meta.fallback_used is False
    assert len(openrouter_ok.calls) == 3
    assert secret not in caplog.text

    # Exhausts max_retries=2 (3 total attempts) and raises
    openrouter_fail = FakeLLMProvider(
        "openrouter",
        responses=[
            ProviderError("openrouter", "err 1", retryable=True),
            ProviderError("openrouter", "err 2", retryable=True),
            ProviderError("openrouter", "err 3", retryable=True),
            ProviderResponse(content="never reached", provider="openrouter", model="openai/gpt-4o-mini"),
        ],
    )
    router_fail = ModelRouter(settings, openrouter_provider=openrouter_fail, retry_backoff_seconds=0.0)
    with pytest.raises(ProviderError):
        await router_fail.generate("planner", _messages())
    assert len(openrouter_fail.calls) == 3

    # Non-retryable error does NOT retry
    openrouter_non_retry = FakeLLMProvider(
        "openrouter",
        responses=[
            ProviderError("openrouter", "bad request", retryable=False),
            ProviderResponse(content="never reached", provider="openrouter", model="openai/gpt-4o-mini"),
        ],
    )
    router_nr = ModelRouter(settings, openrouter_provider=openrouter_non_retry, retry_backoff_seconds=0.0)
    with pytest.raises(ProviderError):
        await router_nr.generate("planner", _messages())
    assert len(openrouter_non_retry.calls) == 1
