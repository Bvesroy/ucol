# Task & State Backend — HTTP API Contract

This document defines the HTTP API contract between **Agent 1 (Task & State Backend)** and **Agent 2 (Telegram interface, AI model router, Planner Agent, Lookup Agent)**.

---

## 1. Base URL & API Prefix

- **Default Local Base URL:** `http://127.0.0.1:8000`
- **Container / Service Base URL:** `http://<backend-host>:8000`
- **API Prefix:** `/api/v1` (all task and event endpoints live under `/api/v1/tasks`)
- **Health Endpoint:** `/health` (at root, outside `/api/v1`)
- **Content-Type:** `application/json` for all request and response bodies.

---

## 2. Authentication

- **Protected Endpoints (`/api/v1/tasks*`):** Require an internal bearer token in the `Authorization` header:
  ```http
  Authorization: Bearer <INTERNAL_API_TOKEN>
  ```
  Tokens are compared in constant time against the backend's configured `INTERNAL_API_TOKEN`. Missing, empty, or invalid tokens return `401 Unauthorized` with `WWW-Authenticate: Bearer`.
- **Public Endpoints:** `GET /health` requires **no** authentication so load balancers, Docker healthchecks, and Agent 2 startup probes can check readiness.
- **Security Note:** Never log `INTERNAL_API_TOKEN` or the `Authorization` header in Agent 2 logs or task events.

---

## 3. State Machine & Valid Transitions

Every task moves through an explicit lifecycle.

```mermaid
stateDiagram-v2
    [*] --> received : POST /api/v1/tasks
    received --> planning : POST /transition
    planning --> reviewing : POST /transition
    reviewing --> planned : POST /plan
    received --> failed : POST /transition or /fail
    planning --> failed : POST /transition or /fail
    reviewing --> failed : POST /transition or /fail
    planned --> [*]
    failed --> [*]
```

### Transition Rules

| From | To | Endpoint | Notes |
| --- | --- | --- | --- |
| `received` | `planning` | `POST /api/v1/tasks/{task_id}/transition` | Agent 2 begins planning |
| `planning` | `reviewing` | `POST /api/v1/tasks/{task_id}/transition` | Planner finished; Reviewer/Lookup begins |
| `reviewing` | `planned` | `POST /api/v1/tasks/{task_id}/plan` | **Required.** Atomically stores `plan` + `review` and sets `status = "planned"` |
| `received` | `failed` | `POST /api/v1/tasks/{task_id}/fail` (or `/transition`) | Terminal failure |
| `planning` | `failed` | `POST /api/v1/tasks/{task_id}/fail` (or `/transition`) | Terminal failure |
| `reviewing` | `failed` | `POST /api/v1/tasks/{task_id}/fail` (or `/transition`) | Terminal failure |

- **Idempotent identical transition:** Calling `/transition` with `to_status` equal to the task's current `status` is a safe no-op (`200 OK`).
- **Guarded `planned` state:** Calling `/transition` with `to_status: "planned"` is rejected with `409 Conflict` unless both `plan` and `review` are already stored. Always use `POST /api/v1/tasks/{task_id}/plan` to complete a task.
- **Invalid transitions:** Any other transition (e.g., `received -> reviewing`, `received -> planned`, `planned -> planning`, `planned -> failed`, `failed -> planning`) returns `409 Conflict`.

---

## 4. Shared Data Schemas

### `TaskStatus` (enum)
`"received" | "planning" | "reviewing" | "planned" | "failed"`

### `TaskResponse`
```json
{
  "id": "b6d9f1a4-7b8e-4c11-9d2a-1f4e5c6a7b8c",
  "source": "telegram",
  "external_user_id": "tg_987654321",
  "input_text": "Plan a 3-step migration from SQLite to PostgreSQL.",
  "status": "received",
  "plan": null,
  "review": null,
  "error": null,
  "created_at": "2026-12-30T21:47:26Z",
  "updated_at": "2026-12-30T21:47:26Z"
}
```

### `TaskEventResponse`
```json
{
  "id": "e1a2b3c4-d5e6-4f7a-8b9c-0d1e2f3a4b5c",
  "task_id": "b6d9f1a4-7b8e-4c11-9d2a-1f4e5c6a7b8c",
  "event_type": "task_created",
  "message": "Task received from telegram",
  "data": {
    "source": "telegram"
  },
  "created_at": "2026-12-30T21:47:26Z"
}
```

