# Agent 2 Runtime — Architecture, Setup & Operations Guide

**Agent 2** is the intelligence and user-facing layer of the task-planning system. It receives user requests through Telegram, orchestrates a local-first **Planner Agent** and **Lookup/Review Agent** via a configurable **Model Router** (Ollama / OpenRouter), and persists all task state, plans, reviews, and audit events exclusively through **Agent 1's FastAPI HTTP Backend**.

---

## 1. Architecture Overview

Agent 2 is strictly decoupled from Agent 1's database and internal implementation. Every task creation, state transition, plan persistence, event log, and failure record travels over HTTP to Agent 1's `/api/v1` API authenticated with a shared Bearer token (`INTERNAL_API_TOKEN`).

```mermaid
flowchart LR
    TG["Telegram User"] -->|"Commands / Text / Voice"| GW["telegram/ Gateway\n(bot, handlers, access_control, formatters)"]
    GW -->|"TaskOrchestrationPipeline.run()"| PIPE["agent_runtime/orchestration/pipeline.py"]
    PIPE -->|"Create / Transition / Plan / Fail"| BC["agent_runtime/api_client/backend_client.py\n(httpx.AsyncClient + Bearer Auth)"]
    PIPE -->|"1. Draft / Revise Plan"| PLAN["agent_runtime/agents/planner.py\n(PlannerAgent)"]
    PIPE -->|"2. Review Plan"| LOOK["agent_runtime/agents/lookup.py\n(LookupAgent + NullLookupSearchTool)"]
    PLAN -->|"generate(stage='planner')"| MR["agent_runtime/model_router/router.py\n(ModelRouter)"]
    LOOK -->|"generate(stage='lookup')"| MR
    MR -->|"Local-first"| OLL["OllamaProvider\n(/api/chat)"]
    MR -->|"Opt-in fallback / explicit"| OR["OpenRouterProvider\n(/api/v1/chat/completions)"]
    BC -->|"HTTP /api/v1/tasks*"| BE["Agent 1 FastAPI Backend\n(SQLite / PostgreSQL)"]
```

### Module Layout

| Path | Responsibility |
| --- | --- |
| `agent_runtime/config.py` | `AgentRuntimeSettings`, `.env` loading, `redact_secrets()`, logging configuration |
| `agent_runtime/api_client/backend_client.py` | Async `BackendClient` wrapping all 8 `/api/v1/tasks*` HTTP endpoints with retries |
| `agent_runtime/model_router/` | `LLMProvider` interface, `OllamaProvider`, `OpenRouterProvider`, `ModelRouter` |
| `agent_runtime/agents/schemas.py` | Pydantic v2 schemas (`PlanTask`, `ExecutionPlan`, `LookupReview`, `ModelSelectionMetadata`, `PipelineResult`) |
| `agent_runtime/agents/prompts.py` | System/user prompt builders and JSON correction prompts for Planner & Lookup |
| `agent_runtime/agents/planner.py` | `PlannerAgent` with JSON fence stripping and bounded schema correction |
| `agent_runtime/agents/lookup.py` | `LookupAgent`, `LookupSearchTool` protocol, and Phase 1 `NullLookupSearchTool` |
| `agent_runtime/orchestration/pipeline.py` | `TaskOrchestrationPipeline` managing lifecycle transitions and max-2 revision loops |
| `telegram/` | `bot.py` (`python-telegram-bot` v20+), `handlers.py`, `access_control.py`, `formatters.py` |
| `tests_agent/` | Offline mocked `pytest` + `pytest-asyncio` test suite |

---

## 2. Installation

### Prerequisites

- **Python 3.12+**
- Running **Agent 1 FastAPI Backend** (see `backend/README.md`)
- Local **Ollama** instance (recommended default) and/or an **OpenRouter** API key
- A **Telegram Bot Token** from `@BotFather`

### Option A: `venv` + `pip`

From the repository root:

```bash
python3.12 -m venv .venv
source .venv/bin/activate
pip install -r requirements-agent.txt
```

### Option B: `uv`

```bash
uv venv --python 3.12
source .venv/bin/activate
uv pip install -r requirements-agent.txt
```

`requirements-agent.txt` installs `pydantic` (v2), `httpx`, `python-telegram-bot` (v20+), `python-dotenv`, `pytest`, and `pytest-asyncio`.

---

## 3. Environment Configuration

Copy `.env.agent.example` to `.env` (loaded automatically by `load_settings()` via `python-dotenv` when present):

