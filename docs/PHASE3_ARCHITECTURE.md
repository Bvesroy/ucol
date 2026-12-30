# Phase 3 Architecture, Multi-Repo Orchestration & Operations Guide

Phase 3 extends the **Agent 2** runtime (`agent_runtime/` + `telegram/`) with **multi-repository workspace coordination**, a **SQLite-backed durable task queue & transactional outbox**, **Plane & n8n external integrations**, **approval-gated GitHub delivery**, **multi-repo QA verification**, and **Phase 3 Telegram operations commands**, backed by **Agent 1**'s repository and workspace HTTP API (`/api/v1/repositories`, `/api/v1/workspaces*`).

> **Contract & Backward Compatibility:** All Phase 1 (`/api/v1/tasks*`) and Phase 2 (`/api/v1/sandboxes*`, `/api/v1/executions*`) endpoints and workflows remain intact. See [PHASE3_CONTRACT.md](PHASE3_CONTRACT.md) for the frozen v3.0 Agent 1 <-> Agent 2 repository/workspace HTTP contract, [PHASE2_ARCHITECTURE.md](PHASE2_ARCHITECTURE.md) for Phase 2 execution orchestration, and [AGENT_RUNTIME.md](AGENT_RUNTIME.md) for Phase 1 runtime details.

---

## 1. High-Level Architecture

```mermaid
flowchart TB
    TG["Telegram Gateway\n(/repos, /workspaces, /publish, /queue\n+ Phase 1/2 commands)"]
    QUEUE["DurableTaskQueue\n(SQLite WAL: task_queue + outbox_events)"]
    MRC["MultiRepoCoordinator\n(validate, allocate, collect diffs, cleanup)"]
    QA["IndependentQAAgent\n(verify_multi_repo_delivery)"]
    GH["GitHubDeliveryManager\n(approval-gated publish, auto_merge=False)"]
    PLANE["PlaneClient / PlaneIntegrationHook\n(Issues, status sync, comments)"]
    N8N["N8nClient / N8nIntegrationHook\n(Webhook triggers, watchdog alerts)"]
    BC["BackendClient\n(agent_runtime/api_client/backend_client.py)"]
    A1["Agent 1 FastAPI Backend\n(/api/v1/repositories, /api/v1/workspaces*)"]

    TG --> BC
    TG --> GH
    TG --> QUEUE
    MRC --> BC
    GH --> BC
    BC -->|"Bearer INTERNAL_API_TOKEN"| A1
    MRC -->|"workspace_diffs"| QA
    QUEUE -->|"outbox_events"| PLANE
    QUEUE -->|"outbox_events"| N8N
```

### Phase 3 Module Layout

| Path | Responsibility |
| --- | --- |
| `agent_runtime/orchestration/multi_repo.py` | `MultiRepoCoordinator` and `RepositoryNotApprovedError` for repo allowlist validation, deterministic workspace allocation, diff collection, and best-effort cleanup |
| `agent_runtime/orchestration/queue.py` | `DurableTaskQueue` (thread-safe SQLite WAL persistence for `task_queue` and `outbox_events` with idempotency, backoff, and crash recovery) |
| `agent_runtime/integrations/plane.py` | `PlaneClient`, `PlaneClientError`, and `PlaneIntegrationHook` (issue creation/updates, status mapping, comments, secret redaction) |
| `agent_runtime/integrations/n8n.py` | `N8nClient`, `N8nClientError`, and `N8nIntegrationHook` (webhook triggers with `X-Idempotency-Key`, bounded retries, secret redaction) |
| `agent_runtime/integrations/github_delivery.py` | `GitHubDeliveryManager`, `GitHubDeliveryError`, and `PublishApprovalError` (approval-gated publish, protected branch checks, strict `auto_merge=False`) |
| `agent_runtime/qa/verifier.py` | `IndependentQAAgent.verify_multi_repo_delivery` (multi-repo branch, `head_commit`, `changed_files`, artifact, log, and exit-code verification) |
| `agent_runtime/api_client/backend_client.py` | Async `BackendClient` methods for `/api/v1/repositories` and `/api/v1/workspaces*` |
| `agent_runtime/config.py` | `AgentRuntimeSettings`, `load_settings`, `redact_secrets`, and `_SecretRedactionFilter` with Phase 3 environment variables |
| `telegram/handlers.py` & `telegram/formatters.py` | Telegram `/repos`, `/workspaces`, `/publish`, `/queue` handlers and response formatters |

