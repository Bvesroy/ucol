# Phase 2 Final Integration, Stabilization & Acceptance Report

## 1. Canonical Baseline & Ownership
- **Agent 1 (Backend, Sandbox Infrastructure & Execution Runtime)**: `ucol/backend/`, `ucol/infra/backend/Dockerfile`, `ucol/docs/API_CONTRACT.md`, `ucol/docs/PHASE2_CONTRACT.md`, `ucol/docs/PHASE2_REPORT.md`.
- **Agent 2 (Orchestration, Scheduling, Governance, QA & Telegram)**: `ucol/agent_runtime/`, `ucol/telegram/`, `ucol/tests_agent/`, `ucol/docs/AGENT_RUNTIME.md`, `ucol/docs/PHASE2_ARCHITECTURE.md`.
- **Reconciled Test Baseline**: `69` tests in `ucol/backend/tests/` (`31` Phase 1 + `38` Phase 2) + `71` tests in `ucol/tests_agent/` (`36` Phase 1 + `35` Phase 2) = **140 automated tests**.

## 2. Integration Fixes Applied During Stabilization
1. **`SandboxProfile.capabilities` & Wire Normalization (`agent_runtime/`)**:
   - Updated `SandboxProfile.capabilities` to accept `list[str] | dict[str, str]`.
   - Added `_normalize_execution_task_payload` in `BackendClient.create_execution` to map `runtime_type`, `workspace`, `resource_requirements.network`, and `approval_flags` to the `PHASE2_CONTRACT.md` wire schema.
2. **Logical Tool Probing (`backend/app/workers/base.py`)**:
   - Mapped Agent 2's logical permission names (`run_command`, `read_file`, `write_file`, `edit_file`, `list_dir`, `search_code`) in `ExecutionWorker.probe_tool` to `sh` inside Linux sandboxes while continuing to probe actual binaries (`python3`, `git`, `pytest`) directly.
3. **Instabox Profile Key Fallback (`backend/app/providers/instabox_provider.py`)**:
   - Added `_resolve_profile_key_env()` to fall back to `~/.config/instabox/profiles/*.key` via `INSTABOX_API_KEY` when the default CLI session is expired, without logging or exposing keys.

## 3. Real End-to-End Acceptance Verification (No Mocks / No ASGITransport)
Executed against a live `uvicorn app.main:app` HTTP server (`http://127.0.0.1:18080`) backed by an `alembic upgrade head` SQLite database and a real `smolvm` microVM (`Bves`):
1. **Telegram Auth**: `is_user_authorized(12345, {12345}) == True`, unauthorized user `99999` rejected (`False`).
2. **Phase 1 Lifecycle**: `POST /api/v1/tasks` (`201 Created`, duplicate `idempotency_key` deduplicated) -> `planning` -> `reviewing` -> `POST /api/v1/tasks/{task_id}/plan` (`planned`).
3. **Agent 2 Orchestration & SmolVM Execution**: `ExecutionOrchestrator` scheduled `step-1` via `DependencyGraphEngine`, selected `worker-testing-default` and `smolvm:bves`, executed `calc.py` + `test_calc.py` + `python3 -m unittest -v test_calc.py` inside the real SmolVM microVM, emitted `8` lifecycle events (`sandbox.requested` .. `sandbox.released`), passed `IndependentQAAgent`, persisted completion (`status: "completed"`), and emitted `6` notifications (`[task_completed]`).
4. **Backend Restart Persistence**: Terminated Uvicorn, restarted on the same SQLite database, and verified task, execution session (`succeeded`), and all `8` events persisted intact.
5. **Security & QA Negative Checks**: Verified `401` on missing/wrong Bearer tokens, `403` on unapproved destructive/privileged/traversal requests, `ToolMCPRegistry` approval gating, and `IndependentQAAgent` rejection of missing evidence (`INSUFFICIENT_EVIDENCE`), non-zero exit codes (`VERIFICATION_FAILED`), and missing expected files (`VERIFICATION_FAILED`).

## 4. Acceptance Status
All Phase 2 acceptance criteria are satisfied. See [PHASE2_PROVIDER_CAPABILITY_MATRIX.md](PHASE2_PROVIDER_CAPABILITY_MATRIX.md), [PHASE2_SECURITY_AUDIT.md](PHASE2_SECURITY_AUDIT.md), [PHASE2_TEST_RESULTS.md](PHASE2_TEST_RESULTS.md), and [PHASE2_KNOWN_LIMITATIONS.md](PHASE2_KNOWN_LIMITATIONS.md).