```bash
cp .env.agent.example .env
```

### Environment Variables Reference

| Variable | Required | Default | Description |
| --- | --- | --- | --- |
| `BACKEND_URL` | Yes | `http://127.0.0.1:8000` | Base URL of Agent 1's FastAPI backend |
| `INTERNAL_API_TOKEN` | Yes | — | Shared Bearer token matching Agent 1's `INTERNAL_API_TOKEN` |
| `TELEGRAM_BOT_TOKEN` | Yes | — | Bot token issued by `@BotFather` |
| `TELEGRAM_ALLOWED_USER_IDS` | Yes | `""` (denies all) | Comma-separated numeric Telegram user IDs permitted to use the bot |
| `LLM_PROVIDER` | No | `ollama` | Active provider mode: `ollama`, `openrouter`, or `auto` |
| `ALLOW_REMOTE_FALLBACK` | No | `false` | When `true`, allows `auto` mode to fall back from Ollama to OpenRouter |
| `OLLAMA_BASE_URL` | No | `http://localhost:11434` | Base URL of the local Ollama server |
| `OLLAMA_MODEL` | Conditional | `""` | Default Ollama model (required when using Ollama without stage overrides) |
| `OPENROUTER_API_KEY` | Conditional | `""` | OpenRouter API key (required for `openrouter` or remote fallback) |
| `OPENROUTER_MODEL` | Conditional | `""` | Default OpenRouter model (e.g., `openai/gpt-4o-mini`) |
| `PLANNER_MODEL` | No | `""` | Optional model override specifically for `PlannerAgent` |
| `LOOKUP_MODEL` | No | `""` | Optional model override specifically for `LookupAgent` |
| `REQUEST_TIMEOUT_SECONDS` | No | `30.0` | HTTP request timeout for backend and LLM provider calls |
| `MAX_RETRIES` | No | `2` | Bounded retry count for transient connection/5xx/retryable provider errors |
| `MAX_REVISION_CYCLES` | No | `2` | Maximum Planner ↔ Lookup revision loops per task |
| `MAX_JSON_CORRECTION_ATTEMPTS` | No | `1` | Bounded JSON repair attempts when model output fails schema validation |

> [!CAUTION]
> Never commit `.env` or share `INTERNAL_API_TOKEN`, `TELEGRAM_BOT_TOKEN`, or `OPENROUTER_API_KEY`. Agent 2 uses `redact_secrets()` to scrub sensitive tokens from logs, error messages, and Telegram replies.

---

## 4. Telegram Bot Setup

### 4.1 Create a Bot with `@BotFather`

1. Open Telegram and start a chat with `@BotFather`.
2. Send `/newbot` and follow the prompts to choose a display name and a username ending in `bot`.
3. Copy the HTTP API token provided by `@BotFather` and set it as `TELEGRAM_BOT_TOKEN` in `.env`.

### 4.2 Configure the User Allowlist (`TELEGRAM_ALLOWED_USER_IDS`)

1. Retrieve your numeric Telegram user ID (for example, by messaging `@userinfobot` or `@RawDataBot`).
2. Add one or more comma-separated integer IDs to `.env`:
   ```env
   TELEGRAM_ALLOWED_USER_IDS=123456789,987654321
   ```
3. **Strict Access Control (`telegram/access_control.py`):**
   - `is_user_authorized(user_id, allowed_user_ids)` rejects `None` user IDs and **denies all users** if `TELEGRAM_ALLOWED_USER_IDS` is empty.
   - Unauthorized users are rejected on **all** commands (`/start`, `/help`, `/status`, `/recent`) and **all** text or voice messages.

### 4.3 Supported Commands & Message Flows

| Input | Behavior |
| --- | --- |
| `/start` | Greets an authorized user and explains how to submit a planning request |
| `/help` | Lists available commands and usage instructions |
| `/status <task_id>` | Queries `GET /api/v1/tasks/{task_id}` and formats the current task status |
| `/recent` | Queries `GET /api/v1/tasks?external_user_id=...&limit=10` and lists recent tasks |
| Text message | Generates deterministic idempotency key `tg:{chat_id}:{message_id}`, sends an acknowledgment, runs `TaskOrchestrationPipeline` asynchronously, and posts the formatted plan/review summary |
| Voice message | Phase 1 extensible hook: replies that voice processing (STT) will be enabled in a later phase |

---

## 5. Ollama Setup (Local-First Default)

Agent 2 defaults to local execution via Ollama (`LLM_PROVIDER=ollama`) so task data stays on your machine.

