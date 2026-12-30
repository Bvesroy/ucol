"""Phase 3.2A tests for Telegram trusted approval flow, RBAC, and AST hygiene."""

from __future__ import annotations

import ast
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from agent_runtime.api_client.backend_client import BackendClientError
from agent_runtime.governance.permissions import PermissionDeniedError
from agent_runtime.integrations.github_delivery import (
    GitHubDeliveryManager,
    PublishApprovalError,
)
from telegram.handlers import TelegramHandlers


def _make_update(
    *,
    user_id: int | None,
    chat_id: int = 9001,
    message_id: int = 77,
    text: str | None = None,
) -> Any:
    message = SimpleNamespace(
        text=text,
        chat_id=chat_id,
        message_id=message_id,
        reply_text=AsyncMock(),
    )
    user = SimpleNamespace(id=user_id, username="tester") if user_id is not None else None
    chat = SimpleNamespace(id=chat_id)
    return SimpleNamespace(
        effective_user=user,
        effective_message=message,
        effective_chat=chat,
    )


def _make_callback_update(
    *,
    user_id: int | None,
    data: str,
    chat_id: int = 9001,
    message_id: int = 88,
) -> Any:
    msg = SimpleNamespace(chat_id=chat_id, message_id=message_id)
    query = SimpleNamespace(
        id=f"cb-{message_id}",
        data=data,
        message=msg,
        answer=AsyncMock(),
        edit_message_text=AsyncMock(),
    )
    user = SimpleNamespace(id=user_id, username="tester") if user_id is not None else None
    chat = SimpleNamespace(id=chat_id)
    return SimpleNamespace(
        effective_user=user,
        effective_chat=chat,
        callback_query=query,
    )


def _make_context(args: list[str] | None = None) -> Any:
    return SimpleNamespace(args=args or [])


def _extract_callback_data(reply_markup: Any) -> list[str]:
    if reply_markup is None:
        return []
    out: list[str] = []
    for row in getattr(reply_markup, "inline_keyboard", []):
        for btn in row:
            cb = getattr(btn, "callback_data", None)
            if cb:
                out.append(str(cb))
    return out


# ---------------------------------------------------------------------------
# 1. AST check: zero duplicate method definitions in TelegramHandlers
# ---------------------------------------------------------------------------


def test_telegram_handlers_ast_has_no_duplicate_methods() -> None:
    handlers_path = Path(__file__).resolve().parent.parent / "telegram" / "handlers.py"
    tree = ast.parse(handlers_path.read_text(encoding="utf-8"), filename=str(handlers_path))

    cls_node = next(
        (
            node
            for node in tree.body
            if isinstance(node, ast.ClassDef) and node.name == "TelegramHandlers"
        ),
        None,
    )
    assert cls_node is not None, "TelegramHandlers class not found"

    method_names = [
        node.name
        for node in cls_node.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    ]
    duplicates = sorted(
        {name for name in method_names if method_names.count(name) > 1}
    )
    assert duplicates == [], f"Duplicate methods in TelegramHandlers: {duplicates}"
    assert len(method_names) >= 25


