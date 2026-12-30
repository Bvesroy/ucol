from __future__ import annotations

from typing import Any

import httpx

from agent_runtime.model_router.providers import (
    ChatMessage,
    LLMProvider,
    ProviderError,
    ProviderResponse,
)


class OllamaProvider(LLMProvider):
    """Local-first LLM provider using Ollama's native /api/chat endpoint."""

    provider_name = "ollama"

    def __init__(
        self,
        base_url: str = "http://localhost:11434",
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self._client = client

    async def chat(
        self,
        messages: list[ChatMessage],
        model: str,
        json_schema: dict[str, Any] | None = None,
        timeout: float = 30.0,
    ) -> ProviderResponse:
        if not model.strip():
            raise ProviderError(
                self.provider_name,
                "Model name must not be empty",
                retryable=False,
            )

        payload: dict[str, Any] = {
            "model": model,
            "messages": [{"role": m.role, "content": m.content} for m in messages],
            "stream": False,
        }
        if json_schema is not None:
            payload["format"] = json_schema if json_schema else "json"

        url = f"{self.base_url}/api/chat"
        response = await self._post(url=url, payload=payload, timeout=timeout)

        if response.status_code < 200 or response.status_code >= 300:
            retryable = response.status_code >= 500 or response.status_code in {408, 429}
            detail = self._extract_error_detail(response)
            raise ProviderError(
                self.provider_name,
                f"HTTP {response.status_code}: {detail}",
                retryable=retryable,
            )

        try:
            data = response.json()
        except ValueError as exc:
            raise ProviderError(
                self.provider_name,
                f"Invalid JSON response from Ollama: {exc}",
                retryable=False,
            ) from exc

        if not isinstance(data, dict):
            raise ProviderError(
                self.provider_name,
                "Unexpected non-object JSON response from Ollama",
                retryable=False,
            )

        message_obj = data.get("message")
        if not isinstance(message_obj, dict) or not isinstance(message_obj.get("content"), str):
            raise ProviderError(
                self.provider_name,
                "Missing message.content in Ollama response",
                retryable=False,
            )

        return ProviderResponse(
            content=message_obj["content"],
            provider=self.provider_name,
            model=str(data.get("model") or model),
            raw=data,
        )

    async def _post(
        self,
        url: str,
        payload: dict[str, Any],
        timeout: float,
    ) -> httpx.Response:
        try:
            if self._client is not None:
                return await self._client.post(url, json=payload, timeout=timeout)
            async with httpx.AsyncClient(timeout=timeout) as client:
                return await client.post(url, json=payload, timeout=timeout)
        except httpx.TimeoutException as exc:
            raise ProviderError(
                self.provider_name,
                f"Request timed out after {timeout}s",
                retryable=True,
            ) from exc
        except httpx.RequestError as exc:
            raise ProviderError(
                self.provider_name,
                f"Connection error: {exc}",
                retryable=True,
            ) from exc

    @staticmethod
    def _extract_error_detail(response: httpx.Response) -> str:
        try:
            data = response.json()
            if isinstance(data, dict) and "error" in data:
                return str(data["error"])
        except ValueError:
            pass
        return response.text[:300] if response.text else "empty response"
