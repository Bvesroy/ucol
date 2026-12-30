# Phase 2 Execution & Sandbox Contract (`schema_version: "2.0"`)

This document is the binding HTTP and schema contract between **Agent 1** (Sandbox Infrastructure, VM Management & Worker Runtime) and **Agent 2** (Orchestration, Scheduling & Telegram Interface).

**Phase 1 Preservation**: All Phase 1 `/api/v1/tasks*` endpoints and the `received -> planning -> reviewing -> planned | failed` state machine remain intact and unchanged.

---

## 1. Authentication & Error Envelope

- **Authentication**: All `/api/v1/*` endpoints require `Authorization: Bearer <INTERNAL_API_TOKEN>` (constant-time `hmac.compare_digest` verification). Only `GET /health` is public.
- **Error Envelope**:
  ```json
  {
    "error": {
      "code": "string_code",
      "message": "Human-readable error description",
      "details": null
    }
  }
  ```
- **Standard Status Codes**: `200 OK`, `201 Created`, `401 Unauthorized`, `403 Forbidden`, `404 Not Found`, `409 Conflict` (invalid state transition / resource conflict), `422 Unprocessable Entity`, `503 Service Unavailable`.

---

## 2. Shared Schemas (`schema_version: "2.0"`)

### 2.1 `ToolPermission`
```json
{
  "tool_name": "opencode",
  "operation_class": "reversible",
  "requires_approval": false,
  "allowed_scopes": ["workspace:/tmp/work"]
}
```
- `operation_class`: `"read_only" | "reversible" | "privileged" | "destructive" | "external_side_effect"`

### 2.2 `ExecutionTask`
```json
{
  "schema_version": "2.0",
  "task_id": "uuid",
  "subtask_id": "step-1",
  "idempotency_key": "exec-task-uuid-step-1",
  "objective": "Create a small Python project and run pytest",
  "instructions": "Create hello.py and test_hello.py, then run pytest -v",
  "worker_type": "opencode",
  "repo_url": null,
  "working_dir": "/workspace",
  "required_tools": ["python3", "pytest"],
  "tool_permissions": [],
  "resource_requirements": {
    "os": "linux",
    "cpu_cores": 1,
    "ram_mb": 512,
    "disk_mb": 1024,
    "network_policy": "restricted",
    "isolation_level": "container_or_microvm",
    "timeout_sec": 300
  },
  "approval_flags": {
    "destructive_approved": false,
    "credential_access_approved": false,
    "external_publish_approved": false,
    "infra_change_approved": false
  },
  "checkpoint_id": null,
  "preferred_provider": null,
  "metadata": {}
}
```
- `worker_type`: `"opencode" | "openclaw" | "shell"`

### 2.3 `SandboxProfile`
```json
{
  "schema_version": "2.0",
  "profile_id": "smolvm:bves",
  "provider": "smolvm",
  "resource_id": "Bves",
  "os": "linux",
  "arch": "arm64",
  "cpu_cores": 2,
  "ram_mb": 4096,
  "disk_mb": 20480,
  "network_policy": "nat",
  "isolation_level": "microvm",
  "capabilities": {
    "provision": "verified",
    "exec": "verified",
    "snapshot": "verified",
    "ssh": "verified"
  },
  "health_status": "healthy",
  "availability": "available",
  "cost_hint": "local_free"
}
```
- Capability status values: `"verified" | "unsupported" | "unknown" | "temporarily_unavailable"`

### 2.4 `ExecutionSession`
```json
{
  "schema_version": "2.0",
  "session_id": "uuid",
  "task_id": "uuid",
  "subtask_id": "step-1",
  "idempotency_key": "exec-task-uuid-step-1",
  "sandbox_id": "smolvm:ephemeral-123",
  "provider": "smolvm",
  "worker_type": "opencode",
  "status": "running",
  "started_at": "2026-12-30T16:45:00Z",
  "last_heartbeat_at": "2026-12-30T16:45:05Z",
  "checkpoint_id": null,
  "result": null,
  "metadata": {}
}
```
- `status`: `"pending" | "allocating" | "ready" | "running" | "succeeded" | "failed" | "cancelled" | "timed_out"`