# ---------------------------------------------------------------------------
# 2. Unauthorized user denied on /publish, /repos, /workspaces, /queue, callback
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "handler_name",
    ["publish_command", "repos_command", "workspaces_command", "queue_command"],
)
async def test_unauthorized_user_denied_on_phase3_commands(
    handler_name: str,
    make_settings: Any,
) -> None:
    settings = make_settings(
        telegram_allowed_user_ids=[111],
        telegram_user_roles={111: "admin"},
    )
    backend_client = SimpleNamespace(
        get_task=AsyncMock(),
        list_repositories=AsyncMock(),
        list_workspaces=AsyncMock(),
        request_workspace_approval=AsyncMock(),
        confirm_approval=AsyncMock(),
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
    await getattr(handlers, handler_name)(update, _make_context(args=["task-1"]))

    update.effective_message.reply_text.assert_awaited_once()
    assert "Unauthorized" in update.effective_message.reply_text.call_args.args[0]
    backend_client.list_repositories.assert_not_called()
    backend_client.list_workspaces.assert_not_called()
    backend_client.publish_workspace.assert_not_called()
    github_delivery.execute_publish.assert_not_called()


@pytest.mark.asyncio
async def test_unauthorized_user_denied_on_publish_callback_handler(
    make_settings: Any,
) -> None:
    settings = make_settings(
        telegram_allowed_user_ids=[111],
        telegram_user_roles={111: "operator"},
    )
    backend_client = SimpleNamespace(publish_workspace=AsyncMock())
    github_delivery = SimpleNamespace(execute_publish=AsyncMock())
    handlers = TelegramHandlers(
        settings,
        backend_client,  # type: ignore[arg-type]
        SimpleNamespace(run=AsyncMock()),  # type: ignore[arg-type]
        github_delivery=github_delivery,
    )

    cb_update = _make_callback_update(user_id=999999, data="pub_confirm:deadbeef")
    await handlers.publish_callback_handler(cb_update, _make_context())

    cb_update.callback_query.answer.assert_awaited_once()
    assert "Unauthorized" in cb_update.callback_query.answer.call_args.args[0]
    assert cb_update.callback_query.answer.call_args.kwargs.get("show_alert") is True
    github_delivery.execute_publish.assert_not_called()
    backend_client.publish_workspace.assert_not_called()


# ---------------------------------------------------------------------------
# 3. Viewer role (explicit or default) denied publishing
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "roles_config",
    [{111: "viewer"}, {}],
)
async def test_viewer_role_and_default_role_denied_publishing(
    roles_config: dict[int, str],
    make_settings: Any,
) -> None:
    settings = make_settings(
        telegram_allowed_user_ids=[111],
        telegram_user_roles=roles_config,
    )
    backend_client = SimpleNamespace(
        get_task=AsyncMock(),
        list_workspaces=AsyncMock(),
        request_workspace_approval=AsyncMock(),
        confirm_approval=AsyncMock(),
        publish_workspace=AsyncMock(),
    )
    github_delivery = GitHubDeliveryManager()
    handlers = TelegramHandlers(
        settings,
        backend_client,  # type: ignore[arg-type]
        SimpleNamespace(run=AsyncMock()),  # type: ignore[arg-type]
        github_delivery=github_delivery,
    )

    upd = _make_update(user_id=111)
    await handlers.publish_command(upd, _make_context(args=["task-1"]))
    reply = upd.effective_message.reply_text.call_args.args[0]
    assert "Permission denied" in reply
    assert "viewer" in reply
    backend_client.get_task.assert_not_called()
    backend_client.list_workspaces.assert_not_called()
    backend_client.publish_workspace.assert_not_called()

    cb_upd = _make_callback_update(user_id=111, data="pub_confirm:abc123")
    await handlers.publish_callback_handler(cb_upd, _make_context())
    cb_upd.callback_query.answer.assert_awaited_once()
    assert "Permission denied" in cb_upd.callback_query.answer.call_args.args[0]
    assert cb_upd.callback_query.answer.call_args.kwargs.get("show_alert") is True

    with pytest.raises((PermissionDeniedError, PublishApprovalError)):
        github_delivery.prepare_publish(
            task_id="task-1",
            workspace_id="ws-1",
            repo_id="repo-1",
            branch="feat/p32",
            commit_sha="a" * 40,
            actor="111",
            role="viewer",
            confirmation_id="nonce-1",
        )

    with pytest.raises((PermissionDeniedError, PublishApprovalError)):
        await github_delivery.execute_publish(
            backend_client=backend_client,
            task_id="task-1",
            workspace_id="ws-1",
            repo_id="repo-1",
            branch="feat/p32",
            commit_sha="a" * 40,
            actor="111",
            role="viewer",
            confirmation_id="nonce-1",
        )


