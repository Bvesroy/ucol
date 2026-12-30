# Phase 3.2A Backend Security, Trusted Publish Approval & Artifact Provenance Contract (`schema_version: "3.2"`)

**Owner:** Agent 1 (Backend Security, Git Integrity & Trusted Publish Approval)  
**Consumer:** Agent 2 (Orchestration, Queue, QA & Telegram)  
**Baseline:** `6ac003808fc99fe13d4692449f9541b124e9d3e7` (`origin/main`)  
**Status:** FROZEN v3.2  

All Phase 1, Phase 2, and Phase 3 endpoints remain backward-compatible, **except** `POST /api/v1/workspaces/{workspace_id}/publish` now requires a **server-side verified `approval_id`** (rejecting arbitrary `approval_token` strings or client-supplied `external_publish_approved=True` alone with `403 Forbidden`).

---

## 1. Trusted Server-Side Publish Approval Lifecycle (Mission D)

### Lifecycle States
- Active progression: `requested` → `approved` → `consuming` → `consumed`
- Terminal / negative states: `rejected`, `expired`, `revoked`, `failed`

### Binding Invariants
Every `PublishApproval` is strictly bound to:
- `approval_id` (UUID, one-time server-generated identifier)
- `task_id`, `workspace_id`, `repo_id`, `branch`, `commit_sha`
- `requested_by`
- `approver_id`, `approver_role` (`"admin"` or `"operator"`), `approval_source` (e.g. `"telegram"`, `"cli"`, `"api"`), `confirmation_ref`
- `created_at`, `expires_at` (bounded TTL, default `900` seconds, max `3600`), `consumed_at`

An approval for one `(workspace_id, branch, commit_sha)` **cannot** authorize any other workspace, branch, or commit.

### Approval Endpoints (Bearer Auth Required)

#### 1.1 Request Approval
`POST /api/v1/workspaces/{workspace_id}/approvals`
```json
{
  "actor": "agent-2",
  "commit_sha": "optional-or-current-head-sha",
  "ttl_sec": 900,
  "idempotency_key": "apr-req-ws-1"
}
```
Response (`201 Created` or `200 OK` on idempotency replay): `PublishApprovalResponse` (`status: "requested"`).

#### 1.2 Confirm or Reject Approval (Trusted Human Confirmation Boundary)
`POST /api/v1/approvals/{approval_id}/confirm`
```json
{
  "approver_id": "12345",
  "approver_role": "admin",
  "approval_source": "telegram",
  "confirmation_ref": "tg-callback-987",
  "decision": "approved",
  "commit_sha": "exact-40-char-sha"
}
```
- Validates `approver_role in {"admin", "operator"}` and non-empty `approver_id` + `approval_source`.
- **Server-Side Approver Identity Verification**:
  - When `APPROVED_ADMIN_IDS` / `APPROVED_OPERATOR_IDS` or `REQUIRE_SERVER_APPROVER_REGISTRY=true` is configured in `backend/app/config.py`, the backend independently verifies `approver_id` against the server-side role allowlist (`trust_mode: server_approver_registry`), rejecting spoofed roles or unlisted IDs with `403 Forbidden` (`unverified_approver_identity`).
  - When those lists are unconfigured and `REQUIRE_SERVER_APPROVER_REGISTRY=false`, the backend operates in explicit `delegated_identity_boundary` mode (trusting Agent 2 as the authenticated internal identity boundary) and records that mode in the audit log.
- Validates `commit_sha` matches the approval's bound `commit_sha` (if provided).
- Rejects expired approvals (`403` / `409`).
- Transitions `requested` → `approved` (or `rejected`).

#### 1.3 Revoke Approval
`POST /api/v1/approvals/{approval_id}/revoke`
```json
{
  "actor": "12345",
  "reason": "Cancelled by operator"
}
```
Transitions `requested | approved` → `revoked`.

#### 1.4 Inspect Approvals
- `GET /api/v1/approvals/{approval_id}` → `PublishApprovalResponse`
- `GET /api/v1/workspaces/{workspace_id}/approvals` → `list[PublishApprovalResponse]`

### Updated Publish Endpoint
`POST /api/v1/workspaces/{workspace_id}/publish`
```json
{
  "actor": "agent-2",
  "approval_id": "uuid-of-approved-record",
  "expected_commit_sha": "exact-40-char-sha",
  "idempotency_key": "pub-uuid-1"
}
```
- Atomically transitions the approval `approved` → `consuming` → `consumed` (`403` if missing/unapproved/expired/revoked/wrong-commit/wrong-workspace; `409` if already consumed or concurrent race lost).
- Idempotent replay with the same `idempotency_key` returns the original `WorkspacePublishResponse` (`200 OK`) without re-pushing.
- Verifies remote ref via `git ls-remote <trusted_url> refs/heads/<branch>` after push. If a previous attempt crashed after pushing to the remote but before DB commit, reconciles safely against the remote SHA.

---

## 2. Artifact Integrity Provenance (Mission F)

`Artifact` responses from `GET /api/v1/executions/{session_id}/artifacts` and `GET /api/v1/executions/{session_id}/artifacts/{artifact_id}` include:
```json
{
  "artifact_id": "uuid",
  "session_id": "uuid",
  "task_id": "uuid",
  "path": "hello.py",
  "sha256": "computed-from-bytes",
  "size_bytes": 128,
  "content_type": "text/x-python",
  "preview": "...",
  "content": "...",
  "integrity_status": "verified",
  "verified_sha256": "recomputed-on-retrieval",
  "verified_size_bytes": 128,
  "verified_at": "2026-12-31T04:35:00Z",
  "verification_source": "backend_disk_sha256",
  "created_at": "2026-12-31T04:34:00Z"
}
```
- Missing or corrupted on-disk artifact files fail closed (HTTP `409` / `ValueError` integrity failure) rather than returning unverified bytes.
