# Phase 3 Repository Workspace & Git Delivery Contract (`schema_version: "3.0"`)

**Owner:** Agent 1 (Repository Infrastructure, Backend APIs & Execution Reliability)  
**Consumer:** Agent 2 (Multi-Repository Orchestration, QA, Plane/n8n & Telegram)  
**Status:** FROZEN v3.0  

All Phase 1 (`/api/v1/tasks*`) and Phase 2 (`/api/v1/sandboxes*`, `/api/v1/executions*`) endpoints remain backward-compatible.

---

## 1. Authentication, Authorization & Error Envelope

- **Authentication**: All `/api/v1/*` endpoints require `Authorization: Bearer <INTERNAL_API_TOKEN>` (constant-time `hmac.compare_digest`).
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
- **Standard Status Codes**: `200 OK`, `201 Created`, `401 Unauthorized`, `403 Forbidden` (unapproved host, unsafe URL, protected branch, missing publish approval), `404 Not Found`, `409 Conflict` (invalid workspace state, dirty workspace conflict), `422 Unprocessable Entity`, `503 Service Unavailable`.

---

## 2. Security & Governance Rules

1. **Host Allowlist**: Only approved repository hosts (default: `github.com`, or explicitly configured local test bare remotes in test mode) and `https://` / `ssh://git@` schemes are allowed. Unsafe schemes (`file://` in production, `javascript:`, `ext::`, etc.), path traversal (`..`), and unapproved hosts are rejected with `403 Forbidden` / `422`.
2. **Credential Scoping**: Plaintext credentials/tokens are **never** persisted in the database, events, logs, diffs, artifacts, or LLM prompts. Git credentials are injected transiently per-operation and scrubbed from all outputs.
3. **Branch Protection & Approval**:
   - Direct commits or pushes to protected branches (`main`, `master`) are rejected (`403`).
   - Force pushes (`--force`) and merges are forbidden.
   - `POST /api/v1/workspaces/{workspace_id}/publish` requires `approval_flags.external_publish_approved == true` (returns `403` otherwise).
4. **Idempotency**: Mutating endpoints (`POST /workspaces`, `/checkout`, `/commit`, `/publish`) accept `idempotency_key` and return `200 OK` on replay without duplicating side effects.

---

## 3. Shared Schemas (`schema_version: "3.0"`)

### 3.1 `RepositorySpec`
```json
{
  "schema_version": "3.0",
  "repo_id": "ucol",
  "name": "Bvesroy/ucol",
  "remote_url": "https://github.com/Bvesroy/ucol.git",
  "host": "github.com",
  "default_branch": "main",
  "allowed_branches": ["feat/*", "fix/*", "agent/*"],
  "requires_publish_approval": true,
  "active": true,
  "created_at": "2026-12-31T04:00:00Z"
}
```

### 3.2 `WorkspaceCreateRequest`
```json
{
  "schema_version": "3.0",
  "task_id": "uuid",
  "repo_id": "ucol",
  "base_ref": "main",
  "working_branch": "feat/phase3-task-1",
  "sandbox_id": "smolvm:bves",
  "actor": "agent-2",
  "idempotency_key": "ws-task-uuid-ucol"
}
```

### 3.3 `WorkspaceResponse`
```json
{
  "schema_version": "3.0",
  "workspace_id": "uuid",
  "task_id": "uuid",
  "repo_id": "ucol",
  "remote_url": "https://github.com/Bvesroy/ucol.git",
  "sandbox_id": "smolvm:bves",
  "provider": "smolvm",
  "workspace_path": "/tmp/ucol_workspaces/uuid",
  "base_ref": "main",
  "working_branch": "feat/phase3-task-1",
  "base_commit": "688f5cb073c5...",
  "head_commit": "688f5cb073c5...",
  "status": "ready",
  "error": null,
  "created_at": "2026-12-31T04:00:00Z",
  "updated_at": "2026-12-31T04:00:01Z"
}
```
- `status`: `"pending" | "cloning" | "ready" | "dirty" | "committed" | "published" | "cleaned" | "failed"`