# ---------------------------------------------------------------------------
# 4. Operator & Admin see exact preview details and NO publish occurs early
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["operator", "admin"])
async def test_operator_and_admin_preview_shows_exact_fields_without_publishing(
    role: str,
    make_settings: Any,
) -> None:
    sha = "a1b2c3d4e5f60718293a4b5c6d7e8f9012345678"
    settings = make_settings(
        telegram_allowed_user_ids=[111],
        telegram_user_roles={111: role},
    )
    backend_client = SimpleNamespace(
        get_task=AsyncMock(return_value={"id": "task-42", "status": "completed"}),
        list_repositories=AsyncMock(
            return_value=[{"repo_id": "repo-api", "name": "org/api"}]
        ),
        list_workspaces=AsyncMock(
            return_value=[
                {
                    "workspace_id": "ws-42",
                    "task_id": "task-42",
                    "repo_id": "repo-api",
                    "working_branch": "feat/trusted-approval",
                    "head_commit": sha,
                    "status": "committed",
                }
            ]
        ),
        request_workspace_approval=AsyncMock(),
        confirm_approval=AsyncMock(),
        publish_workspace=AsyncMock(),
    )
    github_delivery = SimpleNamespace(execute_publish=AsyncMock())
    handlers = TelegramHandlers(
        settings,
        backend_client,  # type: ignore[arg-type]
        SimpleNamespace(run=AsyncMock()),  # type: ignore[arg-type]
        github_delivery=github_delivery,
    )

    upd = _make_update(user_id=111, chat_id=5005)
    await handlers.publish_command(upd, _make_context(args=["task-42"]))

    upd.effective_message.reply_text.assert_awaited_once()
    reply = upd.effective_message.reply_text.call_args.args[0]
    markup = upd.effective_message.reply_text.call_args.kwargs.get("reply_markup")

    assert "repo-api" in reply
    assert "feat/trusted-approval" in reply
    assert sha in reply
    assert "ws-42" in reply
    assert "committed" in reply
    assert "CONFIRMATION ID:" in reply

    callbacks = _extract_callback_data(markup)
    assert any(cb.startswith("pub_confirm:") for cb in callbacks)
    assert any(cb.startswith("pub_cancel:") for cb in callbacks)

    # Critical invariant: NO publish or approval calls before explicit confirmation
    backend_client.request_workspace_approval.assert_not_called()
    backend_client.confirm_approval.assert_not_called()
    backend_client.publish_workspace.assert_not_called()
    github_delivery.execute_publish.assert_not_called()


