# Phase 3 Architecture, Multi-Repo Orchestration & Operations Guide

Phase 3 extends the **Agent 2** runtime (`agent_runtime/` + `telegram/`) with **multi-repository workspace coordination**, a **SQLite-backed durable task queue & transactional outbox**, **Plane & n8n external integrations**, **approval-gated GitHub delivery**, **multi-repo QA verification**, and **Phase 3 Telegram operations commands**, backed by **Agent 1**'s repository and workspace HTTP API (`/api/v1/repositories`, `/api/v1/workspaces*`, `/api/v1/approvals*`).

Phase 3.2A hardens the runtime into a single composition root (`ApplicationRuntime`), introduces lease-fenced queue/outbox recovery, enforces trusted server-side `/publish` approvals, and requires cryptographic artifact integrity and per-repository QA evidence.

> **Contract & Backward Compatibility:** All Phase 1 (`/api/v1/tasks*`) and Phase 2 (`/api/v1/sandboxes*`, `/api/v1/executions*`) endpoints and workflows remain intact, except `POST /api/v1/workspaces/{workspace_id}/publish` requires a server-side verified `approval_id`. See [PHASE3_CONTRACT.md](PHASE3_CONTRACT.md) for the v3.0 repository/workspace contract, [PHASE2_ARCHITECTURE.md](PHASE2_ARCHITECTURE.md) for Phase 2 execution orchestration, and [AGENT_RUNTIME.md](AGENT_RUNTIME.md) for Phase 1 runtime details.

---

## 1. Runtime Composition (`ApplicationRuntime`)

`ApplicationRuntime` (`agent_runtime/orchestration/runtime.py`), constructed via `build_application_runtime(settings, ...)`, is the single composition root that wires all Agent 2 components and manages the background `_worker_loop` and `_outbox_loop`.

```mermaid
flowchart TB
    subgraph AR["ApplicationRuntime (build_application_runtime)"]
        direction TB
        TG["TelegramHandlers\n(telegram/handlers.py)"]
        PIPE["TaskOrchestrationPipeline\n(PlannerAgent, LookupAgent, ModelRouter)"]
        ORCH["ExecutionOrchestrator\n(DependencyGraphEngine, WorkerRegistry)"]
        STORE["ExecutionStore\n(SQLite: orchestrator_db_path)"]
        QUEUE["DurableTaskQueue\n(SQLite WAL: queue_db_path\ntask_queue + integration_outbox)"]
        MRC["MultiRepoCoordinator\n(validate, allocate, collect diffs, cleanup)"]
        QA["IndependentQAAgent\n(verify_subtask, verify_multi_repo_delivery)"]
        GH["GitHubDeliveryManager\n(server-approved publish, auto_merge=False)"]
        OBX["OutboxDispatcher\n(_outbox_loop -> Plane/n8n)"]
        BC["BackendClient\n(agent_runtime/api_client/backend_client.py)"]
    end

    A1["Agent 1 FastAPI Backend\n(/api/v1/repositories, /workspaces*, /approvals*)"]
    PLANE["PlaneClient\n(X-API-Key)"]
    N8N["N8nClient\n(X-N8N-API-KEY + X-Idempotency-Key)"]

    TG --> PIPE
    TG --> ORCH
    TG --> GH
    TG --> QUEUE
    TG --> BC
    PIPE --> BC
    PIPE --> QUEUE
    ORCH --> STORE
    ORCH --> MRC
    ORCH --> QA
    ORCH --> BC
    MRC --> BC
    GH --> BC
    QUEUE -->|"_worker_loop (claim_next_task)"| ORCH
    QUEUE -->|"_outbox_loop (claim_next_outbox_event)"| OBX
    OBX --> PLANE
    OBX --> N8N
    BC -->|"Bearer INTERNAL_API_TOKEN"| A1
```

### Runtime Lifecycle (`start()` / `stop()`)

1. **`start()`:**
   - Initializes `ExecutionStore` (`store.init_db()`) and `DurableTaskQueue` (`task_queue.init_db()`).
   - Recovers expired leases on startup via `task_queue.recover_expired_leases()` and `task_queue.recover_expired_outbox_leases()`.
   - Starts `_worker_loop` (bounded by `asyncio.Semaphore(max_concurrent_runs)`) and `_outbox_loop` (polling every `queue_poll_interval_sec`).
