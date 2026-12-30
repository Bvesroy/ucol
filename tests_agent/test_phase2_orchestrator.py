"""Comprehensive Phase 2 tests for ExecutionStore, DependencyGraphEngine, and ExecutionOrchestrator."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from agent_runtime.agents.lookup import LookupAgent
from agent_runtime.agents.planner import PlannerAgent
from agent_runtime.agents.schemas import ExecutionPlan, LookupReview, PlanTask
from agent_runtime.config import AgentRuntimeSettings
from agent_runtime.execution.schemas import Artifact, SubtaskNode
from agent_runtime.governance.permissions import PermissionDeniedError
from agent_runtime.model_router.providers import ProviderResponse
from agent_runtime.model_router.router import ModelRouter
from agent_runtime.orchestration.dag import DependencyGraphEngine
from agent_runtime.orchestration.executor import ExecutionOrchestrator
from agent_runtime.orchestration.feedback import (
    PlannerFeedbackLoop,
    ReplanLimitExceededError,
)
from agent_runtime.orchestration.store import ExecutionStore
from tests_agent.conftest import FakeLLMProvider

VALID_SHA256 = "a" * 64


def _make_two_step_plan() -> ExecutionPlan:
    return ExecutionPlan(
        objective="Build and test health endpoint",
        summary="Create route then run pytest.",
        assumptions=[],
        tasks=[
            PlanTask(
                id="T1",
                title="Write health route",
                description="Write health route",
                dependencies=[],
                required_tools=["write_file"],
                acceptance_criteria=["route created"],
            ),
            PlanTask(
                id="T2",
                title="Run tests",
                description="Run pytest on health route",
                dependencies=["T1"],
                required_tools=["run_command"],
                acceptance_criteria=["tests passed"],
            ),
        ],
        dependencies=[],
        required_tools=["write_file", "run_command"],
        risks=[],
        acceptance_criteria=["all tests passed"],
    )


def _make_mock_backend(
    *,
    sandboxes: list[dict[str, Any]] | None = None,
    session_outcomes: dict[str, list[dict[str, Any]]] | None = None,
) -> MagicMock:
    """Create a mocked BackendClient with programmable per-subtask session outcomes."""
    backend = MagicMock()
    backend.list_sandboxes = AsyncMock(
        return_value=sandboxes
        or [
            {
                "profile_id": "sbx-local-1",
                "provider": "docker",
                "os": "linux",
                "cpu_cores": 4.0,
                "ram_mb": 4096,
                "disk_mb": 8192,
                "network_policy": "restricted",
                "health_status": "healthy",
            }
        ]
    )
    backend.transition_task = AsyncMock(return_value={})
    backend.fail_task = AsyncMock(return_value={})
    backend.record_event = AsyncMock(return_value={})
    backend.cancel_execution = AsyncMock(return_value={"status": "cancelled"})

    outcomes_map = dict(session_outcomes or {})
    session_counter = {"n": 0}
    session_records: dict[str, dict[str, Any]] = {}

    async def _create_execution(exec_task: Any) -> dict[str, Any]:
        session_counter["n"] += 1
        sid = f"sess-{session_counter['n']}"
        queue = outcomes_map.get(exec_task.subtask_id, [])
        outcome = (
            queue.pop(0)
            if queue
            else {
                "status": "succeeded",
                "exit_code": 0,
                "stdout_tail": "route created; 2 tests passed",
                "logs": {"stdout": "route created\n2 tests passed\nall tests passed"},
                "artifacts": [
                    Artifact(
                        artifact_id=f"art-{sid}",
                        session_id=sid,
                        task_id=exec_task.task_id,
                        path="out/result.txt",
                        sha256=VALID_SHA256,
                        size_bytes=128,
                        preview="route created tests passed",
                        integrity_status="verified",
                        verified_sha256=VALID_SHA256,
                        verified_size_bytes=128,
                        verification_source="backend_disk_sha256",
                    ).model_dump()
                ],
                "command_results": [
                    {
                        "command": "pytest",
                        "exit_code": 0,
                        "stdout_tail": "2 passed",
                        "stderr_tail": "",
                        "duration_sec": 0.2,
                    }
                ],
            }
        )
        session_records[sid] = outcome
        return {"session_id": sid, "status": "running"}

    async def _get_execution(session_id: str) -> dict[str, Any]:
        rec = session_records[session_id]
        return {
            "session_id": session_id,
            "status": rec.get("status", "succeeded"),
            "exit_code": rec.get("exit_code"),
            "stdout_tail": rec.get("stdout_tail", ""),
            "stderr_tail": rec.get("stderr_tail", ""),
            "command_results": rec.get("command_results", []),
            "artifacts": rec.get("artifacts", []),
            "error": rec.get("error"),
            "checkpoint_id": rec.get("checkpoint_id"),
            "duration_sec": rec.get("duration_sec", 0.1),
        }

    async def _get_execution_events(session_id: str) -> list[dict[str, Any]]:
        return session_records[session_id].get("events", [])

    async def _get_execution_logs(session_id: str) -> dict[str, Any]:
        return session_records[session_id].get("logs", {})

    async def _get_execution_artifacts(session_id: str) -> list[dict[str, Any]]:
        return session_records[session_id].get("artifacts", [])

    backend.create_execution = AsyncMock(side_effect=_create_execution)
    backend.get_execution = AsyncMock(side_effect=_get_execution)
    backend.get_execution_events = AsyncMock(side_effect=_get_execution_events)
    backend.get_execution_logs = AsyncMock(side_effect=_get_execution_logs)
    backend.get_execution_artifacts = AsyncMock(side_effect=_get_execution_artifacts)
    return backend


# ---------------------------------------------------------------------------
# 1. ExecutionStore persistence tests
# ---------------------------------------------------------------------------


def test_execution_store_runs_idempotency_subtasks_checkpoints_gates_audit_polls(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "phase2.db"
    plan = _make_two_step_plan()

    with ExecutionStore(db_path) as store:
        # Run creation & idempotency
        run1 = store.create_or_get_run(
            task_id="task-1",
            plan=plan,
            status="pending",
            owner_user_id="111222",
            idempotency_key="idem-task-1",
        )
        run2 = store.create_or_get_run(
            task_id="task-1-dup",
            plan=plan,
            status="running",
            owner_user_id="111222",
            idempotency_key="idem-task-1",
        )
        assert run2["task_id"] == "task-1"
        assert run1["plan"]["objective"] == plan.objective

        updated_run = store.update_run_status("task-1", "running", replan_count=1)
        assert updated_run["status"] == "running"
        assert updated_run["replan_count"] == 1

        # Subtasks & checkpoints
        nodes = DependencyGraphEngine.decompose_plan("task-1", plan)
        store.upsert_subtasks("task-1", nodes)

        ready = store.get_ready_subtasks("task-1", max_concurrent=4)
        assert [n.subtask_id for n in ready] == ["T1"]

        store.update_subtask_status(
            "task-1",
            "T1",
            "completed",
            assigned_worker_id="worker-coding-default",
            sandbox_id="sbx-1",
            session_id="sess-1",
            attempt_count=1,
        )
        saved_cp = store.save_checkpoint("task-1", "T1", "cp-001")
        assert saved_cp.checkpoint_id == "cp-001"
        assert store.get_subtask("task-1", "T1").status == "completed"

        ready_after = store.get_ready_subtasks("task-1", max_concurrent=4)
        assert [n.subtask_id for n in ready_after] == ["T2"]

        # Approval gates
        gate = store.create_approval_gate(
            gate_id="gate-1",
            task_id="task-1",
            subtask_id="T2",
            operation_class="destructive",
            requested_permissions={"tools": ["rm"]},
        )
        assert gate["status"] == "pending"
        assert len(store.list_pending_approvals("task-1")) == 1

        resolved = store.resolve_approval_gate("gate-1", "approved", "111222")
        assert resolved["status"] == "approved"
        assert resolved["decided_by"] == "111222"
        assert store.list_pending_approvals("task-1") == []

        # Audit log
        row_id = store.record_audit(
            task_id="task-1",
            actor="111222",
            action="approval_gate_resolved",
            subtask_id="T2",
            details={"gate_id": "gate-1"},
        )
        assert row_id >= 1
        audit_entries = store.get_audit_log("task-1")
        assert len(audit_entries) == 1
        assert audit_entries[0]["details"]["gate_id"] == "gate-1"

        # Telegram polls
        poll = store.save_telegram_poll(
            poll_id="poll-99",
            chat_id=111222,
            task_id="task-1",
            subtask_id="T2",
            poll_type="approval",
            options=["Approve", "Reject"],
        )
        assert poll["selected_option"] is None
        resolved_poll = store.resolve_telegram_poll("poll-99", "Approve")
        assert resolved_poll["selected_option"] == "Approve"
        assert store.get_telegram_poll("poll-99")["options"] == ["Approve", "Reject"]


# ---------------------------------------------------------------------------
# 2. DependencyGraphEngine tests
# ---------------------------------------------------------------------------


def test_dag_sequential_and_parallel_waves() -> None:
    plan = ExecutionPlan(
        objective="Parallel build",
        summary="Fan-out and fan-in",
        tasks=[
            PlanTask(id="T1", title="Init", description="Init", dependencies=[]),
            PlanTask(id="T2", title="Lint", description="Lint", dependencies=["T1"]),
            PlanTask(id="T3", title="Unit", description="Unit", dependencies=["T1"]),
            PlanTask(
                id="T4",
                title="Package",
                description="Package",
                dependencies=["T2", "T3"],
            ),
        ],
    )
    nodes = DependencyGraphEngine.decompose_plan("task-dag", plan)
    waves = DependencyGraphEngine.topological_waves(nodes)
    assert [[n.subtask_id for n in wave] for wave in waves] == [
        ["T1"],
        ["T2", "T3"],
        ["T4"],
    ]


def test_dag_cycle_and_missing_dependency_detection() -> None:
    cyclic = [
        SubtaskNode(subtask_id="A", task_id="t", title="A", dependencies=["B"]),
        SubtaskNode(subtask_id="B", task_id="t", title="B", dependencies=["A"]),
    ]
    with pytest.raises(ValueError, match="Cycle detected"):
        DependencyGraphEngine.validate_dag(cyclic)

    self_dep = [
        SubtaskNode(subtask_id="A", task_id="t", title="A", dependencies=["A"]),
    ]
    with pytest.raises(ValueError, match="cannot depend on itself"):
        DependencyGraphEngine.validate_dag(self_dep)

    missing_dep = [
        SubtaskNode(subtask_id="A", task_id="t", title="A", dependencies=["MISSING"]),
    ]
    with pytest.raises(ValueError, match="missing subtask"):
        DependencyGraphEngine.validate_dag(missing_dep)


def test_dag_conditional_execution_and_concurrency_cap() -> None:
    nodes = [
        SubtaskNode(
            subtask_id="T1",
            task_id="t",
            title="T1",
            status="completed",
        ),
        SubtaskNode(
            subtask_id="T2",
            task_id="t",
            title="T2",
            dependencies=["T1"],
            condition_expr="T1.status == 'completed' and env == 'prod'",
        ),
        SubtaskNode(
            subtask_id="T3",
            task_id="t",
            title="T3",
            dependencies=["T1"],
            condition_expr="T1.status == 'failed' or skip_t3",
        ),
        SubtaskNode(
            subtask_id="T4",
            task_id="t",
            title="T4",
            dependencies=["T1"],
            condition_expr="not disabled",
        ),
    ]

    eligible = DependencyGraphEngine.get_eligible_subtasks(
        nodes,
        completed_ids={"T1"},
        running_ids=set(),
        max_concurrent=1,
        context={"env": "prod", "skip_t3": False, "disabled": False},
    )
    assert [n.subtask_id for n in eligible] == ["T2"]

    eligible_all = DependencyGraphEngine.get_eligible_subtasks(
        nodes,
        completed_ids={"T1"},
        running_ids=set(),
        max_concurrent=4,
        context={"env": "prod", "skip_t3": False, "disabled": False},
    )
    assert [n.subtask_id for n in eligible_all] == ["T2", "T4"]


# ---------------------------------------------------------------------------
# 3. ExecutionOrchestrator end-to-end tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_orchestrator_end_to_end_verified_success(
    make_settings: Callable[..., AgentRuntimeSettings],
    tmp_path: Path,
) -> None:
    settings = make_settings(max_concurrent_executions=2)
    backend = _make_mock_backend()
    notifications: list[tuple[str, dict[str, Any]]] = []

    with ExecutionStore(tmp_path / "orch_ok.db") as store:
        orchestrator = ExecutionOrchestrator(
            settings=settings,
            backend_client=backend,
            store=store,
            notifier=lambda event_type, payload: notifications.append(
                (event_type, payload)
            ),
        )
        result = await orchestrator.start_execution(
            task_id="task-ok",
            owner_user_id="111222",
            plan=_make_two_step_plan(),
            poll_interval_sec=0.0,
        )

        assert result["status"] == "completed"
        assert all(s["status"] == "completed" for s in result["subtasks"])
        assert result["metrics"]["total_executions"] == 2
        assert result["metrics"]["successful_executions"] == 2
        assert result["metrics"]["verification_failures"] == 0
        event_names = [e[0] for e in notifications]
        assert "task_started" in event_names
        assert "task_completed" in event_names
        backend.transition_task.assert_any_await(
            "task-ok", "completed", reason="All subtasks verified"
        )


@pytest.mark.asyncio
async def test_orchestrator_approval_gate_pause_and_resume(
    make_settings: Callable[..., AgentRuntimeSettings],
    tmp_path: Path,
) -> None:
    settings = make_settings()
    backend = _make_mock_backend()
    plan = ExecutionPlan(
        objective="Delete temporary build cache",
        summary="Run destructive cleanup",
        tasks=[
            PlanTask(
                id="T1",
                title="Clean cache",
                description="Clean cache",
                dependencies=[],
                required_tools=["run_command"],
                acceptance_criteria=["tests passed"],
            )
        ],
    )

    with ExecutionStore(tmp_path / "orch_gate.db") as store:
        store.init_db()
        nodes = DependencyGraphEngine.decompose_plan("task-gate", plan)
        # Mark subtask as destructive so PermissionManager requires explicit approval.
        nodes[0] = nodes[0].model_copy(update={"operation_class": "destructive"})
        store.create_or_get_run(
            task_id="task-gate",
            plan=plan,
            status="pending",
            owner_user_id="111222",
        )
        store.upsert_subtasks("task-gate", nodes)

        orchestrator = ExecutionOrchestrator(
            settings=settings,
            backend_client=backend,
            store=store,
        )
        paused = await orchestrator.start_execution(
            task_id="task-gate",
            owner_user_id="111222",
            plan=plan,
            poll_interval_sec=0.0,
        )
        assert paused["status"] == "awaiting_approval"
        assert len(paused["pending_approvals"]) == 1
        gate_id = paused["pending_approvals"][0]["gate_id"]

        await orchestrator.approve_gate(
            gate_id=gate_id,
            approved=True,
            decided_by="111222",
        )
        resumed = await orchestrator.start_execution(
            task_id="task-gate",
            owner_user_id="111222",
            plan=plan,
            poll_interval_sec=0.0,
        )
        assert resumed["status"] == "completed"
        assert resumed["subtasks"][0]["status"] == "completed"


@pytest.mark.asyncio
async def test_orchestrator_cancel_execution_and_ownership(
    make_settings: Callable[..., AgentRuntimeSettings],
    tmp_path: Path,
) -> None:
    settings = make_settings()
    backend = _make_mock_backend()
    plan = _make_two_step_plan()

    with ExecutionStore(tmp_path / "orch_cancel.db") as store:
        store.init_db()
        nodes = DependencyGraphEngine.decompose_plan("task-cancel", plan)
        nodes[0] = nodes[0].model_copy(
            update={
                "status": "running",
                "session_id": "sess-active-1",
                "assigned_worker_id": "worker-coding-default",
            }
        )
        store.create_or_get_run(
            task_id="task-cancel",
            plan=plan,
            status="running",
            owner_user_id="111222",
        )
        store.upsert_subtasks("task-cancel", nodes)

        orchestrator = ExecutionOrchestrator(
            settings=settings,
            backend_client=backend,
            store=store,
        )

        # Non-owner operator cannot cancel
        with pytest.raises(PermissionDeniedError):
            await orchestrator.cancel_execution(
                task_id="task-cancel",
                user_id="999999",
                role="operator",
            )

        cancelled = await orchestrator.cancel_execution(
            task_id="task-cancel",
            user_id="111222",
            role="operator",
        )
        assert cancelled["status"] == "cancelled"
        assert cancelled["cancelled_sessions"] == ["sess-active-1"]
        backend.cancel_execution.assert_awaited_once_with("sess-active-1")
        assert store.get_run("task-cancel")["status"] == "cancelled"


@pytest.mark.asyncio
async def test_orchestrator_recovery_retry_and_bounded_replanning(
    make_settings: Callable[..., AgentRuntimeSettings],
    tmp_path: Path,
) -> None:
    settings = make_settings(
        max_execution_retries=2,
        retry_base_delay_sec=0.0,
        max_replan_cycles=1,
    )
    plan = _make_two_step_plan()

    # T1 succeeds; T2 fails once with transient network error (retried),
    # then fails again (exhausts retry budget -> triggers replanning),
    # then T2_v2 in replanned plan succeeds.
    backend = _make_mock_backend(
        session_outcomes={
            "T2": [
                {
                    "status": "failed",
                    "exit_code": 1,
                    "error": "connection reset by peer",
                    "logs": {"stderr": "connection reset"},
                    "artifacts": [],
                    "command_results": [],
                },
                {
                    "status": "failed",
                    "exit_code": 1,
                    "error": "connection reset by peer",
                    "logs": {"stderr": "connection reset again"},
                    "artifacts": [],
                    "command_results": [],
                },
            ]
        }
    )

    replanned = ExecutionPlan(
        objective="Build and test health endpoint",
        summary="Use offline test runner",
        tasks=[
            PlanTask(
                id="T2_v2",
                title="Run offline tests",
                description="Run offline pytest",
                dependencies=["T1"],
                required_tools=["run_command"],
                acceptance_criteria=["tests passed"],
            )
        ],
    )
    approved_review = LookupReview(
        verdict="approved",
        missing_requirements=[],
        risks=[],
        unverified_assumptions=[],
        suggestions=[],
    )

    fake_provider = FakeLLMProvider(
        "ollama",
        responses=[
            ProviderResponse(
                content=replanned.model_dump_json(),
                provider="ollama",
                model="qwen2.5:7b",
            ),
            ProviderResponse(
                content=approved_review.model_dump_json(),
                provider="ollama",
                model="qwen2.5:7b",
            ),
        ],
    )
    router = ModelRouter(settings, ollama_provider=fake_provider)
    feedback_loop = PlannerFeedbackLoop(
        planner=PlannerAgent(router),
        lookup=LookupAgent(router),
        settings=settings,
    )

    with ExecutionStore(tmp_path / "orch_replan.db") as store:
        orchestrator = ExecutionOrchestrator(
            settings=settings,
            backend_client=backend,
            store=store,
            feedback_loop=feedback_loop,
        )
        result = await orchestrator.start_execution(
            task_id="task-replan",
            owner_user_id="111222",
            plan=plan,
            poll_interval_sec=0.0,
        )

        assert result["status"] == "completed"
        subtask_ids = [s["subtask_id"] for s in result["subtasks"]]
        # Completed T1 must be preserved alongside replanned T2_v2
        assert "T1" in subtask_ids
        assert "T2_v2" in subtask_ids
        assert result["metrics"]["recovery_count"] >= 2
        assert store.get_run("task-replan")["replan_count"] == 1

        # Verify PlannerFeedbackLoop enforces max_replan_cycles bound
        with pytest.raises(ReplanLimitExceededError):
            await feedback_loop.replan_after_failure(
                user_request="test",
                original_plan=plan,
                failed_subtask=SubtaskNode(
                    subtask_id="T2", task_id="task-replan", title="Run tests"
                ),
                completed_subtasks=[],
                error_summary="boom",
                redacted_logs={},
                max_replan_cycles=1,
                current_replan_count=1,
            )
