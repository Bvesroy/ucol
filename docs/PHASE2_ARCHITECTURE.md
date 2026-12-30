# Phase 2 Architecture, API Integration & Deployment Guide

Phase 2 extends the **Agent 2** planning runtime (`agent_runtime/` + `telegram/`) from plan-only generation into governed, observable, fault-tolerant **multi-step execution** backed by **Agent 1**'s sandbox and execution HTTP API (`/api/v1/sandboxes`, `/api/v1/executions*`).

> **Phase 1 Preservation:** All Phase 1 `/api/v1/tasks*` endpoints and the `received -> planning -> reviewing -> planned | failed` state machine remain intact and unchanged. See [AGENT_RUNTIME.md](file:///Users/bves/Developer/Projects/projects/ucol/docs/AGENT_RUNTIME.md) and [API_CONTRACT.md](file:///Users/bves/Developer/Projects/projects/ucol/docs/API_CONTRACT.md) for Phase 1 details.

---

## 1. High-Level Architecture

```mermaid
flowchart TB
    TG["Telegram Gateway\n(/execute, /status, /tasks, /workers, /sandboxes,\n/logs, /artifacts, /cancel, /approve, /retry, Polls)"]
    ORCH["Phase 2 Execution Orchestrator\n(ExecutionStore + DependencyGraphEngine)"]
    GOV["Security Governance & Tool/MCP Registry\n(PermissionManager, RateLimiter, ToolMCPRegistry)"]
    WRK["Worker Registry\n(WorkerRegistry + Least-Privilege Scoping)"]
    MON["Watchdog & Observability\n(ExecutionMonitor, Watchdog, MetricsCollector)"]
    QA["Independent QA Agent\n(IndependentQAAgent)"]
    REC["Failure Recovery Manager\n(RecoveryManager)"]
    FB["Planner Feedback Loop\n(PlannerFeedbackLoop -> PlannerAgent + LookupAgent)"]
    HOOKS["External Integration Hooks\n(ExternalIntegrationHook: NullPlaneHook, NullN8nHook)"]
    BC["BackendClient\n(agent_runtime/api_client/backend_client.py)"]
    A1["Agent 1 FastAPI Backend\n(/api/v1/sandboxes, /api/v1/executions*)"]

    TG --> ORCH
    ORCH --> GOV
    ORCH --> WRK
    ORCH --> MON
    ORCH --> BC
    BC -->|"Bearer INTERNAL_API_TOKEN"| A1
    A1 -->|"ExecutionSession / Logs / Artifacts"| MON
    ORCH --> QA
    QA -->|"VERIFIED_SUCCESS / VERIFICATION_FAILED"| ORCH
    ORCH -->|"On failure / QA failure"| REC
    REC -->|"retry / reallocate_and_resume"| ORCH
    REC -->|"replan"| FB
    FB -->|"Revised ExecutionPlan"| ORCH
    MON --> HOOKS
```

### Phase 2 Module Layout

| Path | Responsibility |
| --- | --- |
| `agent_runtime/execution/schemas.py` | Versioned (`2.0`) Pydantic v2 contracts (`ExecutionTask`, `SandboxProfile`, `ExecutionSession`, `ExecutionResult`, `ExecutionEvent`, `Artifact`, `SubtaskNode`, `QAReport`, `RecoveryDecision`, `ExecutionMetricsReport`) |
| `agent_runtime/orchestration/dag.py` | `DependencyGraphEngine` for plan decomposition, DAG cycle/reference validation, safe condition evaluation, concurrency-aware scheduling, and topological waves |
| `agent_runtime/orchestration/store.py` | `ExecutionStore` (thread-safe SQLite WAL persistence for runs, subtasks, approvals, audit records, and poll state) |
| `agent_runtime/orchestration/feedback.py` | `PlannerFeedbackLoop` for bounded replanning (`max_replan_cycles`) preserving completed subtasks |
| `agent_runtime/governance/permissions.py` | `UserRolePolicy`, `RateLimiter`, and `PermissionManager` (RBAC, session ownership, least-privilege validation, approval gating) |
| `agent_runtime/governance/registry.py` | `ToolRegistryEntry`, `SecurityInspectionResult`, and `ToolMCPRegistry` (allowlist/denylist, 7-step pre-install security pipeline) |
| `agent_runtime/workers/registry.py` | `WorkerProfile`, `WorkerHistoryEntry`, and `WorkerRegistry` (capability/resource matching and scoped permission intersection) |
| `agent_runtime/monitoring/watchdog.py` | `WatchdogAlert`, `ExecutionMonitor`, and `Watchdog` (heartbeat/timeout/artifact/deadlock inspection) |
| `agent_runtime/monitoring/observability.py` | `MetricsCollector` and `ExternalIntegrationHook` (`NullPlaneHook`, `NullN8nHook`) |
| `agent_runtime/recovery/manager.py` | `RecoveryManager` (failure categorization, exponential backoff, checkpoint resume vs. replan/escalate) |
| `agent_runtime/qa/verifier.py` | `IndependentQAAgent` (evidence-based verification of exit codes, commands, logs, SHA-256 artifacts, and acceptance criteria) |
| `agent_runtime/api_client/backend_client.py` | Async `BackendClient` with Phase 2 `/api/v1/sandboxes` and `/api/v1/executions*` methods |

---

## 2. Core Phase 2 Components

### 2.1 Execution Orchestrator & Persistence (`ExecutionStore`)

The Phase 2 Execution Orchestrator coordinates approved plans from decomposition through execution, verification, recovery, and completion using `ExecutionStore` (`agent_runtime/orchestration/store.py`):

- **SQLite WAL Persistence (`ORCHESTRATOR_DB_PATH`, default `data/orchestrator.db`):** Thread-safe (`threading.RLock`, `PRAGMA foreign_keys = ON`, `PRAGMA journal_mode = WAL`) storage for `execution_runs`, `subtasks`, approvals, audit trails, and Telegram poll/checklist mappings.
- **Bounded Concurrency:** Enforces `MAX_CONCURRENT_EXECUTIONS` (default `3`) across active subtask sessions.
- **Idempotency:** Tracks `idempotency_key` at both the run level and per-subtask (`exec-<task_id>-<subtask_id>`), preventing duplicate execution on retries or Telegram message replays.
- **Subtask Lifecycle (`SubtaskStatus`):**
  `pending` → `ready` → `awaiting_approval` *(if gated)* → `running` → `completed` | `failed` | `cancelled` | `skipped`.

### 2.2 Dependency Graph Engine (`DependencyGraphEngine`)

Implemented in `agent_runtime/orchestration/dag.py`:

- **`decompose_plan(task_id, plan)`:** Converts an `ExecutionPlan` into `SubtaskNode` instances and validates the resulting graph.
- **`validate_dag(nodes)`:** Enforces unique `subtask_id` values, verifies all `dependencies` exist, rejects self-dependencies, and runs Kahn's algorithm to reject cycles.
- **`topological_waves(nodes)`:** Groups subtasks into deterministic sequential execution waves where nodes within the same wave can run in parallel.
- **`get_eligible_subtasks(nodes, completed_ids, running_ids, max_concurrent, context)`:** Selects `pending` / `ready` subtasks whose dependencies are all in `completed_ids`, whose `condition_expr` evaluates to `True`, and within `max_concurrent - len(running_ids)` available slots.
- **`evaluate_condition(condition_expr, nodes_by_id, context)`:** Safely evaluates boolean/comparison expressions (`==`, `!=`, `and`/`&&`, `or`/`||`, `not`/`!`, `<subtask_id>.status`) **without `eval()`**.
- **`requires_manual_approval(node)`:** Returns `True` when `node.status == "awaiting_approval"` or `node.operation_class` is `"privileged"`, `"destructive"`, or `"external_side_effect"`.

### 2.3 Security Governance & Tool/MCP Registry

Implemented in `agent_runtime/governance/permissions.py` and `agent_runtime/governance/registry.py`.

#### Permissions & RBAC (`PermissionManager`)
- **Roles (`Role`):** `"admin" | "operator" | "viewer"` modeled via `UserRolePolicy`.
- **Operation Classes (`OperationClass`):** Separates `"read_only"`, `"reversible"`, `"privileged"`, `"destructive"`, and `"external_side_effect"`.
- **Per-User Rate Limiting (`RateLimiter`):** Sliding-window rate limiter configured via `RATE_LIMIT_PER_MINUTE` (default `30`).
- **Ownership & Role Checks:** `verify_role_action(user_id, role, action)` and `verify_session_ownership(user_id, run_owner_id)`.
- **Least-Privilege Enforcement:** `validate_worker_permissions(requested, task_required, approval_flags)` raises `PermissionEscalationError` if a planning agent or worker attempts to silently grant permissions beyond what is explicitly required and authorized.
- **Explicit Approval Gate:** `requires_explicit_approval(operation_class, permissions, approval_flags) -> tuple[bool, str]` blocks `privileged`, `destructive`, `external_side_effect`, or approval-flagged tools until human approval is recorded.

#### Unified Tool & MCP Registry (`ToolMCPRegistry`)
- Maintains explicit `allowlist` and `denylist` sets and `ToolRegistryEntry` metadata (`name`, `description`, `version`, `source`, `install_method`, `dependencies`, `required_permissions`, `supported_environments`, `health_status`, `availability`, `config`, `verification_status`, `enabled`, `is_mcp`).
- **Mandatory Pre-Install Security Pipeline (`inspect_for_install`):**
  1. Inspect source & provenance
  2. Check dependencies
  3. Identify requested `ToolPermission` entries
  4. Run security checks (returning `SecurityInspectionResult` with `allowed`, `risk_level`, `findings`, `requires_approval`)
  5. Enforce `allowlist` / `denylist`
  6. Require explicit human authorization for sensitive installs/permissions (**never** auto-trusts an AI-recommended MCP server)
- Supports `discover`, `register_tool`, `install_tool`, `configure_tool`, `check_health`, `update_version`, `enable_tool`, `disable_tool`, `remove_tool`, and `assign_permissions`, with `redact_secrets` scrubbing applied.

### 2.4 Worker Registry (`WorkerRegistry`)

Implemented in `agent_runtime/workers/registry.py`:

- **Worker Types (`WorkerType`):** `"opencode" | "openclaw" | "coding" | "research" | "testing" | "documentation"`.
- **Profile (`WorkerProfile`):** Tracks `worker_id`, `worker_type`, `capabilities`, `supported_runtimes`, `current_session_id`, `health_status` (`"healthy" | "degraded" | "unhealthy"`), `available`, `max_permissions`, `resource_requirements`, and `execution_history` (`WorkerHistoryEntry`).
- **Requirement-Based Selection (`select_worker(subtask, sandbox)`):**
  - Matches `runtime_type`, required tools/capabilities, `ResourceRequirements` (OS, CPU, RAM, disk, network), `health_status`, and `available` status.
  - Never blindly picks the first available worker when capabilities or sandbox resources do not match (raises `WorkerSelectionError` if no compatible worker exists).
  - Computes scoped least-privilege `ToolPermission` list as the intersection of task-required permissions and the worker's `max_permissions`.

### 2.5 Watchdog & Observability (`ExecutionMonitor`, `Watchdog`, `MetricsCollector`)

Implemented in `agent_runtime/monitoring/watchdog.py` and `agent_runtime/monitoring/observability.py`:

- **`ExecutionMonitor`:** Tracks session registration, heartbeats, duration, `ExecutionEvent` progress, command outcomes, sandbox health, errors, artifacts, and final `ExecutionResult`.
- **`Watchdog`:**
  - `inspect_session(session, events, sandbox_profile, expected_artifacts, now)` detects:
    - `stalled_worker` (missed heartbeat beyond `WATCHDOG_HEARTBEAT_TIMEOUT_SEC`, default `30.0s`)
    - `lost_worker`
    - `unresponsive_sandbox`
    - `repeated_failures`
    - `timeout_exceeded` (beyond `WATCHDOG_TASK_TIMEOUT_SEC`, default `300.0s`)
    - `missing_artifacts`
    - `inconsistent_state`
  - `detect_deadlocks(...)` identifies dependency/session deadlocks. **Silence is never interpreted as success.**
- **`MetricsCollector`:** Aggregates total/successful/failed executions, recovery count, verification failures, average duration, worker utilization, sandbox utilization, tool usage, and resource consumption; exports `ExecutionMetricsReport` via `export_report()`, `export_dict()`, and `export_json()`.

### 2.6 Failure Recovery Manager (`RecoveryManager`)

Implemented in `agent_runtime/recovery/manager.py`:

- **Failure Categorization (`categorize_failure`):** Classifies errors into `"transient_network" | "sandbox_unresponsive" | "worker_crash" | "timeout" | "permission_denied" | "destructive_aborted" | "verification_failed" | "unknown"`.
- **Bounded Recovery Decision (`evaluate_failure(subtask, error, result, attempt_count, max_retries, base_delay_sec)` -> `RecoveryDecision`):**
  - **Safety Invariant:** **Never** auto-retries `destructive`, `external_side_effect`, uncertain partial transactions, or operations requiring additional authorization (returns `"escalate"` or `"abort"`).
  - Checks `checkpoint_id` to choose `"reallocate_and_resume"` when a valid checkpoint exists on sandbox/worker loss.
  - Uses exponential backoff (`base_delay_sec * 2^attempt`) for transient failures within `MAX_EXECUTION_RETRIES` (default `2`).
  - Escalates to `"replan"` when retries are exhausted or verification fails.

### 2.7 Independent QA Agent (`IndependentQAAgent`)

Implemented in `agent_runtime/qa/verifier.py`:

- **`verify_subtask(subtask, result, logs, artifacts, expected_workspace_files)` -> `QAReport`:**
  - **Never trusts `result.status == "succeeded"` alone.**
  - Inspects process `exit_code`, individual `command_results`, non-empty `Artifact` entries (`size_bytes > 0`), valid 64-char hex `sha256` checksums, build/test output patterns in logs (e.g., `Traceback`, `AssertionError`, `failed` vs. `passed`), `expected_workspace_files`, and `subtask.acceptance_criteria` coverage.
  - Returns one of four `QAVerdict` values:
    - `VERIFIED_SUCCESS`
    - `VERIFIED_PARTIAL`
    - `VERIFICATION_FAILED`
    - `INSUFFICIENT_EVIDENCE`

### 2.8 Planner Feedback Loop (`PlannerFeedbackLoop`)

Implemented in `agent_runtime/orchestration/feedback.py`:

- **`replan_after_failure(...) -> tuple[ExecutionPlan, LookupReview]`:**
  - Preserves already-completed subtasks so finished work is not re-executed.
  - Passes structured failure context and secret-redacted logs (`redact_secrets`) to `PlannerAgent`, then validates the revised plan through `LookupAgent`.
  - Enforces bounded `MAX_REPLAN_CYCLES` (default `2`), raising `ReplanLimitExceededError` if exceeded.

---

## 3. Telegram Execution Commands & Interactive Flows

Phase 2 extends the Telegram gateway (`telegram/`) with execution control, observability, approval, and native interactive workflows gated by `TELEGRAM_ALLOWED_USER_IDS` and `PermissionManager` RBAC/rate-limiting:

| Command | Purpose |
| --- | --- |
| `/execute <task_id \| prompt>` | Submit an approved plan or new prompt for Phase 2 DAG execution |
| `/status <task_id \| session_id>` | Query task or execution session status, progress, and active subtasks |
| `/tasks` | List recent tasks and active Phase 2 execution runs |
| `/workers` | List registered workers, capabilities, health status, and current session bindings |
| `/sandboxes` | List discovered `SandboxProfile` entries and provider health from `GET /api/v1/sandboxes` |
| `/logs <session_id>` | Fetch redacted `stdout` / `stderr` logs from `GET /api/v1/executions/{session_id}/logs` |
| `/artifacts <session_id>` | List produced artifacts (path, size, SHA-256, preview) from `GET /api/v1/executions/{session_id}/artifacts` |
| `/cancel <session_id>` | Idempotently cancel an active execution session via `POST /api/v1/executions/{session_id}/cancel` |
| `/approve <task_id> [subtask_id]` | Grant explicit human approval for `awaiting_approval` (`privileged` / `destructive` / `external_side_effect`) subtasks |
| `/retry <task_id> [subtask_id]` | Trigger recovery/retry evaluation for a failed subtask |

### Native Telegram Poll & Checklist Interactions
- **Approval & Decision Polls:** For `awaiting_approval` checkpoints, ambiguous plan choices, or `RecoveryDecision` escalations (`escalate` / `replan`), the gateway can issue native Telegram polls (e.g., Approve / Reject / Modify) and persist poll-to-subtask mappings in `ExecutionStore` so responses are bound to the authorized user and session.
- **Interactive Subtask Checklists:** Multi-step DAG runs surface live subtask progress checklists (`pending`, `running`, `awaiting_approval`, `completed`, `failed`, `skipped`) updated as `ExecutionEvent` and `QAReport` transitions occur.

---

## 4. Agent 1 ↔ Agent 2 HTTP Contract (`schema_version: "2.0"`)

`BackendClient` (`agent_runtime/api_client/backend_client.py`) communicates with Agent 1 over HTTP using `httpx.AsyncClient` with configurable `REQUEST_TIMEOUT_SECONDS` and bounded `MAX_RETRIES`.

### 4.1 Authentication & Error Envelope

- **Authentication:** All `/api/v1/*` endpoints require `Authorization: Bearer <INTERNAL_API_TOKEN>` (verified via constant-time `hmac.compare_digest` on Agent 1). Only `GET /health` is public.
- **Error Envelope:**
  ```json
  {
    "error": {
      "code": "string_code",
      "message": "Human-readable error description",
      "details": null
    }
  }
  ```
- **Standard Status Codes:** `200 OK`, `201 Created`, `401 Unauthorized`, `403 Forbidden`, `404 Not Found`, `409 Conflict`, `422 Unprocessable Entity`, `503 Service Unavailable`.

### 4.2 Phase 2 Endpoints

#### Sandboxes
- `GET /api/v1/sandboxes` — List discovered `SandboxProfile` entries (supports optional `?provider=...&refresh=false`). Mapped to `BackendClient.list_sandboxes()`.
- `GET /api/v1/sandboxes/providers` — Return provider capability matrix (`verified`, `unsupported`, `unknown`, `temporarily_unavailable`) and health status.

#### Executions
- `POST /api/v1/executions` — Submit an `ExecutionTask`. Deduplicates by `idempotency_key` (`201 Created` on new session, `200 OK` on replay). Enforces approval flags (`403 Forbidden` if unapproved). Returns `ExecutionSession`. Mapped to `BackendClient.create_execution(execution_task)`.
- `GET /api/v1/executions/{session_id}` — Return `ExecutionSession` (including `result: ExecutionResult | null`). Mapped to `BackendClient.get_execution(session_id)`.
- `GET /api/v1/executions?task_id=...&status=...&limit=20` — List `ExecutionSession` records. Mapped to `BackendClient.list_executions(task_id=..., limit=...)`.
- `POST /api/v1/executions/{session_id}/cancel` — Idempotent cancellation (`200 OK`), transitions active session to `cancelled`, terminates worker/sandbox, and emits `sandbox.released`. Mapped to `BackendClient.cancel_execution(session_id)`.
- `POST /api/v1/executions/{session_id}/recover` — Evaluate recovery eligibility (`safe_to_retry` | `requires_manual_approval` | `cannot_retry` | `requires_verification`) and resume from checkpoint when eligible.

#### Events, Logs & Artifacts
- `POST /api/v1/executions/{session_id}/events` — Append an `ExecutionEvent` idempotently (`idempotency_key`).
- `GET /api/v1/executions/{session_id}/events?limit=50` — Return chronological `ExecutionEvent[]`. Mapped to `BackendClient.get_execution_events(session_id)`.
- `GET /api/v1/executions/{session_id}/logs` — Return `{"session_id": "...", "stdout": "...", "stderr": "...", "truncated": bool}`. Mapped to `BackendClient.get_execution_logs(session_id)`.
- `GET /api/v1/executions/{session_id}/artifacts` — Return `Artifact[]`. Mapped to `BackendClient.get_execution_artifacts(session_id)`.
- `GET /api/v1/executions/{session_id}/artifacts/{artifact_id}` — Return artifact metadata and content/preview.

See [PHASE2_CONTRACT.md](file:///Users/bves/Developer/Projects/projects/ucol/docs/PHASE2_CONTRACT.md) for full JSON payload examples.

---

## 5. Deployment & Environment Variables

### 5.1 Agent 2 Runtime Environment Variables (`agent_runtime/config.py`)

In addition to Phase 1 variables (`BACKEND_URL`, `INTERNAL_API_TOKEN`, `TELEGRAM_BOT_TOKEN`, `TELEGRAM_ALLOWED_USER_IDS`, `LLM_PROVIDER`, `ALLOW_REMOTE_FALLBACK`, `OLLAMA_BASE_URL`, `OLLAMA_MODEL`, `OPENROUTER_API_KEY`, `OPENROUTER_MODEL`, `PLANNER_MODEL`, `LOOKUP_MODEL`, `REQUEST_TIMEOUT_SECONDS`, `MAX_RETRIES`, `MAX_REVISION_CYCLES`, `MAX_JSON_CORRECTION_ATTEMPTS`, `LOG_LEVEL`), Phase 2 adds:

| Variable | Default | Description |
| --- | --- | --- |
| `ORCHESTRATOR_DB_PATH` | `data/orchestrator.db` | SQLite database path for `ExecutionStore` |
| `MAX_CONCURRENT_EXECUTIONS` | `3` | Maximum concurrent active subtask executions |
| `WATCHDOG_HEARTBEAT_TIMEOUT_SEC` | `30.0` | Seconds before a silent active session triggers `stalled_worker` |
| `WATCHDOG_TASK_TIMEOUT_SEC` | `300.0` | Maximum execution duration before `timeout_exceeded` |
| `MAX_EXECUTION_RETRIES` | `2` | Bounded automatic retry count for eligible failures |
| `RETRY_BASE_DELAY_SEC` | `1.0` | Base delay (seconds) for exponential retry backoff |
| `MAX_REPLAN_CYCLES` | `2` | Maximum `PlannerFeedbackLoop` replanning cycles per task |
| `RATE_LIMIT_PER_MINUTE` | `30` | Sliding-window per-user rate limit for Telegram/orchestrator actions |
| `PLANE_ENABLED` | `false` | Feature flag for future Plane issue-tracker integration |
| `N8N_ENABLED` | `false` | Feature flag for future n8n workflow webhook integration |

### 5.2 Agent 1 Backend Environment Variables (`backend/app/config.py`)

| Variable | Default | Description |
| --- | --- | --- |
| `APP_ENV` | `development` | Runtime environment name |
| `APP_HOST` | `127.0.0.1` | Bind host (use `0.0.0.0` in containers) |
| `APP_PORT` | `8000` | Listen port |
| `DATABASE_URL` | `sqlite:///./data/agent.db` | SQLAlchemy database URL (SQLite or PostgreSQL) |
| `INTERNAL_API_TOKEN` | `replace_me` | Shared Bearer token matching Agent 2's `INTERNAL_API_TOKEN` |
| `CORS_ORIGINS` | `["http://localhost:3000", "http://127.0.0.1:3000"]` | Allowed CORS origins |
| `MAX_INPUT_LENGTH` | `10000` | Maximum task input length |
| `MAX_MESSAGE_LENGTH` | `4000` | Maximum event/error message length |
| `LOG_LEVEL` | `INFO` | Logging level |

### 5.3 Running Services

**1. Agent 1 Backend (local or Docker via [Dockerfile](file:///Users/bves/Developer/Projects/projects/ucol/infra/backend/Dockerfile)):**
```bash
cd backend
alembic upgrade head
uvicorn app.main:app --host 0.0.0.0 --port 8000
```
Or build and run the container image from the repository root:
```bash
docker build -f infra/backend/Dockerfile -t ucol-backend .
docker run --rm -p 8000:8000 -e INTERNAL_API_TOKEN="$INTERNAL_API_TOKEN" ucol-backend
```

**2. Agent 2 Runtime & Telegram Gateway:**
```bash
python3.12 -m venv .venv
source .venv/bin/activate
pip install -r requirements-agent.txt
python -m telegram.bot
```

> [!CAUTION]
> Always set a strong `INTERNAL_API_TOKEN` outside local tests. `redact_secrets()` in `agent_runtime/config.py` scrubs `INTERNAL_API_TOKEN`, `TELEGRAM_BOT_TOKEN`, and `OPENROUTER_API_KEY` from logs and Telegram replies.

---

## 6. Future Integration Hooks (Plane & n8n)

`agent_runtime/monitoring/observability.py` defines the `ExternalIntegrationHook` protocol so external issue-tracking and workflow automation systems can be attached without blocking or coupling Phase 2 execution:

```python
class ExternalIntegrationHook(Protocol):
    name: str
    def on_task_started(self, task_id: str, metadata: dict[str, Any] | None = None) -> None: ...
    def on_task_completed(self, task_id: str, result: ExecutionResult, metadata: dict[str, Any] | None = None) -> None: ...
    def on_alert(self, alert: WatchdogAlert) -> None: ...
    def on_metrics_snapshot(self, report: ExecutionMetricsReport) -> None: ...
```

- **Plane (`PLANE_ENABLED=false`):** `NullPlaneHook` provides a no-op adapter logging debug traces until a concrete Plane API adapter (syncing task status, subtask checklists, and `WatchdogAlert` issues) is enabled.
- **n8n (`N8N_ENABLED=false`):** `NullN8nHook` provides a no-op adapter until webhook dispatch for task completion, alerts, and `ExecutionMetricsReport` snapshots is enabled.

---

## 7. Testing

### Agent 2 Offline Test Suite
Ensure `.venv` has `requirements-agent.txt` installed (including `pytest` and `pytest-asyncio`), then run from the repository root:

```bash
pytest tests_agent
```

For verbose output:
```bash
pytest tests_agent -v
```

### Agent 1 Backend Test Suite
From `backend/` (with `backend/requirements.txt` installed):
```bash
cd backend
pytest
```
