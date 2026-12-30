"""Phase 3 tests for DurableTaskQueue, Plane, n8n, and GitHubDeliveryManager."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest

from agent_runtime.execution.schemas import (
    ApprovalFlags,
    ExecutionMetricsReport,
    ExecutionResult,
)
from agent_runtime.integrations.github_delivery import (
    GitHubDeliveryError,
    GitHubDeliveryManager,
    PublishApprovalError,
)
from agent_runtime.integrations.n8n import (
    N8nClient,
    N8nClientError,
    N8nIntegrationHook,
)
from agent_runtime.integrations.plane import (
    PlaneClient,
    PlaneClientError,
    PlaneIntegrationHook,
)
from agent_runtime.monitoring.watchdog import WatchdogAlert
from agent_runtime.orchestration.queue import DurableTaskQueue


# ---------------------------------------------------------------------------
# DurableTaskQueue tests
# ---------------------------------------------------------------------------


def test_durable_queue_priority_ordering_and_idempotency(tmp_path: Any) -> None:
    db_path = tmp_path / "queue.db"
    with DurableTaskQueue(db_path) as queue:
        q_low = queue.enqueue("task-low", priority=200, payload={"step": "low"})
        q_high1 = queue.enqueue("task-high-1", priority=10, payload={"step": "high1"})
        q_mid = queue.enqueue("task-mid", priority=50, payload={"step": "mid"})
        q_high2 = queue.enqueue("task-high-2", priority=10, payload={"step": "high2"})

        # Idempotent enqueue with same key returns original queue_id without duplicating
        q_dup = queue.enqueue(
            "task-mid",
            priority=50,
            idempotency_key="idem-unique-1",
            payload={"step": "first"},
        )
        q_dup_again = queue.enqueue(
            "task-mid",
            priority=1,
            idempotency_key="idem-unique-1",
            payload={"step": "second"},
        )
        assert q_dup == q_dup_again

        stats_before = queue.get_queue_stats()
        assert stats_before == {
            "queued": 5,
            "in_flight": 0,
            "completed": 0,
            "dead_letter": 0,
        }

        assert queue.dequeue_ready(limit=0) == []

        claimed = queue.dequeue_ready(limit=10)
        assert [item["queue_id"] for item in claimed] == [
            q_high1,
            q_high2,
            q_mid,
            q_dup,
            q_low,
        ]
        assert all(item["status"] == "in_flight" for item in claimed)
        assert claimed[0]["payload"] == {"step": "high1"}

        # Already in_flight, so nothing left ready
        assert queue.dequeue_ready(limit=5) == []

        stats_after = queue.get_queue_stats()
        assert stats_after["in_flight"] == 5
        assert stats_after["queued"] == 0


def test_durable_queue_ack_nack_backoff_dead_letter_and_recovery(tmp_path: Any) -> None:
    db_path = tmp_path / "queue_recovery.db"
    queue = DurableTaskQueue(db_path)
    queue.init_db()
    try:
        q_ack = queue.enqueue("task-ack", priority=10)
        q_dlq = queue.enqueue("task-dlq", priority=20)
        q_rec = queue.enqueue("task-rec", priority=30)

        claimed = queue.dequeue_ready(limit=3)
        assert len(claimed) == 3

        # Ack one item -> completed
        queue.ack(q_ack)
        with pytest.raises(KeyError):
            queue.ack("q-does-not-exist")

        # Nack q_dlq with positive backoff -> queued with future available_at
        nack1 = queue.nack_with_backoff(
            q_dlq, error="transient timeout", base_delay_sec=60.0, max_attempts=3
        )
        assert nack1["status"] == "queued"
        assert nack1["attempt_count"] == 1
        assert nack1["last_error"] == "transient timeout"
        # Not immediately ready due to backoff delay
        assert queue.dequeue_ready(limit=5) == []

        # Second nack with zero delay -> still queued (attempt 2 < 3)
        nack2 = queue.nack_with_backoff(
            q_dlq, error="second failure", base_delay_sec=0.0, max_attempts=3
        )
        assert nack2["status"] == "queued"
        assert nack2["attempt_count"] == 2

        # Re-dequeue and third nack -> dead_letter
        reclaimed = queue.dequeue_ready(limit=5)
        assert [item["queue_id"] for item in reclaimed] == [q_dlq]
        nack3 = queue.nack_with_backoff(
            q_dlq, error="fatal failure", base_delay_sec=0.0, max_attempts=3
        )
        assert nack3["status"] == "dead_letter"
        assert nack3["attempt_count"] == 3
        assert nack3["last_error"] == "fatal failure"

        with pytest.raises(KeyError):
            queue.nack_with_backoff("q-missing", error="nope")

        # q_rec is still in_flight; simulate process restart and recovery
        assert queue.get_queue_stats() == {
            "queued": 0,
            "in_flight": 1,
            "completed": 1,
            "dead_letter": 1,
        }
    finally:
        queue.close()

    with DurableTaskQueue(db_path) as restarted:
        recovered_count = restarted.recover_in_flight()
        assert recovered_count == 1
        stats = restarted.get_queue_stats()
        assert stats == {
            "queued": 1,
            "in_flight": 0,
            "completed": 1,
            "dead_letter": 1,
        }
        ready = restarted.dequeue_ready(limit=5)
        assert [item["queue_id"] for item in ready] == [q_rec]


def test_durable_queue_outbox_lifecycle_and_stats(tmp_path: Any) -> None:
    db_path = tmp_path / "outbox.db"
    with DurableTaskQueue(db_path) as queue:
        obx1 = queue.enqueue_outbox(
            destination="plane",
            event_type="task.completed",
            task_id="task-1",
            idempotency_key="obx-key-1",
            payload={"status": "succeeded"},
        )
        obx1_dup = queue.enqueue_outbox(
            destination="plane",
            event_type="task.completed",
            task_id="task-1",
            idempotency_key="obx-key-1",
            payload={"status": "ignored"},
        )
        assert obx1 == obx1_dup

        obx2 = queue.enqueue_outbox(
            destination="n8n",
            event_type="watchdog.alert",
            task_id="task-2",
            payload={"alert": "stalled"},
        )

        assert queue.get_outbox_stats() == {
            "pending": 2,
            "in_flight": 0,
            "delivered": 0,
            "failed": 0,
        }
        assert queue.claim_pending_outbox(limit=0) == []

        claimed = queue.claim_pending_outbox(limit=10)
        assert [row["outbox_id"] for row in claimed] == [obx1, obx2]
        assert all(row["status"] == "in_flight" for row in claimed)

        queue.mark_outbox_delivered(obx1)
        with pytest.raises(KeyError):
            queue.mark_outbox_delivered("obx-missing")

        # Fail obx2 twice with max_retries=2 -> pending then failed
        fail1 = queue.mark_outbox_failed(obx2, error="502 bad gateway", max_retries=2)
        assert fail1["status"] == "pending"
        assert fail1["retry_count"] == 1
        assert fail1["last_error"] == "502 bad gateway"

        reclaimed = queue.claim_pending_outbox(limit=10)
        assert [row["outbox_id"] for row in reclaimed] == [obx2]

        fail2 = queue.mark_outbox_failed(obx2, error="503 unavailable", max_retries=2)
        assert fail2["status"] == "failed"
        assert fail2["retry_count"] == 2

        with pytest.raises(KeyError):
            queue.mark_outbox_failed("obx-missing", error="err")

        assert queue.get_outbox_stats() == {
            "pending": 0,
            "in_flight": 0,
            "delivered": 1,
            "failed": 1,
        }


# ---------------------------------------------------------------------------
# PlaneClient & PlaneIntegrationHook tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_plane_client_crud_retries_and_secret_redaction(make_settings: Any) -> None:
    calls: list[tuple[str, str, dict[str, Any], str]] = []
    attempt_counter = {"count": 0}
    plane_token = "plane-secret-token-xyz"
    settings = make_settings(
        internal_api_token="internal-secret-abc",
        plane_api_token=plane_token,
    )

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8")) if request.content else {}
        calls.append(
            (
                request.method,
                request.url.path,
                body,
                request.headers.get("X-API-Key", ""),
            )
        )
        if request.url.path.endswith("/comments/"):
            return httpx.Response(201, json={"id": "comment-1"})
        if request.method == "POST":
            return httpx.Response(201, json={"id": "issue-42", "name": body.get("name")})
        if request.method == "PATCH":
            attempt_counter["count"] += 1
            if attempt_counter["count"] == 1:
                return httpx.Response(503, json={"detail": "transient outage"})
            return httpx.Response(200, json={"id": "issue-42", "state": body.get("state")})
        return httpx.Response(404, json={"detail": "not found"})

    transport = httpx.MockTransport(handler)
    async with PlaneClient(
        base_url="https://plane.local",
        api_token=plane_token,
        workspace_slug="ucol-ws",
        project_id="proj-1",
        max_retries=1,
        retry_backoff_seconds=0.0,
        settings=settings,
        transport=transport,
    ) as client:
        created = await client.create_or_update_issue(
            task_id="task-100",
            title="Implement queue",
            description="Phase 3 queue",
            state="running",
            labels=["phase3"],
        )
        assert created["id"] == "issue-42"

        synced = await client.sync_task_status(
            task_id="task-100",
            status="succeeded",
            issue_id="issue-42",
            summary="All tests passed",
        )
        assert synced["state"] == "done"

        commented = await client.add_comment(
            issue_id="issue-42",
            comment="Watchdog check OK",
        )
        assert commented["id"] == "comment-1"

        with pytest.raises(PlaneClientError, match="issue_id is required"):
            await client.add_comment(issue_id="", comment="missing")

    assert calls[0][0] == "POST"
    assert calls[0][1] == "/api/v1/workspaces/ucol-ws/projects/proj-1/issues/"
    assert calls[0][2]["state"] == "in_progress"
    assert calls[0][3] == plane_token
    assert calls[1][0] == "PATCH"
    assert calls[2][0] == "PATCH"  # retried once after 503
    assert calls[3][1].endswith("/issues/issue-42/comments/")

    # Verify secret redaction on error responses
    def error_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            401,
            json={"detail": f"Invalid key {plane_token} and internal-secret-abc"},
        )

    async with PlaneClient(
        base_url="https://plane.local",
        api_token=plane_token,
        settings=settings,
        transport=httpx.MockTransport(error_handler),
    ) as err_client:
        with pytest.raises(PlaneClientError) as exc_info:
            await err_client.create_or_update_issue(task_id="t1", title="Fail")
        msg = str(exc_info.value)
        assert plane_token not in msg
        assert "internal-secret-abc" not in msg
        assert "[REDACTED]" in msg


@pytest.mark.asyncio
async def test_plane_integration_hook_noop_and_enabled() -> None:
    # Disabled hook: safe no-op
    disabled_hook = PlaneIntegrationHook(plane_enabled=False)
    assert disabled_hook.enabled is False
    result = ExecutionResult(session_id="s1", task_id="t1", status="succeeded")
    alert = WatchdogAlert(
        alert_type="stalled_worker",
        task_id="t1",
        subtask_id="st1",
        session_id="s1",
        severity="warning",
        message="No heartbeat",
    )
    disabled_hook.on_task_started("t1", {"title": "Test"})
    disabled_hook.on_task_completed("t1", result)
    disabled_hook.on_alert(alert)
    disabled_hook.on_metrics_snapshot(ExecutionMetricsReport(total_executions=1))

    # Enabled hook with mocked client inside running event loop
    mock_client = SimpleNamespace(
        create_or_update_issue=AsyncMock(return_value={"id": "issue-99"}),
        sync_task_status=AsyncMock(return_value={"id": "issue-99", "state": "done"}),
        add_comment=AsyncMock(return_value={"id": "c-1"}),
    )
    hook = PlaneIntegrationHook(plane_enabled=True, client=mock_client)  # type: ignore[arg-type]
    assert hook.enabled is True

    hook.on_task_started("t1", {"title": "Run task"})
    await asyncio.sleep(0)
    mock_client.create_or_update_issue.assert_awaited_once()
    assert hook._task_issues["t1"] == "issue-99"

    hook.on_alert(alert)
    await asyncio.sleep(0)
    mock_client.add_comment.assert_awaited_once_with(
        issue_id="issue-99",
        comment="[stalled_worker] No heartbeat",
    )

    hook.on_task_completed("t1", result)
    await asyncio.sleep(0)
    mock_client.sync_task_status.assert_awaited_once()
    assert mock_client.sync_task_status.call_args.kwargs["issue_id"] == "issue-99"


# ---------------------------------------------------------------------------
# N8nClient & N8nIntegrationHook tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_n8n_client_trigger_retries_and_secret_redaction(make_settings: Any) -> None:
    received: list[tuple[dict[str, Any], str, str]] = []
    n8n_key = "n8n-secret-key-999"
    settings = make_settings(
        internal_api_token="internal-secret-n8n",
        n8n_api_key=n8n_key,
    )
    state = {"attempt": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        state["attempt"] += 1
        body = json.loads(request.content.decode("utf-8"))
        received.append(
            (
                body,
                request.headers.get("X-N8N-API-KEY", ""),
                request.headers.get("X-Idempotency-Key", ""),
            )
        )
        if state["attempt"] == 1:
            return httpx.Response(502, json={"message": "upstream blip"})
        return httpx.Response(200, json={"accepted": True, "workflow_id": "wf-1"})

    async with N8nClient(
        webhook_url="https://n8n.local/webhook/ucol",
        api_key=n8n_key,
        max_retries=1,
        retry_backoff_seconds=0.0,
        settings=settings,
        transport=httpx.MockTransport(handler),
    ) as client:
        resp = await client.trigger_workflow(
            "task.completed",
            {"task_id": "t-1", "status": "succeeded"},
            idempotency_key="idem-n8n-1",
        )
        assert resp["accepted"] is True
        assert resp["workflow_id"] == "wf-1"

    assert len(received) == 2
    assert received[1][0]["event_type"] == "task.completed"
    assert received[1][0]["payload"] == {"task_id": "t-1", "status": "succeeded"}
    assert received[1][1] == n8n_key
    assert received[1][2] == "idem-n8n-1"

    # Secret redaction on 403 error
    def err_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            403,
            text=f"Forbidden for {n8n_key} / internal-secret-n8n",
        )

    async with N8nClient(
        webhook_url="https://n8n.local/webhook/ucol",
        api_key=n8n_key,
        settings=settings,
        transport=httpx.MockTransport(err_handler),
    ) as err_client:
        with pytest.raises(N8nClientError) as exc_info:
            await err_client.trigger_workflow("task.started", {"task_id": "t-1"})
        msg = str(exc_info.value)
        assert n8n_key not in msg
        assert "internal-secret-n8n" not in msg
        assert "[REDACTED]" in msg


@pytest.mark.asyncio
async def test_n8n_integration_hook_noop_and_enabled() -> None:
    disabled_hook = N8nIntegrationHook(n8n_enabled=False)
    assert disabled_hook.enabled is False
    result = ExecutionResult(session_id="s1", task_id="t1", status="succeeded")
    alert = WatchdogAlert(
        alert_type="timeout_exceeded",
        task_id="t1",
        subtask_id="st1",
        session_id="s1",
        severity="error",
        message="Timed out",
    )
    metrics = ExecutionMetricsReport(total_executions=3, successful_executions=3)
    disabled_hook.on_task_started("t1")
    disabled_hook.on_task_completed("t1", result)
    disabled_hook.on_alert(alert)
    disabled_hook.on_metrics_snapshot(metrics)

    mock_client = SimpleNamespace(
        trigger_workflow=AsyncMock(return_value={"status": "accepted"})
    )
    hook = N8nIntegrationHook(n8n_enabled=True, client=mock_client)  # type: ignore[arg-type]
    assert hook.enabled is True

    hook.on_task_started("t1", {"source": "telegram"})
    hook.on_task_completed("t1", result)
    hook.on_alert(alert)
    hook.on_metrics_snapshot(metrics)
    await asyncio.sleep(0)

    event_types = [call.args[0] for call in mock_client.trigger_workflow.call_args_list]
    assert event_types == [
        "task.started",
        "task.completed",
        "watchdog.alert",
        "metrics.snapshot",
    ]


# ---------------------------------------------------------------------------
# GitHubDeliveryManager tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_github_delivery_manager_approval_gate_never_automerge_and_audit() -> None:
    manager = GitHubDeliveryManager()
    sha = "abc1234" + "0" * 33
    backend_client = SimpleNamespace(
        request_workspace_approval=AsyncMock(return_value={"approval_id": "appr-1"}),
        confirm_approval=AsyncMock(
            return_value={"approval_id": "appr-1", "status": "approved"}
        ),
        publish_workspace=AsyncMock(
            return_value={
                "workspace_id": "ws-1",
                "repo_id": "ucol-repo",
                "branch": "feat/p3",
                "commit_sha": sha,
                "remote_ref": "refs/heads/feat/p3",
                "pr_url": "https://github.com/org/repo/pull/12",
                "status": "published",
            }
        ),
        record_event=AsyncMock(),
    )

    # Blocks when role is viewer, commit_sha is empty, confirmation_id is empty, or approval_source is empty
    with pytest.raises(PublishApprovalError):
        manager.prepare_publish(
            task_id="t-1",
            workspace_id="ws-1",
            repo_id="ucol-repo",
            branch="feat/p3",
            commit_sha=sha,
            actor="111222",
            role="viewer",
            confirmation_id="nonce-1",
        )

    with pytest.raises(PublishApprovalError):
        await manager.execute_publish(
            backend_client=backend_client,
            task_id="t-1",
            workspace_id="ws-1",
            repo_id="ucol-repo",
            branch="feat/p3",
            commit_sha="",
            actor="111222",
            role="operator",
            confirmation_id="nonce-1",
        )

    with pytest.raises(PublishApprovalError):
        await manager.execute_publish(
            backend_client=backend_client,
            task_id="t-1",
            workspace_id="ws-1",
            repo_id="ucol-repo",
            branch="feat/p3",
            commit_sha=sha,
            actor="111222",
            role="operator",
            confirmation_id="",
        )

    with pytest.raises(PublishApprovalError):
        await manager.execute_publish(
            backend_client=backend_client,
            task_id="t-1",
            workspace_id="ws-1",
            repo_id="ucol-repo",
            branch="feat/p3",
            commit_sha=sha,
            actor="111222",
            role="operator",
            confirmation_id="nonce-1",
            approval_source="",
        )

    # Blocks auto_merge=True and protected branches
    with pytest.raises(GitHubDeliveryError, match="Auto-merge is strictly forbidden"):
        manager.prepare_publish(
            task_id="t-1",
            workspace_id="ws-1",
            repo_id="ucol-repo",
            branch="feat/p3",
            commit_sha=sha,
            actor="111222",
            role="operator",
            confirmation_id="nonce-1",
            auto_merge=True,
        )

    with pytest.raises(GitHubDeliveryError, match="protected branch"):
        await manager.execute_publish(
            backend_client=backend_client,
            task_id="t-1",
            workspace_id="ws-1",
            repo_id="ucol-repo",
            branch="main",
            commit_sha=sha,
            actor="111222",
            role="operator",
            confirmation_id="nonce-1",
        )

    backend_client.publish_workspace.assert_not_called()

    # Succeeds with trusted server-side approval flow and never auto-merges
    plan = manager.prepare_publish(
        task_id="t-1",
        workspace_id="ws-1",
        repo_id="ucol-repo",
        branch="feat/p3",
        commit_sha=sha,
        actor="111222",
        role="operator",
        confirmation_id="nonce-1",
        approval_source="telegram",
    )
    assert plan["auto_merge"] is False
    assert plan["requires_human_review"] is True

    result = await manager.execute_publish(
        backend_client=backend_client,
        task_id="t-1",
        workspace_id="ws-1",
        repo_id="ucol-repo",
        branch="feat/p3",
        commit_sha=sha,
        actor="111222",
        role="operator",
        confirmation_id="nonce-1",
        approval_source="telegram",
    )
    assert result["status"] == "published"
    assert result["approval_id"] == "appr-1"
    assert result["auto_merge"] is False
    assert result["requires_human_review"] is True

    backend_client.request_workspace_approval.assert_awaited_once()
    backend_client.confirm_approval.assert_awaited_once()
    backend_client.publish_workspace.assert_awaited_once()
    backend_client.record_event.assert_awaited_once()

    audit_entries = manager.get_audit_log(task_id="t-1")
    assert len(audit_entries) == 2
    assert [entry["action"] for entry in audit_entries] == [
        "prepare_publish",
        "execute_publish",
    ]
    assert all(entry["auto_merge"] is False for entry in audit_entries)
    assert audit_entries[1]["approval_source"] == "telegram"
    assert audit_entries[1]["approval_id"] == "appr-1"