1. **Install Ollama:** Download from [ollama.com](https://ollama.com) or install on macOS via Homebrew:
   ```bash
   brew install ollama
   ```
2. **Start the Ollama service** (if not already running as a background app):
   ```bash
   ollama serve
   ```
3. **Pull a model** with strong JSON/instruction following (for example, `qwen2.5:7b` or `llama3.1:8b`):
   ```bash
   ollama pull qwen2.5:7b
   ```
4. **Configure `.env`:**
   ```env
   LLM_PROVIDER=ollama
   OLLAMA_BASE_URL=http://localhost:11434
   OLLAMA_MODEL=qwen2.5:7b
   ```

`OllamaProvider` sends non-streaming requests (`stream=False`) to `{OLLAMA_BASE_URL}/api/chat` and passes the target Pydantic JSON schema in the `format` field.

---

## 6. OpenRouter Configuration (Remote / Opt-In Fallback)

OpenRouter can be used either as the primary provider or as an explicit fallback when local Ollama is unavailable.

1. Create an API key at [openrouter.ai](https://openrouter.ai).
2. Configure `.env`:
   ```env
   OPENROUTER_API_KEY=sk-or-v1-...
   OPENROUTER_MODEL=openai/gpt-4o-mini
   ```
3. Choose how OpenRouter is activated:
   - **Primary remote mode:**
     ```env
     LLM_PROVIDER=openrouter
     ```
   - **Local-first with opt-in remote fallback:**
     ```env
     LLM_PROVIDER=auto
     ALLOW_REMOTE_FALLBACK=true
     ```

> [!IMPORTANT]
> `ALLOW_REMOTE_FALLBACK` defaults to `false`. Agent 2 **never** silently sends private task data to OpenRouter when `ALLOW_REMOTE_FALLBACK=false`, even if `OPENROUTER_API_KEY` is set. Remote fallback occurs only when `ALLOW_REMOTE_FALLBACK=true` **and** both `OPENROUTER_API_KEY` and an OpenRouter model are configured.

`OpenRouterProvider` sends requests to `https://openrouter.ai/api/v1/chat/completions` with `Authorization: Bearer <OPENROUTER_API_KEY>` and sets `response_format={"type": "json_object"}` when a JSON schema is provided.

---

## 7. Running & Testing

### 7.1 Run Agent 2

Ensure Agent 1's FastAPI backend is running and healthy (`curl http://127.0.0.1:8000/health` returns `200 OK`), then start the Telegram bot from the repository root:

```bash
python -m telegram.bot
```

### 7.2 Run the Test Suite

Run the offline mocked test suite (requires no Telegram credentials, no running Ollama server, and makes no paid API calls):

```bash
pytest tests_agent
```

For verbose output:

```bash
pytest tests_agent -v
```

---

## 8. Backend Integration (Agent 1 `/api/v1` Contract)

`BackendClient` (`agent_runtime/api_client/backend_client.py`) communicates with Agent 1 over HTTP using `httpx.AsyncClient` with:
- `base_url = BACKEND_URL`
- `Authorization: Bearer <INTERNAL_API_TOKEN>` on all `/api/v1/tasks*` routes
- Configurable `REQUEST_TIMEOUT_SECONDS` and bounded retries (`MAX_RETRIES`) on transient connection/5xx errors
- Error wrapping via `BackendClientError(status_code, message)` without leaking `INTERNAL_API_TOKEN`

### Task Lifecycle Statuses

Agent 1 enforces lowercase task statuses:
`received` → `planning` → `reviewing` → `planned` (or `failed` from any active state).

### Endpoint Mapping (All 8 Protected Endpoints + Health)

| `BackendClient` Method | HTTP Endpoint | Request Payload | Notes |
| --- | --- | --- | --- |
| *(startup probe)* | `GET /health` | — | Public readiness check (`200 OK` / `503`) |
| `create_task` | `POST /api/v1/tasks` | `{source, external_user_id, input_text, idempotency_key}` | Creates task in `received` (`201`) or replays existing (`200`) |
| `get_task` | `GET /api/v1/tasks/{task_id}` | — | Returns `TaskResponse` |
| `list_recent_tasks` | `GET /api/v1/tasks?external_user_id=...&limit=10` | — | Returns `{"tasks": [...], "count": N}` (handles list/items envelopes) |
| `transition_task` | `POST /api/v1/tasks/{task_id}/transition` | `{to_status, message, data}` | Transitions `received -> planning`, `planning -> reviewing`, etc. |
| `save_plan` | `POST /api/v1/tasks/{task_id}/plan` | `{plan, review}` | Atomically stores `plan` + `review` and transitions `reviewing -> planned` |
| `record_event` | `POST /api/v1/tasks/{task_id}/events` | `{event_type, message, data}` | Appends audit/progress event without changing status |
| `get_events` | `GET /api/v1/tasks/{task_id}/events` | — | Returns chronological `TaskEventResponse[]` |
| `fail_task` | `POST /api/v1/tasks/{task_id}/fail` | `{error_code, message}` | Transitions active task (`received`/`planning`/`reviewing`) to `failed` |

> [!NOTE]
> `POST /api/v1/tasks/{task_id}/plan` is the **only** valid way to finalize a task as `planned`. Calling `/transition` directly with `to_status: "planned"` before `plan` and `review` are stored is rejected with `409 Conflict`.

---

## 9. Planner Agent, Lookup Agent & Orchestration Pipeline

### 9.1 Planner Agent (`agent_runtime/agents/planner.py`)

`PlannerAgent.create_plan(user_request, revision_feedback=None, previous_plan=None)` generates a structured `ExecutionPlan`:

- **`ExecutionPlan` schema:**
  - `objective`: `str`
  - `summary`: `str`
  - `assumptions`: `list[str]`
  - `tasks`: `list[PlanTask]` (`min_length=1`), where each `PlanTask` contains `id`, `title`, `description`, `dependencies`, `required_tools`, and `acceptance_criteria`
  - `dependencies`: `list[str]`
  - `required_tools`: `list[str]`
  - `risks`: `list[str]`
  - `acceptance_criteria`: `list[str]`
- **Parsing & Bounded Correction:** Strips Markdown ` ```json ... ``` ` fences if present and validates with `ExecutionPlan.model_validate_json()`. On `JSONDecodeError` or Pydantic `ValidationError`, sends the validation error back to the model up to `MAX_JSON_CORRECTION_ATTEMPTS` (default `1`). Raises `PlannerError` if the output remains invalid.

### 9.2 Lookup / Review Agent (`agent_runtime/agents/lookup.py`)

`LookupAgent.review_plan(user_request, plan)` evaluates the `ExecutionPlan` against the original `user_request` and produces a `LookupReview`:

- **`LookupReview` schema:**
  - `verdict`: `"approved" | "revision_required" | "blocked"`
  - `missing_requirements`: `list[str]`
  - `risks`: `list[str]`
  - `unverified_assumptions`: `list[str]`
  - `suggestions`: `list[str]`
- **Parsing & Bounded Correction:** Validates with `LookupReview.model_validate_json()` using the same bounded correction loop (`MAX_JSON_CORRECTION_ATTEMPTS`), raising `LookupError` on persistent failure.
- **Phase 1 Non-Live-Search Boundary:** `LookupAgent` accepts a `LookupSearchTool` protocol (`async def search(self, query: str) -> list[dict[str, Any]]`). In Phase 1, it is wired to `NullLookupSearchTool`, which returns `[]`. Prompts explicitly instruct `LookupAgent` **not** to fabricate or pretend to have verified live external facts, URLs, or shell outputs; any unverified external dependency must be flagged in `unverified_assumptions`.

### 9.3 Revision Loop & Failure Handling (`TaskOrchestrationPipeline`)

```mermaid
flowchart TD
    START["create_task -> received"] --> PLAN_ST["transition -> planning"]
    PLAN_ST --> RUN_P["PlannerAgent.create_plan()"]
    RUN_P --> REV_ST["transition -> reviewing"]
    REV_ST --> RUN_L["LookupAgent.review_plan()"]
    RUN_L -->|"verdict == 'approved'"| SAVE["save_plan({plan, review}) -> planned"]
    RUN_L -->|"verdict == 'revision_required'\n& revision_count < MAX_REVISION_CYCLES (2)"| INC["revision_count += 1\ntransition -> planning"]
    INC --> RUN_P
    RUN_L -->|"verdict == 'blocked'\nor max revisions reached"| FAIL["fail_task() -> failed"]
```

- **Max 2 Revision Cycles:** `revision_count` is bounded by `MAX_REVISION_CYCLES` (default `2`). Each revision passes the previous `ExecutionPlan` and `LookupReview` feedback back to `PlannerAgent`.
- **Fail-Safe Persistence:** If `review.verdict == "blocked"`, revisions are exhausted, or any exception occurs after task creation, the pipeline calls `backend_client.fail_task(...)` and returns `PipelineResult(task_id=task_id, status="FAILED", ...)` with `task_id` preserved. The pipeline **never** reports `PLANNED` if `save_plan` fails.

---

## 10. Runtime Model Provider & Model Selection Report

Every LLM call goes through `ModelRouter.generate(stage, messages, json_schema)` where `stage` is `"planner"` or `"lookup"`.

### Resolution Rules

1. **Provider Selection (`LLM_PROVIDER`):**
   - `"ollama"`: Routes exclusively to `OllamaProvider`.
   - `"openrouter"`: Routes exclusively to `OpenRouterProvider`.
   - `"auto"`: Attempts `OllamaProvider` first (local-first). Falls back to `OpenRouterProvider` **only** if `ALLOW_REMOTE_FALLBACK=true` and both `OPENROUTER_API_KEY` and an OpenRouter model are configured.
2. **Per-Stage Model Selection (`PLANNER_MODEL`, `LOOKUP_MODEL`):**
   - For `stage="planner"`, `ModelRouter` uses `PLANNER_MODEL` if non-empty; otherwise it falls back to the active provider's default (`OLLAMA_MODEL` or `OPENROUTER_MODEL`).
   - For `stage="lookup"`, `ModelRouter` uses `LOOKUP_MODEL` if non-empty; otherwise it falls back to the active provider's default (`OLLAMA_MODEL` or `OPENROUTER_MODEL`).
3. **`shared_model` Detection & Recording:**
   - `ModelRouter` compares the resolved `(provider, model)` pair for `planner` and `lookup`. If both stages resolve to the **same provider and model**, `shared_model=True` is recorded.
   - Each stage invocation produces a `ModelSelectionMetadata` record:
     ```json
     {
       "stage": "planner",
       "provider": "ollama",
       "model": "qwen2.5:7b",
       "shared_model": true,
       "fallback_used": false
     }
     ```
   - All `ModelSelectionMetadata` entries for a run are returned in `PipelineResult.model_usage` and recorded with the task plan/events.

---

## 11. Delivery Scope: Phase 1 vs. Phase 2+

### Completed (Phase 1)

- **Telegram Gateway (`telegram/`):** `python-telegram-bot` v20+ polling bot with `/start`, `/help`, `/status <task_id>`, `/recent`, text task submission, deterministic idempotency keys (`tg:{chat_id}:{message_id}`), and strict `TELEGRAM_ALLOWED_USER_IDS` allowlist enforcement.
- **HTTP Backend Client (`agent_runtime/api_client/`):** Async `BackendClient` integrating with all 8 `/api/v1/tasks*` endpoints of Agent 1 using Bearer token auth, timeouts, and bounded retries.
- **Local-First Model Router (`agent_runtime/model_router/`):** `OllamaProvider`, opt-in `OpenRouterProvider` gated by `ALLOW_REMOTE_FALLBACK`, per-stage `PLANNER_MODEL`/`LOOKUP_MODEL` overrides, and `ModelSelectionMetadata` tracking (`shared_model`, `fallback_used`).
- **Planner & Lookup Agents (`agent_runtime/agents/`):** Strict Pydantic v2 schemas (`ExecutionPlan`, `LookupReview`), JSON fence stripping, bounded JSON correction loops, and `NullLookupSearchTool` interface.
- **Orchestration Pipeline (`agent_runtime/orchestration/`):** `TaskOrchestrationPipeline` enforcing Agent 1's state machine, max-2 revision cycles, atomic `save_plan`, and fail-safe `fail_task` handling.
- **Voice Message Hook:** Phase 1 handler acknowledging voice messages and informing users that STT is deferred.
- **Offline Test Suite (`tests_agent/`):** Mocked `pytest` + `pytest-asyncio` tests covering router, planner, lookup, pipeline, and Telegram gateway.

### Deferred (Phase 2+)

- **Live External Search (`LookupSearchTool`):** Concrete web search, documentation retrieval, or knowledge-base lookup implementations replacing `NullLookupSearchTool`.
- **Voice Speech-to-Text (STT):** Transcribing Telegram voice notes into text task requests.
- **Tool & Shell Execution:** Executing approved `ExecutionPlan` steps (Phase 1 is strictly planning and review).
- **Telegram Webhook Mode & Interactive Keyboards:** Production webhook deployment and inline button callbacks for plan approval/re-runs.
- **Conversational Follow-ups:** Multi-turn refinement of already-`planned` tasks.
