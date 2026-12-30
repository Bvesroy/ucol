"""Comprehensive Phase 2 tests for Watchdog, ExecutionMonitor, MetricsCollector, RecoveryManager, and IndependentQAAgent."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from agent_runtime.execution.schemas import (
    Artifact,
    CommandResult,
    ExecutionEvent,
    ExecutionMetricsReport,
    ExecutionResult,
    ExecutionSession,
    SandboxProfile,
    SubtaskNode,
)
from agent_runtime.monitoring.observability import (
    MetricsCollector,
    NullN8nHook,
    NullPlaneHook,
)
from agent_runtime.monitoring.watchdog import ExecutionMonitor, Watchdog
from agent_runtime.qa.verifier import IndependentQAAgent
from agent_runtime.recovery.manager import RecoveryManager

VALID_SHA256 = "b" * 64


# ---------------------------------------------------------------------------
# 1. ExecutionMonitor & Watchdog tests
# ---------------------------------------------------------------------------


def test_execution_monitor_tracks_telemetry_snapshot() -> None:
    monitor = ExecutionMonitor()
    start = datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
    session = ExecutionSession(
        session_id="sess-1",
        task_id="task-1",
        subtask_id="T1",
        status="running",
        started_at=start,
    )
    monitor.register_session(session)
    monitor.record_heartbeat("sess-1", start + timedelta(seconds=10))
    monitor.record_event(
        ExecutionEvent(
            id="ev-1",
            session_id="sess-1",
            task_id="task-1",
            event_type="command_completed",
            message="ok",
            created_at=start + timedelta(seconds=15),
        )
    )
    monitor.record_command_outcome(
        "sess-1",
        CommandResult(command="pytest", exit_code=0, duration_sec=0.5),
    )
    monitor.record_sandbox_health(
        "sess-1",
        SandboxProfile(profile_id="sbx-1", provider="docker", health_status="healthy"),
    )

    snap = monitor.get_session_snapshot("sess-1", now=start + timedelta(seconds=20))
    assert snap["duration_sec"] == 20.0
    assert snap["progress_event_count"] == 1
    assert snap["command_count"] == 1
    assert snap["error_count"] == 0
    assert snap["sandbox_health"]["profile_id"] == "sbx-1"


def test_watchdog_detects_stalled_lost_sandbox_timeout_and_missing_artifacts() -> None:
    wd = Watchdog(
        heartbeat_timeout_sec=30.0,
        lost_worker_timeout_sec=90.0,
        task_timeout_sec=120.0,
        max_consecutive_failures=2,
        progress_stall_timeout_sec=45.0,
    )
    start = datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)

    # Stalled worker (heartbeat overdue > 30s, < 90s)
    stalled_sess = ExecutionSession(
        session_id="s-stalled",
        task_id="t1",
        subtask_id="T1",
        status="running",
        started_at=start,
        last_heartbeat_at=start + timedelta(seconds=10),
    )
    stalled_alerts = wd.inspect_session(
        stalled_sess, now=start + timedelta(seconds=50)
    )
    assert any(a.alert_type == "stalled_worker" for a in stalled_alerts)

    # Lost worker (heartbeat > 90s old)
    lost_alerts = wd.inspect_session(
        stalled_sess, now=start + timedelta(seconds=110)
    )
    assert any(a.alert_type == "lost_worker" for a in lost_alerts)

    # Timeout exceeded (> 120s)
    timeout_alerts = wd.inspect_session(
        stalled_sess, now=start + timedelta(seconds=150)
    )
    assert any(a.alert_type == "timeout_exceeded" for a in timeout_alerts)

    # Unresponsive sandbox
    unhealthy_sbx = SandboxProfile(
        profile_id="sbx-bad", provider="docker", health_status="unhealthy"
    )
    sbx_alerts = wd.inspect_session(
        stalled_sess,
        sandbox_profile=unhealthy_sbx,
        now=start + timedelta(seconds=20),
    )
    assert any(a.alert_type == "unresponsive_sandbox" for a in sbx_alerts)

    # Missing artifacts & silence never treated as success
    completed_silent = ExecutionSession(
        session_id="s-silent",
        task_id="t1",
        subtask_id="T2",
        status="completed",
        started_at=start,
    )
    silent_alerts = wd.inspect_session(
        completed_silent,
        expected_artifacts=["dist/app.whl"],
        now=start + timedelta(seconds=5),
    )
    alert_types = {a.alert_type for a in silent_alerts}
    assert "inconsistent_state" in alert_types
    assert "missing_artifacts" in alert_types


def test_watchdog_detect_deadlocks() -> None:
    wd = Watchdog()
    nodes = [
        SubtaskNode(subtask_id="A", task_id="t1", title="A", dependencies=["B"]),
        SubtaskNode(subtask_id="B", task_id="t1", title="B", dependencies=["A"]),
    ]
    cycle_alerts = wd.detect_deadlocks(subtasks=nodes)
    assert any("Dependency cycle detected" in a.message for a in cycle_alerts)

    blocked_nodes = [
        SubtaskNode(
            subtask_id="T1", task_id="t1", title="T1", status="failed"
        ),
        SubtaskNode(
            subtask_id="T2",
            task_id="t1",
            title="T2",
            status="pending",
            dependencies=["T1"],
        ),
    ]
    blocked_alerts = wd.detect_deadlocks(subtasks=blocked_nodes)
    assert any("blocked by failed/cancelled" in a.message for a in blocked_alerts)


# ---------------------------------------------------------------------------
# 2. MetricsCollector tests
# ---------------------------------------------------------------------------


def test_metrics_collector_generates_execution_metrics_report() -> None:
    mc = MetricsCollector()
    s1 = ExecutionSession(
        session_id="sess-1",
        task_id="task-1",
        subtask_id="T1",
        sandbox_id="sbx-1",
        worker_type="coding",
        status="running",
    )
    mc.record_execution_start(
        s1,
        required_tools=["write_file", "pytest"],
        resource_requirements={"cpu_cores": 2.0, "ram_mb": 1024, "disk_mb": 2048},
    )
    mc.record_execution_result(
        ExecutionResult(
            session_id="sess-1",
            task_id="task-1",
            status="succeeded",
            exit_code=0,
            duration_sec=2.5,
        ),
        worker_type="coding",
        sandbox_id="sbx-1",
    )
    mc.record_recovery(action="retry", category="transient_network")
    mc.record_verification("VERIFICATION_FAILED")
    mc.record_verification("VERIFIED_SUCCESS")

    report = mc.export_report()
    assert isinstance(report, ExecutionMetricsReport)
    assert report.total_executions == 1
    assert report.successful_executions == 1
    assert report.failed_executions == 0
    assert report.recovery_count == 1
    assert report.verification_failures == 1
    assert report.average_duration_sec == 2.5
    assert report.tool_usage["write_file"] == 1
    assert report.worker_utilization["coding"]["executions"] == 1
    assert report.sandbox_utilization["sbx-1"]["executions"] == 1

    # Null external hooks operate as safe no-ops
    NullPlaneHook().on_metrics_snapshot(report)
    NullN8nHook().on_metrics_snapshot(report)


# ---------------------------------------------------------------------------
# 3. RecoveryManager tests
# ---------------------------------------------------------------------------


def test_recovery_manager_safety_gates_checkpoint_resume_and_backoff() -> None:
    rm = RecoveryManager()

    # Never auto-retry destructive or external_side_effect
    destructive = SubtaskNode(
        subtask_id="T1",
        task_id="task-1",
        title="Drop table",
        operation_class="destructive",
    )
    d_decision = rm.evaluate_failure(destructive, error="connection reset", attempt_count=0)
    assert d_decision.action == "escalate"
    assert d_decision.backoff_seconds == 0.0

    external = SubtaskNode(
        subtask_id="T2",
        task_id="task-1",
        title="Send email",
        operation_class="external_side_effect",
    )
    e_decision = rm.evaluate_failure(external, error="timeout", attempt_count=0)
    assert e_decision.action == "escalate"

    # Never auto-retry permission_denied or partial transactions
    perm_node = SubtaskNode(
        subtask_id="T3",
        task_id="task-1",
        title="Write",
        operation_class="reversible",
    )
    assert (
        rm.evaluate_failure(perm_node, error="403 Forbidden").action == "escalate"
    )
    assert (
        rm.evaluate_failure(perm_node, error="partial transaction half-written").action
        == "escalate"
    )

    # Checkpoint resume on sandbox_unresponsive / worker_crash / timeout
    cp_node = SubtaskNode(
        subtask_id="T4",
        task_id="task-1",
        title="Run build",
        operation_class="reversible",
        checkpoint_id="cp-42",
    )
    resume_decision = rm.evaluate_failure(
        cp_node,
        error="sandbox unresponsive",
        attempt_count=1,
        max_retries=3,
        base_delay_sec=2.0,
    )
    assert resume_decision.action == "reallocate_and_resume"
    assert resume_decision.checkpoint_id == "cp-42"
    assert resume_decision.backoff_seconds == 4.0  # 2.0 * (2**1)

    # Exhausted retries -> replan
    exhausted = rm.evaluate_failure(
        cp_node,
        error="connection reset",
        attempt_count=3,
        max_retries=3,
    )
    assert exhausted.action == "replan"


# ---------------------------------------------------------------------------
# 4. IndependentQAAgent tests
# ---------------------------------------------------------------------------


def test_independent_qa_agent_verdicts() -> None:
    qa = IndependentQAAgent()
    subtask = SubtaskNode(
        subtask_id="T1",
        task_id="task-1",
        title="Build & test",
        acceptance_criteria=["tests passed", "dist/app.whl created"],
    )

    # 1. Worker claims succeeded with ZERO evidence -> INSUFFICIENT_EVIDENCE
    empty_result = ExecutionResult(
        session_id="s1",
        task_id="task-1",
        status="succeeded",
        exit_code=None,
    )
    insufficient = qa.verify_subtask(
        SubtaskNode(subtask_id="T1", task_id="task-1", title="No criteria"),
        empty_result,
        logs={},
        artifacts=[],
    )
    assert insufficient.verdict == "INSUFFICIENT_EVIDENCE"

    # 2. Bad exit code -> VERIFICATION_FAILED
    bad_exit = ExecutionResult(
        session_id="s2",
        task_id="task-1",
        status="succeeded",
        exit_code=1,
    )
    failed_exit = qa.verify_subtask(subtask, bad_exit, logs={}, artifacts=[])
    assert failed_exit.verdict == "VERIFICATION_FAILED"
    assert "exit_code:1" in failed_exit.checks_failed

    # 3. Missing expected artifact -> VERIFICATION_FAILED
    good_exit_no_art = ExecutionResult(
        session_id="s3",
        task_id="task-1",
        status="succeeded",
        exit_code=0,
        command_results=[CommandResult(command="pytest", exit_code=0)],
    )
    missing_art = qa.verify_subtask(
        subtask,
        good_exit_no_art,
        logs={"stdout": "3 tests passed"},
        artifacts=[],
        expected_workspace_files={"dist/app.whl": VALID_SHA256},
    )
    assert missing_art.verdict == "VERIFICATION_FAILED"
    assert "missing_expected_file:dist/app.whl" in missing_art.checks_failed

    # 4. Full concrete evidence -> VERIFIED_SUCCESS
    valid_art = Artifact(
        artifact_id="art-1",
        session_id="s4",
        task_id="task-1",
        path="dist/app.whl",
        sha256=VALID_SHA256,
        size_bytes=2048,
        preview="wheel built",
        integrity_status="verified",
        verified_sha256=VALID_SHA256,
        verified_size_bytes=2048,
        verification_source="backend_disk_sha256",
    )
    full_result = ExecutionResult(
        session_id="s4",
        task_id="task-1",
        status="succeeded",
        exit_code=0,
        command_results=[CommandResult(command="pytest", exit_code=0)],
        artifacts=[valid_art],
    )
    verified = qa.verify_subtask(
        subtask,
        full_result,
        logs={"stdout": "3 tests passed\ndist/app.whl created"},
        artifacts=[valid_art],
        expected_workspace_files={"dist/app.whl": VALID_SHA256},
    )
    assert verified.verdict == "VERIFIED_SUCCESS"
    assert verified.checks_failed == []
    assert verified.missing_requirements == []
