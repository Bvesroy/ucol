"""Phase 2 tests for secret redaction, permission policy, worker failures, timeouts, and checkpoint recovery."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import pytest
from sqlalchemy.orm import Session

from app.models.execution import ExecutionSessionModel
from app.models.task import Task
from app.providers.base import ExecutionOutput, SandboxProviderAdapter
from app.schemas.execution import (
    ApprovalFlags,
    CapabilityStatus,
    ExecutionStatus,
    ExecutionTask,
    OperationClass,
    RecoveryEligibility,
    ResourceRequirements,
    SandboxProfile,
    ToolPermission,
    WorkerType,
)
from app.security.redaction import PermissionDeniedError, enforce_execution_policy, redact_secrets
from app.services import execution_service
from app.services.checkpoint_service import CheckpointService
from app.services.sandbox_manager import SandboxManager
from app.workers.openclaw_worker import OpenClawWorker
from app.workers.opencode_worker import OpenCodeWorker


def _make_task(**overrides) -> ExecutionTask:
    base = {
        "task_id": "task-sec-1",
        "subtask_id": "step-1",
        "idempotency_key": "idem-sec-1",
        "objective": "Run safe check",
        "instructions": "echo ok",
        "worker_type": WorkerType.SHELL,
        "working_dir": "/workspace",
        "resource_requirements": ResourceRequirements(timeout_sec=120),
    }
    base.update(overrides)
    return ExecutionTask(**base)


def _seed_task(db: Session, task_id: str = "task-sec-1") -> None:
    if db.get(Task, task_id) is None:
        db.add(Task(id=task_id, source="telegram", external_user_id="tg-sec", input_text="test"))
        db.commit()


def _mock_manager_with_execute(execute_side_effect) -> SandboxManager:
    profile = SandboxProfile(
        profile_id="smolvm:test",
        provider="smolvm",
        resource_id="test",
        os="linux",
        arch="arm64",
        cpu_cores=2,
        ram_mb=2048,
        disk_mb=10240,
        network_policy="nat",
        isolation_level="microvm",
        capabilities={
            "provision": CapabilityStatus.VERIFIED,
            "exec": CapabilityStatus.VERIFIED,
            "snapshot": CapabilityStatus.VERIFIED,
            "ssh": CapabilityStatus.UNSUPPORTED,
        },
        health_status="healthy",
        availability="available",
        cost_hint="local_free",
    )
    adapter = MagicMock(spec=SandboxProviderAdapter)
    adapter.discover.return_value = [profile]
    adapter.capabilities.return_value = profile.capabilities
    adapter.health_check.return_value = {"status": "healthy"}
    adapter.allocate.return_value = {"sandbox_id": "smolvm:test", "state": "running"}
    adapter.execute.side_effect = execute_side_effect
    adapter.collect_artifacts.return_value = []
    adapter.terminate.return_value = True
    return SandboxManager(providers={"smolvm": adapter})


# ---------------------------------------------------------------------------
# Secret redaction
# ---------------------------------------------------------------------------


def test_redact_secrets_patterns() -> None:
    raw = (
        "Authorization: Bearer super_secret_token_12345\n"
        "INSTABOX_KEY=ibk_abcdef123456\n"
        "OPENAI_API_KEY=sk-proj-1234567890abcdef\n"
        "GH_TOKEN=ghp_1234567890abcdef\n"
        "GOOGLE_API_KEY=AIzaSyDummyKey1234567890\n"
        "DATABASE_URL=https://admin:mySecretPass@db.internal:5432/app\n"
        "password=hunter2_secret\n"
    )
    redacted = redact_secrets(raw)
    for leaked in (
        "super_secret_token_12345",
        "ibk_abcdef123456",
        "sk-proj-1234567890abcdef",
        "ghp_1234567890abcdef",
        "AIzaSyDummyKey1234567890",
        "mySecretPass",
        "hunter2_secret",
    ):
        assert leaked not in redacted
    assert "[REDACTED]" in redacted


# ---------------------------------------------------------------------------
# Execution policy & permission enforcement
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "task_kwargs",
    [
        {"tool_permissions": [ToolPermission(tool_name="rm", operation_class=OperationClass.DESTRUCTIVE)]},
        {"tool_permissions": [ToolPermission(tool_name="sudo", operation_class=OperationClass.PRIVILEGED)]},
        {"tool_permissions": [ToolPermission(tool_name="gh", operation_class=OperationClass.EXTERNAL_SIDE_EFFECT)]},
        {
            "tool_permissions": [
                ToolPermission(
                    tool_name="cat",
                    operation_class=OperationClass.READ_ONLY,
                    allowed_scopes=["~/.ssh/id_rsa"],
                )
            ]
        },
        {"metadata": {"infra_change": True}},
        {"metadata": {"credential_access": True}},
        {"working_dir": "/workspace/../../etc"},
        {"working_dir": "   "},
    ],
)
def test_enforce_execution_policy_rejects_unapproved_or_traversal(task_kwargs: dict) -> None:
    task = _make_task(**task_kwargs)
    with pytest.raises(PermissionDeniedError):
        enforce_execution_policy(task)


def test_enforce_execution_policy_allows_explicitly_approved() -> None:
    task = _make_task(
        tool_permissions=[
            ToolPermission(tool_name="rm", operation_class=OperationClass.DESTRUCTIVE, requires_approval=True),
            ToolPermission(tool_name="sudo", operation_class=OperationClass.PRIVILEGED),
            ToolPermission(tool_name="gh", operation_class=OperationClass.EXTERNAL_SIDE_EFFECT),
        ],
        approval_flags=ApprovalFlags(
            destructive_approved=True,
            infra_change_approved=True,
            external_publish_approved=True,
        ),
    )
    enforce_execution_policy(task)


def test_enforce_execution_policy_rejects_out_of_bounds_timeout() -> None:
    task = _make_task(resource_requirements=ResourceRequirements(timeout_sec=3601))
    with pytest.raises(PermissionDeniedError):
        enforce_execution_policy(task)


# ---------------------------------------------------------------------------
# Timeout, worker crash, OpenClaw unsupported, OpenCode fail-closed
# ---------------------------------------------------------------------------


def test_command_timeout_sets_timed_out_status(db_session: Session) -> None:
    _seed_task(db_session)

    def exec_fn(_rid, cmd, **_kwargs):
        if cmd.startswith("mkdir -p"):
            return ExecutionOutput(exit_code=0, stdout="", stderr="", duration_sec=0.01)
        return ExecutionOutput(exit_code=124, stdout="", stderr="timed out", duration_sec=2.0, timed_out=True)

    manager = _mock_manager_with_execute(exec_fn)
    task = _make_task(idempotency_key="idem-timeout", metadata={"command": "sleep 999"})
    session, created = execution_service.submit_execution(db_session, task, manager)
    assert created is True
    assert session.status == ExecutionStatus.TIMED_OUT
    assert session.result is not None
    assert session.result.exit_code == 124


def test_openclaw_unsupported_fails_explicitly(db_session: Session) -> None:
    _seed_task(db_session)

    def exec_fn(_rid, cmd, **_kwargs):
        if cmd.startswith("command -v openclaw"):
            return ExecutionOutput(exit_code=1, stdout="", stderr="", duration_sec=0.01)
        return ExecutionOutput(exit_code=0, stdout="", stderr="", duration_sec=0.01)

    manager = _mock_manager_with_execute(exec_fn)
    task = _make_task(idempotency_key="idem-openclaw", worker_type=WorkerType.OPENCLAW)
    session, _ = execution_service.submit_execution(db_session, task, manager)
    assert session.status == ExecutionStatus.FAILED
    assert session.result is not None
    assert session.result.exit_code == 127
    assert "unsupported" in str(session.result.error).lower()


def test_opencode_without_tool_evidence_fails_closed() -> None:
    adapter = MagicMock(spec=SandboxProviderAdapter)
    adapter.capabilities.return_value = {"exec": CapabilityStatus.VERIFIED}
    adapter.collect_artifacts.return_value = []

    def exec_fn(_rid, cmd, **_kwargs):
        if cmd.startswith("mkdir -p") or cmd.startswith("command -v opencode"):
            return ExecutionOutput(exit_code=0, stdout="/usr/bin/opencode\n", stderr="", duration_sec=0.01)
        # Simulate opencode printing plain text with no tool_use/command evidence
        return ExecutionOutput(exit_code=0, stdout="I think I did it!", stderr="", duration_sec=0.1)

    adapter.execute.side_effect = exec_fn
    worker = OpenCodeWorker()
    result = worker.run(_make_task(worker_type=WorkerType.OPENCODE), adapter, "vm1", None)
    assert result.status == ExecutionStatus.FAILED
    assert "no verifiable execution evidence" in (result.error or "")


def test_worker_crash_sets_failed_and_releases_sandbox(db_session: Session) -> None:
    _seed_task(db_session)
    manager = _mock_manager_with_execute(RuntimeError("unexpected VM transport crash with sk-secret123456"))
    task = _make_task(idempotency_key="idem-crash", metadata={"command": "echo hi"})
    session, _ = execution_service.submit_execution(db_session, task, manager)
    assert session.status == ExecutionStatus.FAILED
    assert session.result is not None
    assert "sk-secret123456" not in str(session.result.error)
    assert "[REDACTED]" in str(session.result.error)
    # Reservation must be released in finally
    assert manager.release_sandbox(db_session, session.session_id) == 0


# ---------------------------------------------------------------------------
# Checkpoint, heartbeat, stale detection & recovery eligibility
# ---------------------------------------------------------------------------


def test_checkpoint_heartbeat_and_stale_detection(db_session: Session) -> None:
    _seed_task(db_session)
    old_time = datetime.now(timezone.utc) - timedelta(minutes=10)
    stale_sess = ExecutionSessionModel(
        session_id="sess-stale",
        task_id="task-sec-1",
        subtask_id="step-1",
        idempotency_key="idem-stale",
        worker_type="shell",
        status=ExecutionStatus.RUNNING.value,
        objective="obj",
        instructions="cmd",
        working_dir="/workspace",
        last_heartbeat_at=old_time,
    )
    fresh_sess = ExecutionSessionModel(
        session_id="sess-fresh",
        task_id="task-sec-1",
        subtask_id="step-2",
        idempotency_key="idem-fresh",
        worker_type="shell",
        status=ExecutionStatus.RUNNING.value,
        objective="obj",
        instructions="cmd",
        working_dir="/workspace",
        last_heartbeat_at=datetime.now(timezone.utc),
    )
    db_session.add_all([stale_sess, fresh_sess])
    db_session.commit()

    svc = CheckpointService()
    ckpt_id = svc.save_checkpoint(db_session, "sess-fresh", {"step": 2})
    assert ckpt_id.startswith("ckpt-")

    hb = svc.record_heartbeat(db_session, "sess-fresh")
    assert hb is not None

    stale = svc.detect_stale_sessions(db_session, heartbeat_timeout_sec=120)
    assert [s.session_id for s in stale] == ["sess-stale"]


def test_evaluate_recovery_all_four_outcomes() -> None:
    svc = CheckpointService()

    def _sess(status: str, meta: dict | None = None, result: dict | None = None) -> ExecutionSessionModel:
        return ExecutionSessionModel(
            session_id="s-1",
            task_id="task-sec-1",
            subtask_id="step-1",
            idempotency_key="idem-1",
            worker_type="shell",
            status=status,
            objective="obj",
            instructions="cmd",
            working_dir="/workspace",
            metadata_json=meta or {},
            result=result,
        )

    safe_task = _make_task()
    assert svc.evaluate_recovery(_sess(ExecutionStatus.FAILED.value), safe_task) == RecoveryEligibility.SAFE_TO_RETRY

    destructive_task = _make_task(
        tool_permissions=[ToolPermission(tool_name="rm", operation_class=OperationClass.DESTRUCTIVE)]
    )
    assert (
        svc.evaluate_recovery(_sess(ExecutionStatus.FAILED.value), destructive_task)
        == RecoveryEligibility.REQUIRES_MANUAL_APPROVAL
    )

    assert svc.evaluate_recovery(_sess(ExecutionStatus.SUCCEEDED.value), safe_task) == RecoveryEligibility.CANNOT_RETRY
    assert svc.evaluate_recovery(_sess(ExecutionStatus.CANCELLED.value), safe_task) == RecoveryEligibility.CANNOT_RETRY
    assert (
        svc.evaluate_recovery(_sess(ExecutionStatus.FAILED.value, meta={"attempt": 3}), safe_task, max_attempts=3)
        == RecoveryEligibility.CANNOT_RETRY
    )

    assert (
        svc.evaluate_recovery(_sess(ExecutionStatus.FAILED.value, meta={"disconnected_mid_command": True}), safe_task)
        == RecoveryEligibility.REQUIRES_VERIFICATION
    )
    assert (
        svc.evaluate_recovery(
            _sess(ExecutionStatus.FAILED.value, result={"error": "ssh broken pipe during exec"}),
            safe_task,
        )
        == RecoveryEligibility.REQUIRES_VERIFICATION
    )
    assert (
        svc.evaluate_recovery(_sess(ExecutionStatus.RUNNING.value), safe_task)
        == RecoveryEligibility.REQUIRES_VERIFICATION
    )