2. **`stop(timeout=10.0)`:**
   - Signals `_stop_event` to stop claiming new work, awaits/cancels `_worker_task`, `_outbox_task`, and `_in_flight_tasks`, then closes `PlaneClient`, `N8nClient`, `BackendClient`, `ExecutionStore`, and `DurableTaskQueue`.

### Phase 3 Module Layout

| Path | Responsibility |
| --- | --- |
| `agent_runtime/orchestration/runtime.py` | `ApplicationRuntime` and `build_application_runtime` composition root, startup lease recovery, `_worker_loop`, `_outbox_loop`, graceful shutdown |
| `agent_runtime/orchestration/multi_repo.py` | `MultiRepoCoordinator` and `RepositoryNotApprovedError` for repo allowlist validation, deterministic workspace allocation, diff collection, and best-effort cleanup |
| `agent_runtime/orchestration/queue.py` | `DurableTaskQueue` (thread-safe SQLite WAL persistence for `task_queue`, `integration_outbox`, and `outbox_events` with `claim_token` leases, backoff, and crash recovery) |
| `agent_runtime/orchestration/store.py` | `ExecutionStore` (SQLite WAL persistence for `execution_runs`, `subtasks`, `execution_audit_log`, `approval_gates`, and `telegram_polls`) |
| `agent_runtime/integrations/outbox_dispatcher.py` | `OutboxDispatcher` (claims `integration_outbox` events, dispatches to `PlaneClient`/`N8nClient` with `idempotency_key`, acks/nacks with `claim_token`) |
| `agent_runtime/integrations/plane.py` | `PlaneClient`, `PlaneClientError`, and `PlaneIntegrationHook` (issue creation/updates, status mapping, comments, secret redaction) |
| `agent_runtime/integrations/n8n.py` | `N8nClient`, `N8nClientError`, and `N8nIntegrationHook` (webhook triggers with `X-Idempotency-Key`, bounded retries, secret redaction) |
| `agent_runtime/integrations/github_delivery.py` | `GitHubDeliveryManager`, `GitHubDeliveryError`, and `PublishApprovalError` (server-side approval request/confirm + publish, protected branch checks, strict `auto_merge=False`) |
| `agent_runtime/qa/verifier.py` | `IndependentQAAgent` and `RepositoryEvidence` (multi-repo branch, `commit_sha`, `changed_files`, per-repo tests, cross-repo contracts, and `sha256` artifact integrity verification) |
| `agent_runtime/api_client/backend_client.py` | Async `BackendClient` methods for `/api/v1/repositories`, `/api/v1/workspaces*`, and `/api/v1/approvals*` |
| `agent_runtime/config.py` | `AgentRuntimeSettings`, `load_settings`, `redact_secrets`, and `_SecretRedactionFilter` |
| `telegram/handlers.py` & `telegram/formatters.py` | Telegram `/repos`, `/workspaces`, `/publish` (confirmation + callback flow), `/queue` handlers and response formatters |

---

## 2. SQLite Deployment Boundary

Agent 2 persistence is intentionally scoped to **single-host SQLite** (`ExecutionStore` and `DurableTaskQueue`).

