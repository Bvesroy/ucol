"""Async HTTP client for Agent 1's Task & State Backend."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import httpx

logger = logging.getLogger(__name__)


class BackendClientError(Exception):
    """Raised when a backend API request fails or returns an invalid response."""

    def __init__(self, message: str, status_code: int | None = None) -> None:
        self.status_code: int | None = status_code
        self.message: str = message
        super().__init__(message)


class BackendClient:
    """Async HTTP client for the Task & State Backend API."""

    def __init__(
        self,
        base_url: str,
        internal_api_token: str = "",
        *,
        timeout: float = 30.0,
        max_retries: int = 2,
        retry_backoff_seconds: float = 0.1,
        client: httpx.AsyncClient | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self._internal_api_token = internal_api_token
        self.timeout = timeout
        self.max_retries = max(0, max_retries)
        self.retry_backoff_seconds = max(0.0, retry_backoff_seconds)

        if client is not None:
            self._client = client
            self._owns_client = False
        else:
            self._client = httpx.AsyncClient(
                base_url=self.base_url,
                timeout=self.timeout,
                transport=transport,
            )
            self._owns_client = True

    async def __aenter__(self) -> BackendClient:
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        """Close the underlying httpx.AsyncClient if owned by this instance."""
        if self._owns_client:
            await self._client.aclose()

    def _redact(self, text: str) -> str:
        """Ensure internal_api_token never appears in logs or error messages."""
        if self._internal_api_token:
            return text.replace(self._internal_api_token, "[REDACTED]")
        return text

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self._internal_api_token:
            headers["Authorization"] = f"Bearer {self._internal_api_token}"
        return headers

    def _build_url(self, path: str) -> str:
        if self._client.base_url and str(self._client.base_url):
            return path
        return f"{self.base_url}{path}"

    async def _request(
        self,
        method: str,
        path: str,
        *,
        json: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
    ) -> Any:
        url = self._build_url(path)
        last_error: BackendClientError | None = None

        for attempt in range(self.max_retries + 1):
            try:
                response = await self._client.request(
                    method=method,
                    url=url,
                    json=json,
                    params=params,
                    headers=self._headers(),
                    timeout=self.timeout,
                )
            except httpx.TimeoutException as exc:
                safe_msg = self._redact(f"Backend request timed out: {exc}")
                logger.warning(
                    "Backend %s %s timeout (attempt %d/%d)",
                    method,
                    path,
                    attempt + 1,
                    self.max_retries + 1,
                )
                last_error = BackendClientError(safe_msg, status_code=None)
                if attempt < self.max_retries:
                    await self._sleep_backoff(attempt)
                    continue
                raise last_error from exc
            except httpx.TransportError as exc:
                safe_msg = self._redact(f"Backend connection error: {exc}")
                logger.warning(
                    "Backend %s %s transport error (attempt %d/%d): %s",
                    method,
                    path,
                    attempt + 1,
                    self.max_retries + 1,
                    safe_msg,
                )
                last_error = BackendClientError(safe_msg, status_code=None)
                if attempt < self.max_retries:
                    await self._sleep_backoff(attempt)
                    continue
                raise last_error from exc

            if 500 <= response.status_code < 600:
                detail = self._extract_error_detail(response)
                logger.warning(
                    "Backend %s %s returned %d (attempt %d/%d): %s",
                    method,
                    path,
                    response.status_code,
                    attempt + 1,
                    self.max_retries + 1,
                    detail,
                )
                last_error = BackendClientError(
                    f"Backend server error ({response.status_code}): {detail}",
                    status_code=response.status_code,
                )
                if attempt < self.max_retries:
                    await self._sleep_backoff(attempt)
                    continue
                raise last_error

            if response.status_code < 200 or response.status_code >= 300:
                detail = self._extract_error_detail(response)
                raise BackendClientError(
                    f"Backend request failed ({response.status_code}): {detail}",
                    status_code=response.status_code,
                )

            try:
                return response.json()
            except ValueError as exc:
                raise BackendClientError(
                    "Invalid JSON response from backend",
                    status_code=response.status_code,
                ) from exc

        assert last_error is not None  # pragma: no cover
        raise last_error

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

    @staticmethod
    def _ensure_dict(data: Any, endpoint: str) -> dict[str, Any]:
        if not isinstance(data, dict):
            raise BackendClientError(
                f"Expected JSON object from {endpoint}, got {type(data).__name__}",
                status_code=None,
            )
        return data

    @staticmethod
    def _extract_list(
        data: Any,
        keys: tuple[str, ...],
        method_name: str,
    ) -> list[dict[str, Any]]:
        if isinstance(data, list):
            return [item for item in data if isinstance(item, dict)]
        if isinstance(data, dict):
            for key in keys:
                if isinstance(data.get(key), list):
                    return [item for item in data[key] if isinstance(item, dict)]
        raise BackendClientError(
            f"Unexpected {method_name} response type: {type(data).__name__}",
            status_code=None,
        )

    async def create_task(
        self,
        *,
        external_user_id: str,
        input_text: str | None = None,
        raw_input: str | None = None,
        title: str | None = None,
        idempotency_key: str | None = None,
        source: str = "telegram",
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Create a new task via POST /api/v1/tasks."""
        resolved_input = input_text if input_text is not None else raw_input
        if resolved_input is None:
            resolved_input = title
        if not resolved_input:
            raise ValueError("input_text or raw_input must be provided")

        payload: dict[str, Any] = {
            "source": source,
            "external_user_id": external_user_id,
            "input_text": resolved_input,
            "idempotency_key": idempotency_key,
        }
        data = await self._request("POST", "/api/v1/tasks", json=payload)
        return self._ensure_dict(data, "POST /api/v1/tasks")

    async def get_task(self, task_id: str) -> dict[str, Any]:
        """Fetch a task by ID via GET /api/v1/tasks/{task_id}."""
        data = await self._request("GET", f"/api/v1/tasks/{task_id}")
        return self._ensure_dict(data, f"GET /api/v1/tasks/{task_id}")

    async def list_recent_tasks(
        self,
        *,
        external_user_id: str | None = None,
        limit: int = 10,
        status: str | None = None,
    ) -> list[dict[str, Any]]:
        """List recent tasks via GET /api/v1/tasks."""
        params: dict[str, Any] = {"limit": limit}
        if external_user_id is not None:
            params["external_user_id"] = external_user_id
        if status is not None:
            params["status"] = status

        data = await self._request("GET", "/api/v1/tasks", params=params)
        if isinstance(data, list):
            return [item for item in data if isinstance(item, dict)]
        if isinstance(data, dict):
            for key in ("tasks", "items"):
                if isinstance(data.get(key), list):
                    return [item for item in data[key] if isinstance(item, dict)]
        raise BackendClientError(
            f"Unexpected list_recent_tasks response type: {type(data).__name__}",
            status_code=None,
        )

    async def transition_task(
        self,
        task_id: str,
        to_status: str,
        reason: str | None = None,
        data: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Transition a task to a new state via POST /api/v1/tasks/{task_id}/transition."""
        payload = {
            "to_status": to_status.lower(),
            "message": reason or "",
            "data": data or {},
        }
        resp = await self._request(
            "POST", f"/api/v1/tasks/{task_id}/transition", json=payload
        )
        return self._ensure_dict(resp, f"POST /api/v1/tasks/{task_id}/transition")

    async def save_plan(
        self,
        task_id: str,
        plan_payload: dict[str, Any],
        review: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Atomically store plan + review and mark planned via POST /api/v1/tasks/{task_id}/plan."""
        if review is not None:
            body: dict[str, Any] = {"plan": plan_payload, "review": review}
        elif "plan" in plan_payload and "review" in plan_payload:
            body = {
                "plan": plan_payload["plan"],
                "review": plan_payload["review"],
            }
        else:
            body = {
                "plan": plan_payload,
                "review": plan_payload.get("review", {"verdict": "approved"}),
            }

        resp = await self._request("POST", f"/api/v1/tasks/{task_id}/plan", json=body)
        return self._ensure_dict(resp, f"POST /api/v1/tasks/{task_id}/plan")

    async def record_event(
        self,
        task_id: str,
        event_type: str,
        payload: dict[str, Any] | None = None,
        message: str | None = None,
        data: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Record a task timeline event via POST /api/v1/tasks/{task_id}/events."""
        resolved_message = message or event_type
        resolved_data = data if data is not None else payload
        body = {
            "event_type": event_type,
            "message": resolved_message[:4000],
            "data": resolved_data or {},
        }
        resp = await self._request("POST", f"/api/v1/tasks/{task_id}/events", json=body)
        return self._ensure_dict(resp, f"POST /api/v1/tasks/{task_id}/events")

    async def get_events(self, task_id: str) -> list[dict[str, Any]]:
        """List chronological events for a task via GET /api/v1/tasks/{task_id}/events."""
        data = await self._request("GET", f"/api/v1/tasks/{task_id}/events")
        if isinstance(data, list):
            return [item for item in data if isinstance(item, dict)]
        if isinstance(data, dict) and isinstance(data.get("events"), list):
            return [item for item in data["events"] if isinstance(item, dict)]
        raise BackendClientError(
            f"Unexpected get_events response type: {type(data).__name__}",
            status_code=None,
        )

    async def fail_task(
        self,
        task_id: str,
        error_message: str,
        details: dict[str, Any] | None = None,
        error_code: str = "AGENT_ERROR",
    ) -> dict[str, Any]:
        """Mark a task as failed via POST /api/v1/tasks/{task_id}/fail."""
        resolved_code = error_code
        if details and isinstance(details.get("error_code"), str) and details["error_code"]:
            resolved_code = details["error_code"]
        body = {
            "error_code": resolved_code[:64],
            "message": (error_message or "Task failed")[:4000],
        }
        resp = await self._request("POST", f"/api/v1/tasks/{task_id}/fail", json=body)
        return self._ensure_dict(resp, f"POST /api/v1/tasks/{task_id}/fail")

    # ------------------------------------------------------------------
    # Phase 2: Sandbox & Execution Endpoints
    # ------------------------------------------------------------------

    async def list_sandboxes(self) -> list[dict[str, Any]]:
        """List available execution sandboxes via GET /api/v1/sandboxes."""
        data = await self._request("GET", "/api/v1/sandboxes")
        return self._extract_list(data, ("sandboxes", "items"), "list_sandboxes")

    async def create_execution(
        self, execution_task: dict[str, Any] | Any
    ) -> dict[str, Any]:
        """Create a new execution session via POST /api/v1/executions."""
        if hasattr(execution_task, "model_dump"):
            raw = execution_task.model_dump(mode="json")
        elif isinstance(execution_task, dict):
            raw = dict(execution_task)
        else:
            raise TypeError(
                "execution_task must be a dict or Pydantic model with model_dump()"
            )
        payload = self._normalize_execution_task_payload(raw)
        resp = await self._request("POST", "/api/v1/executions", json=payload)
        return self._ensure_dict(resp, "POST /api/v1/executions")

    @staticmethod
    def _normalize_execution_task_payload(raw: dict[str, Any]) -> dict[str, Any]:
        """Normalize Agent 2 ExecutionTask fields to docs/PHASE2_CONTRACT.md wire schema."""
        if "worker_type" in raw and "working_dir" in raw:
            return raw

        task_id = str(raw.get("task_id") or "")
        subtask_id = str(raw.get("subtask_id") or raw.get("step_id") or "step-1")
        idempotency_key = str(
            raw.get("idempotency_key") or f"exec-{task_id}-{subtask_id}"
        )
        objective = str(raw.get("objective") or subtask_id or "Execute task")
        instructions = str(raw.get("instructions") or objective)
        worker_type = str(raw.get("worker_type") or raw.get("runtime_type") or "shell")
        working_dir = str(raw.get("working_dir") or raw.get("workspace") or "/workspace")
        if not working_dir.strip():
            working_dir = "/workspace"

        res_req = dict(raw.get("resource_requirements") or {})
        raw_net = res_req.pop("network", None)
        if "network_policy" not in res_req:
            if isinstance(raw_net, bool):
                res_req["network_policy"] = "nat" if raw_net else "restricted"
            elif isinstance(raw_net, str) and raw_net.strip():
                res_req["network_policy"] = raw_net.strip()
            else:
                res_req["network_policy"] = "restricted"
        res_req["cpu_cores"] = max(1, int(round(float(res_req.get("cpu_cores", 1)))))
        res_req["ram_mb"] = max(64, int(res_req.get("ram_mb", 512)))
        res_req["disk_mb"] = max(64, int(res_req.get("disk_mb", 1024)))
        res_req["timeout_sec"] = max(1, int(res_req.get("timeout_sec", 300)))

        flags = dict(raw.get("approval_flags") or {})
        wire_flags = {
            "destructive_approved": bool(
                flags.get(
                    "destructive_approved",
                    flags.get("allow_destructive_commands", False),
                )
            ),
            "credential_access_approved": bool(
                flags.get("credential_access_approved", False)
            ),
            "external_publish_approved": bool(
                flags.get("external_publish_approved", False)
            ),
            "infra_change_approved": bool(
                flags.get("infra_change_approved", False)
            ),
        }

        metadata = dict(raw.get("metadata") or {})
        if raw.get("plan_id"):
            metadata.setdefault("plan_id", raw["plan_id"])
        if raw.get("step_id"):
            metadata.setdefault("step_id", raw["step_id"])

        return {
            "schema_version": str(raw.get("schema_version") or "2.0"),
            "task_id": task_id,
            "subtask_id": subtask_id,
            "idempotency_key": idempotency_key,
            "objective": objective,
            "instructions": instructions,
            "worker_type": worker_type,
            "repo_url": raw.get("repo_url"),
            "working_dir": working_dir,
            "required_tools": list(raw.get("required_tools") or []),
            "tool_permissions": list(raw.get("tool_permissions") or []),
            "resource_requirements": res_req,
            "approval_flags": wire_flags,
            "checkpoint_id": raw.get("checkpoint_id"),
            "preferred_provider": raw.get("preferred_provider"),
            "workspace_id": raw.get("workspace_id"),
            "repo_id": raw.get("repo_id"),
            "metadata": metadata,
        }

    async def get_execution(self, session_id: str) -> dict[str, Any]:
        """Fetch an execution session by ID via GET /api/v1/executions/{session_id}."""
        resp = await self._request("GET", f"/api/v1/executions/{session_id}")
        return self._ensure_dict(resp, f"GET /api/v1/executions/{session_id}")

    async def list_executions(
        self,
        task_id: str | None = None,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        """List execution sessions via GET /api/v1/executions."""
        params: dict[str, Any] = {"limit": limit}
        if task_id is not None:
            params["task_id"] = task_id
        data = await self._request("GET", "/api/v1/executions", params=params)
        return self._extract_list(data, ("executions", "items"), "list_executions")

    async def cancel_execution(self, session_id: str) -> dict[str, Any]:
        """Cancel an execution session via POST /api/v1/executions/{session_id}/cancel."""
        resp = await self._request("POST", f"/api/v1/executions/{session_id}/cancel")
        return self._ensure_dict(resp, f"POST /api/v1/executions/{session_id}/cancel")

    async def get_execution_events(self, session_id: str) -> list[dict[str, Any]]:
        """List events for an execution session via GET /api/v1/executions/{session_id}/events."""
        data = await self._request("GET", f"/api/v1/executions/{session_id}/events")
        return self._extract_list(data, ("events", "items"), "get_execution_events")

    async def get_execution_logs(self, session_id: str) -> Any:
        """Fetch logs for an execution session via GET /api/v1/executions/{session_id}/logs."""
        return await self._request("GET", f"/api/v1/executions/{session_id}/logs")

    async def get_execution_artifacts(self, session_id: str) -> list[dict[str, Any]]:
        """List artifacts for an execution session via GET /api/v1/executions/{session_id}/artifacts."""
        data = await self._request("GET", f"/api/v1/executions/{session_id}/artifacts")
        return self._extract_list(
            data, ("artifacts", "items"), "get_execution_artifacts"
        )

    # ------------------------------------------------------------------
    # Phase 3: Repository & Workspace Endpoints
    # ------------------------------------------------------------------

    async def list_repositories(self) -> list[dict[str, Any]]:
        """List approved repositories via GET /api/v1/repositories."""
        data = await self._request("GET", "/api/v1/repositories")
        return self._extract_list(data, ("repositories", "items"), "list_repositories")

    async def allocate_workspace(
        self,
        *,
        task_id: str,
        repo_id: str,
        branch: str | None = None,
        working_branch: str | None = None,
        base_ref: str = "main",
        idempotency_key: str | None = None,
        sandbox_id: str | None = None,
        actor: str = "agent-2",
    ) -> dict[str, Any]:
        """Allocate an isolated repository workspace via POST /api/v1/workspaces."""
        resolved_branch = working_branch or branch
        if not resolved_branch:
            raise ValueError("branch or working_branch must be provided")
        payload: dict[str, Any] = {
            "schema_version": "3.0",
            "task_id": task_id,
            "repo_id": repo_id,
            "base_ref": base_ref,
            "working_branch": resolved_branch,
            "actor": actor,
        }
        if sandbox_id is not None:
            payload["sandbox_id"] = sandbox_id
        if idempotency_key is not None:
            payload["idempotency_key"] = idempotency_key
        resp = await self._request("POST", "/api/v1/workspaces", json=payload)
        return self._ensure_dict(resp, "POST /api/v1/workspaces")

    async def get_workspace(self, workspace_id: str) -> dict[str, Any]:
        """Fetch workspace metadata via GET /api/v1/workspaces/{workspace_id}."""
        resp = await self._request("GET", f"/api/v1/workspaces/{workspace_id}")
        return self._ensure_dict(resp, f"GET /api/v1/workspaces/{workspace_id}")

    async def list_workspaces(
        self,
        *,
        task_id: str | None = None,
        repo_id: str | None = None,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        """List workspaces via GET /api/v1/workspaces."""
        params: dict[str, Any] = {"limit": limit}
        if task_id is not None:
            params["task_id"] = task_id
        if repo_id is not None:
            params["repo_id"] = repo_id
        data = await self._request("GET", "/api/v1/workspaces", params=params)
        return self._extract_list(data, ("workspaces", "items"), "list_workspaces")

    async def get_workspace_status(self, workspace_id: str) -> dict[str, Any]:
        """Fetch git status for a workspace via GET /api/v1/workspaces/{workspace_id}/status."""
        resp = await self._request("GET", f"/api/v1/workspaces/{workspace_id}/status")
        return self._ensure_dict(
            resp, f"GET /api/v1/workspaces/{workspace_id}/status"
        )

    async def get_workspace_diff(self, workspace_id: str) -> dict[str, Any]:
        """Fetch secret-redacted git diff via GET /api/v1/workspaces/{workspace_id}/diff."""
        resp = await self._request("GET", f"/api/v1/workspaces/{workspace_id}/diff")
        return self._ensure_dict(resp, f"GET /api/v1/workspaces/{workspace_id}/diff")

    async def commit_workspace(
        self,
        workspace_id: str,
        *,
        message: str,
        files: list[str] | None = None,
        actor: str = "agent-2",
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Stage and commit changes in a workspace via POST /api/v1/workspaces/{workspace_id}/commit."""
        resolved_key = idempotency_key or f"commit-{workspace_id}-{actor}"
        payload: dict[str, Any] = {
            "message": message,
            "files": list(files) if files is not None else [],
            "actor": actor,
            "idempotency_key": resolved_key,
        }
        resp = await self._request(
            "POST", f"/api/v1/workspaces/{workspace_id}/commit", json=payload
        )
        return self._ensure_dict(
            resp, f"POST /api/v1/workspaces/{workspace_id}/commit"
        )

    async def get_workspace_events(
        self,
        workspace_id: str,
        *,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """List audit events for a workspace via GET /api/v1/workspaces/{workspace_id}/events."""
        data = await self._request(
            "GET",
            f"/api/v1/workspaces/{workspace_id}/events",
            params={"limit": limit},
        )
        return self._extract_list(
            data, ("events", "items"), "get_workspace_events"
        )

    async def cleanup_workspace(self, workspace_id: str) -> dict[str, Any]:
        """Clean up an isolated workspace via POST /api/v1/workspaces/{workspace_id}/cleanup."""
        resp = await self._request("POST", f"/api/v1/workspaces/{workspace_id}/cleanup")
        return self._ensure_dict(resp, f"POST /api/v1/workspaces/{workspace_id}/cleanup")

    async def request_workspace_approval(
        self,
        workspace_id: str,
        *,
        task_id: str = "",
        repo_id: str = "",
        branch: str = "",
        commit_sha: str | None = None,
        requested_by: str = "agent-2",
        actor: str | None = None,
        ttl_sec: int = 600,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Request a trusted publish approval via POST /api/v1/workspaces/{workspace_id}/approvals."""
        resolved_actor = actor or requested_by or "agent-2"
        resolved_key = idempotency_key or (
            f"apr-req-{workspace_id}-{commit_sha or 'head'}"
        )
        payload: dict[str, Any] = {
            "actor": resolved_actor,
            "ttl_sec": ttl_sec,
            "idempotency_key": resolved_key,
        }
        if commit_sha is not None:
            payload["commit_sha"] = commit_sha
        resp = await self._request(
            "POST", f"/api/v1/workspaces/{workspace_id}/approvals", json=payload
        )
        return self._ensure_dict(
            resp, f"POST /api/v1/workspaces/{workspace_id}/approvals"
        )

    async def confirm_approval(
        self,
        approval_id: str,
        *,
        approver_id: str,
        approver_role: str,
        approval_source: str = "telegram",
        confirmation_message_id: str | None = None,
        confirmation_ref: str | None = None,
        commit_sha: str | None = None,
        decision: str = "approved",
    ) -> dict[str, Any]:
        """Confirm or reject a publish approval via POST /api/v1/approvals/{approval_id}/confirm."""
        resolved_ref = confirmation_ref or confirmation_message_id or f"ref-{approval_id}"
        payload: dict[str, Any] = {
            "approver_id": approver_id,
            "approver_role": approver_role,
            "approval_source": approval_source,
            "confirmation_ref": resolved_ref,
            "decision": decision,
        }
        if commit_sha is not None:
            payload["commit_sha"] = commit_sha
        resp = await self._request(
            "POST", f"/api/v1/approvals/{approval_id}/confirm", json=payload
        )
        return self._ensure_dict(
            resp, f"POST /api/v1/approvals/{approval_id}/confirm"
        )

    async def revoke_approval(
        self,
        approval_id: str,
        *,
        actor: str,
        reason: str = "",
    ) -> dict[str, Any]:
        """Revoke a publish approval via POST /api/v1/approvals/{approval_id}/revoke."""
        payload: dict[str, Any] = {
            "actor": actor,
            "reason": reason,
        }
        resp = await self._request(
            "POST", f"/api/v1/approvals/{approval_id}/revoke", json=payload
        )
        return self._ensure_dict(
            resp, f"POST /api/v1/approvals/{approval_id}/revoke"
        )

    async def get_approval(self, approval_id: str) -> dict[str, Any]:
        """Fetch a publish approval via GET /api/v1/approvals/{approval_id}."""
        resp = await self._request("GET", f"/api/v1/approvals/{approval_id}")
        return self._ensure_dict(resp, f"GET /api/v1/approvals/{approval_id}")

    async def list_workspace_approvals(
        self, workspace_id: str
    ) -> list[dict[str, Any]]:
        """List publish approvals for a workspace via GET /api/v1/workspaces/{workspace_id}/approvals."""
        data = await self._request(
            "GET", f"/api/v1/workspaces/{workspace_id}/approvals"
        )
        return self._extract_list(
            data, ("approvals", "items"), "list_workspace_approvals"
        )

    async def publish_workspace(
        self,
        workspace_id: str,
        *,
        approval_id: str,
        actor: str = "agent-2",
        idempotency_key: str,
        expected_commit_sha: str | None = None,
    ) -> dict[str, Any]:
        """Publish a workspace branch via POST /api/v1/workspaces/{workspace_id}/publish."""
        if not approval_id or not approval_id.strip():
            raise ValueError("approval_id must be provided")
        if not idempotency_key or not idempotency_key.strip():
            raise ValueError("idempotency_key must be provided")
        payload: dict[str, Any] = {
            "approval_id": approval_id,
            "actor": actor,
            "idempotency_key": idempotency_key,
        }
        if expected_commit_sha is not None:
            payload["expected_commit_sha"] = expected_commit_sha
        resp = await self._request(
            "POST", f"/api/v1/workspaces/{workspace_id}/publish", json=payload
        )
        return self._ensure_dict(
            resp, f"POST /api/v1/workspaces/{workspace_id}/publish"
        )