---

## 2. Core Phase 3 Components

### 2.1 Multi-Repository Orchestration (`MultiRepoCoordinator`)

Implemented in `agent_runtime/orchestration/multi_repo.py`:

- **Deterministic Idempotency Key:** `build_idempotency_key(task_id, repo_id)` generates `ws-{task_id}-{repo_id}` so workspace allocation replays are idempotent.
- **Repository Validation (`validate_repositories(requested_repo_ids, backend_client)`):**
  - Fetches approved repositories via `backend_client.list_repositories()`.
  - Filters out inactive repositories (`active is False`).
  - Raises `RepositoryNotApprovedError(unapproved_repo_ids=...)` if any requested `repo_id` is missing or inactive.
- **Workspace Allocation (`allocate_task_workspaces(task_id, repo_branches, backend_client, base_ref="main", *, sandbox_id=None, actor="agent-2")`):**
  - Rejects empty `task_id`, `repo_id`, or `working_branch`.
  - Rejects protected branches (`main`, `master`) as working branches.
  - Calls `backend_client.allocate_workspace(...)` per repository with `idempotency_key=ws-{task_id}-{repo_id}` and optional `sandbox_id`.
- **Diff Collection (`collect_workspace_diffs(allocations, backend_client)`):**
  - Calls `backend_client.get_workspace_diff(workspace_id)` for each allocated repository and returns `{repo_id: diff_data}` for QA verification.
- **Cleanup (`cleanup_task_workspaces(allocations, backend_client)`):**
  - Best-effort cleanup across all allocated workspaces via `backend_client.cleanup_workspace(workspace_id)` (logging warnings on individual failures without aborting cleanup of remaining workspaces).

### 2.2 Durable Task Queue & Transactional Outbox (`DurableTaskQueue`)

Implemented in `agent_runtime/orchestration/queue.py` using SQLite (`PRAGMA foreign_keys = ON`, `PRAGMA journal_mode = WAL` for file-backed DBs, protected by `threading.RLock`).

#### `task_queue` Table
- **Columns:** `queue_id`, `task_id`, `subtask_id`, `priority` (default `100`), `status` (`queued | in_flight | completed | dead_letter`), `attempt_count`, `idempotency_key` (`UNIQUE`), `payload_json`, `last_error`, `available_at`, `created_at`, `updated_at`.
- **Operations:**
  - `enqueue(task_id, subtask_id="", priority=100, idempotency_key="", payload=None) -> str`: Idempotent on non-empty `idempotency_key`; returns existing `queue_id` on duplicate key.
  - `dequeue_ready(limit=1) -> list[dict]`: Uses `BEGIN IMMEDIATE` to atomically claim `queued` items where `available_at <= now`, ordered by `priority ASC, created_at ASC`, transitioning them to `in_flight`.
  - `ack(queue_id)`: Marks an item `completed` (raises `KeyError` if not found).
  - `nack_with_backoff(queue_id, error, base_delay_sec=1.0, max_attempts=3) -> dict`: Increments `attempt_count`; requeues with exponential backoff (`base_delay_sec * 2^(attempt - 1)`) or moves to `dead_letter` once `attempt_count >= max_attempts`.
  - `recover_in_flight() -> int`: Resets all `in_flight` items back to `queued` for crash recovery on startup.
  - `get_queue_stats() -> dict[str, int]`: Returns counts for `queued`, `in_flight`, `completed`, and `dead_letter`.