### 2.5 `Artifact`
```json
{
  "artifact_id": "uuid",
  "session_id": "uuid",
  "task_id": "uuid",
  "path": "hello.py",
  "sha256": "...",
  "size_bytes": 128,
  "content_type": "text/x-python",
  "preview": "def greet(): ...",
  "created_at": "2026-12-30T16:45:10Z"
}
```

### 2.6 `ExecutionResult`
```json
{
  "schema_version": "2.0",
  "session_id": "uuid",
  "task_id": "uuid",
  "status": "succeeded",
  "exit_code": 0,
  "stdout_tail": "... (max 4000 chars, secrets redacted)",
  "stderr_tail": "... (max 4000 chars, secrets redacted)",
  "artifacts": [],
  "command_results": [
    {
      "command": "pytest -v",
      "exit_code": 0,
      "duration_sec": 0.42,
      "stdout_tail": "1 passed in 0.02s",
      "stderr_tail": ""
    }
  ],
  "error": null,
  "duration_sec": 2.35
}
```
- `stdout_tail` and `stderr_tail` are bounded to **4000 characters** and passed through secret redaction.

### 2.7 `ExecutionEvent`
Minimum required `event_type` values:
- `sandbox.requested`
- `sandbox.allocated`
- `sandbox.ready`
- `sandbox.failed`
- `worker.started`
- `worker.heartbeat`
- `worker.progress`
- `worker.command_completed`
- `worker.failed`
- `artifact.created`
- `sandbox.released`

```json
{
  "id": "uuid",
  "session_id": "uuid",
  "task_id": "uuid",
  "event_type": "worker.command_completed",
  "message": "Command pytest -v exited with 0",
  "data": {"exit_code": 0},
  "idempotency_key": "evt-uuid-1",
  "created_at": "2026-12-30T16:45:10Z"
}
```

---

## 3. HTTP Endpoints

### 3.1 Sandboxes & Capabilities
- `GET /api/v1/sandboxes` — List discovered `SandboxProfile` entries (supports optional `?provider=...&refresh=false`).
- `GET /api/v1/sandboxes/providers` — Return provider capability matrix (`verified`, `unsupported`, `unknown`, `temporarily_unavailable`) and health status.

### 3.2 Executions
- `POST /api/v1/executions` — Submit an `ExecutionTask`.
  - Deduplicates by `idempotency_key` (`201 Created` on new session, `200 OK` on replay).
  - Enforces approval flags for `destructive`, `privileged`, `external_side_effect`, or credential/infra operations (`403` if unapproved).
  - Returns `ExecutionSession`.
- `GET /api/v1/executions/{session_id}` — Return `ExecutionSession` (including `result: ExecutionResult | null`).
- `GET /api/v1/executions?task_id=...&status=...&limit=20` — List `ExecutionSession` records.
- `POST /api/v1/executions/{session_id}/cancel` — Idempotent cancellation (`200 OK`), transitions active session to `cancelled`, terminates worker/sandbox, and emits `sandbox.released`.
- `POST /api/v1/executions/{session_id}/recover` — Evaluate recovery eligibility (`safe_to_retry` | `requires_manual_approval` | `cannot_retry` | `requires_verification`) and safely resume from checkpoint when eligible.

### 3.3 Events, Logs & Artifacts
- `POST /api/v1/executions/{session_id}/events` — Append an `ExecutionEvent` idempotently (`idempotency_key`). Returns `201 Created` (or `200 OK` on replay).
- `GET /api/v1/executions/{session_id}/events?limit=50` — Return chronological `ExecutionEvent[]`.
- `GET /api/v1/executions/{session_id}/logs` — Return `{"session_id": "...", "stdout": "...", "stderr": "...", "truncated": bool}`.
- `GET /api/v1/executions/{session_id}/artifacts` — Return `Artifact[]`.
- `GET /api/v1/executions/{session_id}/artifacts/{artifact_id}` — Return artifact metadata + content/preview.