| Property | Operational Boundary |
| --- | --- |
| **Deployment Topology** | **Single-host persistence only.** All Agent 2 workers and handlers reading/writing `orchestrator_db_path` and `queue_db_path` must reside on the same host with local filesystem access. |
| **SQLite Configuration** | `DurableTaskQueue` sets `PRAGMA foreign_keys = ON`, `PRAGMA busy_timeout = 5000`, `timeout=5.0`, `check_same_thread=False`, `isolation_level=None`, and (for file-backed DBs) `PRAGMA journal_mode = WAL` and `PRAGMA synchronous = NORMAL`. In-process access is serialized with `threading.RLock()` and explicit `BEGIN IMMEDIATE` transactions. `ExecutionStore` sets `PRAGMA foreign_keys = ON`, `PRAGMA journal_mode = WAL`, and `threading.RLock()`. |
| **Concurrency Limitations** | `BEGIN IMMEDIATE` serializes all write transactions to a single writer at a time. WAL allows concurrent readers alongside one writer, but heavy multi-process write contention can exceed `busy_timeout = 5000` (5 seconds). **Do not** place SQLite DBs on network filesystems (NFS, SMB, EFS) where file locking and `-shm` shared memory semantics are unsafe. |
| **Database Path Ownership** | `settings.orchestrator_db_path` (default `data/orchestrator.db`) is owned by `ExecutionStore` (`execution_runs`, `subtasks`, `execution_audit_log`, `approval_gates`, `telegram_polls`). `settings.queue_db_path` (default `data/queue.db`) is owned by `DurableTaskQueue` (`task_queue`, `integration_outbox`, `outbox_events`). |
| **Backup & Recovery** | Backups must capture consistent snapshots including `-wal` and `-shm` state (use SQLite's online backup API / `sqlite3 ... ".backup ..."` or quiesce/checkpoint before file copy). On restart, `ApplicationRuntime.start()` calls `recover_expired_leases()` and `recover_expired_outbox_leases()` to reset any `claimed`/`running`/`in_flight` rows whose `lease_until < now`. |
| **Why Not Redis-Style Horizontal Scheduling** | SQLite has no network-accessible shared broker, no pub/sub fanout, and no cluster-wide distributed locking across separate machines. Concurrency scales vertically within a single host (`MAX_CONCURRENT_RUNS` via `asyncio.Semaphore` in `_worker_loop`), rather than across a multi-node horizontal worker fleet. |

---

## 3. Outbox Delivery Semantics (`DurableTaskQueue` & `OutboxDispatcher`)

External integrations (`PlaneClient`, `N8nClient`) are decoupled from task execution via the `integration_outbox` table in `agent_runtime/orchestration/queue.py` and `OutboxDispatcher` in `agent_runtime/integrations/outbox_dispatcher.py`.

### Guarantees & Mechanics

1. **At-Least-Once Delivery:**
   - `enqueue_outbox_event(...)` inserts an event with `status = 'pending'` and an optional `UNIQUE` `idempotency_key` (duplicate non-empty keys return the existing `event_id`).
   - `ApplicationRuntime._enqueue_terminal_outbox(...)` enqueues `task_completed` / `task_failed` events with deterministic key `outbox:{event_type}:{task_id}:{status}`.
   - `OutboxDispatcher.dispatch_once()` atomically claims events via `claim_next_outbox_event(worker_id, lease_sec=...)`, transitioning `pending -> claimed` with a unique `claim_token` and `lease_until`.
2. **Idempotency Keys & Destination Participation:**
   - Every dispatched event carries a stable `idempotency_key` (falling back to `obx-{event_id}` if unset).
   - `N8nClient` forwards `X-Idempotency-Key`, and `PlaneClient` accepts `idempotency_key` on issue/status/comment calls. Because delivery is at-least-once, destinations must treat `idempotency_key` as deduplication keys.
3. **Crash-Before-Ack & Lease Fencing:**
   - If the process crashes **after** sending the HTTP request to Plane/n8n but **before** `ack_outbox_event(event_id, claim_token)` commits, the row stays `claimed` until `lease_until` passes.
   - `recover_expired_outbox_leases()` resets only rows where `status = 'claimed'` and `lease_until < now` back to `pending` (clearing `claimed_by`, `claim_token`, `claimed_at`, `lease_until`, `next_retry_at`), causing redelivery on the next `_outbox_loop` pass.
   - `ack_outbox_event`, `nack_outbox_event`, and `renew_outbox_lease` require both `event_id` and matching `claim_token` while `status = 'claimed'`, preventing a stalled worker whose lease expired from overwriting a newer worker's claim.
4. **Backoff & Dead-Letter:**
   - On delivery error (or disabled destination), `nack_outbox_event` increments `attempt_count` and requeues (`status = 'pending'`) with exponential backoff `2^(attempt_count - 1)` seconds until `attempt_count >= max_attempts`, at which point `status` becomes `dead_letter`.

---

## 4. Trusted Server-Side Telegram `/publish` Approval Lifecycle

`POST /api/v1/workspaces/{workspace_id}/publish` no longer accepts client-supplied `approval_token` strings or `external_publish_approved=True` flags alone. Every publish requires a **server-side verified `approval_id`** bound to the exact `(task_id, workspace_id, repo_id, branch, commit_sha)`.

### End-to-End Lifecycle (`requested -> approved -> consuming -> consumed`)

```mermaid
sequenceDiagram
    participant U as Telegram Operator/Admin
    participant TG as TelegramHandlers
    participant GH as GitHubDeliveryManager
    participant A1 as Agent 1 Backend

    U->>TG: /publish <task_id> [workspace_id]
    TG->>TG: Verify allowlist, rate limit, role in {admin, operator}
    TG->>A1: get_task(task_id) & list_workspaces(task_id)
    alt Multiple workspaces & none specified
        TG-->>U: Inline buttons: pub_select:<nonce>:<ws_id>
        U->>TG: Select workspace callback
    end
    TG-->>U: Preview + nonce (TTL 60..3600s)<br/>pub_confirm:<nonce> / pub_cancel:<nonce>
    U->>TG: Confirm (callback or /publish confirm <nonce>)
    TG->>TG: Verify user_id, chat_id, TTL; mark nonce consumed
    TG->>GH: execute_publish(..., confirmation_id=nonce, approval_source="telegram")
    GH->>GH: _validate_publish_gate (auto_merge=False, non-protected branch, RBAC)
    GH->>A1: POST /api/v1/workspaces/{ws_id}/approvals
    A1-->>GH: approval_id (status: "requested")
    GH->>A1: POST /api/v1/approvals/{approval_id}/confirm (decision="approved")
    A1-->>GH: status: "approved"
    GH->>A1: POST /api/v1/workspaces/{ws_id}/publish (approval_id, expected_commit_sha, idempotency_key)
    A1->>A1: Atomic transition: approved -> consuming -> consumed<br/>git push + git ls-remote verification
    A1-->>GH: WorkspacePublishResponse (auto_merge=False)
    GH-->>TG: Formatted result + human review notice
```

### Key Safeguards (`telegram/handlers.py` & `agent_runtime/integrations/github_delivery.py`)

- **RBAC & Protected Branches:** Only `admin` and `operator` roles may initiate or confirm `/publish`; `main` and `master` (`refs/heads/main`, `refs/heads/master`) are always rejected.
- **No Silent Multi-Workspace Selection:** When a task has multiple workspaces and no `workspace_id` argument is given, `TelegramHandlers` requires explicit `pub_select:<nonce>:<workspace_id>` selection rather than defaulting to the first workspace.
- **Bound Single-Use Confirmation (`_PendingPublishConfirmation`):** Each preview issues a short-lived `nonce` bound to `(user_id, chat_id, task_id, workspace_id, repo_id, branch, commit_sha)` with TTL `min(3600, max(60, approval_ttl_seconds))`. Confirmations are marked `consumed = True` before network calls to prevent replay races.
- **Server-Side State Machine & Commit Pinning:** Agent 1 binds `PublishApproval` to `(workspace_id, branch, commit_sha)` and atomically transitions `requested -> approved -> consuming -> consumed` (returning `403` on expired/revoked/mismatched approvals and `409` on replay/race). `auto_merge=False` and `requires_human_review=True` are always enforced.

---

## 5. Per-Repository QA Evidence & Artifact Integrity Verification

Implemented in `agent_runtime/qa/verifier.py` (`IndependentQAAgent` and `RepositoryEvidence`):

### 5.1 Per-Repository Evidence (`verify_multi_repo_delivery`)

`verify_multi_repo_delivery` fails closed (`VERIFICATION_FAILED` or `INSUFFICIENT_EVIDENCE`) unless every required repository provides independent evidence:

1. **Repository & Workspace Identity:** `ev.repo_id` must match the required `repo_id`, `workspace_id` must be non-empty and unique across repositories (`duplicate_workspace_id` fails), `branch` must match `expected_branch`, and `commit_sha` must be a valid 40-character non-zero Git SHA (`_is_strict_commit_sha`).
2. **Non-Empty Diff & Changed Files:** Requires non-empty `changed_files` / `diff` (unless `diff_waived` or `"empty_diff"` in `waived_tests`) and verifies all `expected_changed_files`.
3. **Independent Per-Repo Tests:** Requires both `test_commands` and `exit_codes` (all `0`), verifies `required_tests` (unless explicitly waived), and scans `logs` for failure markers, skipped tests without a waiver, or `0 tests ran` / `collected 0 items`.
4. **Cross-Repo Contracts:** Validates `depends_on` dependencies and `cross_repo_contracts` (`source_repo`, `target_repo`, `required_files`, `required_tokens`).

### 5.2 Artifact Integrity Verification (`_verify_artifact_integrity`)

`IndependentQAAgent` never trusts a bare `Artifact.sha256` hex string without cryptographic provenance:

- **Non-Empty & Format Check:** Rejects `size_bytes <= 0`, malformed `sha256` strings, or `integrity_status in {"mismatch", "missing"}`.
- **In-Memory Byte Verification:** When `content` bytes/text are present, recomputes `hashlib.sha256(raw).hexdigest()` and verifies it matches `artifact.sha256`.
- **Backend Disk Provenance (`backend_disk_sha256`):** When `content` is not embedded, requires `integrity_status == "verified"` (and if `verified_sha256` is present, verifies it matches `artifact.sha256`). Per the Phase 3.2A backend contract, Agent 1 recomputes `verified_sha256` from on-disk bytes on artifact retrieval (`verification_source: "backend_disk_sha256"`) and fails closed if the file is missing or corrupted.
- **Fail-Closed Missing Provenance:** Artifacts with a `sha256` string but neither `content` bytes nor `integrity_status == "verified"` are recorded in `missing_requirements` and prevent `VERIFIED_SUCCESS`.

---

## 6. Agent 1 <-> Agent 2 Repository, Workspace & Approval Endpoints

`BackendClient` (`agent_runtime/api_client/backend_client.py`) consumes the Agent 1 HTTP API:

| Method | Endpoint | `BackendClient` Method |
| --- | --- | --- |
| `GET` | `/api/v1/repositories` | `list_repositories()` |
| `POST` | `/api/v1/workspaces` | `allocate_workspace(...)` |
| `GET` | `/api/v1/workspaces/{workspace_id}` | `get_workspace(workspace_id)` |
| `GET` | `/api/v1/workspaces` | `list_workspaces(task_id=..., repo_id=..., limit=20)` |
| `GET` | `/api/v1/workspaces/{workspace_id}/diff` | `get_workspace_diff(workspace_id)` |
| `POST` | `/api/v1/workspaces/{workspace_id}/approvals` | `request_workspace_approval(workspace_id, ...)` |
| `POST` | `/api/v1/approvals/{approval_id}/confirm` | `confirm_approval(approval_id, ...)` |
| `POST` | `/api/v1/workspaces/{workspace_id}/publish` | `publish_workspace(workspace_id, ...)` |
| `POST` | `/api/v1/workspaces/{workspace_id}/cleanup` | `cleanup_workspace(workspace_id)` |

---

## 7. Telegram Phase 3 Commands

Implemented in `telegram/handlers.py` and formatted in `telegram/formatters.py` (all gated by `_ensure_authorized` / `_ensure_authorized_and_rate_limited`):

| Command | Usage | Behavior |
| --- | --- | --- |
| `/repos` | `/repos` | Calls `backend_client.list_repositories()` and formats `repo_id`, `name`, `host`, `default_branch`, `active`, and `requires_publish_approval`. |
| `/workspaces` | `/workspaces [task_id]` | Calls `backend_client.list_workspaces(task_id=...)` and formats `status`, `workspace_id`, `repo_id`, `working_branch`, `task_id`, and truncated `head_commit`. |
| `/publish` | `/publish <task_id> [workspace_id]` | Role-gated (`admin`/`operator`), checks workspace eligibility, presents bound confirmation preview (`pub_select` / `pub_confirm` / `pub_cancel` or `/publish confirm|cancel <nonce>`), executes server-side approval + publish with `auto_merge=False`. |
| `/queue` | `/queue` | Queries `DurableTaskQueue.get_queue_stats()` and `get_outbox_stats()` and formats `TASK QUEUE` (`queued`, `in_flight`, `completed`, `dead_letter`) and `OUTBOX` (`pending`, `in_flight`, `delivered`, `failed`) counts. |

---

## 8. Configuration & Environment Variables

Loaded by `load_settings()` into `AgentRuntimeSettings` (`agent_runtime/config.py`):

| Variable | Default | Description |
| --- | --- | --- |
| `ORCHESTRATOR_DB_PATH` | `data/orchestrator.db` | SQLite path for `ExecutionStore` |
| `QUEUE_DB_PATH` | `data/queue.db` | SQLite path for `DurableTaskQueue` (`task_queue` + `integration_outbox`) |
| `QUEUE_LEASE_SECONDS` | `60.0` | Lease duration in seconds for claimed tasks (`> 0`) |
| `OUTBOX_LEASE_SECONDS` | `30.0` | Lease duration in seconds for claimed outbox events (`> 0`) |
| `QUEUE_POLL_INTERVAL_SEC` | `1.0` | Poll interval in seconds for `_worker_loop` and `_outbox_loop` (`> 0`) |
| `OUTBOX_MAX_RETRIES` | `3` | Maximum retry attempts for outbox delivery (`>= 0`) |
| `MAX_CONCURRENT_RUNS` | `3` | Maximum concurrent orchestrated runs (`>= 1`) |
| `APPROVAL_TTL_SECONDS` | `3600` | TTL in seconds for approval validity (`> 0`; `/publish` preview bounds to `60..3600`) |
| `PLANE_ENABLED` | `false` | Enable `PlaneClient` / `PlaneIntegrationHook` dispatch |
| `PLANE_API_URL` | `""` | Base URL for Plane API (trailing slash stripped) |
| `PLANE_API_TOKEN` | `""` | Plane API key (`X-API-Key`), automatically redacted |
| `PLANE_WORKSPACE_SLUG` | `""` | Plane workspace slug for issue routes |
| `PLANE_PROJECT_ID` | `""` | Default Plane project ID |
| `N8N_ENABLED` | `false` | Enable `N8nClient` / `N8nIntegrationHook` webhook dispatch |
| `N8N_WEBHOOK_URL` | `""` | n8n webhook URL (trailing slash stripped) |
| `N8N_API_KEY` | `""` | Optional n8n API key (`X-N8N-API-KEY`), automatically redacted |
| `GITHUB_DEFAULT_OWNER` | `""` | Default GitHub owner/org for repository operations |

---

## 9. Security Boundaries

1. **Host Allowlist & URL Validation:** Per [PHASE3_CONTRACT.md](PHASE3_CONTRACT.md), Agent 1 only permits approved repository hosts (default `github.com`, or explicitly configured local bare remotes in test mode) over `https://` or `ssh://git@`, rejecting unsafe schemes, path traversal (`..`), and unapproved hosts. Agent 2's `MultiRepoCoordinator.validate_repositories()` additionally enforces that every requested `repo_id` is present and active in Agent 1's approved registry.
2. **No Auto-Merge & Protected Branch Enforcement:** `GitHubDeliveryManager` forbids `auto_merge=True` (`GitHubDeliveryError`), forbids publishing `main` or `master`, enforces RBAC (`admin`/`operator`), and requires a server-side confirmed `approval_id` pinned to `(workspace_id, branch, commit_sha)`.
3. **No Secret Leakage:** `redact_secrets()` and `_SecretRedactionFilter` (`agent_runtime/config.py`) scrub `internal_api_token`, `telegram_bot_token`, `openrouter_api_key`, `plane_api_token`, and `n8n_api_key` from logs, outbox errors, and Telegram responses.

---

## 10. Testing & Verification

Run the Agent 2 test suite:

```bash
pytest tests_agent
```