### Standard Error Responses
- `401 Unauthorized`: `{"detail": "Invalid or missing authentication token"}` (with `WWW-Authenticate: Bearer`)
- `404 Not Found`: `{"detail": "Task '<task_id>' not found"}`
- `409 Conflict`: `{"detail": "<state transition error message>"}`
- `422 Unprocessable Entity`: FastAPI/Pydantic validation error payload (`{"detail": [...]}`)
- `503 Service Unavailable`: `{"status": "error", "database": "unreachable"}` (on `GET /health`)

---

## 5. Endpoints

### 5.1 `GET /health`
Public readiness probe checking application and database connectivity.

- **Auth:** None
- **Status Codes:** `200 OK`, `503 Service Unavailable`

**Response (`200 OK`):**
```json
{
  "status": "ok",
  "database": "connected"
}
```

**Response (`503 Service Unavailable`):**
```json
{
  "status": "error",
  "database": "unreachable"
}
```

**curl:**
```bash
curl -i http://127.0.0.1:8000/health
```

---

### 5.2 `POST /api/v1/tasks`
Create a new task in `received` state. Supports idempotent creation via `idempotency_key`.

- **Auth:** `Bearer <INTERNAL_API_TOKEN>`
- **Status Codes:** `201 Created` (new task), `200 OK` (idempotent replay), `401 Unauthorized`, `422 Unprocessable Entity`

**Request Body:**
```json
{
  "source": "telegram",
  "external_user_id": "tg_987654321",
  "input_text": "Plan a 3-step migration from SQLite to PostgreSQL.",
  "idempotency_key": "tg-msg-10042"
}
```
| Field | Type | Constraints |
| --- | --- | --- |
| `source` | `string` | Required, 1–64 chars |
| `external_user_id` | `string` | Required, 1–128 chars |
| `input_text` | `string` | Required, 1–10000 chars |
| `idempotency_key` | `string \| null` | Optional, max 255 chars, unique |

**Response (`201 Created` or `200 OK` on replay):** `TaskResponse` JSON.

**curl:**
```bash
curl -i -X POST http://127.0.0.1:8000/api/v1/tasks \
  -H "Authorization: Bearer $INTERNAL_API_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "source": "telegram",
    "external_user_id": "tg_987654321",
    "input_text": "Plan a 3-step migration from SQLite to PostgreSQL.",
    "idempotency_key": "tg-msg-10042"
  }'
```

---

### 5.3 `GET /api/v1/tasks/{task_id}`
Fetch a single task by ID.

- **Auth:** `Bearer <INTERNAL_API_TOKEN>`
- **Status Codes:** `200 OK`, `401 Unauthorized`, `404 Not Found`

**Response (`200 OK`):** `TaskResponse` JSON.

**curl:**
```bash
curl -i http://127.0.0.1:8000/api/v1/tasks/b6d9f1a4-7b8e-4c11-9d2a-1f4e5c6a7b8c \
  -H "Authorization: Bearer $INTERNAL_API_TOKEN"
```

---

### 5.4 `GET /api/v1/tasks`
List tasks with optional filtering by user and status.

- **Auth:** `Bearer <INTERNAL_API_TOKEN>`
- **Query Parameters:**
  - `external_user_id` (`string`, optional)
  - `status` (`TaskStatus`, optional)
  - `limit` (`integer`, optional, default `20`, range `1..100`)
- **Status Codes:** `200 OK`, `401 Unauthorized`, `422 Unprocessable Entity`

**Response (`200 OK`):** `TaskResponse[]` JSON array.

**curl:**
```bash
curl -i "http://127.0.0.1:8000/api/v1/tasks?external_user_id=tg_987654321&status=planned&limit=10" \
  -H "Authorization: Bearer $INTERNAL_API_TOKEN"
```

---

### 5.5 `POST /api/v1/tasks/{task_id}/transition`
Transition a task to a new state (`received -> planning`, `planning -> reviewing`, or active -> `failed`).

- **Auth:** `Bearer <INTERNAL_API_TOKEN>`
- **Status Codes:** `200 OK`, `401 Unauthorized`, `404 Not Found`, `409 Conflict`, `422 Unprocessable Entity`

