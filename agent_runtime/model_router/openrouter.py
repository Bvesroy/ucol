from __future__ import annotations

from typing import Any

import httpx

from agent_runtime.model_router.providers import (
    ChatMessage,
    LLMProvider,
    ProviderError,
    ProviderResponse,
)


class OpenRouterProvider(LLMProvider):
    """Remote LLM provider using OpenRouter's OpenAI-compatible chat completions API."""

    provider_name = "openrouter"
    DEFAULT_BASE_URL = "https://openrouter.ai/api/v1"

    def __init__(
        self,
        api_key: str,
        base_url: str = DEFAULT_BASE_URL,
        client: httpx.AsyncClient | None = None,
        app_name: str = "agent-runtime",
    ) -> None:
        self._api_key = api_key
        self.base_url = base_url.rstrip("/")
        self._client = client
        self._app_name = app_name

    def _sanitize(self, text: str) -> str:
        if self._api_key:
            return text.replace(self._api_key, "[REDACTED]")
        return text

    async def chat(
        self,
        messages: list[ChatMessage],
        model: str,
        json_schema: dict[str, Any] | None = None,
        timeout: float = 30.0,
    ) -> ProviderResponse:
        if not self._api_key.strip():
            raise ProviderError(
                self.provider_name,
                "OpenRouter API key is not configured",
                retryable=False,
            )
        if not model.strip():
            raise ProviderError(
                self.provider_name,
                "Model name must not be empty",
                retryable=False,
            )

        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
            "X-Title": self._app_name,
        }
        payload: dict[str, Any] = {
            "model": model,
            "messages": [{"role": m.role, "content": m.content} for m in messages],
        }
        if json_schema is not None:
            payload["response_format"] = {"type": "json_object"}

        url = f"{self.base_url}/chat/completions"
        response = await self._post(url=url, headers=headers, payload=payload, timeout=timeout)

        if response.status_code < 200 or response.status_code >= 300:
            retryable = response.status_code >= 500 or response.status_code in {408, 429}
            detail = self._sanitize(self._extract_error_detail(response))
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
                self._sanitize(f"Invalid JSON response from OpenRouter: {exc}"),
                retryable=False,
            ) from exc

        if not isinstance(data, dict):
            raise ProviderError(
                self.provider_name,
                "Unexpected non-object JSON response from OpenRouter",
                retryable=False,
            )

        choices = data.get("choices")
        if not isinstance(choices, list) or not choices:
            raise ProviderError(
                self.provider_name,
                "Missing choices in OpenRouter response",
                retryable=False,
            )

        first_choice = choices[0]
        message_obj = first_choice.get("message") if isinstance(first_choice, dict) else None
        content = message_obj.get("content") if isinstance(message_obj, dict) else None
        if not isinstance(content, str):
            raise ProviderError(
                self.provider_name,
                "Missing message.content in OpenRouter response",
                retryable=False,
            )

        return ProviderResponse(
            content=content,
            provider=self.provider_name,
            model=str(data.get("model") or model),
            raw=data,
        )

    async def _post(
        self,
        url: str,
        headers: dict[str, str],
        payload: dict[str, Any],
        timeout: float,
    ) -> httpx.Response:
        try:
            if self._client is not None:
                return await self._client.post(
                    url, headers=headers, json=payload, timeout=timeout
                )
            async with httpx.AsyncClient(timeout=timeout) as client:
                return await client.post(url, headers=headers, json=payload, timeout=timeout)
        except httpx.TimeoutException as exc:
            raise ProviderError(
                self.provider_name,
                f"Request timed out after {timeout}s",
                retryable=True,
            ) from exc
        except httpx.RequestError as exc:
            raise ProviderError(
                self.provider_name,
                self._sanitize(f"Connection error: {exc}"),
                retryable=True,
            ) from exc

    @staticmethod
    def _extract_error_detail(response: httpx.Response) -> str:
        try:
            data = response.json()
            if isinstance(data, dict):
                error_obj = data.get("error")
                if isinstance(error_obj, dict) and "message" in error_obj:
                    return str(error_obj["message"])
                if error_obj is not None:
                    return str(error_obj)
        except ValueError:
            pass
        return response.text[:300] if response.text else "empty response"
