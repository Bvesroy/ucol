# Phase 2 Consolidated Test Results

## 1. Canonical Test Commands & Baseline Reconciliation

The Phase 1 test count difference (`31` vs `36`) comes from the two separate component test suites in the merged repository:
- **Agent 1 Backend (`ucol/backend/tests/`)**: `31` Phase 1 tests + `38` Phase 2 tests = **69 tests**
- **Agent 2 Runtime & Telegram (`ucol/tests_agent/`)**: `36` Phase 1 tests + `35` Phase 2 tests = **71 tests**
- **Combined Repository Total**: **140 automated tests**

Canonical commands:
```bash
# Agent 1 Backend (unit, contract, security, and live SmolVM E2E)
cd /Users/bves/Developer/Projects/projects/ucol/backend && .venv/bin/pytest -v

# Agent 2 Orchestrator, Governance, QA, Recovery, and Telegram
cd /Users/bves/Developer/Projects/projects/ucol && uv run --with-requirements requirements-agent.txt pytest tests_agent -v
```

## 2. Breakdown by Test Category

| Suite | Category | Count | Passed | Failed | Skipped |
|---|---|---|---|---|---|
| `backend/tests/` (Phase 1) | DB, state machine, auth, health, tasks API | 31 | 31 | 0 | 0 |
| `backend/tests/test_phase2_providers.py` | Mocked provider adapters + live SmolVM discovery | 10 | 10 | 0 | 0 |
| `backend/tests/test_phase2_sandbox_manager.py` | Selection, reservations, stale cleanup | 6 | 6 | 0 | 0 |
| `backend/tests/test_phase2_security_and_recovery.py` | Redaction, 403 policy, timeouts, recovery | 17 | 17 | 0 | 0 |
| `backend/tests/test_phase2_contract.py` | In-process FastAPI `TestClient` contract | 4 | 4 | 0 | 0 |
| `backend/tests/test_phase2_e2e_live.py` | Live `smolvm` microVM Python project + `unittest` | 1 | 1 | 0 | 0 |
| `tests_agent/` (Phase 1 + Phase 2) | Router, Planner, Lookup, DAG, Governance, QA, Recovery, Telegram | 71 | 71 | 0 | 0 |
| **Total Automated Suites** | **All unit, contract, and live-provider tests** | **140** | **140** | **0** | **0** |
