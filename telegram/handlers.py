"""Async Telegram command, message, and callback handlers."""

from __future__ import annotations

import inspect
import logging
import time
import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from agent_runtime.api_client.backend_client import BackendClient, BackendClientError
from agent_runtime.config import AgentRuntimeSettings, redact_secrets
from agent_runtime.governance.permissions import PermissionManager, Role
from telegram.access_control import is_user_authorized, make_idempotency_key
from telegram.formatters import (
    format_error_message,
    format_execution_artifacts,
    format_execution_logs,
    format_execution_status,
    format_pipeline_result,
    format_publish_preview,
    format_publish_result,
    format_queue_status,
    format_recent_tasks,
    format_repositories_list,
    format_sandboxes_list,
    format_task_status,
    format_tasks_list,
    format_workers_list,
    format_workspaces_list,
)

if TYPE_CHECKING:
    from agent_runtime.governance.permissions import RateLimiter
    from agent_runtime.orchestration.pipeline import TaskOrchestrationPipeline
    from agent_runtime.orchestration.store import ExecutionStore
    from agent_runtime.workers.registry import WorkerRegistry
    from telegram import Update
    from telegram.ext import ContextTypes

logger = logging.getLogger(__name__)

_UNAUTHORIZED_MESSAGE = "Unauthorized. Your Telegram user ID is not on the allowlist."
_RATE_LIMITED_MESSAGE = "Rate limit exceeded. Please wait before sending another command."
_VOICE_PHASE1_MESSAGE = (
    "Voice message received. Voice transcription and processing will be enabled in a "
    "later phase. Please send a text message for now."
)
_APPROVE_TRUE_VALUES = {"yes", "y", "approve", "approved", "true", "1"}
_APPROVE_FALSE_VALUES = {"no", "n", "reject", "rejected", "deny", "denied", "false", "0"}
_PUBLISH_ROLES: frozenset[str] = frozenset({"admin", "operator"})
_PROTECTED_BRANCHES: frozenset[str] = frozenset({"main", "master"})
_VALID_ROLES: frozenset[str] = frozenset({"admin", "operator", "viewer"})


@dataclass
class _PendingPublishConfirmation:
    """Bound, single-use, expiring publish confirmation record."""

    nonce: str
    user_id: int
    chat_id: int
    task_id: str
    workspace_id: str
    repo_id: str
    repo_name: str
    branch: str
    commit_sha: str
    expires_at: float
    candidates: list[dict[str, Any]]
    requires_selection: bool = False
    consumed: bool = False


def _build_inline_keyboard(rows: list[list[tuple[str, str]]]) -> Any | None:
    """Construct an InlineKeyboardMarkup if python-telegram-bot is available."""
    try:
        from telegram import InlineKeyboardButton, InlineKeyboardMarkup
    except ImportError:
        return None
    buttons = [
        [InlineKeyboardButton(text=label, callback_data=data) for label, data in row]
        for row in rows
    ]
    return InlineKeyboardMarkup(buttons)


