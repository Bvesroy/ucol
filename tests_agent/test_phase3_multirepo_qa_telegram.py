"""Phase 3 tests for MultiRepoCoordinator, multi-repo QA verification, and Telegram Phase 3 commands."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from agent_runtime.execution.schemas import CommandResult, ExecutionResult, SubtaskNode
from agent_runtime.orchestration.multi_repo import (
    MultiRepoCoordinator,
    RepositoryNotApprovedError,
)
from agent_runtime.qa.verifier import IndependentQAAgent
from telegram.handlers import TelegramHandlers


def _make_update(
    *,
    user_id: int | None,
    chat_id: int = 9001,
    message_id: int = 88,
    username: str = "tester",
) -> Any:
    message = SimpleNamespace(
        text="",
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


# ---------------------------------------------------------------------------
# MultiRepoCoordinator tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_multi_repo_coordinator_validation_and_rejection() -> None:
    coordinator = MultiRepoCoordinator()
    backend_client = SimpleNamespace(
        list_repositories=AsyncMock(
            return_value=[
                {"repo_id": "repo-api", "name": "api", "active": True},
                {"repo_id": "repo-web", "name": "web", "active": True},
                {"repo_id": "repo-archived", "name": "archived", "active": False},
            ]
        )
    )

    validated = await coordinator.validate_repositories(
        ["repo-api", "repo-web"], backend_client
    )
    assert [r["repo_id"] for r in validated] == ["repo-api", "repo-web"]

    # Rejects LLM-invented / unapproved repo and inactive repo
    with pytest.raises(RepositoryNotApprovedError) as exc_info:
        await coordinator.validate_repositories(
            ["repo-api", "llm-invented-repo", "repo-archived"],
            backend_client,
        )
    assert exc_info.value.unapproved_repo_ids == [
        "llm-invented-repo",
        "repo-archived",
    ]


@pytest.mark.asyncio
async def test_multi_repo_coordinator_allocate_diffs_and_cleanup() -> None:
    coordinator = MultiRepoCoordinator()
    backend_client = SimpleNamespace(
        allocate_workspace=AsyncMock(
            side_effect=lambda **kwargs: {
                "workspace_id": f"ws-{kwargs['repo_id']}",
                "task_id": kwargs["task_id"],
                "repo_id": kwargs["repo_id"],
                "branch": kwargs["working_branch"],
                "idempotency_key": kwargs["idempotency_key"],
            }
        ),
        get_workspace_diff=AsyncMock(
            side_effect=lambda ws_id: {
                "workspace_id": ws_id,
                "branch": "feat/p3",
                "head_commit": "1234567abcdef",
                "changed_files": ["src/main.py"],
            }
        ),
        cleanup_workspace=AsyncMock(
            side_effect=[RuntimeError("cleanup transient"), None]
        ),
    )

    # Rejects protected branch as working branch
    with pytest.raises(ValueError, match="Protected branch"):
        await coordinator.allocate_task_workspaces(
            "task-9",
            {"repo-api": "main"},
            backend_client,
        )

    allocations = await coordinator.allocate_task_workspaces(
        "task-9",
        {"repo-api": "feat/p3", "repo-web": "feat/p3"},
        backend_client,
        sandbox_id="sbx-1",
    )
    assert allocations["repo-api"]["idempotency_key"] == "ws-task-9-repo-api"
    assert allocations["repo-web"]["idempotency_key"] == "ws-task-9-repo-web"
    assert backend_client.allocate_workspace.call_args_list[0].kwargs["sandbox_id"] == "sbx-1"

    diffs = await coordinator.collect_workspace_diffs(allocations, backend_client)
    assert set(diffs.keys()) == {"repo-api", "repo-web"}
    assert diffs["repo-api"]["head_commit"] == "1234567abcdef"

    # Best-effort cleanup continues even if first workspace cleanup raises
    await coordinator.cleanup_task_workspaces(allocations, backend_client)
    assert backend_client.cleanup_workspace.await_count == 2


# ---------------------------------------------------------------------------
# IndependentQAAgent.verify_multi_repo_delivery tests
# ---------------------------------------------------------------------------


def _make_subtask() -> SubtaskNode:
    return SubtaskNode(
        subtask_id="sub-mr-1",
        task_id="task-mr-1",
        title="Multi-repo change",
    )


def test_qa_verify_multi_repo_delivery_success_and_failures() -> None:
    qa = IndependentQAAgent()
    subtask = _make_subtask()
    passing_result = ExecutionResult(
        session_id="sess-1",
        task_id="task-mr-1",
        status="succeeded",
        exit_code=0,
        command_results=[
            CommandResult(command="pytest", exit_code=0, stdout_tail="5 passed")
        ],
    )
    expected_branches = {"repo-api": "feat/p3", "repo-web": "feat/p3"}

    # 1. Verified success
    good_diffs = {
        "repo-api": {
            "workspace_id": "ws-api",
            "branch": "feat/p3",
            "head_commit": "a1b2c3d4" * 5,
            "changed_files": ["api/routes.py"],
            "test_commands": ["pytest api/"],
            "exit_codes": [0],
        },
        "repo-web": {
            "workspace_id": "ws-web",
            "branch": "feat/p3",
            "head_commit": "e5f6a7b8" * 5,
            "changed_files": ["web/app.tsx"],
            "test_commands": ["npm test"],
            "exit_codes": [0],
        },
    }
    report_ok = qa.verify_multi_repo_delivery(
        task_id="task-mr-1",
        subtask=subtask,
        result=passing_result,
        workspace_diffs=good_diffs,
        expected_repo_branches=expected_branches,
        expected_changed_files={"repo-api": ["api/routes.py"]},
        logs={"test_output": "5 tests passed"},
    )
    assert report_ok.verdict == "VERIFIED_SUCCESS"
    assert not report_ok.checks_failed

    # 2. Branch mismatch -> VERIFICATION_FAILED
    bad_branch_diffs = {
        **good_diffs,
        "repo-web": {
            "branch": "feat/wrong",
            "head_commit": "e5f6a7b8",
            "changed_files": ["web/app.tsx"],
        },
    }
    report_branch = qa.verify_multi_repo_delivery(
        task_id="task-mr-1",
        subtask=subtask,
        result=passing_result,
        workspace_diffs=bad_branch_diffs,
        expected_repo_branches=expected_branches,
    )
    assert report_branch.verdict == "VERIFICATION_FAILED"
    assert any("branch_mismatch:repo-web" in c for c in report_branch.checks_failed)

    # 3. Empty diff -> VERIFICATION_FAILED
    empty_diff_diffs = {
        **good_diffs,
        "repo-api": {
            "branch": "feat/p3",
            "head_commit": "a1b2c3d4",
            "changed_files": [],
            "diff": "",
        },
    }
    report_empty = qa.verify_multi_repo_delivery(
        task_id="task-mr-1",
        subtask=subtask,
        result=passing_result,
        workspace_diffs=empty_diff_diffs,
        expected_repo_branches=expected_branches,
    )
    assert report_empty.verdict == "VERIFICATION_FAILED"
    assert "empty_diff:repo-api" in report_empty.checks_failed

    # 4. Missing repo diff -> VERIFICATION_FAILED
    report_missing_repo = qa.verify_multi_repo_delivery(
        task_id="task-mr-1",
        subtask=subtask,
        result=passing_result,
        workspace_diffs={"repo-api": good_diffs["repo-api"]},
        expected_repo_branches=expected_branches,
    )
    assert report_missing_repo.verdict == "VERIFICATION_FAILED"
    assert "missing_repo_evidence:repo-web" in report_missing_repo.checks_failed

    # 5. Missing test / exit evidence -> INSUFFICIENT_EVIDENCE (never VERIFIED_SUCCESS)
    no_evidence_result = ExecutionResult(
        session_id="sess-2",
        task_id="task-mr-1",
        status="succeeded",
        exit_code=None,
        command_results=[],
    )
    no_test_diffs = {
        "repo-api": {
            "workspace_id": "ws-api",
            "branch": "feat/p3",
            "head_commit": "a1b2c3d4" * 5,
            "changed_files": ["api/routes.py"],
        },
        "repo-web": {
            "workspace_id": "ws-web",
            "branch": "feat/p3",
            "head_commit": "e5f6a7b8" * 5,
            "changed_files": ["web/app.tsx"],
        },
    }
    report_no_test = qa.verify_multi_repo_delivery(
        task_id="task-mr-1",
        subtask=subtask,
        result=no_evidence_result,
        workspace_diffs=no_test_diffs,
        expected_repo_branches=expected_branches,
        logs={},
    )
    assert report_no_test.verdict == "INSUFFICIENT_EVIDENCE"
    assert any("Missing independent test execution evidence" in m for m in report_no_test.missing_requirements)


# ---------------------------------------------------------------------------
# Phase 3 Telegram commands tests (/repos, /workspaces, /publish, /queue)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "command_name",
    ["repos_command", "workspaces_command", "publish_command", "queue_command"],
)
async def test_phase3_telegram_unauthorized_rejected(
    command_name: str,
    make_settings: Any,
) -> None:
    settings = make_settings(telegram_allowed_user_ids=[111222])
    backend_client = SimpleNamespace(
        list_repositories=AsyncMock(),
        list_workspaces=AsyncMock(),
        publish_workspace=AsyncMock(),
    )
    task_queue = SimpleNamespace(
        get_queue_stats=AsyncMock(),
        get_outbox_stats=AsyncMock(),
    )
    github_delivery = SimpleNamespace(execute_publish=AsyncMock())
    handlers = TelegramHandlers(
        settings,
        backend_client,  # type: ignore[arg-type]
        SimpleNamespace(run=AsyncMock()),  # type: ignore[arg-type]
        task_queue=task_queue,
        github_delivery=github_delivery,
    )

    update = _make_update(user_id=999999)
    await getattr(handlers, command_name)(update, _make_context(args=["task-1"]))

    reply = update.effective_message.reply_text.call_args.args[0]
    assert "Unauthorized" in reply
    backend_client.list_repositories.assert_not_called()
    backend_client.list_workspaces.assert_not_called()
    backend_client.publish_workspace.assert_not_called()
    task_queue.get_queue_stats.assert_not_called()
    github_delivery.execute_publish.assert_not_called()


@pytest.mark.asyncio
async def test_phase3_telegram_authorized_commands_and_secret_redaction(
    make_settings: Any,
) -> None:
    secret_token = "test-internal-api-token-secret"
    bot_secret = "123456:TEST_TELEGRAM_BOT_TOKEN_SECRET"
    settings = make_settings(
        telegram_allowed_user_ids=[111222],
        telegram_user_roles={111222: "operator"},
        internal_api_token=secret_token,
        telegram_bot_token=bot_secret,
    )
    backend_client = SimpleNamespace(
        get_task=AsyncMock(return_value={"id": "task-10", "status": "completed"}),
        list_repositories=AsyncMock(
            return_value=[
                {
                    "repo_id": "repo-1",
                    "name": f"core-{secret_token}",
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
                    "workspace_id": "ws-10",
                    "task_id": "task-10",
                    "repo_id": "repo-1",
                    "working_branch": "feat/p3",
                    "status": "allocated",
                    "head_commit": "abcdef123456",
                }
            ]
        ),
        publish_workspace=AsyncMock(),
    )
    github_delivery = SimpleNamespace(
        execute_publish=AsyncMock(
            return_value={
                "workspace_id": "ws-10",
                "repo_id": "repo-1",
                "branch": "feat/p3",
                "commit_sha": "abcdef123456",
                "remote_ref": "refs/heads/feat/p3",
                "status": "published",
                "message": f"ok {bot_secret}",
            }
        )
    )
    task_queue = SimpleNamespace(
        get_queue_stats=lambda: {
            "queued": 2,
            "in_flight": 1,
            "completed": 4,
            "dead_letter": 0,
        },
        get_outbox_stats=lambda: {
            "pending": 1,
            "in_flight": 0,
            "delivered": 3,
            "failed": 0,
        },
    )

    handlers = TelegramHandlers(
        settings,
        backend_client,  # type: ignore[arg-type]
        SimpleNamespace(run=AsyncMock()),  # type: ignore[arg-type]
        task_queue=task_queue,
        github_delivery=github_delivery,
    )

    # /repos (with secret redaction)
    upd_repos = _make_update(user_id=111222)
    await handlers.repos_command(upd_repos, _make_context())
    repos_reply = upd_repos.effective_message.reply_text.call_args.args[0]
    assert "REPOSITORIES:" in repos_reply
    assert "repo-1" in repos_reply
    assert secret_token not in repos_reply
    assert "[REDACTED]" in repos_reply

    # /workspaces task-10
    upd_ws = _make_update(user_id=111222)
    await handlers.workspaces_command(upd_ws, _make_context(args=["task-10"]))
    backend_client.list_workspaces.assert_awaited_with(task_id="task-10")
    ws_reply = upd_ws.effective_message.reply_text.call_args.args[0]
    assert "WORKSPACES:" in ws_reply
    assert "ws-10" in ws_reply

    # /publish without args -> usage
    upd_pub_usage = _make_update(user_id=111222)
    await handlers.publish_command(upd_pub_usage, _make_context())
    assert "Usage: /publish" in upd_pub_usage.effective_message.reply_text.call_args.args[0]

    # /publish task-10 -> preview first, then callback confirm (redacts bot_secret)
    upd_pub = _make_update(user_id=111222, chat_id=9001)
    await handlers.publish_command(upd_pub, _make_context(args=["task-10"]))
    github_delivery.execute_publish.assert_not_called()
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
            id="cb-10",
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
    assert bot_secret not in pub_reply
    assert "[REDACTED]" in pub_reply

    # /queue
    upd_queue = _make_update(user_id=111222)
    await handlers.queue_command(upd_queue, _make_context())
    queue_reply = upd_queue.effective_message.reply_text.call_args.args[0]
    assert "TASK QUEUE:" in queue_reply
    assert "queued: 2" in queue_reply
    assert "OUTBOX:" in queue_reply
    assert "delivered: 3" in queue_reply

    # /queue when not configured
    handlers_no_q = TelegramHandlers(
        settings,
        backend_client,  # type: ignore[arg-type]
        SimpleNamespace(run=AsyncMock()),  # type: ignore[arg-type]
    )
    upd_no_q = _make_update(user_id=111222)
    await handlers_no_q.queue_command(upd_no_q, _make_context())
    assert "not configured" in upd_no_q.effective_message.reply_text.call_args.args[0]
