# Phase 2 Implementation Report — Sandbox Infrastructure, VM Management & Execution Runtime

## 1. Architecture Summary

Phase 2 extends the Phase 1 FastAPI + SQLAlchemy 2 + Alembic control plane (`ucol/backend/`) without modifying any Phase 1 task lifecycle routes (`received -> planning -> reviewing -> planned | failed`).

### New Modules & Responsibilities
- **Shared Contract (`docs/PHASE2_CONTRACT.md`, `app/schemas/execution.py`)**: `schema_version: "2.0"` schemas (`ExecutionTask`, `SandboxProfile`, `ExecutionSession`, `ExecutionResult`, `ExecutionEvent`, `ToolPermission`, `Artifact`, `CommandResult`, `ProviderCapabilityReport`, `RecoveryResponse`).
- **Persistence (`app/models/execution.py`, `migrations/versions/0002_phase2_execution_tables.py`)**:
  - `execution_sessions`
  - `execution_events` (append-only with `idempotency_key` deduplication)
  - `artifacts` (SHA-256, size, content type, preview, persisted on disk under `data/artifacts/{session_id}/`)
  - `sandbox_reservations` (concurrent conflict prevention and stale reservation cleanup)
- **Provider Adapters (`app/providers/`)**:
  - `SandboxProviderAdapter` ABC (`discover`, `capabilities`, `health_check`, `list_resources`, `provision`, `allocate`, `connect`, `execute`, `collect_artifacts`, `checkpoint`, `terminate`).
  - `SmolVMProvider`, `InstaboxProvider`, `AltareProvider`, `DockerProvider`.
- **Sandbox Manager (`app/services/sandbox_manager.py`)**:
  - Multi-factor selection (OS, CPU, RAM, disk, required tools, network policy, isolation level, duration, cost hint) that avoids over-provisioning.
  - Exclusive resource reservation (`reserve_sandbox`, `release_sandbox`, `cleanup_stale_reservations`).
- **Worker Runtime (`app/workers/`)**:
  - `OpenCodeWorker` (primary): validates sandbox & tools, runs `opencode run --format json` or structured sandbox commands via `provider.execute(...)`, rejects AI text without real command/file/test evidence.
  - `OpenClawWorker` (secondary): probes `openclaw` inside the sandbox and fails explicitly with `unsupported` when not present.
  - `ShellWorker`: executes Python, Node/TS, Git, and shell build/test commands inside the sandbox and collects artifacts.
- **Security & Recovery (`app/security/redaction.py`, `app/services/checkpoint_service.py`)**:
  - Secret redaction (`Bearer`, `ibk_`, `sk-`, `ghp_`, `AIza`, URL credentials, `password=`/`token=`/`secret=`/`API_KEY=`) and 4000-char log tail bounding.
  - Execution policy enforcement (`403` on unapproved `destructive`, `privileged`, `external_side_effect`, credential-access, or infra-change tasks; `working_dir` traversal check; `timeout_sec` bounds `1..3600`).
  - Checkpoints, heartbeats, stale session detection, and recovery classification (`safe_to_retry`, `requires_manual_approval`, `cannot_retry`, `requires_verification`).
- **HTTP API (`app/api/sandboxes.py`, `app/api/executions.py`, `app/services/execution_service.py`)**:
  - `GET /api/v1/sandboxes`, `GET /api/v1/sandboxes/providers`
  - `POST /api/v1/executions`, `GET /api/v1/executions/{session_id}`, `GET /api/v1/executions`
  - `POST /api/v1/executions/{session_id}/cancel`, `POST /api/v1/executions/{session_id}/recover`
  - `POST/GET /api/v1/executions/{session_id}/events`, `GET /api/v1/executions/{session_id}/logs`
  - `GET /api/v1/executions/{session_id}/artifacts`, `GET /api/v1/executions/{session_id}/artifacts/{artifact_id}`

---

## 2. Verified Provider Capability Inventory

| Provider | CLI / Binary | Discovered Resources | Health / Auth Status | Provision | Exec | Snapshot / Checkpoint | Notes |
|---|---|---|---|---|---|---|---|
| **SmolVM** | `/Users/bves/.local/bin/smolvm` | `Bves` (2c/4G/20G), `research-sandbox` (2c/6G/20G) | `healthy` (`verified`) | `verified` | `verified` | `verified` | Live microVM execution & artifact collection verified end-to-end |
| **Instabox** | `/Users/bves/.local/bin/instabox` | 4 local profile configs (`101424`, `110462`, `116106`, `3240`) | `temporarily_unavailable` (session expired) | `temporarily_unavailable` | `temporarily_unavailable` | `temporarily_unavailable` | Profile stems inventoried without reading credentials; `instabox login` or `INSTABOX_API_KEY` required for live use |
| **Altare** | `/Users/bves/.local/bin/altr` | Accounts `bves`, `bvesroy` (+ default) | `altr` CLI present; auth checked via `altr whoami` | `verified` / `temporarily_unavailable` | `verified` / `temporarily_unavailable` | `unsupported` | `altr go` supports `exec`/`cp`/`fork`/`pause`; no native snapshot API |
| **Docker** | `/opt/homebrew/bin/docker` | Local containers | `temporarily_unavailable` if daemon stopped, `verified` if running | `verified` / `temporarily_unavailable` | `verified` / `temporarily_unavailable` | `unsupported` | Local container fallback when Docker daemon is running |
| **OpenClaw** | Not installed | N/A | `unsupported` | N/A | N/A | N/A | `OpenClawWorker` fails explicitly rather than faking support |

---

## 3. Deployment & Run Instructions

```bash
cd /Users/bves/Developer/Projects/projects/ucol/backend

# 1. Apply Phase 1 + Phase 2 database migrations
.venv/bin/alembic upgrade head

# 2. Run the complete test suite (Phase 1 + Phase 2 + Live SmolVM E2E)
.venv/bin/pytest -v

# 3. Start the backend server
.venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8000
```

## 4. Known Limitations
- **Instabox**: Local CLI session is currently expired (`instabox: session expired (unauthenticated)`), so live Instabox VM operations are reported as `temporarily_unavailable` until re-authenticated.
- **OpenClaw**: Not installed on the host or default VM images; `OpenClawWorker` reports `unsupported` and fails safely.
- **OpenCode inside fresh microVMs**: `opencode` v2.5.1 is installed on the host (`/opt/homebrew/bin/opencode`), while minimal guest images (e.g., `alpine`) do not bundle `opencode` by default; `OpenCodeWorker` probes the sandbox first and falls back to structured sandbox commands only when explicitly provided in `metadata["commands"]`, otherwise failing closed rather than faking execution.
