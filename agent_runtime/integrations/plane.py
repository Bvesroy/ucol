"""Plane issue-tracker async client and ExternalIntegrationHook adapter."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Coroutine
from typing import Any

import httpx

from agent_runtime.config import AgentRuntimeSettings, redact_secrets
from agent_runtime.execution.schemas import ExecutionMetricsReport, ExecutionResult
from agent_runtime.monitoring.watchdog import WatchdogAlert

logger = logging.getLogger(__name__)

_STATUS_TO_PLANE_STATE: dict[str, str] = {
    "pending": "backlog",
    "queued": "backlog",
    "planning": "todo",
    "planned": "todo",
    "running": "in_progress",
    "in_progress": "in_progress",
    "succeeded": "done",
    "completed": "done",
    "failed": "cancelled",
    "cancelled": "cancelled",
    "timed_out": "cancelled",
}


class PlaneClientError(Exception):
    """Raised when a Plane API request fails or returns an invalid response."""

    def __init__(self, message: str, status_code: int | None = None) -> None:
        self.status_code: int | None = status_code
        self.message: str = message
        super().__init__(message)


class PlaneClient:
    """Async HTTPX client for Plane issue tracking with bounded retries and redaction."""

    def __init__(
        self,
        base_url: str = "",
        api_token: str = "",
        *,
        workspace_slug: str = "",
        project_id: str = "",
        timeout: float = 15.0,
        max_retries: int = 2,
        retry_backoff_seconds: float = 0.1,
        settings: AgentRuntimeSettings | None = None,
        client: httpx.AsyncClient | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.base_url = base_url.strip().rstrip("/")
        self._api_token = api_token.strip()
        self.workspace_slug = workspace_slug.strip()
        self.project_id = project_id.strip()
        self.timeout = timeout
        self.max_retries = max(0, max_retries)
        self.retry_backoff_seconds = max(0.0, retry_backoff_seconds)
        self._settings = settings

        if client is not None:
            self._client = client
            self._owns_client = False
        else:
            self._client = httpx.AsyncClient(
                base_url=self.base_url or "http://localhost",
                timeout=self.timeout,
                transport=transport,
            )
            self._owns_client = True

    async def __aenter__(self) -> PlaneClient:
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        """Close the underlying httpx.AsyncClient if owned by this instance."""
        if self._owns_client:
            await self._client.aclose()

    @property
    def is_configured(self) -> bool:
        """Return True when Plane base_url and API token are both configured."""
        return bool(self.base_url and self._api_token)

    def _redact(self, text: str) -> str:
        """Strip configured Plane API token and runtime secrets from text."""
        redacted = redact_secrets(text, self._settings)
        if self._api_token:
            redacted = redacted.replace(self._api_token, "[REDACTED]")
        return redacted

    def _headers(self, idempotency_key: str | None = None) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self._api_token:
            headers["X-API-Key"] = self._api_token
        if idempotency_key:
            headers["X-Idempotency-Key"] = idempotency_key
        return headers

    def _issues_base_path(self, project_id: str | None = None) -> str:
        proj = (project_id or self.project_id).strip()
        if self.workspace_slug and proj:
            return f"/api/v1/workspaces/{self.workspace_slug}/projects/{proj}/issues"
        if proj:
            return f"/api/v1/projects/{proj}/issues"
        return "/api/v1/issues"

    def _build_url(self, path: str) -> str:
        if self._client.base_url and str(self._client.base_url):
            return path
        return f"{self.base_url}{path}"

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

    async def _request(
        self,
        method: str,
        path: str,
        *,
        json: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        if not self.base_url:
            raise PlaneClientError("Plane base_url is not configured.")

        url = self._build_url(path)
        headers = self._headers(idempotency_key)
        last_error: PlaneClientError | None = None

        for attempt in range(self.max_retries + 1):
            try:
                response = await self._client.request(
                    method=method,
                    url=url,
                    json=json,
                    params=params,
                    headers=headers,
                    timeout=self.timeout,
                )
            except httpx.TimeoutException as exc:
                safe_msg = self._redact(f"Plane request timed out: {exc}")
                logger.warning(
                    "Plane %s %s timeout (attempt %d/%d)",
                    method,
                    path,
                    attempt + 1,
                    self.max_retries + 1,
                )
                last_error = PlaneClientError(safe_msg, status_code=None)
                if attempt < self.max_retries:
                    await self._sleep_backoff(attempt)
                    continue
                raise last_error from exc
            except httpx.TransportError as exc:
                safe_msg = self._redact(f"Plane transport error: {exc}")
                logger.warning(
                    "Plane %s %s transport error (attempt %d/%d): %s",
                    method,
                    path,
                    attempt + 1,
                    self.max_retries + 1,
                    safe_msg,
                )
                last_error = PlaneClientError(safe_msg, status_code=None)
                if attempt < self.max_retries:
                    await self._sleep_backoff(attempt)
                    continue
                raise last_error from exc

            if 500 <= response.status_code < 600:
                detail = self._extract_error_detail(response)
                logger.warning(
                    "Plane %s %s returned %d (attempt %d/%d): %s",
                    method,
                    path,
                    response.status_code,
                    attempt + 1,
                    self.max_retries + 1,
                    detail,
                )
                last_error = PlaneClientError(
                    f"Plane server error ({response.status_code}): {detail}",
                    status_code=response.status_code,
                )
                if attempt < self.max_retries:
                    await self._sleep_backoff(attempt)
                    continue
                raise last_error

            if response.status_code < 200 or response.status_code >= 300:
                detail = self._extract_error_detail(response)
                raise PlaneClientError(
                    f"Plane request failed ({response.status_code}): {detail}",
                    status_code=response.status_code,
                )

            if not response.content:
                return {}
            try:
                data = response.json()
            except ValueError as exc:
                raise PlaneClientError(
                    "Invalid JSON response from Plane",
                    status_code=response.status_code,
                ) from exc

            if isinstance(data, dict):
                return data
            return {"data": data}

        assert last_error is not None  # pragma: no cover
        raise last_error

    async def create_or_update_issue(
        self,
        *,
        task_id: str,
        title: str,
        description: str = "",
        state: str | None = None,
        issue_id: str | None = None,
        project_id: str | None = None,
        labels: list[str] | None = None,
        metadata: dict[str, Any] | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Create a new Plane issue or update an existing one if issue_id is provided."""
        base_path = self._issues_base_path(project_id)
        payload: dict[str, Any] = {
            "name": title,
            "description_html": description,
            "external_id": task_id,
        }
        if state is not None:
            payload["state"] = _STATUS_TO_PLANE_STATE.get(state.lower(), state)
        if labels:
            payload["labels"] = list(labels)
        if metadata:
            payload["metadata"] = dict(metadata)

        if issue_id:
            return await self._request(
                "PATCH",
                f"{base_path}/{issue_id}/",
                json=payload,
                idempotency_key=idempotency_key,
            )
        return await self._request(
            "POST",
            f"{base_path}/",
            json=payload,
            idempotency_key=idempotency_key,
        )

    async def sync_task_status(
        self,
        *,
        task_id: str,
        status: str,
        issue_id: str | None = None,
        project_id: str | None = None,
        summary: str = "",
        metadata: dict[str, Any] | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Synchronize a UCOL task status to Plane."""
        mapped_state = _STATUS_TO_PLANE_STATE.get(status.lower(), status)
        if issue_id:
            base_path = self._issues_base_path(project_id)
            payload: dict[str, Any] = {
                "state": mapped_state,
                "external_id": task_id,
            }
            if summary:
                payload["description_html"] = summary
            if metadata:
                payload["metadata"] = dict(metadata)
            return await self._request(
                "PATCH",
                f"{base_path}/{issue_id}/",
                json=payload,
                idempotency_key=idempotency_key,
            )

        return await self.create_or_update_issue(
            task_id=task_id,
            title=f"UCOL Task {task_id}",
            description=summary,
            state=mapped_state,
            project_id=project_id,
            metadata=metadata,
            idempotency_key=idempotency_key,
        )

    async def add_comment(
        self,
        *,
        issue_id: str,
        comment: str,
        project_id: str | None = None,
        metadata: dict[str, Any] | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Add a comment to an existing Plane issue."""
        if not issue_id:
            raise PlaneClientError("issue_id is required to add a comment.")
        base_path = self._issues_base_path(project_id)
        payload: dict[str, Any] = {"comment_html": comment}
        if metadata:
            payload["metadata"] = dict(metadata)
        return await self._request(
            "POST",
            f"{base_path}/{issue_id}/comments/",
            json=payload,
            idempotency_key=idempotency_key,
        )


class PlaneIntegrationHook:
    """ExternalIntegrationHook adapter for Plane that no-ops safely when disabled."""

    name: str = "plane"

    def __init__(
        self,
        *,
        plane_enabled: bool | None = None,
        base_url: str = "",
        api_token: str = "",
        workspace_slug: str = "",
        project_id: str = "",
        settings: AgentRuntimeSettings | None = None,
        client: PlaneClient | None = None,
    ) -> None:
        resolved_enabled = (
            plane_enabled
            if plane_enabled is not None
            else (settings.plane_enabled if settings is not None else False)
        )
        self._base_url = base_url.strip()
        self._api_token = api_token.strip()
        self.enabled: bool = bool(
            resolved_enabled
            and (client is not None or (self._base_url and self._api_token))
        )
        if client is not None:
            self._client: PlaneClient | None = client
        elif self.enabled:
            self._client = PlaneClient(
                base_url=self._base_url,
                api_token=self._api_token,
                workspace_slug=workspace_slug,
                project_id=project_id,
                settings=settings,
            )
        else:
            self._client = None
        self._task_issues: dict[str, str] = {}

    def _dispatch(self, coro: Coroutine[Any, Any, dict[str, Any]], label: str) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            try:
                asyncio.run(coro)
            except Exception as exc:
                logger.warning("PlaneIntegrationHook.%s failed: %s", label, exc)
            return

        task = loop.create_task(coro)

        def _on_done(done_task: asyncio.Task[dict[str, Any]]) -> None:
            if done_task.cancelled():
                return
            exc = done_task.exception()
            if exc is not None:
                logger.warning("PlaneIntegrationHook.%s failed: %s", label, exc)

        task.add_done_callback(_on_done)

    def on_task_started(
        self, task_id: str, metadata: dict[str, Any] | None = None
    ) -> None:
        """Create or update a Plane issue when a task starts."""
        if not self.enabled or self._client is None:
            logger.debug("PlaneIntegrationHook.on_task_started no-op for task_id=%s", task_id)
            return

        meta = dict(metadata or {})
        title = str(meta.get("title") or f"UCOL Task {task_id}")
        description = str(meta.get("description") or "")
        issue_id = meta.get("plane_issue_id") or self._task_issues.get(task_id)

        async def _run() -> dict[str, Any]:
            assert self._client is not None
            resp = await self._client.create_or_update_issue(
                task_id=task_id,
                title=title,
                description=description,
                state="running",
                issue_id=str(issue_id) if issue_id else None,
                metadata=meta,
            )
            created_id = resp.get("id") or resp.get("issue_id")
            if created_id:
                self._task_issues[task_id] = str(created_id)
            return resp

        self._dispatch(_run(), "on_task_started")

    def on_task_completed(
        self,
        task_id: str,
        result: ExecutionResult,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        """Sync task completion status to Plane."""
        if not self.enabled or self._client is None:
            logger.debug(
                "PlaneIntegrationHook.on_task_completed no-op for task_id=%s", task_id
            )
            return

        meta = dict(metadata or {})
        issue_id = meta.get("plane_issue_id") or self._task_issues.get(task_id)
        summary = f"Execution {result.session_id} finished with status={result.status}"
        if result.error:
            summary = f"{summary}: {result.error}"

        async def _run() -> dict[str, Any]:
            assert self._client is not None
            return await self._client.sync_task_status(
                task_id=task_id,
                status=result.status,
                issue_id=str(issue_id) if issue_id else None,
                summary=summary,
                metadata=meta,
            )

        self._dispatch(_run(), "on_task_completed")

    def on_alert(self, alert: WatchdogAlert) -> None:
        """Post a comment on the linked Plane issue for a watchdog alert."""
        if not self.enabled or self._client is None:
            logger.debug(
                "PlaneIntegrationHook.on_alert no-op for alert_type=%s", alert.alert_type
            )
            return

        issue_id = self._task_issues.get(alert.task_id)
        if not issue_id:
            logger.debug(
                "PlaneIntegrationHook.on_alert skipped: no linked issue_id for task_id=%s",
                alert.task_id,
            )
            return

        async def _run() -> dict[str, Any]:
            assert self._client is not None
            return await self._client.add_comment(
                issue_id=issue_id,
                comment=f"[{alert.alert_type}] {alert.message}",
            )

        self._dispatch(_run(), "on_alert")

    def on_metrics_snapshot(self, report: ExecutionMetricsReport) -> None:
        """No-op for Plane on periodic metrics snapshots."""
        if not self.enabled:
            logger.debug("PlaneIntegrationHook.on_metrics_snapshot no-op")
            return
        logger.debug(
            "PlaneIntegrationHook.on_metrics_snapshot observed total_executions=%d",
            report.total_executions,
        )
