from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any, Literal

from pydantic import BaseModel, Field


class ChatMessage(BaseModel):
    """A single message in a chat completion request."""

    role: Literal["system", "user", "assistant"]
    content: str


class ProviderResponse(BaseModel):
    """Normalized response returned by an LLM provider."""

    content: str
    provider: str
    model: str
    raw: dict[str, Any] = Field(default_factory=dict)


class ProviderError(Exception):
    """Error raised when an LLM provider call fails."""

    def __init__(self, provider: str, message: str, retryable: bool = False) -> None:
        self.provider = provider
        self.message = message
        self.retryable = retryable
        super().__init__(f"[{provider}] {message}")


class LLMProvider(ABC):
    """Abstract base class for LLM provider adapters."""

    @abstractmethod
    async def chat(
        self,
        messages: list[ChatMessage],
        model: str,
        json_schema: dict[str, Any] | None = None,
        timeout: float = 30.0,
    ) -> ProviderResponse:
        """Send chat messages to the provider and return a normalized response."""