**Request Body:**
```json
{
  "to_status": "planning",
  "message": "Planner agent started",
  "data": {
    "model": "gpt-4.1"
  }
}
```
| Field | Type | Constraints |
| --- | --- | --- |
| `to_status` | `TaskStatus` | Required |
| `message` | `string \| null` | Optional, max 4000 chars |
| `data` | `object \| null` | Optional JSON object |

**Response (`200 OK`):** Updated `TaskResponse` JSON.

**curl:**
```bash
curl -i -X POST http://127.0.0.1:8000/api/v1/tasks/b6d9f1a4-7b8e-4c11-9d2a-1f4e5c6a7b8c/transition \
  -H "Authorization: Bearer $INTERNAL_API_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "to_status": "planning",
    "message": "Planner agent started",
    "data": {"model": "gpt-4.1"}
  }'
```

---

### 5.6 `POST /api/v1/tasks/{task_id}/plan`
Atomically store the generated `plan` and `review` and transition the task from `reviewing` to `planned`.

- **Auth:** `Bearer <INTERNAL_API_TOKEN>`
- **Status Codes:** `200 OK`, `401 Unauthorized`, `404 Not Found`, `409 Conflict` (if not in `reviewing`), `422 Unprocessable Entity`

**Request Body:**
```json
{
  "plan": {
    "summary": "Migrate SQLite to PostgreSQL in 3 phases",
    "steps": [
      "Provision PostgreSQL and run alembic upgrade head",
      "Backfill data and verify row counts",
      "Switch DATABASE_URL and restart backend"
    ]
  },
  "review": {
    "approved": true,
    "notes": "All steps are reversible and verified against current schema."
  }
}
```
| Field | Type | Constraints |
| --- | --- | --- |
| `plan` | `object` | Required, non-empty JSON object |
| `review` | `object` | Required, non-empty JSON object |

**Response (`200 OK`):** Updated `TaskResponse` JSON with `status: "planned"`, `plan`, and `review` populated.

**curl:**
```bash
curl -i -X POST http://127.0.0.1:8000/api/v1/tasks/b6d9f1a4-7b8e-4c11-9d2a-1f4e5c6a7b8c/plan \
  -H "Authorization: Bearer $INTERNAL_API_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "plan": {"summary": "Migrate DB", "steps": ["Run migrations", "Cut over"]},
    "review": {"approved": true, "notes": "Looks solid"}
  }'
```

---

### 5.7 `POST /api/v1/tasks/{task_id}/events`
Append an audit/progress event to a task's timeline without changing its state.

- **Auth:** `Bearer <INTERNAL_API_TOKEN>`
- **Status Codes:** `201 Created`, `401 Unauthorized`, `404 Not Found`, `422 Unprocessable Entity`

**Request Body:**
```json
{
  "event_type": "lookup_completed",
  "message": "Fetched 3 relevant docs from knowledge base",
  "data": {
    "doc_count": 3
  }
}
```
| Field | Type | Constraints |
| --- | --- | --- |
| `event_type` | `string` | Required, 1–64 chars |
| `message` | `string` | Required, 1–4000 chars |
| `data` | `object \| null` | Optional JSON object |

**Response (`201 Created`):** `TaskEventResponse` JSON.

**curl:**
```bash
curl -i -X POST http://127.0.0.1:8000/api/v1/tasks/b6d9f1a4-7b8e-4c11-9d2a-1f4e5c6a7b8c/events \
  -H "Authorization: Bearer $INTERNAL_API_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "event_type": "lookup_completed",
    "message": "Fetched 3 relevant docs",
    "data": {"doc_count": 3}
  }'
```

---

### 5.8 `GET /api/v1/tasks/{task_id}/events`
Retrieve all events for a task in chronological order (`created_at` ascending).

- **Auth:** `Bearer <INTERNAL_API_TOKEN>`
- **Status Codes:** `200 OK`, `401 Unauthorized`, `404 Not Found`

**Response (`200 OK`):** `TaskEventResponse[]` JSON array.

**curl:**
```bash
curl -i http://127.0.0.1:8000/api/v1/tasks/b6d9f1a4-7b8e-4c11-9d2a-1f4e5c6a7b8c/events \
  -H "Authorization: Bearer $INTERNAL_API_TOKEN"
```

---