# ---------------------------------------------------------------------------
# 5. Callback confirmation: binding, replay, expiry, wrong user/chat, backend chain & errors
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("use_delivery_manager", [True, False])
async def test_callback_confirmation_bound_and_executes_server_approval_chain(
    use_delivery_manager: bool,
    make_settings: Any,
) -> None:
    sha = "deadbeef" * 5
    settings = make_settings(
        telegram_allowed_user_ids=[111],
        telegram_user_roles={111: "operator"},
    )
    call_order: list[str] = []

    async def _req_approval(ws_id: str, **kwargs: Any) -> dict[str, Any]:
        call_order.append("request_workspace_approval")
        assert ws_id == "ws-1"
        assert kwargs["task_id"] == "task-1"
        assert kwargs["repo_id"] == "repo-1"
        assert kwargs["branch"] == "feat/p32"
        assert kwargs["commit_sha"] == sha
        return {"approval_id": "appr-99"}

    async def _confirm_approval(approval_id: str, **kwargs: Any) -> dict[str, Any]:
        call_order.append("confirm_approval")
        assert approval_id == "appr-99"
        assert kwargs["approver_id"] == "111"
        assert kwargs["approver_role"] == "operator"
        assert kwargs["approval_source"] == "telegram"
        assert kwargs["decision"] == "approved"
        return {"approval_id": "appr-99", "status": "approved"}

    async def _publish_ws(ws_id: str, **kwargs: Any) -> dict[str, Any]:
        call_order.append("publish_workspace")
        assert ws_id == "ws-1"
        assert kwargs["approval_id"] == "appr-99"
        assert kwargs["expected_commit_sha"] == sha
        return {
            "workspace_id": "ws-1",
            "repo_id": "repo-1",
            "branch": "feat/p32",
            "commit_sha": sha,
            "remote_ref": "refs/heads/feat/p32",
            "pr_url": "https://github.com/org/repo/pull/77",
            "status": "published",
        }

    backend_client = SimpleNamespace(
        get_task=AsyncMock(return_value={"id": "task-1", "status": "completed"}),
        list_repositories=AsyncMock(return_value=[{"repo_id": "repo-1", "name": "org/repo"}]),
        list_workspaces=AsyncMock(
            return_value=[
                {
                    "workspace_id": "ws-1",
                    "task_id": "task-1",
                    "repo_id": "repo-1",
                    "working_branch": "feat/p32",
                    "head_commit": sha,
                    "status": "committed",
                }
            ]
        ),
        request_workspace_approval=AsyncMock(side_effect=_req_approval),
        confirm_approval=AsyncMock(side_effect=_confirm_approval),
        publish_workspace=AsyncMock(side_effect=_publish_ws),
        record_event=AsyncMock(),
    )
    github_delivery = GitHubDeliveryManager() if use_delivery_manager else None
    handlers = TelegramHandlers(
        settings,
        backend_client,  # type: ignore[arg-type]
        SimpleNamespace(run=AsyncMock()),  # type: ignore[arg-type]
        github_delivery=github_delivery,
    )

    upd = _make_update(user_id=111, chat_id=9001)
    await handlers.publish_command(upd, _make_context(args=["task-1"]))
    callbacks = _extract_callback_data(
        upd.effective_message.reply_text.call_args.kwargs.get("reply_markup")
    )
    confirm_cb = next(cb for cb in callbacks if cb.startswith("pub_confirm:"))
    nonce = confirm_cb.split(":", 1)[1]

    pending = handlers._pending_publishes[nonce]
    assert (
        pending.user_id,
        pending.chat_id,
        pending.task_id,
        pending.workspace_id,
        pending.repo_id,
        pending.branch,
        pending.commit_sha,
    ) == (111, 9001, "task-1", "ws-1", "repo-1", "feat/p32", sha)

    cb_upd = _make_callback_update(user_id=111, chat_id=9001, data=confirm_cb)
    await handlers.publish_callback_handler(cb_upd, _make_context())

    assert call_order == [
        "request_workspace_approval",
        "confirm_approval",
        "publish_workspace",
    ]
    edited = cb_upd.callback_query.edit_message_text.call_args.args[0]
    assert "PUBLISH STATUS: published" in edited
    assert "https://github.com/org/repo/pull/77" in edited
    assert "Auto-merge is disabled" in edited


@pytest.mark.asyncio
async def test_callback_replay_rejected(make_settings: Any) -> None:
    sha = "b" * 40
    settings = make_settings(
        telegram_allowed_user_ids=[111],
        telegram_user_roles={111: "operator"},
    )
    backend_client = SimpleNamespace(
        get_task=AsyncMock(return_value={"id": "task-1", "status": "completed"}),
        list_repositories=AsyncMock(return_value=[]),
        list_workspaces=AsyncMock(
            return_value=[
                {
                    "workspace_id": "ws-1",
                    "task_id": "task-1",
                    "repo_id": "repo-1",
                    "working_branch": "feat/replay",
                    "head_commit": sha,
                    "status": "committed",
                }
            ]
        ),
        request_workspace_approval=AsyncMock(return_value={"approval_id": "appr-1"}),
        confirm_approval=AsyncMock(return_value={"approval_id": "appr-1", "status": "approved"}),
        publish_workspace=AsyncMock(
            return_value={
                "workspace_id": "ws-1",
                "repo_id": "repo-1",
                "branch": "feat/replay",
                "commit_sha": sha,
                "status": "published",
            }
        ),
    )
    handlers = TelegramHandlers(
        settings,
        backend_client,  # type: ignore[arg-type]
        SimpleNamespace(run=AsyncMock()),  # type: ignore[arg-type]
        github_delivery=GitHubDeliveryManager(),
    )

    upd = _make_update(user_id=111, chat_id=9001)
    await handlers.publish_command(upd, _make_context(args=["task-1"]))
    confirm_cb = next(
        cb
        for cb in _extract_callback_data(
            upd.effective_message.reply_text.call_args.kwargs.get("reply_markup")
        )
        if cb.startswith("pub_confirm:")
    )

    cb1 = _make_callback_update(user_id=111, chat_id=9001, data=confirm_cb)
    await handlers.publish_callback_handler(cb1, _make_context())
    assert backend_client.publish_workspace.await_count == 1

    # Replay same callback -> rejected
    cb2 = _make_callback_update(user_id=111, chat_id=9001, data=confirm_cb)
    await handlers.publish_callback_handler(cb2, _make_context())
    replay_reply = cb2.callback_query.edit_message_text.call_args.args[0]
    assert "replay rejected" in replay_reply.lower() or "already used" in replay_reply.lower()
    assert backend_client.publish_workspace.await_count == 1