#### `outbox_events` Table
- **Columns:** `outbox_id`, `destination`, `event_type`, `task_id`, `idempotency_key` (`UNIQUE`), `payload_json`, `status` (`pending | in_flight | delivered | failed`), `retry_count`, `last_error`, `created_at`, `updated_at`, `delivered_at`.
- **Operations:**
  - `enqueue_outbox(destination, event_type, task_id, idempotency_key="", payload=None) -> str`: Idempotent insert on non-empty `idempotency_key`.
  - `claim_pending_outbox(limit=20) -> list[dict]`: Uses `BEGIN IMMEDIATE` to atomically claim `pending` events ordered by `created_at ASC` and mark them `in_flight`.
  - `mark_outbox_delivered(outbox_id)`: Sets `status = 'delivered'` and records `delivered_at`.
  - `mark_outbox_failed(outbox_id, error, max_retries=3) -> dict`: Increments `retry_count`; returns to `pending` if `retry_count < max_retries`, otherwise marks `failed`.
  - `get_outbox_stats() -> dict[str, int]`: Returns counts for `pending`, `in_flight`, `delivered`, and `failed`.

### 2.3 Plane & n8n Integrations

#### Plane (`PlaneClient` & `PlaneIntegrationHook`)
Implemented in `agent_runtime/integrations/plane.py`:

- **`PlaneClient`:** Async `httpx.AsyncClient` wrapper authenticating via `X-API-Key: <PLANE_API_TOKEN>` with bounded retries and exponential backoff (capped at `1.0s`).
  - Resolves issue paths based on `workspace_slug` and `project_id`: `/api/v1/workspaces/{workspace_slug}/projects/{project_id}/issues` (or `/api/v1/projects/{project_id}/issues` / `/api/v1/issues`).
  - Maps UCOL task/execution statuses (`pending`/`queued` -> `backlog`, `planning`/`planned` -> `todo`, `running`/`in_progress` -> `in_progress`, `succeeded`/`completed` -> `done`, `failed`/`cancelled`/`timed_out` -> `cancelled`).
  - Key methods: `create_or_update_issue(...)`, `sync_task_status(...)`, `add_comment(...)`.
  - Scrubs `PLANE_API_TOKEN` and all runtime secrets from error details via `_redact()`.
- **`PlaneIntegrationHook`:** Implements `ExternalIntegrationHook` (`name = "plane"`). Safely no-ops when `PLANE_ENABLED` is `False` or when `PLANE_API_URL` / `PLANE_API_TOKEN` are missing. Dispatches async updates (`on_task_started`, `on_task_completed`, `on_alert`, `on_metrics`) non-blockingly and tracks `task_id -> issue_id` mappings in memory.

#### n8n (`N8nClient` & `N8nIntegrationHook`)
Implemented in `agent_runtime/integrations/n8n.py`:

- **`N8nClient`:** Async `httpx.AsyncClient` webhook client authenticating via `X-N8N-API-KEY: <N8N_API_KEY>` and forwarding `X-Idempotency-Key` headers.
  - `trigger_workflow(event_type, payload=None, idempotency_key=None)` posts `{event_type, idempotency_key, payload, timestamp}` to `N8N_WEBHOOK_URL` with bounded retries and `_redact()` scrubbing on all errors/timeouts.
- **`N8nIntegrationHook`:** Implements `ExternalIntegrationHook` (`name = "n8n"`). Safely no-ops when `N8N_ENABLED` is `False` or `N8N_WEBHOOK_URL` is unset. Emits `task.started` (`n8n-task-started-{task_id}`), `task.completed` (`n8n-task-completed-{task_id}-{session_id}`), and watchdog alerts.

### 2.4 Approval-Gated GitHub Delivery (`GitHubDeliveryManager`)

Implemented in `agent_runtime/integrations/github_delivery.py`:

- **Strict Policy Gates (`_validate_publish_gate`):**
  1. **No Auto-Merge:** Passing `auto_merge=True` immediately raises `GitHubDeliveryError`. Every prepared/published result explicitly sets `auto_merge: False` and `requires_human_review: True`.
  2. **Protected Branches:** Publishing `main` or `master` raises `GitHubDeliveryError`.
  3. **RBAC Enforcement:** Calls `PermissionManager.verify_role_action(actor, role, "execute")`; unauthorized roles raise `PublishApprovalError`.
  4. **Explicit Approval:** Requires either `approval_flags.external_publish_approved == True` or a non-empty `approval_token`; otherwise raises `PublishApprovalError`.
