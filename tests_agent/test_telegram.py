"""Tests for Telegram allowlist, idempotency keys, handlers, and formatters."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from agent_runtime.agents.schemas import ExecutionPlan, LookupReview, PipelineResult
from agent_runtime.governance.permissions import RateLimiter
from agent_runtime.orchestration.store import ExecutionStore
from telegram.access_control import is_user_authorized, make_idempotency_key
from telegram.bot import build_application
from telegram.formatters import (
    format_error_message,
    format_execution_artifacts,
    format_execution_logs,
    format_execution_status,
    format_pipeline_result,
    format_progress_notification,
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
from telegram.handlers import TelegramHandlers


def _make_update(
    *,
    user_id: int | None,
    text: str | None = None,
    chat_id: int = 9001,
    message_id: int = 77,
    username: str = "tester",
) -> Any:
    message = SimpleNamespace(
        text=text,
        chat_id=chat_id,
        message_id=message_id,
        reply_text=AsyncMock(),
    )
    user = SimpleNamespace(id=user_id, username=username) if user_id is not None else None
    chat = SimpleNamespace(id=chat_id)
    return SimpleNamespace(
        effective_user=user,
        effective_message=message,
        effective_chat=chat,
    )


def _make_context(args: list[str] | None = None) -> Any:
    return SimpleNamespace(args=args or [])


def test_is_user_authorized_and_idempotency_key() -> None:
    assert is_user_authorized(111222, [111222, 333444]) is True
    assert is_user_authorized(999999, [111222, 333444]) is False
    assert is_user_authorized(111222, []) is False
    assert is_user_authorized(None, [111222]) is False
    assert is_user_authorized(True, [1, 111222]) is False  # type: ignore[arg-type]

    key1 = make_idempotency_key(9001, 77)
    key2 = make_idempotency_key(9001, 77)
    key3 = make_idempotency_key(9001, 78)
    assert key1 == "tg:9001:77"
    assert key1 == key2
    assert key1 != key3


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "handler_name",
    [
        "start_command",
        "help_command",
        "status_command",
        "recent_command",
        "text_message_handler",
        "voice_message_handler",
    ],
)
async def test_unauthorized_user_rejected_on_all_handlers(
    handler_name: str,
    make_settings: Any,
) -> None:
    settings = make_settings(telegram_allowed_user_ids=[111222])
    backend_client = SimpleNamespace(
        get_task=AsyncMock(),
        list_recent_tasks=AsyncMock(),
    )
    pipeline = SimpleNamespace(run=AsyncMock())
    handlers = TelegramHandlers(settings, backend_client, pipeline)  # type: ignore[arg-type]

    update = _make_update(user_id=999999, text="hello")
    context = _make_context(args=["task-1"])

    await getattr(handlers, handler_name)(update, context)

    update.effective_message.reply_text.assert_awaited_once()
    reply = update.effective_message.reply_text.call_args.args[0]
    assert "Unauthorized" in reply
    backend_client.get_task.assert_not_called()
    backend_client.list_recent_tasks.assert_not_called()
    pipeline.run.assert_not_called()


@pytest.mark.asyncio
async def test_authorized_start_help_status_and_recent_commands(make_settings: Any) -> None:
    settings = make_settings(telegram_allowed_user_ids=[111222])
    backend_client = SimpleNamespace(
        get_task=AsyncMock(
            return_value={
                "id": "task-123",
                "status": "planned",
                "input_text": "Deploy local cache",
                "plan": {"objective": "Configure local Redis"},
            }
        ),
        list_recent_tasks=AsyncMock(
            return_value=[
                {"id": "task-123", "status": "planned", "input_text": "Deploy local cache"},
                {"id": "task-122", "status": "failed", "input_text": "Broken request"},
            ]
        ),
    )
    pipeline = SimpleNamespace(run=AsyncMock())
    handlers = TelegramHandlers(settings, backend_client, pipeline)  # type: ignore[arg-type]

    # /start
    upd_start = _make_update(user_id=111222)
    await handlers.start_command(upd_start, _make_context())
    assert "ready" in upd_start.effective_message.reply_text.call_args.args[0].lower()

    # /help
    upd_help = _make_update(user_id=111222)
    await handlers.help_command(upd_help, _make_context())
    help_text = upd_help.effective_message.reply_text.call_args.args[0]
    assert "/status" in help_text
    assert "/recent" in help_text

    # /status without args
    upd_status_empty = _make_update(user_id=111222)
    await handlers.status_command(upd_status_empty, _make_context(args=[]))
    assert "Usage: /status" in upd_status_empty.effective_message.reply_text.call_args.args[0]

    # /status with task_id
    upd_status = _make_update(user_id=111222)
    await handlers.status_command(upd_status, _make_context(args=["task-123"]))
    backend_client.get_task.assert_awaited_once_with("task-123")
    status_text = upd_status.effective_message.reply_text.call_args.args[0]
    assert "TASK: task-123" in status_text
    assert "STATUS: planned" in status_text

    # /recent
    upd_recent = _make_update(user_id=111222)
    await handlers.recent_command(upd_recent, _make_context())
    backend_client.list_recent_tasks.assert_awaited_once_with(
        external_user_id="111222",
        limit=10,
    )
    recent_text = upd_recent.effective_message.reply_text.call_args.args[0]
    assert "RECENT TASKS:" in recent_text
    assert "task-123" in recent_text


@pytest.mark.asyncio
async def test_authorized_text_message_flow(
    make_settings: Any,
    sample_plan: ExecutionPlan,
    sample_approved_review: LookupReview,
) -> None:
    settings = make_settings(telegram_allowed_user_ids=[111222])
    backend_client = SimpleNamespace()
    pipeline = SimpleNamespace(
        run=AsyncMock(
            return_value=PipelineResult(
                task_id="task-777",
                status="planned",
                plan=sample_plan,
                review=sample_approved_review,
                revision_count=0,
            )
        )
    )
    handlers = TelegramHandlers(settings, backend_client, pipeline)  # type: ignore[arg-type]

    update = _make_update(
        user_id=111222,
        text="Build a local health check endpoint",
        chat_id=5001,
        message_id=88,
        username="alice",
    )
    await handlers.text_message_handler(update, _make_context())

    assert update.effective_message.reply_text.await_count == 2
    ack_msg = update.effective_message.reply_text.call_args_list[0].args[0]
    summary_msg = update.effective_message.reply_text.call_args_list[1].args[0]

    assert "Request received" in ack_msg
    assert "TASK: task-777" in summary_msg
    assert "STATUS: PLAN READY" in summary_msg
    assert "/status task-777" in summary_msg

    pipeline.run.assert_awaited_once_with(
        external_user_id="111222",
        user_request="Build a local health check endpoint",
        idempotency_key="tg:5001:88",
        metadata={
            "source": "telegram",
            "chat_id": 5001,
            "message_id": 88,
            "username": "alice",
        },
    )


@pytest.mark.asyncio
async def test_authorized_voice_message_phase1_response(make_settings: Any) -> None:
    settings = make_settings(telegram_allowed_user_ids=[111222])
    backend_client = SimpleNamespace()
    pipeline = SimpleNamespace(run=AsyncMock())
    handlers = TelegramHandlers(settings, backend_client, pipeline)  # type: ignore[arg-type]

    update = _make_update(user_id=111222)
    await handlers.voice_message_handler(update, _make_context())

    update.effective_message.reply_text.assert_awaited_once()
    reply = update.effective_message.reply_text.call_args.args[0]
    assert "later phase" in reply.lower()
    pipeline.run.assert_not_called()


def test_formatters_output_and_secret_redaction(
    make_settings: Any,
    sample_plan: ExecutionPlan,
    sample_approved_review: LookupReview,
) -> None:
    secret_api = "test-internal-api-token-secret"
    secret_or = "sk-or-very-secret-key"
    settings = make_settings(
        internal_api_token=secret_api,
        openrouter_api_key=secret_or,
    )

    ready_result = PipelineResult(
        task_id="task-900",
        status="planned",
        plan=sample_plan,
        review=sample_approved_review,
        revision_count=1,
    )
    formatted_ready = format_pipeline_result(ready_result, settings)
    assert "TASK: task-900" in formatted_ready
    assert "STATUS: PLAN READY" in formatted_ready
    assert f"OBJECTIVE: {sample_plan.objective}" in formatted_ready
    assert "EXECUTION PLAN:" in formatted_ready
    assert "1. Create health route:" in formatted_ready
    assert "LOOKUP REVIEW: Approved | revisions: 1" in formatted_ready
    assert "RISKS:" in formatted_ready
    assert "NEXT:" in formatted_ready
    assert "/status task-900" in formatted_ready

    failed_result = PipelineResult(
        task_id="task-901",
        status="failed",
        error=f"Auth error with {secret_api} and {secret_or}",
    )
    formatted_failed = format_pipeline_result(failed_result, settings)
    assert "TASK: task-901" in formatted_failed
    assert "STATUS: FAILED" in formatted_failed
    assert secret_api not in formatted_failed
    assert secret_or not in formatted_failed
    assert "[REDACTED]" in formatted_failed

    err_msg = format_error_message("task-901", f"Bearer {secret_api}", settings)
    assert secret_api not in err_msg
    assert "[REDACTED]" in err_msg

    assert format_recent_tasks([], settings) == "No recent tasks found."
    status_str = format_task_status(
        {"id": "task-1", "status": "planning", "input_text": "Do something"},
        settings,
    )
    assert "TASK: task-1" in status_str
    assert "STATUS: planning" in status_str


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "handler_name",
    [
        "execute_command",
        "tasks_command",
        "workers_command",
        "sandboxes_command",
        "logs_command",
        "artifacts_command",
        "cancel_command",
        "approve_command",
        "retry_command",
    ],
)
async def test_unauthorized_user_rejected_on_phase2_handlers(
    handler_name: str,
    make_settings: Any,
) -> None:
    settings = make_settings(telegram_allowed_user_ids=[111222])
    backend_client = SimpleNamespace(
        list_recent_tasks=AsyncMock(),
        list_sandboxes=AsyncMock(),
    )
    pipeline = SimpleNamespace(run=AsyncMock())
    orchestrator = SimpleNamespace(
        start_execution=AsyncMock(),
        get_task_logs=AsyncMock(),
        get_task_artifacts=AsyncMock(),
        cancel_execution=AsyncMock(),
        approve_gate=AsyncMock(),
        retry_task=AsyncMock(),
    )
    worker_registry = SimpleNamespace(list_workers=AsyncMock())
    handlers = TelegramHandlers(
        settings,
        backend_client,  # type: ignore[arg-type]
        pipeline,  # type: ignore[arg-type]
        orchestrator=orchestrator,
        worker_registry=worker_registry,  # type: ignore[arg-type]
    )

    update = _make_update(user_id=999999)
    context = _make_context(args=["task-1", "yes"])

    await getattr(handlers, handler_name)(update, context)

    update.effective_message.reply_text.assert_awaited_once()
    assert "Unauthorized" in update.effective_message.reply_text.call_args.args[0]
    orchestrator.start_execution.assert_not_called()
    orchestrator.cancel_execution.assert_not_called()
    orchestrator.approve_gate.assert_not_called()
    orchestrator.retry_task.assert_not_called()


@pytest.mark.asyncio
async def test_phase2_commands_and_rate_limiting(make_settings: Any) -> None:
    settings = make_settings(
        telegram_allowed_user_ids=[111222],
        internal_api_token="secret-tok-123",
        rate_limit_per_minute=20,
    )
    backend_client = SimpleNamespace(
        get_task=AsyncMock(return_value={"id": "task-1", "status": "planned", "title": "Build"}),
        list_recent_tasks=AsyncMock(return_value=[{"id": "task-1", "status": "running"}]),
        list_sandboxes=AsyncMock(
            return_value=[
                {
                    "profile_id": "sb-1",
                    "provider": "docker",
                    "health_status": "healthy",
                    "os": "linux",
                    "cpu_cores": 2,
                    "ram_mb": 1024,
                    "network_policy": "none",
                }
            ]
        ),
    )
    pipeline = SimpleNamespace(run=AsyncMock())
    orchestrator = SimpleNamespace(
        start_execution=AsyncMock(
            return_value={"task_id": "task-1", "status": "running", "subtasks": []}
        ),
        get_task_execution_status=AsyncMock(
            return_value={
                "task_id": "task-1",
                "status": "awaiting_approval",
                "pending_approvals": [
                    {"gate_id": "gate-1", "subtask_id": "sub-1", "operation_class": "privileged"}
                ],
            }
        ),
        get_task_logs=AsyncMock(return_value={"logs": "token=secret-tok-123 ok"}),
        get_task_artifacts=AsyncMock(
            return_value=[{"path": "out/report.txt", "size_bytes": 42, "sha256": "abcdef123456"}]
        ),
        cancel_execution=AsyncMock(return_value={"task_id": "task-1", "status": "cancelled"}),
        approve_gate=AsyncMock(return_value={"task_id": "task-1", "status": "running"}),
        retry_task=AsyncMock(return_value={"task_id": "task-1", "status": "running"}),
    )
    worker_registry = SimpleNamespace(
        list_workers=lambda: [
            {
                "worker_id": "shell-1",
                "worker_type": "shell",
                "health_status": "healthy",
                "available": True,
            }
        ]
    )
    rate_limiter = RateLimiter(rate_limit_per_minute=20)
    handlers = TelegramHandlers(
        settings,
        backend_client,  # type: ignore[arg-type]
        pipeline,  # type: ignore[arg-type]
        orchestrator=orchestrator,
        worker_registry=worker_registry,  # type: ignore[arg-type]
        rate_limiter=rate_limiter,
    )

    # /execute
    upd_exec = _make_update(user_id=111222)
    await handlers.execute_command(upd_exec, _make_context(args=["task-1"]))
    orchestrator.start_execution.assert_awaited_once_with(task_id="task-1", owner_user_id="111222")
    assert "EXECUTION STATUS: running" in upd_exec.effective_message.reply_text.call_args.args[0]

    # /status includes Phase 2 execution status
    upd_status = _make_update(user_id=111222)
    await handlers.status_command(upd_status, _make_context(args=["task-1"]))
    status_reply = upd_status.effective_message.reply_text.call_args.args[0]
    assert "STATUS: planned" in status_reply
    assert "EXECUTION STATUS: awaiting_approval" in status_reply
    assert "gate-1" in status_reply

    # /tasks, /workers, /sandboxes
    upd_tasks = _make_update(user_id=111222)
    await handlers.tasks_command(upd_tasks, _make_context())
    assert "TASKS:" in upd_tasks.effective_message.reply_text.call_args.args[0]

    upd_workers = _make_update(user_id=111222)
    await handlers.workers_command(upd_workers, _make_context())
    assert "shell-1" in upd_workers.effective_message.reply_text.call_args.args[0]

    upd_sandboxes = _make_update(user_id=111222)
    await handlers.sandboxes_command(upd_sandboxes, _make_context())
    assert "sb-1" in upd_sandboxes.effective_message.reply_text.call_args.args[0]

    # /logs (redacted) & /artifacts
    upd_logs = _make_update(user_id=111222)
    await handlers.logs_command(upd_logs, _make_context(args=["task-1"]))
    logs_reply = upd_logs.effective_message.reply_text.call_args.args[0]
    assert "secret-tok-123" not in logs_reply
    assert "[REDACTED]" in logs_reply

    upd_art = _make_update(user_id=111222)
    await handlers.artifacts_command(upd_art, _make_context(args=["task-1"]))
    assert "out/report.txt" in upd_art.effective_message.reply_text.call_args.args[0]

    # /approve, /cancel, /retry
    upd_approve = _make_update(user_id=111222)
    await handlers.approve_command(upd_approve, _make_context(args=["gate-1", "yes"]))
    orchestrator.approve_gate.assert_awaited_once_with(
        gate_id="gate-1", approved=True, decided_by="111222"
    )

    upd_cancel = _make_update(user_id=111222)
    await handlers.cancel_command(upd_cancel, _make_context(args=["task-1"]))
    orchestrator.cancel_execution.assert_awaited_once_with(task_id="task-1", user_id="111222")

    upd_retry = _make_update(user_id=111222)
    await handlers.retry_command(upd_retry, _make_context(args=["task-1"]))
    orchestrator.retry_task.assert_awaited_once_with(task_id="task-1", user_id="111222")


@pytest.mark.asyncio
async def test_rate_limiter_blocks_excess_commands(make_settings: Any) -> None:
    settings = make_settings(telegram_allowed_user_ids=[111222], rate_limit_per_minute=1)
    backend_client = SimpleNamespace(list_recent_tasks=AsyncMock(return_value=[]))
    pipeline = SimpleNamespace(run=AsyncMock())
    limiter = RateLimiter(rate_limit_per_minute=1)
    handlers = TelegramHandlers(
        settings,
        backend_client,  # type: ignore[arg-type]
        pipeline,  # type: ignore[arg-type]
        rate_limiter=limiter,
    )

    upd1 = _make_update(user_id=111222)
    await handlers.tasks_command(upd1, _make_context())
    assert "No tasks found" in upd1.effective_message.reply_text.call_args.args[0]

    upd2 = _make_update(user_id=111222)
    await handlers.tasks_command(upd2, _make_context())
    assert "Rate limit exceeded" in upd2.effective_message.reply_text.call_args.args[0]


@pytest.mark.asyncio
async def test_approve_poll_and_poll_answer_handler(make_settings: Any, tmp_path: Any) -> None:
    settings = make_settings(telegram_allowed_user_ids=[111222])
    store = ExecutionStore(tmp_path / "exec.db")
    store.init_db()
    orchestrator = SimpleNamespace(
        approve_gate=AsyncMock(return_value={"task_id": "task-1", "status": "running"})
    )
    handlers = TelegramHandlers(
        settings,
        SimpleNamespace(),  # type: ignore[arg-type]
        SimpleNamespace(),  # type: ignore[arg-type]
        orchestrator=orchestrator,
        store=store,
    )

    reply_poll = AsyncMock(
        return_value=SimpleNamespace(poll=SimpleNamespace(id="poll-99"), chat_id=9001)
    )
    upd = _make_update(user_id=111222)
    upd.effective_message.reply_poll = reply_poll
    await handlers.approve_command(upd, _make_context(args=["gate-42"]))
    reply_poll.assert_awaited_once()
    saved = store.get_telegram_poll("poll-99")
    assert saved is not None
    assert saved["poll_type"] == "approval:gate-42"

    poll_answer_update = SimpleNamespace(
        poll_answer=SimpleNamespace(
            poll_id="poll-99",
            user=SimpleNamespace(id=111222),
            option_ids=[0],
        )
    )
    ctx = SimpleNamespace(bot=SimpleNamespace(send_message=AsyncMock()))
    await handlers.poll_answer_handler(poll_answer_update, ctx)
    orchestrator.approve_gate.assert_awaited_once_with(
        gate_id="gate-42", approved=True, decided_by="111222"
    )
    resolved = store.get_telegram_poll("poll-99")
    assert resolved is not None
    assert resolved["selected_option"] == "Approve"
    ctx.bot.send_message.assert_awaited_once()
    store.close()


def test_phase2_formatters_and_build_application(make_settings: Any) -> None:
    settings = make_settings(
        telegram_bot_token="123456:ABC-DEF1234ghIkl-zyx57W2v1u123ew11",
        internal_api_token="super-secret-token",
    )
    for event_type in (
        "task_started",
        "environment_allocated",
        "worker_started",
        "progress_updated",
        "failure_detected",
        "recovery_initiated",
        "verification_started",
        "task_completed",
        "approval_required",
    ):
        msg = format_progress_notification(
            event_type,
            {
                "task_id": "task-1",
                "gate_id": "gate-1",
                "message": "detail with super-secret-token",
            },
            settings,
        )
        assert "EVENT:" in msg
        assert "super-secret-token" not in msg
        assert "[REDACTED]" in msg

    assert "No tasks found" in format_tasks_list([], settings)
    assert "No workers registered" in format_workers_list([], settings)
    assert "No sandboxes available" in format_sandboxes_list([], settings)
    assert "No execution logs" in format_execution_logs("t1", None, settings)
    assert "No artifacts found" in format_execution_artifacts("t1", [], settings)
    assert "TASK: t1" in format_execution_status({"task_id": "t1", "status": "running"}, settings)

    app = build_application(settings, backend_client=SimpleNamespace(), pipeline=SimpleNamespace())  # type: ignore[arg-type]
    registered_commands: set[str] = set()
    for handler_list in app.handlers.values():
        for h in handler_list:
            cmds = getattr(h, "commands", None)
            if cmds:
                registered_commands.update(cmds)
    for expected in (
        "start",
        "help",
        "status",
        "recent",
        "execute",
        "tasks",
        "workers",
        "sandboxes",
        "logs",
        "artifacts",
        "cancel",
        "approve",
        "retry",
        "repos",
        "workspaces",
        "publish",
        "queue",
    ):
        assert expected in registered_commands


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "handler_name",
    [
        "repos_command",
        "workspaces_command",
        "publish_command",
        "queue_command",
    ],
)
async def test_unauthorized_user_rejected_on_phase3_handlers(
    handler_name: str,
    make_settings: Any,
) -> None:
    settings = make_settings(telegram_allowed_user_ids=[111222])
    backend_client = SimpleNamespace(
        list_repositories=AsyncMock(),
        list_workspaces=AsyncMock(),
        publish_workspace=AsyncMock(),
    )
    pipeline = SimpleNamespace(run=AsyncMock())
    task_queue = SimpleNamespace(
        get_queue_stats=lambda: {"queued": 0},
        get_outbox_stats=lambda: {"pending": 0},
    )
    github_delivery = SimpleNamespace(execute_publish=AsyncMock())
    handlers = TelegramHandlers(
        settings,
        backend_client,  # type: ignore[arg-type]
        pipeline,  # type: ignore[arg-type]
        task_queue=task_queue,
        github_delivery=github_delivery,
    )

    update = _make_update(user_id=999999)
    context = _make_context(args=["task-1", "ws-1"])

    await getattr(handlers, handler_name)(update, context)

    update.effective_message.reply_text.assert_awaited_once()
    assert "Unauthorized" in update.effective_message.reply_text.call_args.args[0]
    backend_client.list_repositories.assert_not_called()
    backend_client.list_workspaces.assert_not_called()
    backend_client.publish_workspace.assert_not_called()
    github_delivery.execute_publish.assert_not_called()


@pytest.mark.asyncio
async def test_phase3_commands_and_rate_limiting(make_settings: Any) -> None:
    settings = make_settings(
        telegram_allowed_user_ids=[111222],
        telegram_user_roles={111222: "operator"},
        internal_api_token="secret-p3-tok",
        rate_limit_per_minute=20,
    )
    sha = "abc123456789" + "0" * 28
    backend_client = SimpleNamespace(
        get_task=AsyncMock(return_value={"id": "task-1", "status": "completed"}),
        list_repositories=AsyncMock(
            return_value=[
                {
                    "repo_id": "ucol",
                    "name": "Bvesroy/ucol",
                    "host": "github.com",
                    "default_branch": "main",
                    "active": True,
                    "requires_publish_approval": True,
                }
            ]
        ),
        list_workspaces=AsyncMock(
            return_value=[
                {
                    "workspace_id": "ws-1",
                    "task_id": "task-1",
                    "repo_id": "ucol",
                    "working_branch": "feat/p3",
                    "status": "committed",
                    "head_commit": sha,
                }
            ]
        ),
        request_workspace_approval=AsyncMock(return_value={"approval_id": "appr-1"}),
        confirm_approval=AsyncMock(return_value={"approval_id": "appr-1", "status": "approved"}),
        publish_workspace=AsyncMock(
            return_value={
                "workspace_id": "ws-1",
                "repo_id": "ucol",
                "branch": "feat/p3",
                "commit_sha": sha,
                "remote_ref": "refs/heads/feat/p3",
                "status": "published",
            }
        ),
    )
    pipeline = SimpleNamespace(run=AsyncMock())
    task_queue = SimpleNamespace(
        get_queue_stats=lambda: {
            "queued": 2,
            "in_flight": 1,
            "completed": 5,
            "dead_letter": 0,
        },
        get_outbox_stats=lambda: {"pending": 1, "delivered": 4, "failed": 0},
    )
    github_delivery = SimpleNamespace(
        execute_publish=AsyncMock(
            return_value={
                "workspace_id": "ws-1",
                "repo_id": "ucol",
                "branch": "feat/p3",
                "commit_sha": sha,
                "remote_ref": "refs/heads/feat/p3",
                "status": "published",
            }
        )
    )
    rate_limiter = RateLimiter(rate_limit_per_minute=20)
    handlers = TelegramHandlers(
        settings,
        backend_client,  # type: ignore[arg-type]
        pipeline,  # type: ignore[arg-type]
        rate_limiter=rate_limiter,
        task_queue=task_queue,
        github_delivery=github_delivery,
    )

    # /repos
    upd_repos = _make_update(user_id=111222)
    await handlers.repos_command(upd_repos, _make_context())
    repos_reply = upd_repos.effective_message.reply_text.call_args.args[0]
    assert "REPOSITORIES:" in repos_reply
    assert "ucol" in repos_reply

    # /workspaces [task_id]
    upd_ws = _make_update(user_id=111222)
    await handlers.workspaces_command(upd_ws, _make_context(args=["task-1"]))
    backend_client.list_workspaces.assert_awaited_once_with(task_id="task-1")
    ws_reply = upd_ws.effective_message.reply_text.call_args.args[0]
    assert "WORKSPACES:" in ws_reply
    assert "ws-1" in ws_reply

    # /publish without args
    upd_pub_empty = _make_update(user_id=111222)
    await handlers.publish_command(upd_pub_empty, _make_context(args=[]))
    assert "Usage: /publish" in upd_pub_empty.effective_message.reply_text.call_args.args[0]

    # /publish <task_id> <workspace_id> -> preview first, then callback confirm via github_delivery
    upd_pub = _make_update(user_id=111222, chat_id=9001)
    await handlers.publish_command(upd_pub, _make_context(args=["task-1", "ws-1"]))
    github_delivery.execute_publish.assert_not_called()
    preview_reply = upd_pub.effective_message.reply_text.call_args.args[0]
    assert "CONFIRMATION ID:" in preview_reply
    markup = upd_pub.effective_message.reply_text.call_args.kwargs["reply_markup"]
    confirm_data = next(
        btn.callback_data
        for row in markup.inline_keyboard
        for btn in row
        if btn.callback_data.startswith("pub_confirm:")
    )
    cb_upd = SimpleNamespace(
        effective_user=SimpleNamespace(id=111222, username="tester"),
        effective_chat=SimpleNamespace(id=9001),
        callback_query=SimpleNamespace(
            id="cb-1",
            data=confirm_data,
            message=SimpleNamespace(chat_id=9001, message_id=77),
            answer=AsyncMock(),
            edit_message_text=AsyncMock(),
        ),
    )
    await handlers.publish_callback_handler(cb_upd, _make_context())
    github_delivery.execute_publish.assert_awaited_once()
    pub_reply = cb_upd.callback_query.edit_message_text.call_args.args[0]
    assert "PUBLISH STATUS: published" in pub_reply
    assert "Auto-merge is disabled" in pub_reply

    # /publish <task_id> fallback without github_delivery (preview -> confirm -> server approval chain)
    handlers_fallback = TelegramHandlers(
        settings,
        backend_client,  # type: ignore[arg-type]
        pipeline,  # type: ignore[arg-type]
    )
    upd_pub_fb = _make_update(user_id=111222, chat_id=9001)
    await handlers_fallback.publish_command(upd_pub_fb, _make_context(args=["task-1"]))
    backend_client.publish_workspace.assert_not_called()
    fb_markup = upd_pub_fb.effective_message.reply_text.call_args.kwargs["reply_markup"]
    fb_confirm_data = next(
        btn.callback_data
        for row in fb_markup.inline_keyboard
        for btn in row
        if btn.callback_data.startswith("pub_confirm:")
    )
    cb_fb = SimpleNamespace(
        effective_user=SimpleNamespace(id=111222, username="tester"),
        effective_chat=SimpleNamespace(id=9001),
        callback_query=SimpleNamespace(
            id="cb-2",
            data=fb_confirm_data,
            message=SimpleNamespace(chat_id=9001, message_id=78),
            answer=AsyncMock(),
            edit_message_text=AsyncMock(),
        ),
    )
    await handlers_fallback.publish_callback_handler(cb_fb, _make_context())
    backend_client.request_workspace_approval.assert_awaited_once()
    backend_client.confirm_approval.assert_awaited_once()
    backend_client.publish_workspace.assert_awaited_once()
    pub_fb_reply = cb_fb.callback_query.edit_message_text.call_args.args[0]
    assert "PUBLISH STATUS: published" in pub_fb_reply
    assert "human review" in pub_fb_reply.lower()

    # /queue
    upd_queue = _make_update(user_id=111222)
    await handlers.queue_command(upd_queue, _make_context())
    queue_reply = upd_queue.effective_message.reply_text.call_args.args[0]
    assert "TASK QUEUE:" in queue_reply
    assert "queued: 2" in queue_reply
    assert "OUTBOX:" in queue_reply
    assert "pending: 1" in queue_reply


def test_phase3_formatters_and_redaction(make_settings: Any) -> None:
    secret_tok = "super-secret-p3-token"
    settings = make_settings(
        telegram_bot_token="123456:ABC-DEF1234ghIkl-zyx57W2v1u123ew11",
        internal_api_token=secret_tok,
    )

    assert "No repositories found" in format_repositories_list([], settings)
    assert "No workspaces found" in format_workspaces_list([], settings)

    repos_msg = format_repositories_list(
        [{"repo_id": "r1", "name": f"org/repo-{secret_tok}"}],
        settings,
    )
    assert secret_tok not in repos_msg
    assert "[REDACTED]" in repos_msg

    ws_msg = format_workspaces_list(
        [{"workspace_id": "ws-1", "task_id": "t1", "repo_id": "r1", "working_branch": f"feat/{secret_tok}"}],
        settings,
    )
    assert secret_tok not in ws_msg
    assert "[REDACTED]" in ws_msg

    pub_msg = format_publish_result(
        {
            "workspace_id": "ws-1",
            "repo_id": "r1",
            "branch": "feat/ok",
            "status": "published",
            "message": f"token={secret_tok}",
        },
        settings,
    )
    assert secret_tok not in pub_msg
    assert "[REDACTED]" in pub_msg
    assert "Auto-merge is disabled" in pub_msg
    assert "human review" in pub_msg.lower()

    q_msg = format_queue_status({"queued": 3, "in_flight": 1}, {"pending": 2}, settings)
    assert "queued: 3" in q_msg
    assert "pending: 2" in q_msg

    app = build_application(
        settings,
        backend_client=SimpleNamespace(),  # type: ignore[arg-type]
        pipeline=SimpleNamespace(),  # type: ignore[arg-type]
        task_queue=SimpleNamespace(),
        github_delivery=SimpleNamespace(),
    )
    registered_commands: set[str] = set()
    for handler_list in app.handlers.values():
        for h in handler_list:
            cmds = getattr(h, "commands", None)
            if cmds:
                registered_commands.update(cmds)
    for expected in ("repos", "workspaces", "publish", "queue"):
        assert expected in registered_commands