### 5.9 `POST /api/v1/tasks/{task_id}/fail`
Mark an active task (`received`, `planning`, or `reviewing`) as `failed` and persist structured error details.

- **Auth:** `Bearer <INTERNAL_API_TOKEN>`
- **Status Codes:** `200 OK`, `401 Unauthorized`, `404 Not Found`, `409 Conflict` (e.g., if task is already `planned`), `422 Unprocessable Entity`

**Request Body:**
```json
{
  "error_code": "MODEL_TIMEOUT",
  "message": "Planner model timed out after 30s"
}
```
| Field | Type | Constraints |
| --- | --- | --- |
| `error_code` | `string` | Required, 1–64 chars |
| `message` | `string` | Required, 1–4000 chars |

**Response (`200 OK`):** Updated `TaskResponse` JSON with `status: "failed"` and `error: {"error_code": "...", "message": "..."}`.

**curl:**
```bash
curl -i -X POST http://127.0.0.1:8000/api/v1/tasks/b6d9f1a4-7b8e-4c11-9d2a-1f4e5c6a7b8c/fail \
  -H "Authorization: Bearer $INTERNAL_API_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "error_code": "MODEL_TIMEOUT",
    "message": "Planner model timed out after 30s"
  }'
```

---

## 6. Integration Guide for Agent 2

1. **Startup check:** Poll `GET /health` until `200 OK` before dispatching traffic.
2. **Task creation (Telegram webhook/poller):**
   - Generate a deterministic `idempotency_key` (e.g., `f"tg:{chat_id}:{message_id}"`) and call `POST /api/v1/tasks`.
   - Store the returned `id` (`task_id`) for all subsequent calls. Re-sending the same `idempotency_key` safely returns `200 OK` with the existing task.
3. **Orchestration loop:**
   - Call `POST /api/v1/tasks/{task_id}/transition` with `{"to_status": "planning"}`.
   - Log intermediate steps (model selection, lookup hits) via `POST /api/v1/tasks/{task_id}/events`.
   - Once the Planner Agent finishes, transition to `reviewing` via `POST /api/v1/tasks/{task_id}/transition` with `{"to_status": "reviewing"}`.
   - Once the Reviewer/Lookup step finishes, call `POST /api/v1/tasks/{task_id}/plan` with both `plan` and `review` objects to atomically finalize the task as `planned`.
4. **Failure handling:**
   - On any unrecoverable error in `received`, `planning`, or `reviewing`, call `POST /api/v1/tasks/{task_id}/fail` with a concise `error_code` and `message` (never include API keys or secrets).
5. **User status queries:**
   - Use `GET /api/v1/tasks?external_user_id=<id>&limit=10` or `GET /api/v1/tasks/{task_id}` + `GET /api/v1/tasks/{task_id}/events` to answer user status commands in Telegram.

### Python `httpx` Example

```python
import httpx

BASE_URL = "http://127.0.0.1:8000"
HEADERS = {"Authorization": "Bearer replace_me"}

with httpx.Client(base_url=BASE_URL, headers=HEADERS, timeout=10.0) as client:
    # 1. Public health check
    health = client.get("/health")
    health.raise_for_status()

    # 2. Idempotent task creation (201 on new, 200 on replay)
    resp = client.post(
        "/api/v1/tasks",
        json={
            "source": "telegram",
            "external_user_id": "tg_987654321",
            "input_text": "Plan a 3-step migration from SQLite to PostgreSQL.",
            "idempotency_key": "tg:987654321:10042",
        },
    )
    resp.raise_for_status()
    task_id = resp.json()["id"]

    # 3. Transition received -> planning -> reviewing -> planned
    client.post(f"/api/v1/tasks/{task_id}/transition", json={"to_status": "planning"}).raise_for_status()
    client.post(
        f"/api/v1/tasks/{task_id}/events",
        json={"event_type": "planner_started", "message": "Drafting plan"},
    ).raise_for_status()
    client.post(f"/api/v1/tasks/{task_id}/transition", json={"to_status": "reviewing"}).raise_for_status()
    client.post(
        f"/api/v1/tasks/{task_id}/plan",
        json={
            "plan": {"steps": ["Run migrations", "Backfill", "Cut over"]},
            "review": {"approved": True, "notes": "Verified"},
        },
    ).raise_for_status()
```