### 3.4 `WorkspaceStatusResponse`
```json
{
  "workspace_id": "uuid",
  "repo_id": "ucol",
  "branch": "feat/phase3-task-1",
  "head_commit": "688f5cb073c5...",
  "dirty": true,
  "changed_files": [
    {"path": "app.py", "status": "modified"}
  ],
  "ahead": 1,
  "behind": 0
}
```

### 3.5 `WorkspaceDiffResponse`
```json
{
  "workspace_id": "uuid",
  "branch": "feat/phase3-task-1",
  "base_commit": "688f5cb073c5...",
  "head_commit": "688f5cb073c5...",
  "diff": "diff --git a/app.py b/app.py\n...",
  "truncated": false
}
```

### 3.6 `WorkspaceCommitRequest` & `WorkspaceCommitResponse`
Request:
```json
{
  "message": "feat: implement requested change",
  "files": ["app.py"],
  "actor": "agent-2",
  "idempotency_key": "commit-uuid-1"
}
```
Response:
```json
{
  "workspace_id": "uuid",
  "repo_id": "ucol",
  "branch": "feat/phase3-task-1",
  "commit_sha": "abc1234...",
  "changed_files": ["app.py"],
  "status": "committed"
}
```

### 3.7 `WorkspacePublishRequest` & `WorkspacePublishResponse`
Request:
```json
{
  "actor": "agent-2",
  "approval_flags": {
    "external_publish_approved": true
  },
  "approval_token": "tg-approve-123",
  "idempotency_key": "pub-uuid-1"
}
```
Response:
```json
{
  "workspace_id": "uuid",
  "repo_id": "ucol",
  "branch": "feat/phase3-task-1",
  "commit_sha": "abc1234...",
  "remote_ref": "refs/heads/feat/phase3-task-1",
  "status": "published"
}
```

### 3.8 `WorkspaceAuditEvent`
```json
{
  "id": "uuid",
  "workspace_id": "uuid",
  "task_id": "uuid",
  "repo_id": "ucol",
  "branch": "feat/phase3-task-1",
  "commit_sha": "abc1234...",
  "actor": "agent-2",
  "approval_granted": true,
  "operation": "publish",
  "message": "Pushed feat/phase3-task-1 to origin",
  "idempotency_key": "pub-uuid-1",
  "created_at": "2026-12-31T04:05:00Z"
}
```

---

## 4. Endpoints

- `GET /api/v1/repositories` — List approved repositories.
- `POST /api/v1/repositories` — Register/validate an approved repository (`201` new, `200` existing).
- `POST /api/v1/workspaces` — Allocate isolated sandbox workspace, clone/fetch repo, pin `base_ref`, create `working_branch` (`201` new, `200` idempotent replay).
- `GET /api/v1/workspaces/{workspace_id}` — Get workspace metadata & status.
- `GET /api/v1/workspaces?task_id=...&repo_id=...&limit=20` — List workspaces.
- `POST /api/v1/workspaces/{workspace_id}/checkout` — Fetch/checkout a specific `ref` or working branch (`{ref, create_branch, actor, idempotency_key}`).
- `GET /api/v1/workspaces/{workspace_id}/status` — Git status, `HEAD`, dirty state, and changed files.
- `GET /api/v1/workspaces/{workspace_id}/diff` — Secret-redacted Git diff.
- `POST /api/v1/workspaces/{workspace_id}/commit` — Stage & commit permitted changes on non-protected working branch.
- `POST /api/v1/workspaces/{workspace_id}/publish` — Push working branch after explicit `external_publish_approved=true`.
- `POST /api/v1/workspaces/{workspace_id}/cleanup` — Safely delete isolated workspace and mark `cleaned`.
- `GET /api/v1/workspaces/{workspace_id}/events` — Chronological `WorkspaceAuditEvent[]`.

### Phase 2 Alignment
- `ExecutionTask` accepts optional `workspace_id: str | None = None` and `repo_id: str | None = None` so `POST /api/v1/executions` can run inside an allocated repository workspace.
- `Artifact` `sha256` and `size_bytes` are verified against actual artifact bytes before persistence.
