# Task & State Backend

FastAPI + SQLAlchemy 2 + Alembic service that manages task persistence, lifecycle state transitions, plans/reviews, and append-only task events for Agent 2.

## Prerequisites

- Python 3.12
- No external services (Redis/Docker/Postgres) are required for local development; SQLite is used by default.

## Installation

From the `backend/` directory:

```bash
python3.12 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

Create your local `.env` file from the example:

```bash
cp .env.example .env
```

Set a strong `INTERNAL_API_TOKEN` in `.env` before running outside local tests.

## Database Migrations

Run Alembic migrations to initialize or upgrade the database schema:

```bash
alembic upgrade head
```

## Running Locally

Start the development server:

```bash
uvicorn app.main:app --reload
```

The API will be available at `http://127.0.0.1:8000`.

## Running Tests

Run the offline test suite (uses an isolated temporary SQLite database):

```bash
pytest
```

## API Examples

Health check (public):

```bash
curl http://127.0.0.1:8000/health
```

Create a task:

```bash
curl -X POST http://127.0.0.1:8000/api/v1/tasks \
  -H "Authorization: Bearer $INTERNAL_API_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "source": "telegram",
    "external_user_id": "tg_123456",
    "input_text": "Draft a rollout checklist",
    "idempotency_key": "tg-msg-1"
  }'
```

Transition a task to `planning`:

```bash
curl -X POST http://127.0.0.1:8000/api/v1/tasks/<task_id>/transition \
  -H "Authorization: Bearer $INTERNAL_API_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"to_status": "planning", "message": "Planner started"}'
```

Store plan and review (transitions `reviewing -> planned`):

```bash
curl -X POST http://127.0.0.1:8000/api/v1/tasks/<task_id>/plan \
  -H "Authorization: Bearer $INTERNAL_API_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "plan": {"steps": ["Step 1", "Step 2"]},
    "review": {"approved": true}
  }'
```

See [docs/API_CONTRACT.md](../docs/API_CONTRACT.md) for the complete endpoint reference.

## Security Notes

- **Bearer Authentication:** All `/api/v1/tasks*` routes require `Authorization: Bearer <INTERNAL_API_TOKEN>` verified using constant-time comparison (`secrets.compare_digest`). Only `GET /health` is public.
- **No Secret Logging:** Tokens, `Authorization` headers, and `.env` secrets must never be logged or persisted in `task_events`.
- **Restricted CORS:** Configure `CORS_ORIGINS` explicitly; do not use wildcard origins in production.
- **Input Bounds:** Request payloads enforce strict length limits (`input_text` max 10,000 chars, `message` max 4,000 chars) and state transitions are enforced server-side.
- **Container Hardening:** `infra/backend/Dockerfile` runs the application as a non-root user (`appuser`).
