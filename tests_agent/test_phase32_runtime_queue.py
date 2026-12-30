"""Phase 3.2A runtime composition, durable queue lease, and outbox crash-safety tests."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import threading
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from telegram.ext import Application

from agent_runtime.api_client.backend_client import BackendClient
from agent_runtime.agents.schemas import (
    ExecutionPlan,
    LookupReview,
    ModelSelectionMetadata,
    PlanTask,
)
from agent_runtime.integrations.github_delivery import GitHubDeliveryManager
from agent_runtime.integrations.n8n import N8nClient
from agent_runtime.integrations.outbox_dispatcher import OutboxDispatcher
from agent_runtime.integrations.plane import PlaneClient
from agent_runtime.orchestration.executor import ExecutionOrchestrator
from agent_runtime.orchestration.multi_repo import MultiRepoCoordinator
from agent_runtime.orchestration.pipeline import TaskOrchestrationPipeline
from agent_runtime.orchestration.queue import DurableTaskQueue
from agent_runtime.orchestration.runtime import (
    ApplicationRuntime,
    build_application_runtime,
)
from agent_runtime.orchestration.store import ExecutionStore
from agent_runtime.qa.verifier import IndependentQAAgent
from telegram.bot import build_application
from telegram.handlers import TelegramHandlers


def _make_runtime_settings(make_settings: Any, tmp_path: Any, **overrides: Any) -> Any:
    defaults = {
        "queue_db_path": str(tmp_path / "queue.db"),
        "orchestrator_db_path": str(tmp_path / "orchestrator.db"),
        "queue_lease_seconds": 30.0,
        "outbox_lease_seconds": 20.0,
        "outbox_max_retries": 3,
        "max_execution_retries": 2,
        "queue_poll_interval_sec": 0.05,
    }
    defaults.update(overrides)
    return make_settings(**defaults)


def _sample_plan(task_id: str = "task-p32-1") -> ExecutionPlan:
    return ExecutionPlan(
        objective=f"Execute {task_id}",
        summary="Run a deterministic test step.",
        assumptions=[],
        tasks=[
            PlanTask(
                id="T1",
                title="Step 1",
                description="Do step 1",
                dependencies=[],
                required_tools=[],
                acceptance_criteria=["Step 1 succeeds"],
            )
        ],
        dependencies=[],
        required_tools=[],
        risks=[],
        acceptance_criteria=["Task succeeds"],
    )


def _make_mock_backend(task_id: str = "task-p32-1") -> SimpleNamespace:
    return SimpleNamespace(
        create_task=AsyncMock(return_value={"id": task_id, "status": "pending"}),
        transition_task=AsyncMock(return_value={"id": task_id, "status": "planning"}),
        save_plan=AsyncMock(return_value={"id": task_id, "status": "planned"}),
        record_event=AsyncMock(return_value={"ok": True}),
        fail_task=AsyncMock(return_value={"id": task_id, "status": "failed"}),
        aclose=AsyncMock(),
    )


# ---------------------------------------------------------------------------
# 1. Runtime startup composition
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_build_application_runtime_wires_all_real_components(
    make_settings: Any,
    tmp_path: Any,
) -> None:
    settings = _make_runtime_settings(make_settings, tmp_path)
    runtime = build_application_runtime(settings)
    try:
        assert isinstance(runtime, ApplicationRuntime)
        assert isinstance(runtime.backend_client, BackendClient)
        assert isinstance(runtime.pipeline, TaskOrchestrationPipeline)
        assert isinstance(runtime.store, ExecutionStore)
        assert isinstance(runtime.orchestrator, ExecutionOrchestrator)
        assert isinstance(runtime.task_queue, DurableTaskQueue)
        assert isinstance(runtime.multi_repo, MultiRepoCoordinator)
        assert isinstance(runtime.qa_agent, IndependentQAAgent)
        assert isinstance(runtime.github_delivery, GitHubDeliveryManager)
        assert isinstance(runtime.outbox_dispatcher, OutboxDispatcher)
        assert isinstance(runtime.telegram_handlers, TelegramHandlers)

        # Verify shared wiring between composition root components
        assert runtime.pipeline._queue is runtime.task_queue
        assert runtime.outbox_dispatcher._queue is runtime.task_queue
        assert runtime.telegram_handlers._task_queue is runtime.task_queue
        assert runtime.telegram_handlers._pipeline is runtime.pipeline
        assert runtime.telegram_handlers._orchestrator is runtime.orchestrator
        assert runtime.telegram_handlers._store is runtime.store
        assert runtime.telegram_handlers._github_delivery is runtime.github_delivery
    finally:
        await runtime._close_resources()


@pytest.mark.asyncio
async def test_build_application_wires_application_runtime_in_bot_data(
    make_settings: Any,
    tmp_path: Any,
) -> None:
    settings = _make_runtime_settings(make_settings, tmp_path)
    app = build_application(settings)
    assert isinstance(app, Application)
    runtime = app.bot_data.get("runtime")
    assert isinstance(runtime, ApplicationRuntime)
    try:
        assert isinstance(runtime.backend_client, BackendClient)
        assert isinstance(runtime.pipeline, TaskOrchestrationPipeline)
        assert isinstance(runtime.store, ExecutionStore)
        assert isinstance(runtime.orchestrator, ExecutionOrchestrator)
        assert isinstance(runtime.task_queue, DurableTaskQueue)
        assert isinstance(runtime.multi_repo, MultiRepoCoordinator)
        assert isinstance(runtime.qa_agent, IndependentQAAgent)
        assert isinstance(runtime.github_delivery, GitHubDeliveryManager)
        assert isinstance(runtime.outbox_dispatcher, OutboxDispatcher)
        assert isinstance(runtime.telegram_handlers, TelegramHandlers)
    finally:
        await runtime._close_resources()


# ---------------------------------------------------------------------------
# 2. End-to-end pipeline -> queue -> worker -> orchestrator -> ack
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_pipeline_enqueue_worker_claim_orchestrator_ack_only_after_terminal_success(
    make_settings: Any,
    tmp_path: Any,
) -> None:
    settings = _make_runtime_settings(make_settings, tmp_path)
    task_id = "task-e2e-ack"
    plan = _sample_plan(task_id)
    review = LookupReview(verdict="approved")
    meta = ModelSelectionMetadata(
        stage="planner",
        provider="ollama",
        model="qwen2.5:7b",
        shared_model=True,
        fallback_used=False,
    )

    backend = _make_mock_backend(task_id)
    planner = SimpleNamespace(create_plan=AsyncMock(return_value=(plan, meta)))
    lookup = SimpleNamespace(review_plan=AsyncMock(return_value=(review, meta)))

    queue = DurableTaskQueue(settings.queue_db_path)
    queue.init_db()
    pipeline = TaskOrchestrationPipeline(
        settings=settings,
        backend_client=backend,
        planner=planner,
        lookup=lookup,
        queue=queue,
    )

    status_during_execution: list[str] = []

    async def _fake_start_execution(
        *,
        task_id: str,
        owner_user_id: str,
        plan: ExecutionPlan | None = None,
    ) -> dict[str, Any]:
        # Task must be 'running' (not 'completed') while orchestrator is executing
        row = queue._conn.execute(
            "SELECT status FROM task_queue WHERE task_id = ?",
            (task_id,),
        ).fetchone()
        assert row is not None
        status_during_execution.append(str(row["status"]))
        assert plan is not None
        assert owner_user_id == "user-42"
        return {"status": "succeeded", "summary": "All steps passed"}

    orchestrator = SimpleNamespace(start_execution=AsyncMock(side_effect=_fake_start_execution))
    runtime = build_application_runtime(
        settings,
        backend_client=backend,
        pipeline=pipeline,
        orchestrator=orchestrator,
        task_queue=queue,
    )

    try:
        result = await pipeline.run(
            external_user_id="user-42",
            user_request="Build health endpoint",
            idempotency_key="idem-e2e-1",
        )
        assert result.status == "planned"
        assert result.task_id == task_id

        # Before worker claims, task is queued
        assert queue.get_queue_stats()["queued"] == 1
        assert queue.get_queue_stats()["completed"] == 0

        processed = await runtime.process_next_task()
        assert processed is True
        orchestrator.start_execution.assert_awaited_once()

        # Verify task was NOT acked prematurely during execution
        assert status_during_execution == ["running"]

        # After terminal result, task is acked ('completed') and outbox has terminal event
        stats = queue.get_queue_stats()
        assert stats["completed"] == 1
        assert stats["queued"] == 0
        assert stats["in_flight"] == 0

        outbox_rows = queue._conn.execute(
            "SELECT event_type, task_id FROM integration_outbox ORDER BY created_at ASC"
        ).fetchall()
        event_types = [str(r["event_type"]) for r in outbox_rows]
        assert "task_planned" in event_types
        assert "task_completed" in event_types
    finally:
        await runtime._close_resources()


@pytest.mark.asyncio
async def test_worker_nacks_and_does_not_ack_on_non_terminal_or_failed_result(
    make_settings: Any,
    tmp_path: Any,
) -> None:
    settings = _make_runtime_settings(make_settings, tmp_path)
    queue = DurableTaskQueue(settings.queue_db_path)
    queue.init_db()

    queue.enqueue(
        task_id="task-fail-1",
        idempotency_key="idem-fail-1",
        payload={"task_id": "task-fail-1", "owner_user_id": "u-1"},
        max_attempts=3,
    )

    orchestrator = SimpleNamespace(
        start_execution=AsyncMock(
            return_value={"status": "failed", "error": "sandbox exited 1"}
        )
    )
    runtime = build_application_runtime(
        settings,
        backend_client=_make_mock_backend("task-fail-1"),
        orchestrator=orchestrator,
        task_queue=queue,
    )

    try:
        processed = await runtime.process_next_task()
        assert processed is True

        row = queue._conn.execute(
            "SELECT status, attempt_count, last_error FROM task_queue WHERE task_id = ?",
            ("task-fail-1",),
        ).fetchone()
        assert row is not None
        assert row["status"] == "pending"
        assert row["attempt_count"] == 1
        assert "sandbox exited 1" in str(row["last_error"])
        assert queue.get_queue_stats()["completed"] == 0
    finally:
        await runtime._close_resources()


# ---------------------------------------------------------------------------
# 3. Queue lease & crash-safety
# ---------------------------------------------------------------------------


def test_queue_enqueue_idempotency_and_claim_token_fencing(tmp_path: Any) -> None:
    q = DurableTaskQueue(tmp_path / "queue.db")
    q.init_db()
    try:
        qid1 = q.enqueue(task_id="t-fence", idempotency_key="key-1", payload={"a": 1})
        qid2 = q.enqueue(task_id="t-fence", idempotency_key="key-1", payload={"a": 2})
        qid3 = q.enqueue(task_id="t-other", idempotency_key="key-2", payload={"a": 3})
        assert qid1 == qid2
        assert qid3 != qid1

        claimed_a = q.claim_next_task("worker-a", lease_sec=5.0)
        assert claimed_a is not None
        assert claimed_a.queue_id == qid1
        assert claimed_a.claimed_by == "worker-a"
        assert claimed_a.claim_token

        # Simulate lease expiry and reclaim by worker-b
        future = datetime.now(timezone.utc) + timedelta(seconds=30)
        recovered = q.recover_expired_leases(now=future)
        assert recovered == 1

        claimed_b = q.claim_next_task("worker-b", lease_sec=30.0)
        assert claimed_b is not None
        assert claimed_b.queue_id == qid1
        assert claimed_b.claimed_by == "worker-b"
        assert claimed_b.claim_token != claimed_a.claim_token

        # Stale worker-a is fenced from ack, nack, and renew_lease
        assert q.ack_task(qid1, claimed_a.claim_token) is False
        assert q.nack_task(qid1, claimed_a.claim_token, error="stale") == "not_owner"
        assert q.renew_lease(qid1, claimed_a.claim_token, lease_sec=60.0) is False

        # Active worker-b succeeds
        assert q.ack_task(qid1, claimed_b.claim_token or "") is True
        row = q._conn.execute(
            "SELECT status FROM task_queue WHERE queue_id = ?", (qid1,)
        ).fetchone()
        assert row is not None
        assert row["status"] == "completed"
    finally:
        q.close()


def test_queue_renew_lease_only_for_matching_claim_token(tmp_path: Any) -> None:
    q = DurableTaskQueue(tmp_path / "queue.db")
    q.init_db()
    try:
        qid = q.enqueue(task_id="t-renew", idempotency_key="renew-1")
        claimed = q.claim_next_task("worker-1", lease_sec=5.0)
        assert claimed is not None
        assert claimed.claim_token is not None
        original_lease = claimed.lease_until

        assert q.renew_lease(qid, "wrong-token", lease_sec=120.0) is False
        row_after_wrong = q._conn.execute(
            "SELECT lease_until FROM task_queue WHERE queue_id = ?", (qid,)
        ).fetchone()
        assert row_after_wrong is not None
        assert row_after_wrong["lease_until"] == original_lease

        assert q.renew_lease(qid, claimed.claim_token, lease_sec=120.0) is True
        row_after_valid = q._conn.execute(
            "SELECT lease_until FROM task_queue WHERE queue_id = ?", (qid,)
        ).fetchone()
        assert row_after_valid is not None
        assert str(row_after_valid["lease_until"]) > str(original_lease)
    finally:
        q.close()


def test_recover_expired_leases_never_resets_active_non_expired_tasks(tmp_path: Any) -> None:
    q = DurableTaskQueue(tmp_path / "queue.db")
    q.init_db()
    try:
        q_expired = q.enqueue(task_id="t-exp", priority=1, idempotency_key="k-exp")
        q_active = q.enqueue(task_id="t-act", priority=2, idempotency_key="k-act")

        c_exp = q.claim_next_task("worker-1", lease_sec=1.0)
        c_act = q.claim_next_task("worker-2", lease_sec=300.0)
        assert c_exp is not None and c_exp.queue_id == q_expired
        assert c_act is not None and c_act.queue_id == q_active
        assert q.mark_task_running(q_active, c_act.claim_token or "") is True

        cutoff = datetime.now(timezone.utc) + timedelta(seconds=10)
        recovered = q.recover_expired_leases(now=cutoff)
        assert recovered == 1

        exp_row = q._conn.execute(
            "SELECT status, claimed_by, claim_token, lease_until FROM task_queue WHERE queue_id = ?",
            (q_expired,),
        ).fetchone()
        act_row = q._conn.execute(
            "SELECT status, claimed_by, claim_token, lease_until FROM task_queue WHERE queue_id = ?",
            (q_active,),
        ).fetchone()
        assert exp_row is not None and act_row is not None

        assert exp_row["status"] == "pending"
        assert exp_row["claimed_by"] is None
        assert exp_row["claim_token"] is None
        assert exp_row["lease_until"] is None

        assert act_row["status"] == "running"
        assert act_row["claimed_by"] == "worker-2"
        assert act_row["claim_token"] == c_act.claim_token
        assert act_row["lease_until"] is not None
    finally:
        q.close()


def test_queue_bounded_retry_backoff_and_dead_letter(tmp_path: Any) -> None:
    q = DurableTaskQueue(tmp_path / "queue.db")
    q.init_db()
    try:
        qid = q.enqueue(task_id="t-dlq", idempotency_key="dlq-1", max_attempts=3)

        # First nack with positive backoff prevents immediate reclaim
        c1 = q.claim_next_task("w1", lease_sec=10.0)
        assert c1 is not None
        assert q.nack_task(qid, c1.claim_token or "", "err-1", backoff_sec=30.0) == "requeued"
        assert q.claim_next_task("w1", lease_sec=10.0) is None

        # Simulate backoff elapsed by resetting available_at/next_retry_at via past update
        past = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
        q._conn.execute(
            "UPDATE task_queue SET available_at = ?, next_retry_at = ? WHERE queue_id = ?",
            (past, past, qid),
        )

        # Second attempt -> requeued (with 0 backoff for immediate 3rd claim)
        c2 = q.claim_next_task("w1", lease_sec=10.0)
        assert c2 is not None
        assert q.nack_task(qid, c2.claim_token or "", "err-2", backoff_sec=0.0) == "requeued"

        # Third attempt -> dead_letter
        c3 = q.claim_next_task("w1", lease_sec=10.0)
        assert c3 is not None
        assert q.nack_task(qid, c3.claim_token or "", "err-3", backoff_sec=0.0) == "dead_letter"

        assert q.claim_next_task("w1", lease_sec=10.0) is None
        stats = q.get_queue_stats()
        assert stats["dead_letter"] == 1
        row = q._conn.execute(
            "SELECT status, attempt_count, last_error FROM task_queue WHERE queue_id = ?",
            (qid,),
        ).fetchone()
        assert row is not None
        assert row["status"] == "dead_letter"
        assert row["attempt_count"] == 3
        assert row["last_error"] == "err-3"
    finally:
        q.close()


def test_concurrent_worker_claim_protection_never_double_claims(tmp_path: Any) -> None:
    db_path = tmp_path / "concurrent.db"
    q = DurableTaskQueue(db_path)
    q.init_db()
    total_tasks = 16
    try:
        enqueued_ids = {
            q.enqueue(task_id=f"t-{i}", idempotency_key=f"conc-{i}")
            for i in range(total_tasks)
        }
        assert len(enqueued_ids) == total_tasks

        num_workers = 8
        barrier = threading.Barrier(num_workers)

        def _worker(worker_idx: int) -> list[str]:
            barrier.wait(timeout=5.0)
            claimed_ids: list[str] = []
            while True:
                item = q.claim_next_task(f"worker-{worker_idx}", lease_sec=30.0)
                if item is None:
                    break
                claimed_ids.append(item.queue_id)
            return claimed_ids

        with ThreadPoolExecutor(max_workers=num_workers) as pool:
            results = list(pool.map(_worker, range(num_workers)))

        all_claimed = [qid for batch in results for qid in batch]
        assert len(all_claimed) == total_tasks
        assert len(set(all_claimed)) == total_tasks
        assert set(all_claimed) == enqueued_ids
    finally:
        q.close()


def test_queue_restart_recovery_on_same_wal_db(tmp_path: Any) -> None:
    db_path = tmp_path / "restart.db"

    q1 = DurableTaskQueue(db_path)
    q1.init_db()
    qid = q1.enqueue(task_id="t-restart", idempotency_key="restart-1")
    claimed = q1.claim_next_task("crashed-worker", lease_sec=0.5)
    assert claimed is not None
    assert claimed.queue_id == qid
    q1.close()

    q2 = DurableTaskQueue(db_path)
    q2.init_db()
    try:
        future = datetime.now(timezone.utc) + timedelta(seconds=10)
        recovered = q2.recover_expired_leases(now=future)
        assert recovered == 1

        reclaimed = q2.claim_next_task("restarted-worker", lease_sec=30.0)
        assert reclaimed is not None
        assert reclaimed.queue_id == qid
        assert reclaimed.claimed_by == "restarted-worker"
        assert reclaimed.claim_token != claimed.claim_token
    finally:
        q2.close()


# ---------------------------------------------------------------------------
# 4. Outbox lease & crash-safety
# ---------------------------------------------------------------------------


def test_outbox_idempotency_fencing_backoff_dead_letter_and_recovery(tmp_path: Any) -> None:
    q = DurableTaskQueue(tmp_path / "outbox.db")
    q.init_db()
    try:
        e1 = q.enqueue_outbox_event(
            destination="plane",
            event_type="task.completed",
            task_id="t-obx-1",
            idempotency_key="obx-key-1",
            payload={"status": "completed"},
            max_attempts=2,
        )
        e1_dup = q.enqueue_outbox_event(
            destination="plane",
            event_type="task.completed",
            task_id="t-obx-1",
            idempotency_key="obx-key-1",
            payload={"status": "completed"},
            max_attempts=2,
        )
        assert e1 == e1_dup

        e_active = q.enqueue_outbox_event(
            destination="n8n",
            event_type="task.started",
            task_id="t-obx-2",
            idempotency_key="obx-key-2",
            payload={"status": "running"},
            max_attempts=3,
        )

        c1 = q.claim_next_outbox_event("obs-w1", lease_sec=1.0)
        c_act = q.claim_next_outbox_event("obs-w2", lease_sec=300.0)
        assert c1 is not None and c1.event_id == e1
        assert c_act is not None and c_act.event_id == e_active
        assert c1.claim_token is not None

        # Lease renewal fencing
        assert q.renew_outbox_lease(e1, "wrong-token", lease_sec=60.0) is False
        assert q.renew_outbox_lease(e1, c1.claim_token, lease_sec=2.0) is True

        # Recover only expired outbox lease
        future = datetime.now(timezone.utc) + timedelta(seconds=10)
        recovered = q.recover_expired_outbox_leases(now=future)
        assert recovered == 1

        # Reclaim e1 with worker 3; stale worker 1 is fenced
        c3 = q.claim_next_outbox_event("obs-w3", lease_sec=30.0)
        assert c3 is not None and c3.event_id == e1
        assert c3.claim_token != c1.claim_token
        assert q.ack_outbox_event(e1, c1.claim_token) is False
        assert q.nack_outbox_event(e1, c1.claim_token, "stale") == "not_owner"

        # Active e_active was never reset
        act_row = q._conn.execute(
            "SELECT status, claim_token FROM integration_outbox WHERE event_id = ?",
            (e_active,),
        ).fetchone()
        assert act_row is not None
        assert act_row["status"] == "claimed"
        assert act_row["claim_token"] == c_act.claim_token

        # Nack backoff -> dead_letter when max_attempts=2 exhausted
        assert q.nack_outbox_event(e1, c3.claim_token or "", "err-1", backoff_sec=0.0) == "requeued"
        c4 = q.claim_next_outbox_event("obs-w3", lease_sec=30.0)
        assert c4 is not None and c4.event_id == e1
        assert q.nack_outbox_event(e1, c4.claim_token or "", "err-2", backoff_sec=0.0) == "dead_letter"

        stats = q.get_integration_outbox_stats()
        assert stats["dead_letter"] == 1
        assert stats["claimed"] == 1
    finally:
        q.close()


@pytest.mark.asyncio
async def test_outbox_dispatcher_acks_only_on_2xx_and_reports_destinations(
    make_settings: Any,
    tmp_path: Any,
) -> None:
    settings = _make_runtime_settings(make_settings, tmp_path)
    q = DurableTaskQueue(settings.queue_db_path)
    q.init_db()

    n8n_transport = httpx.MockTransport(
        lambda request: httpx.Response(200, json={"ok": True})
    )
    n8n_client = N8nClient(
        webhook_url="https://n8n.local/webhook/ucol",
        api_key="n8n-secret",
        max_retries=0,
        settings=settings,
        transport=n8n_transport,
    )

    plane_transport = httpx.MockTransport(
        lambda request: httpx.Response(201, json={"id": "issue-1"})
    )
    plane_client = PlaneClient(
        base_url="https://plane.local",
        api_token="plane-secret",
        workspace_slug="ws",
        project_id="proj",
        max_retries=0,
        settings=settings,
        transport=plane_transport,
    )

    try:
        disabled_dispatcher = OutboxDispatcher(queue=q, settings=settings)
        assert disabled_dispatcher.get_destination_status() == {
            "plane": "disabled",
            "n8n": "disabled",
        }

        partial_dispatcher = OutboxDispatcher(
            queue=q, plane_client=plane_client, settings=settings
        )
        assert partial_dispatcher.destination_status == {
            "plane": "configured",
            "n8n": "disabled",
        }

        dispatcher = OutboxDispatcher(
            queue=q,
            plane_client=plane_client,
            n8n_client=n8n_client,
            settings=settings,
        )
        assert dispatcher.get_destination_status() == {
            "plane": "configured",
            "n8n": "configured",
        }

        q.enqueue_outbox_event(
            destination="n8n",
            event_type="task.completed",
            task_id="t-200",
            idempotency_key="obx-200-n8n",
            payload={"status": "completed"},
        )
        q.enqueue_outbox_event(
            destination="plane",
            event_type="task.created",
            task_id="t-200",
            idempotency_key="obx-200-plane",
            payload={"title": "Test issue"},
        )

        summary = await dispatcher.dispatch_once(max_events=10)
        assert summary["claimed"] == 2
        assert summary["delivered"] == 2
        assert summary["failed"] == 0
        assert summary["destinations"] == {"plane": "configured", "n8n": "configured"}
        assert q.get_integration_outbox_stats()["delivered"] == 2
    finally:
        await n8n_client.aclose()
        await plane_client.aclose()
        q.close()


@pytest.mark.asyncio
async def test_outbox_dispatcher_nacks_on_500_and_timeout_without_corrupting_task_state(
    make_settings: Any,
    tmp_path: Any,
) -> None:
    settings = _make_runtime_settings(make_settings, tmp_path)
    q = DurableTaskQueue(settings.queue_db_path)
    q.init_db()

    # Primary task state in task_queue (completed)
    qid = q.enqueue(task_id="t-primary", idempotency_key="primary-1")
    claimed_primary = q.claim_next_task("w1", lease_sec=30.0)
    assert claimed_primary is not None
    assert q.ack_task(qid, claimed_primary.claim_token or "") is True

    # Outbox events for the same task_id: one hits HTTP 500, one hits ReadTimeout
    n8n_500 = N8nClient(
        webhook_url="https://n8n.local/webhook/fail",
        max_retries=0,
        settings=settings,
        transport=httpx.MockTransport(
            lambda request: httpx.Response(500, json={"error": "server error"})
        ),
    )

    def _timeout_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out", request=request)

    plane_timeout = PlaneClient(
        base_url="https://plane.local",
        api_token="plane-secret",
        workspace_slug="ws",
        project_id="proj",
        max_retries=0,
        settings=settings,
        transport=httpx.MockTransport(_timeout_handler),
    )

    dispatcher = OutboxDispatcher(
        queue=q,
        plane_client=plane_timeout,
        n8n_client=n8n_500,
        settings=settings,
    )

    try:
        ev_n8n = q.enqueue_outbox_event(
            destination="n8n",
            event_type="task.completed",
            task_id="t-primary",
            idempotency_key="obx-500",
            payload={"status": "completed"},
            max_attempts=3,
        )
        ev_plane = q.enqueue_outbox_event(
            destination="plane",
            event_type="task.created",
            task_id="t-primary",
            idempotency_key="obx-timeout",
            payload={"title": "Primary"},
            max_attempts=3,
        )

        summary = await dispatcher.dispatch_once(max_events=10)
        assert summary["claimed"] == 2
        assert summary["delivered"] == 0
        assert summary["failed"] == 2

        for ev_id in (ev_n8n, ev_plane):
            row = q._conn.execute(
                "SELECT status, attempt_count, last_error, delivered_at FROM integration_outbox WHERE event_id = ?",
                (ev_id,),
            ).fetchone()
            assert row is not None
            assert row["status"] == "pending"
            assert row["attempt_count"] == 1
            assert row["last_error"] is not None
            assert row["delivered_at"] is None

        # Primary task_queue state must be completely untouched
        primary_row = q._conn.execute(
            "SELECT status, attempt_count, last_error FROM task_queue WHERE queue_id = ?",
            (qid,),
        ).fetchone()
        assert primary_row is not None
        assert primary_row["status"] == "completed"
        assert primary_row["attempt_count"] == 0
        assert primary_row["last_error"] is None
    finally:
        await n8n_500.aclose()
        await plane_timeout.aclose()
        q.close()


@pytest.mark.asyncio
async def test_runtime_worker_lease_heartbeat_prevents_premature_stale_recovery(
    tmp_path: Path,
    make_settings: Any,
) -> None:
    """Periodic lease renewal keeps a long-running task alive past the initial lease window."""
    import asyncio

    settings = make_settings(
        orchestrator_db_path=str(tmp_path / "orch_hb.db"),
        queue_db_path=str(tmp_path / "queue_hb.db"),
        queue_lease_seconds=0.2,
    )
    runtime = build_application_runtime(settings)
    recovered_during_run: list[int] = []

    async def slow_execution(**kwargs: Any) -> dict[str, Any]:
        # Sleep longer than the initial 0.2s lease; heartbeat renews every ~0.067s
        await asyncio.sleep(0.35)
        recovered_during_run.append(runtime.task_queue.recover_expired_leases())
        await asyncio.sleep(0.1)
        return {"task_id": kwargs["task_id"], "status": "completed", "summary": "slow done"}

    runtime.orchestrator.start_execution = AsyncMock(side_effect=slow_execution)

    try:
        runtime.task_queue.enqueue(
            task_id="task-long-hb",
            idempotency_key="idem-long-hb",
            payload={"owner_user_id": "1001"},
        )
        processed = await runtime.process_next_task()
        assert processed is True
        assert recovered_during_run == [0]

        row = runtime.task_queue._conn.execute(
            "SELECT status FROM task_queue WHERE task_id = ?",
            ("task-long-hb",),
        ).fetchone()
        assert row is not None
        assert row["status"] == "completed"
    finally:
        await runtime.stop()