- **Two-Phase Operations:**
  - `prepare_publish(...) -> dict`: Validates gates, generates deterministic `idempotency_key` (`pub-{task_id}-{workspace_id}-{branch}`), records an in-memory audit entry, and returns a publish plan.
  - `execute_publish(backend_client=..., ...) -> dict`: Validates gates, calls `backend_client.publish_workspace(...)`, records an audit entry, and emits a `github_delivery.published` event if `backend_client.record_event` is available.
  - `get_audit_log(task_id=None) -> list[dict]`: Returns publish audit entries, optionally filtered by `task_id`.

### 2.5 Multi-Repo QA (`IndependentQAAgent.verify_multi_repo_delivery`)

Implemented in `agent_runtime/qa/verifier.py`:

`IndependentQAAgent.verify_multi_repo_delivery(...)` produces a `QAReport` (`VERIFIED_SUCCESS`, `VERIFIED_PARTIAL`, `VERIFICATION_FAILED`, or `INSUFFICIENT_EVIDENCE`) by checking:
1. **Execution Status, Exit Code & Command Results:** Verifies `result.status == "succeeded"`, `exit_code == 0`, and all `command_results` exited `0`.
2. **Artifacts:** Checks `size_bytes > 0` and validates `sha256` hex digests when present.
3. **Logs & Test Output:** Scans logs for failure markers / failed test counts and requires test output or exit-code evidence (cannot pass on git diff alone).
4. **Per-Repository Workspace Diffs (`workspace_diffs` vs `expected_repo_branches`):**
   - Confirms each expected `repo_id` has a diff payload.
   - Verifies `branch` / `working_branch` matches `expected_repo_branches[repo_id]`.
   - Verifies `head_commit` is a valid non-zero Git commit SHA.
   - Verifies `changed_files` (or parsed diff paths) is non-empty.
   - When `expected_changed_files` is provided, verifies every expected path appears in `changed_files` for that repository.

---

## 3. Agent 1 <-> Agent 2 Repository & Workspace Endpoints

`BackendClient` (`agent_runtime/api_client/backend_client.py`) consumes the frozen v3.0 HTTP endpoints defined in [PHASE3_CONTRACT.md](PHASE3_CONTRACT.md):

| Method | Endpoint | `BackendClient` Method |
| --- | --- | --- |
| `GET` | `/api/v1/repositories` | `list_repositories()` |
| `POST` | `/api/v1/workspaces` | `allocate_workspace(...)` |
| `GET` | `/api/v1/workspaces/{workspace_id}` | `get_workspace(workspace_id)` |
| `GET` | `/api/v1/workspaces` | `list_workspaces(task_id=..., repo_id=..., limit=20)` |
| `GET` | `/api/v1/workspaces/{workspace_id}/diff` | `get_workspace_diff(workspace_id)` |
| `POST` | `/api/v1/workspaces/{workspace_id}/publish` | `publish_workspace(workspace_id, ...)` |
| `POST` | `/api/v1/workspaces/{workspace_id}/cleanup` | `cleanup_workspace(workspace_id)` |

Additional Agent 1 endpoints specified in [PHASE3_CONTRACT.md](PHASE3_CONTRACT.md): `POST /api/v1/repositories`, `POST /api/v1/workspaces/{workspace_id}/checkout`, `GET /api/v1/workspaces/{workspace_id}/status`, `POST /api/v1/workspaces/{workspace_id}/commit`, and `GET /api/v1/workspaces/{workspace_id}/events`.

---

## 4. Telegram Phase 3 Commands

Implemented in `telegram/handlers.py` and formatted in `telegram/formatters.py` (all gated by `_ensure_authorized_and_rate_limited`):

