# Phase 2 Security Audit

## 1. Controls Verified

| Control | Implementation | Verification Evidence |
|---|---|---|
| **Internal API Bearer Auth** | `backend/app/security/authentication.py` (`hmac.compare_digest`) | Missing or wrong Bearer token on `/api/v1/*` returns `401 Unauthorized` (tested over live HTTP and `TestClient`). Public endpoint is `GET /health` only. |
| **Telegram User Allowlist & RBAC** | `telegram/access_control.py` (`is_user_authorized`), `agent_runtime/governance/permissions.py` (`PermissionManager`) | Unauthorized Telegram user IDs are rejected (`is_user_authorized(99999, {12345}) == False`); role actions and session ownership enforced. |
| **Destructive & Privileged Gating** | `backend/app/security/redaction.py` (`enforce_execution_policy`), `agent_runtime/governance/permissions.py` | Unapproved `destructive`, `privileged`, `external_side_effect`, credential-access, and infra-change tasks return `403 Forbidden`. |
| **Path Traversal & Timeout Bounds** | `backend/app/security/redaction.py`, `backend/app/workers/base.py` | `working_dir` containing `..` (e.g. `/tmp/../../etc`) is rejected with `403 Forbidden`; timeouts are bounded to `1..3600` seconds. |
| **Secret Redaction** | `backend/app/security/redaction.py` (`redact_secrets`), `agent_runtime/config.py` | Scrubs `Bearer`, `ibk_`, `sk-`, `ghp_`, `AIza`, URL credentials, and `password=`/`token=`/`secret=`/`API_KEY=` from logs and tails (max 4000 chars). |
| **Sandbox & Session Isolation** | `SandboxManager.reserve_sandbox`, `ExecutionWorker` | Tasks execute inside provider sandboxes (`provider.execute`), never directly on the host; concurrent reservations conflict-prevented via `sandbox_reservations`. |
| **Tool & MCP Governance** | `agent_runtime/governance/registry.py` (`ToolMCPRegistry`) | `inspect_for_install` enforces allowlist/denylist and flags unapproved external tools with `requires_approval=True`. |
| **Idempotent Cancellation** | `POST /api/v1/executions/{session_id}/cancel` | Transitions active session to `cancelled`, terminates sandbox execution, and emits `sandbox.released`. |
| **Repository Secret Hygiene** | Gitto `secret_scan.py`, `.gitignore` | `.env`, `backend/.env`, `backend/data/`, `*.db`, `*.key`, `*.pem`, `.gitsy/` excluded from Git. |
