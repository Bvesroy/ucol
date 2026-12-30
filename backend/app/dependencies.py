"""Shared FastAPI dependencies and Phase 2+ integration protocols."""

from collections.abc import Generator
from typing import Any, Protocol, runtime_checkable

from fastapi import Depends
from sqlalchemy.orm import Session

from app.database import get_db
from app.security.authentication import verify_internal_token

require_internal_auth = Depends(verify_internal_token)


def get_db_session() -> Generator[Session, None, None]:
    """Provide a SQLAlchemy session for FastAPI route dependencies."""
    yield from get_db()


@runtime_checkable
class QueuePublisherProtocol(Protocol):
    """Interface for publishing background jobs or events to a queue."""

    async def publish(self, topic: str, payload: dict[str, Any]) -> None: ...


@runtime_checkable
class ProjectTrackerProtocol(Protocol):
    """Interface for syncing task state with an external project tracker."""

    async def sync_task(
        self,
        task_id: str,
        status: str,
        metadata: dict[str, Any] | None = None,
    ) -> None: ...


@runtime_checkable
class AutomationWebhookProtocol(Protocol):
    """Interface for emitting automation webhook events."""

    async def emit(self, event: str, payload: dict[str, Any]) -> None: ...


@runtime_checkable
class SandboxProviderProtocol(Protocol):
    """Interface for provisioning and tearing down execution sandboxes."""

    async def create_sandbox(self, config: dict[str, Any] | None = None) -> str: ...

    async def destroy_sandbox(self, sandbox_id: str) -> None: ...


@runtime_checkable
class McpRegistryProtocol(Protocol):
    """Interface for discovering and invoking registered MCP tools."""

    async def list_tools(self) -> list[dict[str, Any]]: ...

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]: ...


class NoOpQueuePublisher:
    """Default no-op queue publisher stub."""

    async def publish(self, topic: str, payload: dict[str, Any]) -> None:
        return None


class NoOpProjectTracker:
    """Default no-op project tracker stub."""

    async def sync_task(
        self,
        task_id: str,
        status: str,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        return None


class NoOpAutomationWebhook:
    """Default no-op automation webhook stub."""

    async def emit(self, event: str, payload: dict[str, Any]) -> None:
        return None


class NoOpSandboxProvider:
    """Default no-op sandbox provider stub."""

    async def create_sandbox(self, config: dict[str, Any] | None = None) -> str:
        return "noop-sandbox"

    async def destroy_sandbox(self, sandbox_id: str) -> None:
        return None


class NoOpMcpRegistry:
    """Default no-op MCP registry stub."""

    async def list_tools(self) -> list[dict[str, Any]]:
        return []

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        return {}


def get_queue_publisher() -> QueuePublisherProtocol:
    """Provide the configured queue publisher."""
    return NoOpQueuePublisher()


def get_project_tracker() -> ProjectTrackerProtocol:
    """Provide the configured project tracker."""
    return NoOpProjectTracker()


def get_automation_webhook() -> AutomationWebhookProtocol:
    """Provide the configured automation webhook emitter."""
    return NoOpAutomationWebhook()


def get_sandbox_provider() -> SandboxProviderProtocol:
    """Provide the configured sandbox provider."""
    return NoOpSandboxProvider()


def get_mcp_registry() -> McpRegistryProtocol:
    """Provide the configured MCP registry."""
    return NoOpMcpRegistry()


__all__ = [
    "AutomationWebhookProtocol",
    "McpRegistryProtocol",
    "NoOpAutomationWebhook",
    "NoOpMcpRegistry",
    "NoOpProjectTracker",
    "NoOpQueuePublisher",
    "NoOpSandboxProvider",
    "ProjectTrackerProtocol",
    "QueuePublisherProtocol",
    "SandboxProviderProtocol",
    "get_automation_webhook",
    "get_db",
    "get_db_session",
    "get_mcp_registry",
    "get_project_tracker",
    "get_queue_publisher",
    "get_sandbox_provider",
    "require_internal_auth",
    "verify_internal_token",
]
