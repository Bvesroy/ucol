# UCOL — Autonomous AI Task Planning & Sandboxed Execution Control Plane

UCOL is a two-service Python system for turning user requests into reviewed execution plans and running them inside isolated sandboxes with append-only event logs, artifact collection, and independent QA verification.

![UCOL Architecture](docs/assets/architecture.svg)

## What It Does

- **Control Plane (`backend/`)**: FastAPI + SQLAlchemy 2 + Alembic backend managing task creation (with `idempotency_key` deduplication), a strict Phase 1 lifecycle (`received -> planning -> reviewing -> planned | failed`), Phase 2 execution sessions, sandbox reservations, secret redaction, and checkpoint recovery.
- **Orchestration & Gateway (`agent_runtime/`, `telegram/`)**: Model router, Planner and Lookup agents, DAG dependency scheduler (`DependencyGraphEngine`), RBAC & tool/MCP governance (`PermissionManager`, `ToolMCPRegistry`), worker registry, watchdog, failure recovery, independent QA (`IndependentQAAgent`), and a Telegram bot interface.
- **Sandbox Providers (`backend/app/providers/`)**:
  - **SmolVM**: Local microVM execution (`smolvm`), artifact collection, and checkpointing.
  - **Instabox**: Cloud sandbox inventory and CLI integration.
  - **Altare**: Remote Linux machine CLI integration (`altr`).
  - **Docker**: Local container fallback when the Docker daemon is running.

## Installation

### 1. Backend Control Plane

```bash
cd backend
python3.12 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

cp .env.example .env
# Edit .env and set INTERNAL_API_TOKEN
```

### 2. Orchestrator & Telegram Gateway

```bash
# From the repository root
cp agent.env.example .env
# Set INTERNAL_API_TOKEN, TELEGRAM_BOT_TOKEN, TELEGRAM_ALLOWED_USER_IDS, and model keys
```

## Usage

Start the backend control plane:

```bash
cd backend
alembic upgrade head
uvicorn app.main:app --host 127.0.0.1 --port 8000
```

Verify health:

```bash
curl -s http://127.0.0.1:8000/health
```

Start the Telegram gateway and orchestrator:

```bash
uv run --with-requirements requirements-agent.txt python -m telegram.bot
```

## Running Tests

Run the backend unit, contract, security, and live SmolVM suites:

```bash
cd backend
.venv/bin/pytest -v
```

Run the orchestrator, governance, QA, and Telegram suite from the repository root:

```bash
uv run --with-requirements requirements-agent.txt pytest tests_agent -v
```

## Documentation

- [Phase 1 API Contract](docs/API_CONTRACT.md)
- [Agent Runtime Guide](docs/AGENT_RUNTIME.md)
- [Phase 2 Execution & Sandbox Contract](docs/PHASE2_CONTRACT.md)
- [Phase 2 Architecture](docs/PHASE2_ARCHITECTURE.md)
- [Phase 2 Report](docs/PHASE2_REPORT.md)

## Known Limitations

- **Docker**: Requires a running Docker daemon (`/var/run/docker.sock`); otherwise reported as `temporarily_unavailable`.
- **OpenClaw**: Not installed on the reference host; `OpenClawWorker` fails closed with `unsupported`.
- **Phase 3**: Autonomous multi-repo deployment and external Plane/n8n adapters are stubbed behind feature flags (`PLANE_ENABLED=false`, `N8N_ENABLED=false`) and not yet enabled.

## License

[MIT](LICENSE)