@pytest.mark.asyncio
async def test_callback_expired_rejected(
    make_settings: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import telegram.handlers as handlers_mod

    now = [1000.0]
    monkeypatch.setattr(handlers_mod.time, "monotonic", lambda: now[0])

    settings = make_settings(
        telegram_allowed_user_ids=[111],
        telegram_user_roles={111: "admin"},
        approval_ttl_seconds=60,
    )
    backend_client = SimpleNamespace(
        get_task=AsyncMock(return_value={"id": "task-1", "status": "completed"}),
        list_repositories=AsyncMock(return_value=[]),
        list_workspaces=AsyncMock(
            return_value=[
                {
                    "workspace_id": "ws-1",
                    "task_id": "task-1",
                    "repo_id": "repo-1",
                    "working_branch": "feat/exp",
                    "head_commit": "c" * 40,
                    "status": "committed",
                }
            ]
        ),
        request_workspace_approval=AsyncMock(),
        confirm_approval=AsyncMock(),
        publish_workspace=AsyncMock(),
    )
    handlers = TelegramHandlers(
        settings,
        backend_client,  # type: ignore[arg-type]
        SimpleNamespace(run=AsyncMock()),  # type: ignore[arg-type]
        github_delivery=GitHubDeliveryManager(),
    )

    upd = _make_update(user_id=111, chat_id=9001)
    await handlers.publish_command(upd, _make_context(args=["task-1"]))
    confirm_cb = next(
        cb
        for cb in _extract_callback_data(
            upd.effective_message.reply_text.call_args.kwargs.get("reply_markup")
        )
        if cb.startswith("pub_confirm:")
    )

    # Advance past TTL
    now[0] += 61.0
    cb_exp = _make_callback_update(user_id=111, chat_id=9001, data=confirm_cb)
    await handlers.publish_callback_handler(cb_exp, _make_context())

    exp_reply = cb_exp.callback_query.edit_message_text.call_args.args[0]
    assert "expired" in exp_reply.lower() or "not found" in exp_reply.lower()
    backend_client.request_workspace_approval.assert_not_called()
    backend_client.publish_workspace.assert_not_called()


@pytest.mark.asyncio
async def test_callback_wrong_user_and_wrong_chat_rejected(make_settings: Any) -> None:
    sha = "d" * 40
    settings = make_settings(
        telegram_allowed_user_ids=[111, 222],
        telegram_user_roles={111: "operator", 222: "admin"},
    )
    backend_client = SimpleNamespace(
        get_task=AsyncMock(return_value={"id": "task-1", "status": "completed"}),
        list_repositories=AsyncMock(return_value=[]),
        list_workspaces=AsyncMock(
            return_value=[
                {
                    "workspace_id": "ws-1",
                    "task_id": "task-1",
                    "repo_id": "repo-1",
                    "working_branch": "feat/bound",
                    "head_commit": sha,
                    "status": "committed",
                }
            ]
        ),
        request_workspace_approval=AsyncMock(return_value={"approval_id": "appr-1"}),
        confirm_approval=AsyncMock(return_value={"approval_id": "appr-1", "status": "approved"}),
        publish_workspace=AsyncMock(
            return_value={
                "workspace_id": "ws-1",
                "repo_id": "repo-1",
                "branch": "feat/bound",
                "commit_sha": sha,
                "status": "published",
            }
        ),
    )
    handlers = TelegramHandlers(
        settings,
        backend_client,  # type: ignore[arg-type]
        SimpleNamespace(run=AsyncMock()),  # type: ignore[arg-type]
        github_delivery=GitHubDeliveryManager(),
    )

    upd = _make_update(user_id=111, chat_id=9001)
    await handlers.publish_command(upd, _make_context(args=["task-1"]))
    confirm_cb = next(
        cb
        for cb in _extract_callback_data(
            upd.effective_message.reply_text.call_args.kwargs.get("reply_markup")
        )
        if cb.startswith("pub_confirm:")
    )

    # Wrong user (222) in same chat -> rejected
    cb_wrong_user = _make_callback_update(user_id=222, chat_id=9001, data=confirm_cb)
    await handlers.publish_callback_handler(cb_wrong_user, _make_context())
    assert "different user/chat" in cb_wrong_user.callback_query.edit_message_text.call_args.args[0]
    backend_client.publish_workspace.assert_not_called()

    # Same user (111) in wrong chat (9999) -> rejected
    cb_wrong_chat = _make_callback_update(user_id=111, chat_id=9999, data=confirm_cb)
    await handlers.publish_callback_handler(cb_wrong_chat, _make_context())
    assert "different user/chat" in cb_wrong_chat.callback_query.edit_message_text.call_args.args[0]
    backend_client.publish_workspace.assert_not_called()

    # Original user (111) in original chat (9001) -> succeeds
    cb_owner = _make_callback_update(user_id=111, chat_id=9001, data=confirm_cb)
    await handlers.publish_callback_handler(cb_owner, _make_context())
    backend_client.publish_workspace.assert_awaited_once()
    assert "PUBLISH STATUS: published" in cb_owner.callback_query.edit_message_text.call_args.args[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("status_code", [403, 409])
async def test_callback_backend_rejection_reported_as_failure(
    status_code: int,
    make_settings: Any,
) -> None:
    sha = "e" * 40
    settings = make_settings(
        telegram_allowed_user_ids=[111],
        telegram_user_roles={111: "operator"},
    )
    backend_client = SimpleNamespace(
        get_task=AsyncMock(return_value={"id": "task-1", "status": "completed"}),
        list_repositories=AsyncMock(return_value=[]),
        list_workspaces=AsyncMock(
            return_value=[
                {
                    "workspace_id": "ws-1",
                    "task_id": "task-1",
                    "repo_id": "repo-1",
                    "working_branch": "feat/err",
                    "head_commit": sha,
                    "status": "committed",
                }
            ]
        ),
        request_workspace_approval=AsyncMock(return_value={"approval_id": "appr-1"}),
        confirm_approval=AsyncMock(return_value={"approval_id": "appr-1", "status": "approved"}),
        publish_workspace=AsyncMock(
            side_effect=BackendClientError(
                f"Backend rejected publish with HTTP {status_code}",
                status_code=status_code,
            )
        ),
    )
    handlers = TelegramHandlers(
        settings,
        backend_client,  # type: ignore[arg-type]
        SimpleNamespace(run=AsyncMock()),  # type: ignore[arg-type]
        github_delivery=GitHubDeliveryManager(),
    )

    upd = _make_update(user_id=111, chat_id=9001)
    await handlers.publish_command(upd, _make_context(args=["task-1"]))
    confirm_cb = next(
        cb
        for cb in _extract_callback_data(
            upd.effective_message.reply_text.call_args.kwargs.get("reply_markup")
        )
        if cb.startswith("pub_confirm:")
    )

    cb_upd = _make_callback_update(user_id=111, chat_id=9001, data=confirm_cb)
    await handlers.publish_callback_handler(cb_upd, _make_context())

    reply = cb_upd.callback_query.edit_message_text.call_args.args[0]
    assert "ERROR:" in reply
    assert str(status_code) in reply
    assert "PUBLISH STATUS: published" not in reply


# ---------------------------------------------------------------------------
# 6. Multiple workspaces: never silently picks workspaces[0]
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_multiple_workspaces_requires_explicit_selection_and_never_picks_first(
    make_settings: Any,
) -> None:
    sha1 = "1" * 40
    sha2 = "2" * 40
    settings = make_settings(
        telegram_allowed_user_ids=[111],
        telegram_user_roles={111: "operator"},
    )
    backend_client = SimpleNamespace(
        get_task=AsyncMock(return_value={"id": "task-mr", "status": "completed"}),
        list_repositories=AsyncMock(
            return_value=[
                {"repo_id": "repo-api", "name": "org/api"},
                {"repo_id": "repo-web", "name": "org/web"},
            ]
        ),
        list_workspaces=AsyncMock(
            return_value=[
                {
                    "workspace_id": "ws-1",
                    "task_id": "task-mr",
                    "repo_id": "repo-api",
                    "working_branch": "feat/api",
                    "head_commit": sha1,
                    "status": "committed",
                },
                {
                    "workspace_id": "ws-2",
                    "task_id": "task-mr",
                    "repo_id": "repo-web",
                    "working_branch": "feat/web",
                    "head_commit": sha2,
                    "status": "committed",
                },
            ]
        ),
        request_workspace_approval=AsyncMock(return_value={"approval_id": "appr-ws2"}),
        confirm_approval=AsyncMock(
            return_value={"approval_id": "appr-ws2", "status": "approved"}
        ),
        publish_workspace=AsyncMock(
            return_value={
                "workspace_id": "ws-2",
                "repo_id": "repo-web",
                "branch": "feat/web",
                "commit_sha": sha2,
                "status": "published",
            }
        ),
    )
    handlers = TelegramHandlers(
        settings,
        backend_client,  # type: ignore[arg-type]
        SimpleNamespace(run=AsyncMock()),  # type: ignore[arg-type]
        github_delivery=GitHubDeliveryManager(),
    )

    upd = _make_update(user_id=111, chat_id=9001)
    await handlers.publish_command(upd, _make_context(args=["task-mr"]))

    reply = upd.effective_message.reply_text.call_args.args[0]
    markup = upd.effective_message.reply_text.call_args.kwargs.get("reply_markup")
    callbacks = _extract_callback_data(markup)

    assert "ws-1" in reply
    assert "ws-2" in reply
    assert not any(cb.startswith("pub_confirm:") for cb in callbacks)
    select_ws2 = next(cb for cb in callbacks if cb.endswith(":ws-2"))
    nonce = select_ws2.split(":")[1]

    # Attempting to confirm before selecting a workspace is rejected
    cb_premature = _make_callback_update(
        user_id=111, chat_id=9001, data=f"pub_confirm:{nonce}"
    )
    await handlers.publish_callback_handler(cb_premature, _make_context())
    assert "select a specific workspace" in cb_premature.callback_query.edit_message_text.call_args.args[0].lower()
    backend_client.publish_workspace.assert_not_called()

    # Select ws-2 explicitly
    cb_select = _make_callback_update(user_id=111, chat_id=9001, data=select_ws2)
    await handlers.publish_callback_handler(cb_select, _make_context())
    sel_reply = cb_select.callback_query.edit_message_text.call_args.args[0]
    sel_markup = cb_select.callback_query.edit_message_text.call_args.kwargs.get("reply_markup")
    assert "ws-2" in sel_reply
    assert "repo-web" in sel_reply
    assert "ws-1" not in sel_reply
    backend_client.publish_workspace.assert_not_called()

    confirm_ws2 = next(
        cb for cb in _extract_callback_data(sel_markup) if cb.startswith("pub_confirm:")
    )
    cb_confirm = _make_callback_update(user_id=111, chat_id=9001, data=confirm_ws2)
    await handlers.publish_callback_handler(cb_confirm, _make_context())

    backend_client.publish_workspace.assert_awaited_once()
    assert backend_client.publish_workspace.call_args.args[0] == "ws-2"
    assert backend_client.publish_workspace.call_args.kwargs["expected_commit_sha"] == sha2


# ---------------------------------------------------------------------------
# 7. Task / workspace mismatch and ineligible workspaces rejected
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_task_workspace_mismatch_and_ineligible_rejected(make_settings: Any) -> None:
    settings = make_settings(
        telegram_allowed_user_ids=[111],
        telegram_user_roles={111: "operator"},
    )

    # Case A: get_task returns mismatched task id
    bc_task_mismatch = SimpleNamespace(
        get_task=AsyncMock(return_value={"id": "task-OTHER"}),
        list_workspaces=AsyncMock(),
        publish_workspace=AsyncMock(),
    )
    h1 = TelegramHandlers(
        settings,
        bc_task_mismatch,  # type: ignore[arg-type]
        SimpleNamespace(run=AsyncMock()),  # type: ignore[arg-type]
    )
    upd1 = _make_update(user_id=111)
    await h1.publish_command(upd1, _make_context(args=["task-1"]))
    assert "mismatch" in upd1.effective_message.reply_text.call_args.args[0].lower()
    bc_task_mismatch.list_workspaces.assert_not_called()

    # Case B: list_workspaces returns workspace belonging to another task
    bc_ws_task_mismatch = SimpleNamespace(
        get_task=AsyncMock(return_value={"id": "task-1"}),
        list_workspaces=AsyncMock(
            return_value=[
                {
                    "workspace_id": "ws-other",
                    "task_id": "task-OTHER",
                    "repo_id": "repo-1",
                    "working_branch": "feat/x",
                    "head_commit": "f" * 40,
                    "status": "committed",
                }
            ]
        ),
        publish_workspace=AsyncMock(),
    )
    h2 = TelegramHandlers(
        settings,
        bc_ws_task_mismatch,  # type: ignore[arg-type]
        SimpleNamespace(run=AsyncMock()),  # type: ignore[arg-type]
    )
    upd2 = _make_update(user_id=111)
    await h2.publish_command(upd2, _make_context(args=["task-1"]))
    assert "No workspaces found" in upd2.effective_message.reply_text.call_args.args[0]

    # Case C: requested workspace_id not in task's workspaces
    bc_ws_id_mismatch = SimpleNamespace(
        get_task=AsyncMock(return_value={"id": "task-1"}),
        list_repositories=AsyncMock(return_value=[]),
        list_workspaces=AsyncMock(
            return_value=[
                {
                    "workspace_id": "ws-1",
                    "task_id": "task-1",
                    "repo_id": "repo-1",
                    "working_branch": "feat/x",
                    "head_commit": "f" * 40,
                    "status": "committed",
                }
            ]
        ),
        publish_workspace=AsyncMock(),
    )
    h3 = TelegramHandlers(
        settings,
        bc_ws_id_mismatch,  # type: ignore[arg-type]
        SimpleNamespace(run=AsyncMock()),  # type: ignore[arg-type]
    )
    upd3 = _make_update(user_id=111)
    await h3.publish_command(upd3, _make_context(args=["task-1", "ws-wrong"]))
    assert "ws-wrong not found" in upd3.effective_message.reply_text.call_args.args[0]

    # Case D: protected branch 'main' -> ineligible
    bc_protected = SimpleNamespace(
        get_task=AsyncMock(return_value={"id": "task-1"}),
        list_repositories=AsyncMock(return_value=[]),
        list_workspaces=AsyncMock(
            return_value=[
                {
                    "workspace_id": "ws-1",
                    "task_id": "task-1",
                    "repo_id": "repo-1",
                    "working_branch": "main",
                    "head_commit": "f" * 40,
                    "status": "committed",
                }
            ]
        ),
        publish_workspace=AsyncMock(),
    )
    h4 = TelegramHandlers(
        settings,
        bc_protected,  # type: ignore[arg-type]
        SimpleNamespace(run=AsyncMock()),  # type: ignore[arg-type]
    )
    upd4 = _make_update(user_id=111)
    await h4.publish_command(upd4, _make_context(args=["task-1"]))
    assert "not eligible" in upd4.effective_message.reply_text.call_args.args[0].lower()
    bc_protected.publish_workspace.assert_not_called()
