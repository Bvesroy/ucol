"""n8n webhook client and ExternalIntegrationHook adapter."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Coroutine
from datetime import datetime, timezone
from typing import Any

import httpx

from agent_runtime.config import AgentRuntimeSettings, redact_secrets
from agent_runtime.execution.schemas import ExecutionMetricsReport, ExecutionResult
from agent_runtime.monitoring.watchdog import WatchdogAlert

logger = logging.getLogger(__name__)


class N8nClientError(Exception):
    """Raised when an n8n webhook request fails or returns an invalid response."""

    def __init__(self, message: str, status_code: int | None = None) -> None:
        self.status_code: int | None = status_code
        self.message: str = message
        super().__init__(message)


class N8nClient:
    """Async HTTPX webhook client for n8n with bounded retries and secret redaction."""

    def __init__(
        self,
        webhook_url: str = "",
        api_key: str = "",
        *,
        timeout: float = 15.0,
        max_retries: int = 2,
        retry_backoff_seconds: float = 0.1,
        settings: AgentRuntimeSettings | None = None,
        client: httpx.AsyncClient | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.webhook_url = webhook_url.strip()
        self._api_key = api_key.strip()
        self.timeout = timeout
        self.max_retries = max(0, max_retries)
        self.retry_backoff_seconds = max(0.0, retry_backoff_seconds)
        self._settings = settings

        if client is not None:
            self._client = client
            self._owns_client = False
        else:
            self._client = httpx.AsyncClient(
                timeout=self.timeout,
                transport=transport,
            )
            self._owns_client = True

    async def __aenter__(self) -> N8nClient:
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        """Close the underlying httpx.AsyncClient if owned by this instance."""
        if self._owns_client:
            await self._client.aclose()

    @property
    def is_configured(self) -> bool:
        """Return True when the n8n webhook URL is configured."""
        return bool(self.webhook_url)

    def _redact(self, text: str) -> str:
        """Ensure n8n API key and runtime secrets never appear in logs or errors."""
        redacted = redact_secrets(text, self._settings)
        if self._api_key:
            redacted = redacted.replace(self._api_key, "[REDACTED]")
        return redacted

    def _headers(self, idempotency_key: str | None = None) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self._api_key:
            headers["X-N8N-API-KEY"] = self._api_key
        if idempotency_key:
            headers["X-Idempotency-Key"] = idempotency_key
        return headers

    async def _sleep_backoff(self, attempt: int) -> None:
        if self.retry_backoff_seconds > 0:
            delay = min(self.retry_backoff_seconds * (2**attempt), 1.0)
            await asyncio.sleep(delay)

    def _extract_error_detail(self, response: httpx.Response) -> str:
        try:
            body = response.json()
            if isinstance(body, dict):
                detail = body.get("detail") or body.get("message") or body.get("error")
                if detail is not None:
                    return self._redact(str(detail))
        except ValueError:
            pass
        text = response.text.strip()
        return self._redact(text[:300] if text else f"HTTP {response.status_code}")

    async def trigger_workflow(
        self,
        event_type: str,
        payload: dict[str, Any] | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Trigger an n8n webhook workflow with bounded retries and idempotency."""
        if not self.webhook_url:
            raise N8nClientError("n8n webhook_url is not configured.")

        body: dict[str, Any] = {
            "event_type": event_type,
            "idempotency_key": idempotency_key,
            "payload": dict(payload or {}),
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
        headers = self._headers(idempotency_key)
        last_error: N8nClientError | None = None

        for attempt in range(self.max_retries + 1):
            try:
                response = await self._client.post(
                    url=self.webhook_url,
                    json=body,
                    headers=headers,
                    timeout=self.timeout,
                )
            except httpx.TimeoutException as exc:
                safe_msg = self._redact(f"n8n webhook timed out: {exc}")
                logger.warning(
                    "n8n trigger_workflow %s timeout (attempt %d/%d)",
                    event_type,
                    attempt + 1,
                    self.max_retries + 1,
                )
                last_error = N8nClientError(safe_msg, status_code=None)
                if attempt < self.max_retries:
                    await self._sleep_backoff(attempt)
                    continue
                raise last_error from exc
            except httpx.TransportError as exc:
                safe_msg = self._redact(f"n8n webhook transport error: {exc}")
                logger.warning(
                    "n8n trigger_workflow %s transport error (attempt %d/%d): %s",
                    event_type,
                    attempt + 1,
                    self.max_retries + 1,
                    safe_msg,
                )
                last_error = N8nClientError(safe_msg, status_code=None)
                if attempt < self.max_retries:
                    await self._sleep_backoff(attempt)
                    continue
                raise last_error from exc

            if 500 <= response.status_code < 600:
                detail = self._extract_error_detail(response)
                logger.warning(
                    "n8n trigger_workflow %s returned %d (attempt %d/%d): %s",
                    event_type,
                    response.status_code,
                    attempt + 1,
                    self.max_retries + 1,
                    detail,
                )
                last_error = N8nClientError(
                    f"n8n server error ({response.status_code}): {detail}",
                    status_code=response.status_code,
                )
                if attempt < self.max_retries:
                    await self._sleep_backoff(attempt)
                    continue
                raise last_error

            if response.status_code < 200 or response.status_code >= 300:
                detail = self._extract_error_detail(response)
                raise N8nClientError(
                    f"n8n webhook failed ({response.status_code}): {detail}",
                    status_code=response.status_code,
                )

            if not response.content:
                return {"status": "accepted", "event_type": event_type}
            try:
                data = response.json()
            except ValueError:
                return {
                    "status": "accepted",
                    "event_type": event_type,
                    "raw": self._redact(response.text[:300]),
                }
            if isinstance(data, dict):
                return data
            return {"data": data}

        assert last_error is not None  # pragma: no cover
        raise last_error


class N8nIntegrationHook:
    """ExternalIntegrationHook adapter for n8n that no-ops safely when disabled."""

    name: str = "n8n"

    def __init__(
        self,
        *,
        n8n_enabled: bool | None = None,
        webhook_url: str = "",
        api_key: str = "",
        settings: AgentRuntimeSettings | None = None,
        client: N8nClient | None = None,
    ) -> None:
        resolved_enabled = (
            n8n_enabled
            if n8n_enabled is not None
            else (settings.n8n_enabled if settings is not None else False)
        )
        self._webhook_url = webhook_url.strip()
        self.enabled: bool = bool(
            resolved_enabled and (client is not None or self._webhook_url)
        )
        if client is not None:
            self._client: N8nClient | None = client
        elif self.enabled:
            self._client = N8nClient(
                webhook_url=self._webhook_url,
                api_key=api_key,
                settings=settings,
            )
        else:
            self._client = None

    def _dispatch(self, coro: Coroutine[Any, Any, dict[str, Any]], label: str) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            try:
                asyncio.run(coro)
            except Exception as exc:
                logger.warning("N8nIntegrationHook.%s failed: %s", label, exc)
            return

        task = loop.create_task(coro)

        def _on_done(done_task: asyncio.Task[dict[str, Any]]) -> None:
            if done_task.cancelled():
                return
            exc = done_task.exception()
            if exc is not None:
                logger.warning("N8nIntegrationHook.%s failed: %s", label, exc)

        task.add_done_callback(_on_done)

    def on_task_started(
        self, task_id: str, metadata: dict[str, Any] | None = None
    ) -> None:
        """Trigger an n8n workflow event when a task starts."""
        if not self.enabled or self._client is None:
            logger.debug("N8nIntegrationHook.on_task_started no-op for task_id=%s", task_id)
            return

        payload = {"task_id": task_id, "metadata": dict(metadata or {})}
        self._dispatch(
            self._client.trigger_workflow(
                "task.started",
                payload,
                idempotency_key=f"n8n-task-started-{task_id}",
            ),
            "on_task_started",
        )

    def on_task_completed(
        self,
        task_id: str,
        result: ExecutionResult,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        """Trigger an n8n workflow event when a task finishes."""
        if not self.enabled or self._client is None:
            logger.debug(
                "N8nIntegrationHook.on_task_completed no-op for task_id=%s", task_id
            )
            return

        payload = {
            "task_id": task_id,
            "session_id": result.session_id,
            "status": result.status,
            "exit_code": result.exit_code,
            "duration_sec": result.duration_sec,
            "error": result.error,
            "metadata": dict(metadata or {}),
        }
        self._dispatch(
            self._client.trigger_workflow(
                "task.completed",
                payload,
                idempotency_key=f"n8n-task-completed-{task_id}-{result.session_id}",
            ),
            "on_task_completed",
        )

    def on_alert(self, alert: WatchdogAlert) -> None:
        """Forward a watchdog alert to n8n."""
        if not self.enabled or self._client is None:
            logger.debug(
                "N8nIntegrationHook.on_alert no-op for alert_type=%s", alert.alert_type
            )
            return

        payload = alert.model_dump(mode="json")
        self._dispatch(
            self._client.trigger_workflow(
                "watchdog.alert",
                payload,
                idempotency_key=f"n8n-alert-{alert.task_id}-{alert.alert_type}",
            ),
            "on_alert",
        )

    def on_metrics_snapshot(self, report: ExecutionMetricsReport) -> None:
        """Publish an aggregated metrics snapshot to n8n."""
        if not self.enabled or self._client is None:
            logger.debug("N8nIntegrationHook.on_metrics_snapshot no-op")
            return

        payload = report.model_dump(mode="json")
        self._dispatch(
            self._client.trigger_workflow("metrics.snapshot", payload),
            "on_metrics_snapshot",
        )