class TelegramHandlers:
    """Handlers for Telegram bot commands, text requests, callbacks, and voice hooks."""

    def __init__(
        self,
        settings: AgentRuntimeSettings,
        backend_client: BackendClient,
        pipeline: TaskOrchestrationPipeline,
        *,
        orchestrator: Any | None = None,
        worker_registry: WorkerRegistry | None = None,
        store: ExecutionStore | None = None,
        rate_limiter: RateLimiter | None = None,
        task_queue: Any | None = None,
        github_delivery: Any | None = None,
        permission_manager: PermissionManager | None = None,
    ) -> None:
        self._settings = settings
        self._backend_client = backend_client
        self._pipeline = pipeline
        self._orchestrator = orchestrator
        self._worker_registry = worker_registry
        self._store = store
        self._rate_limiter = rate_limiter
        self._task_queue = task_queue
        self._github_delivery = github_delivery
        self._permission_manager = permission_manager
        self._pending_publishes: dict[str, _PendingPublishConfirmation] = {}

    async def _ensure_authorized(self, update: Update) -> bool:
        user = update.effective_user
        user_id = user.id if user is not None else None
        if is_user_authorized(user_id, self._settings.telegram_allowed_user_ids):
            return True

        logger.warning("Rejected unauthorized Telegram access from user_id=%s", user_id)
        if update.effective_message is not None:
            await update.effective_message.reply_text(_UNAUTHORIZED_MESSAGE)
        return False

    async def _ensure_authorized_and_rate_limited(self, update: Update) -> bool:
        if not await self._ensure_authorized(update):
            return False
        if self._rate_limiter is None:
            return True

        user = update.effective_user
        user_id = user.id if user is not None else None
        if user_id is not None and not self._rate_limiter.allow(
            user_id, limit_override=self._settings.rate_limit_per_minute
        ):
            logger.warning("Rate limited Telegram user_id=%s", user_id)
            if update.effective_message is not None:
                await update.effective_message.reply_text(_RATE_LIMITED_MESSAGE)
            return False
        return True

    def _resolve_user_role(self, user_id: int | None) -> Role:
        """Resolve Telegram user role from config or PermissionManager; default to 'viewer'."""
        if user_id is None:
            return "viewer"

        roles_map = getattr(self._settings, "telegram_user_roles", None) or {}
        configured_role = roles_map.get(user_id)
        if isinstance(configured_role, str) and configured_role.strip().lower() in _VALID_ROLES:
            return configured_role.strip().lower()  # type: ignore[return-value]

        if self._permission_manager is not None:
            policy = self._permission_manager.get_policy(user_id)
            if policy is not None and policy.role in _VALID_ROLES:
                return policy.role

        return "viewer"

    def _extract_single_arg(self, context: ContextTypes.DEFAULT_TYPE) -> str:
        args = getattr(context, "args", None) or []
        return str(args[0]).strip() if args else ""

    async def start_command(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
    ) -> None:
        """Handle `/start`."""
        if not await self._ensure_authorized(update):
            return
        if update.effective_message is None:
            return
        await update.effective_message.reply_text(
            "Personal AI Agent Runtime is ready.\n"
            "Send any text message to create and review an execution plan, "
            "or use /help to see available commands."
        )

    async def help_command(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
    ) -> None:
        """Handle `/help`."""
        if not await self._ensure_authorized(update):
            return
        if update.effective_message is None:
            return
        await update.effective_message.reply_text(
            "Available commands:\n"
            "/start - Verify bot access and readiness\n"
            "/help - Show this help message\n"
            "/status <task_id> - Check status of a task\n"
            "/recent - List recent tasks\n"
            "/execute <task_id> - Start execution for a planned task\n"
            "/tasks - List tasks\n"
            "/workers - List registered execution workers\n"
            "/sandboxes - List available execution sandboxes\n"
            "/logs <task_id> - View redacted execution logs\n"
            "/artifacts <task_id> - List execution artifacts\n"
            "/cancel <task_id> - Cancel active execution\n"
            "/approve <gate_id> [yes|no] - Approve or reject an execution gate\n"
            "/retry <task_id> - Retry a failed task execution\n"
            "/repos - List approved repositories\n"
            "/workspaces [task_id] - List allocated workspaces\n"
            "/publish <task_id> [workspace_id] - Publish workspace branch (approval-gated)\n"
            "/queue - Show durable task queue and outbox status\n"
            "Send any plain text message to plan and enqueue a new task."
        )

    async def status_command(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
    ) -> None:
        """Handle `/status <task_id>`."""
        if not await self._ensure_authorized_and_rate_limited(update):
            return
        if update.effective_message is None:
            return

        task_id = self._extract_single_arg(context)
        if not task_id:
            await update.effective_message.reply_text("Usage: /status <task_id>")
            return

        try:
            task = await self._backend_client.get_task(task_id)
            reply = format_task_status(task, self._settings)
            if self._orchestrator is not None:
                try:
                    exec_status = await self._orchestrator.get_task_execution_status(
                        task_id=task_id
                    )
                    if exec_status:
                        reply = (
                            f"{reply}\n\n"
                            f"{format_execution_status(exec_status, self._settings)}"
                        )
                except Exception as exec_exc:
                    logger.debug(
                        "No execution status for %s: %s",
                        task_id,
                        redact_secrets(str(exec_exc), self._settings),
                    )
        except BackendClientError as exc:
            logger.warning(
                "Backend error fetching task %s: %s",
                task_id,
                redact_secrets(str(exc), self._settings),
            )
            reply = format_error_message(task_id, exc.message, self._settings)
        except Exception as exc:
            logger.exception(
                "Unexpected error fetching task %s: %s",
                task_id,
                redact_secrets(str(exc), self._settings),
            )
            reply = format_error_message(task_id, str(exc), self._settings)

        await update.effective_message.reply_text(reply)

    async def recent_command(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
    ) -> None:
        """Handle `/recent`."""
        if not await self._ensure_authorized(update):
            return
        if update.effective_message is None or update.effective_user is None:
            return

        external_user_id = str(update.effective_user.id)
        try:
            tasks = await self._backend_client.list_recent_tasks(
                external_user_id=external_user_id,
                limit=10,
            )
            reply = format_recent_tasks(tasks, self._settings)
        except BackendClientError as exc:
            logger.warning(
                "Backend error listing recent tasks: %s",
                redact_secrets(str(exc), self._settings),
            )
            reply = format_error_message(None, exc.message, self._settings)
        except Exception as exc:
            logger.exception(
                "Unexpected error listing recent tasks: %s",
                redact_secrets(str(exc), self._settings),
            )
            reply = format_error_message(None, str(exc), self._settings)

        await update.effective_message.reply_text(reply)

    async def text_message_handler(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
    ) -> None:
        """Handle incoming text requests by running the planning + durable enqueue pipeline."""
        if not await self._ensure_authorized(update):
            return

        message = update.effective_message
        user = update.effective_user
        if message is None or user is None:
            return

        user_request = (message.text or "").strip()
        if not user_request:
            await message.reply_text("Please send a non-empty text request.")
            return

        chat_id = (
            update.effective_chat.id
            if update.effective_chat is not None
            else message.chat_id
        )
        idempotency_key = make_idempotency_key(chat_id, message.message_id)

        await message.reply_text("Request received. Creating and reviewing your plan...")

        try:
            result = await self._pipeline.run(
                external_user_id=str(user.id),
                user_request=user_request,
                idempotency_key=idempotency_key,
                metadata={
                    "source": "telegram",
                    "chat_id": chat_id,
                    "message_id": message.message_id,
                    "username": user.username,
                },
            )
            reply = format_pipeline_result(result, self._settings)
        except Exception as exc:
            logger.exception(
                "Pipeline execution failed for idempotency_key=%s: %s",
                idempotency_key,
                redact_secrets(str(exc), self._settings),
            )
            reply = format_error_message(None, str(exc), self._settings)

        await message.reply_text(reply)

    async def voice_message_handler(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
    ) -> None:
        """Extensible voice hook: authenticate and reply with text notice."""
        if not await self._ensure_authorized(update):
            return
        if update.effective_message is None:
            return

        await update.effective_message.reply_text(_VOICE_PHASE1_MESSAGE)

    async def execute_command(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
    ) -> None:
        """Handle `/execute <task_id>`."""
        if not await self._ensure_authorized_and_rate_limited(update):
            return
        if update.effective_message is None or update.effective_user is None:
            return

        task_id = self._extract_single_arg(context)
        if not task_id:
            await update.effective_message.reply_text("Usage: /execute <task_id>")
            return
        if self._orchestrator is None:
            await update.effective_message.reply_text(
                "Execution orchestrator is not configured."
            )
            return

        try:
            result = await self._orchestrator.start_execution(
                task_id=task_id,
                owner_user_id=str(update.effective_user.id),
            )
            reply = format_execution_status(result, self._settings)
        except BackendClientError as exc:
            logger.warning(
                "Backend error executing task %s: %s",
                task_id,
                redact_secrets(str(exc), self._settings),
            )
            reply = format_error_message(task_id, exc.message, self._settings)
        except Exception as exc:
            logger.exception(
                "Unexpected error executing task %s: %s",
                task_id,
                redact_secrets(str(exc), self._settings),
            )
            reply = format_error_message(task_id, str(exc), self._settings)

        await update.effective_message.reply_text(reply)

    async def tasks_command(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
    ) -> None:
        """Handle `/tasks`."""
        if not await self._ensure_authorized_and_rate_limited(update):
            return
        if update.effective_message is None or update.effective_user is None:
            return

        try:
            tasks = await self._backend_client.list_recent_tasks(
                external_user_id=str(update.effective_user.id),
                limit=20,
            )
            reply = format_tasks_list(tasks, self._settings)
        except BackendClientError as exc:
            logger.warning(
                "Backend error listing tasks: %s",
                redact_secrets(str(exc), self._settings),
            )
            reply = format_error_message(None, exc.message, self._settings)
        except Exception as exc:
            logger.exception(
                "Unexpected error listing tasks: %s",
                redact_secrets(str(exc), self._settings),
            )
            reply = format_error_message(None, str(exc), self._settings)

        await update.effective_message.reply_text(reply)

    async def workers_command(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
    ) -> None:
        """Handle `/workers`."""
        if not await self._ensure_authorized_and_rate_limited(update):
            return
        if update.effective_message is None:
            return
        if self._worker_registry is None:
            await update.effective_message.reply_text(
                "Worker registry is not configured."
            )
            return

        try:
            workers = self._worker_registry.list_workers()
            reply = format_workers_list(workers, self._settings)
        except Exception as exc:
            logger.exception(
                "Unexpected error listing workers: %s",
                redact_secrets(str(exc), self._settings),
            )
            reply = format_error_message(None, str(exc), self._settings)

        await update.effective_message.reply_text(reply)

    async def sandboxes_command(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
    ) -> None:
        """Handle `/sandboxes`."""
        if not await self._ensure_authorized_and_rate_limited(update):
            return
        if update.effective_message is None:
            return

        try:
            sandboxes = await self._backend_client.list_sandboxes()
            reply = format_sandboxes_list(sandboxes, self._settings)
        except BackendClientError as exc:
            logger.warning(
                "Backend error listing sandboxes: %s",
                redact_secrets(str(exc), self._settings),
            )
            reply = format_error_message(None, exc.message, self._settings)
        except Exception as exc:
            logger.exception(
                "Unexpected error listing sandboxes: %s",
                redact_secrets(str(exc), self._settings),
            )
            reply = format_error_message(None, str(exc), self._settings)

        await update.effective_message.reply_text(reply)

    async def logs_command(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
    ) -> None:
        """Handle `/logs <task_id>`."""
        if not await self._ensure_authorized_and_rate_limited(update):
            return
        if update.effective_message is None:
            return

        task_id = self._extract_single_arg(context)
        if not task_id:
            await update.effective_message.reply_text("Usage: /logs <task_id>")
            return
        if self._orchestrator is None:
            await update.effective_message.reply_text(
                "Execution orchestrator is not configured."
            )
            return

        try:
            logs = await self._orchestrator.get_task_logs(task_id=task_id)
            reply = format_execution_logs(task_id, logs, self._settings)
        except BackendClientError as exc:
            logger.warning(
                "Backend error fetching logs for %s: %s",
                task_id,
                redact_secrets(str(exc), self._settings),
            )
            reply = format_error_message(task_id, exc.message, self._settings)
        except Exception as exc:
            logger.exception(
                "Unexpected error fetching logs for %s: %s",
                task_id,
                redact_secrets(str(exc), self._settings),
            )
            reply = format_error_message(task_id, str(exc), self._settings)

        await update.effective_message.reply_text(reply)

    async def artifacts_command(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
    ) -> None:
        """Handle `/artifacts <task_id>`."""
        if not await self._ensure_authorized_and_rate_limited(update):
            return
        if update.effective_message is None:
            return

        task_id = self._extract_single_arg(context)
        if not task_id:
            await update.effective_message.reply_text("Usage: /artifacts <task_id>")
            return
        if self._orchestrator is None:
            await update.effective_message.reply_text(
                "Execution orchestrator is not configured."
            )
            return

        try:
            artifacts = await self._orchestrator.get_task_artifacts(task_id=task_id)
            reply = format_execution_artifacts(task_id, artifacts, self._settings)
        except BackendClientError as exc:
            logger.warning(
                "Backend error fetching artifacts for %s: %s",
                task_id,
                redact_secrets(str(exc), self._settings),
            )
            reply = format_error_message(task_id, exc.message, self._settings)
        except Exception as exc:
            logger.exception(
                "Unexpected error fetching artifacts for %s: %s",
                task_id,
                redact_secrets(str(exc), self._settings),
            )
            reply = format_error_message(task_id, str(exc), self._settings)

        await update.effective_message.reply_text(reply)

    async def cancel_command(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
    ) -> None:
        """Handle `/cancel <task_id>`."""
        if not await self._ensure_authorized_and_rate_limited(update):
            return
        if update.effective_message is None or update.effective_user is None:
            return

        task_id = self._extract_single_arg(context)
        if not task_id:
            await update.effective_message.reply_text("Usage: /cancel <task_id>")
            return
        if self._orchestrator is None:
            await update.effective_message.reply_text(
                "Execution orchestrator is not configured."
            )
            return

        try:
            result = await self._orchestrator.cancel_execution(
                task_id=task_id,
                user_id=str(update.effective_user.id),
            )
            reply = format_execution_status(result, self._settings)
        except BackendClientError as exc:
            logger.warning(
                "Backend error cancelling task %s: %s",
                task_id,
                redact_secrets(str(exc), self._settings),
            )
            reply = format_error_message(task_id, exc.message, self._settings)
        except Exception as exc:
            logger.exception(
                "Unexpected error cancelling task %s: %s",
                task_id,
                redact_secrets(str(exc), self._settings),
            )
            reply = format_error_message(task_id, str(exc), self._settings)

        await update.effective_message.reply_text(reply)

    async def approve_command(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
    ) -> None:
        """Handle `/approve <gate_id> [yes|no]` and optional native Telegram poll."""
        if not await self._ensure_authorized_and_rate_limited(update):
            return
        if update.effective_message is None or update.effective_user is None:
            return

        args = getattr(context, "args", None) or []
        if not args:
            await update.effective_message.reply_text(
                "Usage: /approve <gate_id> [yes|no]"
            )
            return

        gate_id = str(args[0]).strip()
        if not gate_id:
            await update.effective_message.reply_text(
                "Usage: /approve <gate_id> [yes|no]"
            )
            return

        if len(args) == 1:
            reply_poll = getattr(update.effective_message, "reply_poll", None)
            if self._store is not None and callable(reply_poll):
                options = ["Approve", "Reject"]
                poll_msg = await reply_poll(
                    question=f"Approve execution gate {gate_id}?",
                    options=options,
                    is_anonymous=False,
                    allows_multiple_answers=False,
                )
                poll_obj = getattr(poll_msg, "poll", None)
                poll_id = getattr(poll_obj, "id", None)
                if poll_id:
                    chat_id = (
                        update.effective_chat.id
                        if update.effective_chat is not None
                        else update.effective_message.chat_id
                    )
                    task_id = gate_id
                    subtask_id: str | None = None
                    for pending in self._store.list_pending_approvals():
                        if pending.get("gate_id") == gate_id:
                            task_id = str(pending.get("task_id") or gate_id)
                            subtask_id = pending.get("subtask_id")
                            break
                    self._store.save_telegram_poll(
                        poll_id=str(poll_id),
                        chat_id=chat_id,
                        task_id=task_id,
                        poll_type=f"approval:{gate_id}",
                        options=options,
                        subtask_id=subtask_id,
                    )
                return

            await update.effective_message.reply_text(
                "Usage: /approve <gate_id> [yes|no]"
            )
            return

        decision = str(args[1]).strip().lower()
        if decision in _APPROVE_TRUE_VALUES:
            approved = True
        elif decision in _APPROVE_FALSE_VALUES:
            approved = False
        else:
            await update.effective_message.reply_text(
                "Usage: /approve <gate_id> [yes|no]"
            )
            return

        if self._orchestrator is None:
            await update.effective_message.reply_text(
                "Execution orchestrator is not configured."
            )
            return

        try:
            result = await self._orchestrator.approve_gate(
                gate_id=gate_id,
                approved=approved,
                decided_by=str(update.effective_user.id),
            )
            reply = format_execution_status(result, self._settings)
        except BackendClientError as exc:
            logger.warning(
                "Backend error resolving gate %s: %s",
                gate_id,
                redact_secrets(str(exc), self._settings),
            )
            reply = format_error_message(gate_id, exc.message, self._settings)
        except Exception as exc:
            logger.exception(
                "Unexpected error resolving gate %s: %s",
                gate_id,
                redact_secrets(str(exc), self._settings),
            )
            reply = format_error_message(gate_id, str(exc), self._settings)

        await update.effective_message.reply_text(reply)

    async def poll_answer_handler(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
    ) -> None:
        """Handle Telegram PollAnswer updates for approval polls."""
        poll_answer = getattr(update, "poll_answer", None)
        if poll_answer is None:
            return

        user = getattr(poll_answer, "user", None)
        user_id = user.id if user is not None else None
        if not is_user_authorized(user_id, self._settings.telegram_allowed_user_ids):
            logger.warning(
                "Rejected unauthorized Telegram poll answer from user_id=%s", user_id
            )
            return
        if self._store is None:
            return

        poll_id = str(getattr(poll_answer, "poll_id", ""))
        option_ids = getattr(poll_answer, "option_ids", None) or []
        if not poll_id or not option_ids:
            return

        poll_record = self._store.get_telegram_poll(poll_id)
        if poll_record is None:
            return

        options = poll_record.get("options") or []
        idx = int(option_ids[0])
        if idx < 0 or idx >= len(options):
            return

        selected_option = str(options[idx])
        self._store.resolve_telegram_poll(poll_id, selected_option)

        poll_type = str(poll_record.get("poll_type") or "")
        if poll_type.startswith("approval:"):
            gate_id = poll_type.split(":", 1)[1]
        else:
            gate_id = str(poll_record.get("subtask_id") or poll_record.get("task_id") or "")

        approved = selected_option.strip().lower() in _APPROVE_TRUE_VALUES
        if self._orchestrator is not None and gate_id:
            try:
                result = await self._orchestrator.approve_gate(
                    gate_id=gate_id,
                    approved=approved,
                    decided_by=str(user_id),
                )
                bot = getattr(context, "bot", None)
                chat_id = poll_record.get("chat_id")
                if bot is not None and chat_id is not None:
                    await bot.send_message(
                        chat_id=chat_id,
                        text=format_execution_status(result, self._settings),
                    )
            except Exception as exc:
                logger.exception(
                    "Failed to resolve gate %s from poll %s: %s",
                    gate_id,
                    poll_id,
                    redact_secrets(str(exc), self._settings),
                )

    async def retry_command(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
    ) -> None:
        """Handle `/retry <task_id>`."""
        if not await self._ensure_authorized_and_rate_limited(update):
            return
        if update.effective_message is None or update.effective_user is None:
            return

        task_id = self._extract_single_arg(context)
        if not task_id:
            await update.effective_message.reply_text("Usage: /retry <task_id>")
            return
        if self._orchestrator is None:
            await update.effective_message.reply_text(
                "Execution orchestrator is not configured."
            )
            return

        try:
            result = await self._orchestrator.retry_task(
                task_id=task_id,
                user_id=str(update.effective_user.id),
            )
            reply = format_execution_status(result, self._settings)
        except BackendClientError as exc:
            logger.warning(
                "Backend error retrying task %s: %s",
                task_id,
                redact_secrets(str(exc), self._settings),
            )
            reply = format_error_message(task_id, exc.message, self._settings)
        except Exception as exc:
            logger.exception(
                "Unexpected error retrying task %s: %s",
                task_id,
                redact_secrets(str(exc), self._settings),
            )
            reply = format_error_message(task_id, str(exc), self._settings)

        await update.effective_message.reply_text(reply)

    async def repos_command(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
    ) -> None:
        """Handle `/repos`."""
        if not await self._ensure_authorized_and_rate_limited(update):
            return
        if update.effective_message is None:
            return

        try:
            repos = await self._backend_client.list_repositories()
            reply = format_repositories_list(repos, self._settings)
        except BackendClientError as exc:
            logger.warning(
                "Backend error listing repositories: %s",
                redact_secrets(str(exc), self._settings),
            )
            reply = format_error_message(None, exc.message, self._settings)
        except Exception as exc:
            logger.exception(
                "Unexpected error listing repositories: %s",
                redact_secrets(str(exc), self._settings),
            )
            reply = format_error_message(None, str(exc), self._settings)

        await update.effective_message.reply_text(reply)

    async def workspaces_command(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
    ) -> None:
        """Handle `/workspaces [task_id]`."""
        if not await self._ensure_authorized_and_rate_limited(update):
            return
        if update.effective_message is None:
            return

        task_id = self._extract_single_arg(context) or None
        try:
            workspaces = await self._backend_client.list_workspaces(task_id=task_id)
            reply = format_workspaces_list(workspaces, self._settings)
        except BackendClientError as exc:
            logger.warning(
                "Backend error listing workspaces: %s",
                redact_secrets(str(exc), self._settings),
            )
            reply = format_error_message(task_id, exc.message, self._settings)
        except Exception as exc:
            logger.exception(
                "Unexpected error listing workspaces: %s",
                redact_secrets(str(exc), self._settings),
            )
            reply = format_error_message(task_id, str(exc), self._settings)

        await update.effective_message.reply_text(reply)

    async def publish_command(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
    ) -> None:
        """Handle `/publish <task_id> [workspace_id]` or `/publish confirm|cancel <id>`."""
        if not await self._ensure_authorized_and_rate_limited(update):
            return
        if update.effective_message is None or update.effective_user is None:
            return

        user_id = update.effective_user.id
        role = self._resolve_user_role(user_id)
        if role not in _PUBLISH_ROLES:
            await update.effective_message.reply_text(
                f"Permission denied: role {role!r} cannot publish workspaces "
                "(requires 'admin' or 'operator')."
            )
            return

        args = getattr(context, "args", None) or []
        if not args:
            await update.effective_message.reply_text(
                "Usage: /publish <task_id> [workspace_id]"
            )
            return

        chat_id = (
            update.effective_chat.id
            if update.effective_chat is not None
            else update.effective_message.chat_id
        )
        first_arg = str(args[0]).strip()

        # Text fallback: /publish confirm <nonce> | /publish cancel <nonce>
        if first_arg.lower() in {"confirm", "cancel"}:
            if len(args) < 2 or not str(args[1]).strip():
                await update.effective_message.reply_text(
                    f"Usage: /publish {first_arg.lower()} <confirmation_id>"
                )
                return
            nonce = str(args[1]).strip()
            action = first_arg.lower()
            reply, _ = await self._process_publish_decision(
                action=action,
                nonce=nonce,
                user_id=user_id,
                chat_id=chat_id,
                role=role,
                confirmation_message_id=str(update.effective_message.message_id),
            )
            await update.effective_message.reply_text(reply)
            return

        task_id = first_arg
        requested_ws_id = (
            str(args[1]).strip() if len(args) > 1 and str(args[1]).strip() else None
        )

        try:
            task = await self._backend_client.get_task(task_id)
            if isinstance(task, dict) and task.get("id") and str(task["id"]) != task_id:
                await update.effective_message.reply_text(
                    format_error_message(
                        task_id,
                        f"Task identity mismatch for {task_id}.",
                        self._settings,
                    )
                )
                return

            raw_workspaces = await self._backend_client.list_workspaces(task_id=task_id)
            workspaces = [
                ws
                for ws in (raw_workspaces or [])
                if isinstance(ws, dict)
                and (not ws.get("task_id") or str(ws.get("task_id")) == task_id)
            ]
            if not workspaces:
                await update.effective_message.reply_text(
                    format_error_message(
                        task_id,
                        f"No workspaces found for task {task_id}.",
                        self._settings,
                    )
                )
                return

            repo_names: dict[str, str] = {}
            try:
                repos = await self._backend_client.list_repositories()
                for r in repos or []:
                    if isinstance(r, dict):
                        rid = str(r.get("repo_id") or r.get("id") or "").strip()
                        if rid:
                            repo_names[rid] = str(r.get("name") or rid)
            except Exception:
                pass

            candidates: list[dict[str, Any]] = []
            for ws in workspaces:
                ws_id = str(ws.get("workspace_id") or ws.get("id") or "").strip()
                repo_id = str(ws.get("repo_id") or "").strip()
                branch = str(ws.get("working_branch") or ws.get("branch") or "").strip()
                commit_sha = str(ws.get("head_commit") or ws.get("commit_sha") or "").strip()
                status = str(ws.get("status") or "unknown").strip()
                eligible, reason = self._check_workspace_eligibility(
                    ws_id=ws_id,
                    repo_id=repo_id,
                    branch=branch,
                    commit_sha=commit_sha,
                    status=status,
                )
                candidates.append(
                    {
                        "workspace_id": ws_id,
                        "repo_id": repo_id,
                        "repo_name": repo_names.get(repo_id, repo_id or "unknown"),
                        "branch": branch,
                        "commit_sha": commit_sha,
                        "status": status,
                        "eligible": eligible,
                        "eligibility_reason": reason,
                    }
                )

            selected: dict[str, Any] | None = None
            if requested_ws_id is not None:
                for c in candidates:
                    if c["workspace_id"] == requested_ws_id:
                        selected = c
                        break
                if selected is None:
                    await update.effective_message.reply_text(
                        format_error_message(
                            task_id,
                            f"Workspace {requested_ws_id} not found for task {task_id}.",
                            self._settings,
                        )
                    )
                    return
                display_candidates = [selected]
            elif len(candidates) == 1:
                selected = candidates[0]
                display_candidates = candidates
            else:
                display_candidates = candidates

            self._prune_expired_publishes()
            ttl_sec = min(3600, max(60, int(getattr(self._settings, "approval_ttl_seconds", 900))))
            nonce = uuid.uuid4().hex[:12]
            expires_at = time.monotonic() + ttl_sec

            if selected is not None:
                if not selected["eligible"]:
                    await update.effective_message.reply_text(
                        format_error_message(
                            task_id,
                            f"Workspace {selected['workspace_id']} is not eligible for publish: "
                            f"{selected['eligibility_reason']}",
                            self._settings,
                        )
                    )
                    return

                self._pending_publishes[nonce] = _PendingPublishConfirmation(
                    nonce=nonce,
                    user_id=user_id,
                    chat_id=chat_id,
                    task_id=task_id,
                    workspace_id=selected["workspace_id"],
                    repo_id=selected["repo_id"],
                    repo_name=selected["repo_name"],
                    branch=selected["branch"],
                    commit_sha=selected["commit_sha"],
                    expires_at=expires_at,
                    candidates=display_candidates,
                    requires_selection=False,
                )
                reply = format_publish_preview(
                    task_id,
                    display_candidates,
                    confirmation_id=nonce,
                    expires_in_sec=ttl_sec,
                    settings=self._settings,
                )
                markup = _build_inline_keyboard(
                    [
                        [
                            ("Confirm Publish", f"pub_confirm:{nonce}"),
                            ("Cancel", f"pub_cancel:{nonce}"),
                        ]
                    ]
                )
            else:
                # Multiple workspaces: never silently select workspaces[0]!
                self._pending_publishes[nonce] = _PendingPublishConfirmation(
                    nonce=nonce,
                    user_id=user_id,
                    chat_id=chat_id,
                    task_id=task_id,
                    workspace_id="",
                    repo_id="",
                    repo_name="",
                    branch="",
                    commit_sha="",
                    expires_at=expires_at,
                    candidates=display_candidates,
                    requires_selection=True,
                )
                reply = format_publish_preview(
                    task_id,
                    display_candidates,
                    settings=self._settings,
                )
                rows: list[list[tuple[str, str]]] = [
                    [
                        (
                            f"Select {c['repo_name']} ({c['workspace_id']})",
                            f"pub_select:{nonce}:{c['workspace_id']}",
                        )
                    ]
                    for c in display_candidates
                    if c["eligible"]
                ]
                rows.append([("Cancel", f"pub_cancel:{nonce}")])
                markup = _build_inline_keyboard(rows)

            if markup is not None:
                await update.effective_message.reply_text(reply, reply_markup=markup)
            else:
                await update.effective_message.reply_text(reply)

        except BackendClientError as exc:
            logger.warning(
                "Backend error preparing publish for task %s: %s",
                task_id,
                redact_secrets(str(exc), self._settings),
            )
            await update.effective_message.reply_text(
                format_error_message(task_id, exc.message, self._settings)
            )
        except Exception as exc:
            logger.exception(
                "Unexpected error preparing publish for task %s: %s",
                task_id,
                redact_secrets(str(exc), self._settings),
            )
            await update.effective_message.reply_text(
                format_error_message(task_id, str(exc), self._settings)
            )

    async def publish_callback_handler(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
    ) -> None:
        """Handle inline callback queries for `/publish` confirmation & workspace selection."""
        query = getattr(update, "callback_query", None)
        if query is None:
            return

        user = update.effective_user
        user_id = user.id if user is not None else None
        if not is_user_authorized(user_id, self._settings.telegram_allowed_user_ids):
            await query.answer(_UNAUTHORIZED_MESSAGE, show_alert=True)
            return

        if self._rate_limiter is not None and user_id is not None:
            if not self._rate_limiter.allow(
                user_id, limit_override=self._settings.rate_limit_per_minute
            ):
                await query.answer(_RATE_LIMITED_MESSAGE, show_alert=True)
                return

        role = self._resolve_user_role(user_id)
        if role not in _PUBLISH_ROLES:
            await query.answer(
                f"Permission denied: role {role!r} cannot publish.", show_alert=True
            )
            return

        data = str(getattr(query, "data", "") or "")
        parts = data.split(":")
        prefix = parts[0] if parts else ""
        nonce = parts[1] if len(parts) > 1 else ""

        msg = getattr(query, "message", None)
        chat_id = (
            update.effective_chat.id
            if update.effective_chat is not None
            else getattr(msg, "chat_id", 0)
        )
        msg_id = str(getattr(msg, "message_id", "") or getattr(query, "id", ""))

        if prefix == "pub_select" and len(parts) >= 3:
            chosen_ws_id = parts[2]
            reply, markup = self._select_publish_workspace(
                nonce=nonce,
                workspace_id=chosen_ws_id,
                user_id=user_id,  # type: ignore[arg-type]
                chat_id=chat_id,
            )
            await query.answer()
            if markup is not None:
                await query.edit_message_text(reply, reply_markup=markup)
            else:
                await query.edit_message_text(reply)
            return

        action = "confirm" if prefix == "pub_confirm" else "cancel"
        reply, alert = await self._process_publish_decision(
            action=action,
            nonce=nonce,
            user_id=user_id,  # type: ignore[arg-type]
            chat_id=chat_id,
            role=role,
            confirmation_message_id=msg_id,
        )
        await query.answer(alert or "")
        await query.edit_message_text(reply)

    def _select_publish_workspace(
        self,
        *,
        nonce: str,
        workspace_id: str,
        user_id: int,
        chat_id: int,
    ) -> tuple[str, Any | None]:
        pending = self._pending_publishes.get(nonce)
        if pending is None or pending.consumed:
            return "Publish confirmation not found or already used.", None
        if pending.user_id != user_id or pending.chat_id != chat_id:
            return "Permission denied: confirmation belongs to another user or chat.", None
        if time.monotonic() > pending.expires_at:
            pending.consumed = True
            return "Publish confirmation expired. Run /publish again.", None

        chosen = next(
            (c for c in pending.candidates if c.get("workspace_id") == workspace_id),
            None,
        )
        if chosen is None or not chosen.get("eligible"):
            return f"Workspace {workspace_id} is not eligible for publish.", None

        pending.consumed = True
        new_nonce = uuid.uuid4().hex[:12]
        remaining_ttl = max(60, int(pending.expires_at - time.monotonic()))
        self._pending_publishes[new_nonce] = _PendingPublishConfirmation(
            nonce=new_nonce,
            user_id=user_id,
            chat_id=chat_id,
            task_id=pending.task_id,
            workspace_id=chosen["workspace_id"],
            repo_id=chosen["repo_id"],
            repo_name=chosen["repo_name"],
            branch=chosen["branch"],
            commit_sha=chosen["commit_sha"],
            expires_at=pending.expires_at,
            candidates=[chosen],
            requires_selection=False,
        )
        reply = format_publish_preview(
            pending.task_id,
            [chosen],
            confirmation_id=new_nonce,
            expires_in_sec=remaining_ttl,
            settings=self._settings,
        )
        markup = _build_inline_keyboard(
            [
                [
                    ("Confirm Publish", f"pub_confirm:{new_nonce}"),
                    ("Cancel", f"pub_cancel:{new_nonce}"),
                ]
            ]
        )
        return reply, markup

    async def _process_publish_decision(
        self,
        *,
        action: str,
        nonce: str,
        user_id: int,
        chat_id: int,
        role: Role,
        confirmation_message_id: str,
    ) -> tuple[str, str | None]:
        self._prune_expired_publishes()
        pending = self._pending_publishes.get(nonce)
        if pending is None or pending.consumed:
            return (
                "Publish confirmation not found or already used (replay rejected).",
                "Confirmation invalid or already used.",
            )
        if pending.user_id != user_id or pending.chat_id != chat_id:
            return (
                "Permission denied: confirmation is bound to a different user/chat.",
                "Not your confirmation.",
            )
        if time.monotonic() > pending.expires_at:
            pending.consumed = True
            return (
                "Publish confirmation expired. Run /publish again.",
                "Confirmation expired.",
            )

        if action == "cancel":
            pending.consumed = True
            return f"Publish cancelled for task {pending.task_id}.", "Cancelled."

        if pending.requires_selection or not pending.workspace_id:
            return (
                "Please select a specific workspace first before confirming publish.",
                "Select a workspace first.",
            )

        # Mark consumed immediately before network calls to prevent replay races.
        pending.consumed = True
        actor = str(user_id)
        idempotency_key = f"pub-{pending.task_id}-{pending.workspace_id}-{pending.nonce}"

        try:
            if self._github_delivery is not None:
                result = self._github_delivery.execute_publish(
                    backend_client=self._backend_client,
                    task_id=pending.task_id,
                    workspace_id=pending.workspace_id,
                    repo_id=pending.repo_id,
                    branch=pending.branch,
                    commit_sha=pending.commit_sha,
                    actor=actor,
                    role=role,
                    confirmation_id=pending.nonce,
                    approval_source="telegram",
                    confirmation_message_id=confirmation_message_id,
                    idempotency_key=idempotency_key,
                )
                if inspect.isawaitable(result):
                    result = await result
            else:
                approval = await self._backend_client.request_workspace_approval(
                    pending.workspace_id,
                    task_id=pending.task_id,
                    repo_id=pending.repo_id,
                    branch=pending.branch,
                    commit_sha=pending.commit_sha,
                    requested_by=actor,
                )
                approval_id = str(
                    approval.get("approval_id") or approval.get("id") or ""
                )
                await self._backend_client.confirm_approval(
                    approval_id,
                    approver_id=actor,
                    approver_role=role,
                    approval_source="telegram",
                    confirmation_message_id=confirmation_message_id,
                    decision="approved",
                )
                result = await self._backend_client.publish_workspace(
                    pending.workspace_id,
                    approval_id=approval_id,
                    actor=actor,
                    idempotency_key=idempotency_key,
                    expected_commit_sha=pending.commit_sha,
                )

            if isinstance(result, dict) and "task_id" not in result:
                result = {**result, "task_id": pending.task_id}
            return format_publish_result(result, self._settings), "Published."
        except BackendClientError as exc:
            logger.warning(
                "Backend error publishing workspace %s for task %s: %s",
                pending.workspace_id,
                pending.task_id,
                redact_secrets(str(exc), self._settings),
            )
            return format_error_message(pending.task_id, exc.message, self._settings), None
        except Exception as exc:
            logger.exception(
                "Unexpected error publishing workspace %s for task %s: %s",
                pending.workspace_id,
                pending.task_id,
                redact_secrets(str(exc), self._settings),
            )
            return format_error_message(pending.task_id, str(exc), self._settings), None

    @staticmethod
    def _check_workspace_eligibility(
        *,
        ws_id: str,
        repo_id: str,
        branch: str,
        commit_sha: str,
        status: str,
    ) -> tuple[bool, str]:
        if not ws_id:
            return False, "missing workspace_id"
        if not repo_id:
            return False, "missing repo_id"
        if not branch:
            return False, "missing branch"
        if branch in _PROTECTED_BRANCHES:
            return False, f"protected branch {branch!r}"
        if not commit_sha:
            return False, "missing head commit SHA"
        if status.lower() in {"failed", "cleaned", "deleted", "error"}:
            return False, f"invalid status {status!r}"
        return True, "eligible"

    def _prune_expired_publishes(self) -> None:
        now = time.monotonic()
        expired = [
            key
            for key, item in self._pending_publishes.items()
            if item.consumed or now > item.expires_at
        ]
        for key in expired:
            self._pending_publishes.pop(key, None)

    async def queue_command(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
    ) -> None:
        """Handle `/queue`."""
        if not await self._ensure_authorized_and_rate_limited(update):
            return
        if update.effective_message is None:
            return
        if self._task_queue is None:
            await update.effective_message.reply_text(
                "Task queue is not configured."
            )
            return

        try:
            queue_stats = self._task_queue.get_queue_stats()
            if inspect.isawaitable(queue_stats):
                queue_stats = await queue_stats
            outbox_stats = self._task_queue.get_outbox_stats()
            if inspect.isawaitable(outbox_stats):
                outbox_stats = await outbox_stats
            reply = format_queue_status(queue_stats, outbox_stats, self._settings)
        except Exception as exc:
            logger.exception(
                "Unexpected error reading queue status: %s",
                redact_secrets(str(exc), self._settings),
            )
            reply = format_error_message(None, str(exc), self._settings)

        await update.effective_message.reply_text(reply)