| Command | Usage | Behavior |
| --- | --- | --- |
| `/repos` | `/repos` | Calls `backend_client.list_repositories()` and formats `repo_id`, `name`, `host`, `default_branch`, `active`, and `requires_publish_approval`. |
| `/workspaces` | `/workspaces [task_id]` | Calls `backend_client.list_workspaces(task_id=...)` and formats `status`, `workspace_id`, `repo_id`, `working_branch`, `task_id`, and truncated `head_commit`. |
| `/publish` | `/publish <task_id> [workspace_id]` | Resolves `workspace_id` (from argument or first workspace of `task_id`), builds `approval_token="tg:<actor>:<message_id>"` and `approval_flags={"external_publish_approved": True}`, invokes `GitHubDeliveryManager.execute_publish` (or `backend_client.publish_workspace` fallback), and appends `NOTE: Auto-merge is disabled. PR requires human review and manual merge.` |
| `/queue` | `/queue` | Queries `DurableTaskQueue.get_queue_stats()` and `get_outbox_stats()` and formats `TASK QUEUE` (`queued`, `in_flight`, `completed`, `dead_letter`) and `OUTBOX` (`pending`, `in_flight`, `delivered`, `failed`) counts. |

---

## 5. Configuration & Environment Variables

Loaded by `load_settings()` into `AgentRuntimeSettings` (`agent_runtime/config.py`):

| Variable | Default | Description |
| --- | --- | --- |
| `PLANE_ENABLED` | `false` | Enable `PlaneIntegrationHook` dispatch |
| `PLANE_API_URL` | `""` | Base URL for Plane API (trailing slash stripped) |
| `PLANE_API_TOKEN` | `""` | Plane API key (`X-API-Key`), automatically redacted |
| `PLANE_WORKSPACE_SLUG` | `""` | Plane workspace slug for issue routes |
| `PLANE_PROJECT_ID` | `""` | Default Plane project ID |
| `N8N_ENABLED` | `false` | Enable `N8nIntegrationHook` webhook dispatch |
| `N8N_WEBHOOK_URL` | `""` | n8n webhook URL (trailing slash stripped) |
| `N8N_API_KEY` | `""` | Optional n8n API key (`X-N8N-API-KEY`), automatically redacted |
| `GITHUB_DEFAULT_OWNER` | `""` | Default GitHub owner/org for repository operations |
| `APPROVAL_TTL_SECONDS` | `3600` | TTL in seconds for approval validity (`> 0`) |
| `QUEUE_POLL_INTERVAL_SEC` | `1.0` | Poll interval in seconds for queue/outbox workers (`> 0`) |
| `OUTBOX_MAX_RETRIES` | `3` | Maximum retry attempts for outbox delivery (`>= 0`) |
| `MAX_CONCURRENT_RUNS` | `3` | Maximum concurrent orchestrated runs (`>= 1`) |

---

## 6. Security Boundaries

1. **Host Allowlist & URL Validation:** Per [PHASE3_CONTRACT.md](PHASE3_CONTRACT.md), Agent 1 only permits approved repository hosts (default `github.com`, or explicitly configured local bare remotes in test mode) over `https://` or `ssh://git@`, rejecting unsafe schemes (`file://` in production, `javascript:`, `ext::`), path traversal (`..`), and unapproved hosts (`403` / `422`). Agent 2's `MultiRepoCoordinator.validate_repositories()` additionally enforces that every requested `repo_id` is present and active in Agent 1's approved registry.
2. **No Auto-Merge & Protected Branch Enforcement:** `GitHubDeliveryManager` forbids `auto_merge=True` (`GitHubDeliveryError`), forbids publishing `main` or `master`, enforces RBAC (`operator`/`admin` for `execute`), and requires explicit `external_publish_approved=True` or `approval_token`.
3. **No Secret Leakage:** `redact_secrets()` and `_SecretRedactionFilter` (`agent_runtime/config.py`) scrub `internal_api_token`, `telegram_bot_token`, `openrouter_api_key`, `plane_api_token`, and `n8n_api_key` from logs and Telegram responses. `PlaneClient._redact()`, `N8nClient._redact()`, and Agent 1's `GET /api/v1/workspaces/{workspace_id}/diff` ensure credentials are never persisted or exposed in diffs, events, or error messages.

---

## 7. Testing & Verification

Run the Agent 2 test suite (covering Phase 1, Phase 2, and Phase 3 components including Telegram `/repos`, `/workspaces`, `/publish`, `/queue` handlers):

```bash
pytest tests_agent
```

To run targeted suites during development:

```bash
pytest tests_agent/test_telegram.py
```
