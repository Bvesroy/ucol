"""Execution monitoring and watchdog inspection for Phase 2 sessions."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Literal

from pydantic import BaseModel, Field

from agent_runtime.execution.schemas import (
    Artifact,
    CommandResult,
    ExecutionEvent,
    ExecutionResult,
    ExecutionSession,
    SandboxProfile,
    SubtaskNode,
)

AlertType = Literal[
    "stalled_worker",
    "lost_worker",
    "unresponsive_sandbox",
    "repeated_failures",
    "timeout_exceeded",
    "missing_artifacts",
    "inconsistent_state",
]

AlertSeverity = Literal["info", "warning", "error", "critical"]

_ACTIVE_STATUSES = {"pending", "ready", "running", "awaiting_approval"}
_TERMINAL_SUCCESS_STATUSES = {"completed", "succeeded"}
_TERMINAL_FAILURE_STATUSES = {"failed", "cancelled", "timed_out"}
_HEALTHY_SANDBOX_STATUSES = {"healthy", "ok", "ready"}
_FAILURE_EVENT_TYPES = {
    "command_failed",
    "error",
    "failure",
    "task_failed",
    "subtask_failed",
    "worker_error",
}
_SANDBOX_ERROR_EVENT_TYPES = {
    "sandbox_unresponsive",
    "sandbox_error",
    "sandbox_timeout",
    "sandbox_lost",
}


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


class WatchdogAlert(BaseModel):
    """Structured alert emitted when execution monitoring detects an anomaly."""

    alert_type: AlertType
    task_id: str
    subtask_id: str = ""
    session_id: str = ""
    severity: AlertSeverity = "warning"
    message: str
    detected_at: datetime = Field(default_factory=_utc_now)
    metadata: dict[str, Any] = Field(default_factory=dict)


@dataclass
class _SessionState:
    session_id: str
    task_id: str
    subtask_id: str = ""
    status: str = "pending"
    started_at: datetime | None = None
    last_heartbeat_at: datetime | None = None
    last_progress_at: datetime | None = None
    progress_events: list[ExecutionEvent] = field(default_factory=list)
    command_results: list[CommandResult] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    artifacts: list[Artifact] = field(default_factory=list)
    sandbox_health: dict[str, Any] = field(default_factory=dict)
    duration_sec: float | None = None


class ExecutionMonitor:
    """Tracks heartbeats, duration, progress events, command outcomes, sandbox health, errors, and artifacts."""

    def __init__(self) -> None:
        self._sessions: dict[str, _SessionState] = {}

    def _get_or_create(
        self,
        session_id: str,
        task_id: str = "",
        subtask_id: str = "",
    ) -> _SessionState:
        state = self._sessions.get(session_id)
        if state is None:
            state = _SessionState(
                session_id=session_id,
                task_id=task_id,
                subtask_id=subtask_id,
            )
            self._sessions[session_id] = state
        else:
            if task_id and not state.task_id:
                state.task_id = task_id
            if subtask_id and not state.subtask_id:
                state.subtask_id = subtask_id
        return state

    def register_session(self, session: ExecutionSession) -> None:
        """Register or update tracked state from an ExecutionSession."""
        state = self._get_or_create(
            session.session_id,
            task_id=session.task_id,
            subtask_id=session.subtask_id,
        )
        state.status = session.status
        if session.started_at is not None:
            state.started_at = _ensure_utc(session.started_at)
        if session.last_heartbeat_at is not None:
            state.last_heartbeat_at = _ensure_utc(session.last_heartbeat_at)

    def record_heartbeat(
        self, session_id: str, timestamp: datetime | None = None
    ) -> None:
        """Record a worker heartbeat for a session."""
        state = self._get_or_create(session_id)
        state.last_heartbeat_at = _ensure_utc(timestamp or _utc_now())

    def record_event(self, event: ExecutionEvent) -> None:
        """Record an ExecutionEvent and update progress/error/artifact tracking."""
        state = self._get_or_create(event.session_id, task_id=event.task_id)
        event_time = _ensure_utc(event.created_at or _utc_now())
        event_type = event.event_type.lower()

        if event_type == "heartbeat":
            state.last_heartbeat_at = event_time
            return

        state.progress_events.append(event)
        state.last_progress_at = event_time

        if event_type in _FAILURE_EVENT_TYPES and event.message:
            state.errors.append(event.message)

    def record_command_outcome(
        self, session_id: str, command_result: CommandResult
    ) -> None:
        """Record the outcome of a command executed in a session."""
        state = self._get_or_create(session_id)
        state.command_results.append(command_result)
        if command_result.exit_code != 0:
            err = command_result.stderr_tail or f"exit_code={command_result.exit_code}"
            state.errors.append(f"{command_result.command}: {err}")

    def record_sandbox_health(
        self,
        session_id: str,
        sandbox_profile: SandboxProfile,
        resource_usage: dict[str, Any] | None = None,
    ) -> None:
        """Record sandbox health status and optional resource usage metrics."""
        state = self._get_or_create(session_id)
        state.sandbox_health = {
            "profile_id": sandbox_profile.profile_id,
            "provider": sandbox_profile.provider,
            "health_status": sandbox_profile.health_status,
            "resource_usage": dict(resource_usage or {}),
            "recorded_at": _utc_now().isoformat(),
        }

    def record_error(self, session_id: str, error: str) -> None:
        """Record an error message for a session."""
        if not error:
            return
        state = self._get_or_create(session_id)
        state.errors.append(error)

    def record_artifact(self, session_id: str, artifact: Artifact) -> None:
        """Record a produced artifact for a session."""
        state = self._get_or_create(session_id, task_id=artifact.task_id)
        state.artifacts.append(artifact)

    def record_result(self, result: ExecutionResult) -> None:
        """Record final ExecutionResult telemetry for a session."""
        state = self._get_or_create(result.session_id, task_id=result.task_id)
        state.status = result.status
        state.duration_sec = result.duration_sec
        for cmd in result.command_results:
            self.record_command_outcome(result.session_id, cmd)
        for artifact in result.artifacts:
            self.record_artifact(result.session_id, artifact)
        if result.error:
            state.errors.append(result.error)

    def get_duration_sec(
        self, session_id: str, now: datetime | None = None
    ) -> float:
        """Return recorded or elapsed duration in seconds for a session."""
        state = self._sessions.get(session_id)
        if state is None:
            return 0.0
        if state.duration_sec is not None:
            return state.duration_sec
        if state.started_at is None:
            return 0.0
        current = _ensure_utc(now or _utc_now())
        return max(0.0, (current - state.started_at).total_seconds())

    def get_session_snapshot(
        self, session_id: str, now: datetime | None = None
    ) -> dict[str, Any]:
        """Return a serializable snapshot of tracked telemetry for a session."""
        state = self._sessions.get(session_id)
        if state is None:
            return {}
        return {
            "session_id": state.session_id,
            "task_id": state.task_id,
            "subtask_id": state.subtask_id,
            "status": state.status,
            "duration_sec": self.get_duration_sec(session_id, now=now),
            "last_heartbeat_at": (
                state.last_heartbeat_at.isoformat() if state.last_heartbeat_at else None
            ),
            "last_progress_at": (
                state.last_progress_at.isoformat() if state.last_progress_at else None
            ),
            "progress_event_count": len(state.progress_events),
            "command_count": len(state.command_results),
            "error_count": len(state.errors),
            "artifact_count": len(state.artifacts),
            "sandbox_health": dict(state.sandbox_health),
        }

    def clear_session(self, session_id: str) -> None:
        """Remove tracked state for a session."""
        self._sessions.pop(session_id, None)


class Watchdog:
    """Inspects execution sessions and DAG state for stalls, crashes, deadlocks, and missing evidence."""

    def __init__(
        self,
        heartbeat_timeout_sec: float = 30.0,
        lost_worker_timeout_sec: float | None = None,
        task_timeout_sec: float = 300.0,
        max_consecutive_failures: int = 3,
        progress_stall_timeout_sec: float | None = None,
    ) -> None:
        self.heartbeat_timeout_sec = heartbeat_timeout_sec
        self.lost_worker_timeout_sec = (
            lost_worker_timeout_sec
            if lost_worker_timeout_sec is not None
            else heartbeat_timeout_sec * 3.0
        )
        self.task_timeout_sec = task_timeout_sec
        self.max_consecutive_failures = max_consecutive_failures
        self.progress_stall_timeout_sec = (
            progress_stall_timeout_sec
            if progress_stall_timeout_sec is not None
            else heartbeat_timeout_sec * 2.0
        )

    def inspect_session(
        self,
        session: ExecutionSession,
        events: Sequence[ExecutionEvent] | None = None,
        sandbox_profile: SandboxProfile | None = None,
        expected_artifacts: Sequence[str] | None = None,
        now: datetime | None = None,
        result: ExecutionResult | None = None,
    ) -> list[WatchdogAlert]:
        """Inspect a session and its events/sandbox/artifacts for health or state anomalies.

        Never interprets silence (no heartbeats, no events, no artifacts) as success.
        """
        current_time = _ensure_utc(now or _utc_now())
        event_list = list(events or [])
        expected_list = [a for a in (expected_artifacts or []) if a]
        alerts: list[WatchdogAlert] = []
        status = session.status.lower()

        def _make_alert(
            alert_type: AlertType,
            severity: AlertSeverity,
            message: str,
            metadata: dict[str, Any] | None = None,
        ) -> WatchdogAlert:
            return WatchdogAlert(
                alert_type=alert_type,
                task_id=session.task_id,
                subtask_id=session.subtask_id,
                session_id=session.session_id,
                severity=severity,
                message=message,
                detected_at=current_time,
                metadata=metadata or {},
            )

        # 1. State consistency checks
        if status == "running" and session.started_at is None:
            alerts.append(
                _make_alert(
                    "inconsistent_state",
                    "error",
                    "Session is marked 'running' but has no started_at timestamp.",
                )
            )

        if (
            session.started_at is not None
            and session.last_heartbeat_at is not None
            and _ensure_utc(session.last_heartbeat_at) < _ensure_utc(session.started_at)
        ):
            alerts.append(
                _make_alert(
                    "inconsistent_state",
                    "warning",
                    "Session last_heartbeat_at precedes started_at.",
                )
            )

        if status in _TERMINAL_SUCCESS_STATUSES and not event_list and result is None:
            alerts.append(
                _make_alert(
                    "inconsistent_state",
                    "error",
                    "Session reports completion without any execution events or result evidence.",
                )
            )

        if result is not None:
            if status in _TERMINAL_FAILURE_STATUSES and result.status == "succeeded":
                alerts.append(
                    _make_alert(
                        "inconsistent_state",
                        "error",
                        f"Session status '{session.status}' conflicts with result status 'succeeded'.",
                    )
                )
            if result.status == "succeeded" and result.exit_code not in (None, 0):
                alerts.append(
                    _make_alert(
                        "inconsistent_state",
                        "error",
                        f"Result status is 'succeeded' despite non-zero exit_code={result.exit_code}.",
                    )
                )
            if result.status == "timed_out":
                alerts.append(
                    _make_alert(
                        "timeout_exceeded",
                        "error",
                        f"Session timed out after {result.duration_sec:.1f}s.",
                    )
                )

        # 2. Timeout and heartbeat/progress checks for active sessions
        if status in _ACTIVE_STATUSES and session.started_at is not None:
            started = _ensure_utc(session.started_at)
            elapsed = (current_time - started).total_seconds()
            if elapsed > self.task_timeout_sec:
                alerts.append(
                    _make_alert(
                        "timeout_exceeded",
                        "critical",
                        f"Session exceeded task timeout ({elapsed:.1f}s > {self.task_timeout_sec:.1f}s).",
                        {"elapsed_sec": elapsed, "timeout_sec": self.task_timeout_sec},
                    )
                )

        if status == "running":
            last_hb = (
                _ensure_utc(session.last_heartbeat_at)
                if session.last_heartbeat_at is not None
                else None
            )
            for ev in event_list:
                if ev.event_type.lower() == "heartbeat" and ev.created_at is not None:
                    ev_ts = _ensure_utc(ev.created_at)
                    if last_hb is None or ev_ts > last_hb:
                        last_hb = ev_ts

            worker_alert_emitted = False
            if last_hb is not None:
                hb_age = (current_time - last_hb).total_seconds()
                if hb_age > self.lost_worker_timeout_sec:
                    alerts.append(
                        _make_alert(
                            "lost_worker",
                            "critical",
                            f"Worker heartbeat lost ({hb_age:.1f}s since last heartbeat).",
                            {"heartbeat_age_sec": hb_age},
                        )
                    )
                    worker_alert_emitted = True
                elif hb_age > self.heartbeat_timeout_sec:
                    alerts.append(
                        _make_alert(
                            "stalled_worker",
                            "error",
                            f"Worker heartbeat overdue ({hb_age:.1f}s > {self.heartbeat_timeout_sec:.1f}s).",
                            {"heartbeat_age_sec": hb_age},
                        )
                    )
                    worker_alert_emitted = True
            elif session.started_at is not None:
                since_start = (current_time - _ensure_utc(session.started_at)).total_seconds()
                if since_start > self.lost_worker_timeout_sec:
                    alerts.append(
                        _make_alert(
                            "lost_worker",
                            "critical",
                            f"No heartbeat ever received after {since_start:.1f}s of running.",
                            {"elapsed_sec": since_start},
                        )
                    )
                    worker_alert_emitted = True
                elif since_start > self.heartbeat_timeout_sec:
                    alerts.append(
                        _make_alert(
                            "stalled_worker",
                            "warning",
                            f"No heartbeat received within {self.heartbeat_timeout_sec:.1f}s of start.",
                            {"elapsed_sec": since_start},
                        )
                    )
                    worker_alert_emitted = True

            # Check progress silence even if heartbeats or no events exist
            if not worker_alert_emitted:
                progress_times = [
                    _ensure_utc(ev.created_at)
                    for ev in event_list
                    if ev.event_type.lower() != "heartbeat" and ev.created_at is not None
                ]
                ref_time = (
                    max(progress_times)
                    if progress_times
                    else (_ensure_utc(session.started_at) if session.started_at else None)
                )
                if ref_time is not None:
                    silence_sec = (current_time - ref_time).total_seconds()
                    if silence_sec > self.progress_stall_timeout_sec:
                        alerts.append(
                            _make_alert(
                                "stalled_worker",
                                "warning",
                                f"No progress events observed for {silence_sec:.1f}s.",
                                {"silence_sec": silence_sec},
                            )
                        )

        # 3. Sandbox health checks
        sandbox_unresponsive = False
        if sandbox_profile is not None:
            health = sandbox_profile.health_status.strip().lower()
            if health not in _HEALTHY_SANDBOX_STATUSES:
                sandbox_unresponsive = True
                alerts.append(
                    _make_alert(
                        "unresponsive_sandbox",
                        "critical",
                        f"Sandbox '{sandbox_profile.profile_id}' health_status is '{sandbox_profile.health_status}'.",
                        {"profile_id": sandbox_profile.profile_id, "health_status": sandbox_profile.health_status},
                    )
                )
        if not sandbox_unresponsive:
            for ev in event_list:
                if ev.event_type.lower() in _SANDBOX_ERROR_EVENT_TYPES:
                    alerts.append(
                        _make_alert(
                            "unresponsive_sandbox",
                            "error",
                            ev.message or f"Sandbox reported '{ev.event_type}'.",
                            {"event_id": ev.id},
                        )
                    )
                    break

        # 4. Repeated failure checks
        failure_count = 0
        consecutive_failures = 0
        for ev in event_list:
            ev_type = ev.event_type.lower()
            is_fail = (
                ev_type in _FAILURE_EVENT_TYPES
                or (isinstance(ev.data.get("exit_code"), int) and ev.data["exit_code"] != 0)
                or ev.data.get("failed") is True
            )
            if is_fail:
                failure_count += 1
                consecutive_failures += 1
            elif ev_type not in {"heartbeat", "log"}:
                consecutive_failures = 0

        if result is not None:
            for cmd in result.command_results:
                if cmd.exit_code != 0:
                    failure_count += 1
                    consecutive_failures += 1
                else:
                    consecutive_failures = 0

        if (
            consecutive_failures >= self.max_consecutive_failures
            or failure_count >= self.max_consecutive_failures
        ):
            alerts.append(
                _make_alert(
                    "repeated_failures",
                    "error",
                    f"Detected {failure_count} failure(s) ({consecutive_failures} consecutive).",
                    {
                        "failure_count": failure_count,
                        "consecutive_failures": consecutive_failures,
                    },
                )
            )

        # 5. Missing artifacts checks (never treat silence on expected artifacts as success)
        if expected_list and (
            status in _TERMINAL_SUCCESS_STATUSES
            or (result is not None and result.status == "succeeded")
        ):
            produced_paths: set[str] = set()
            for ev in event_list:
                path = ev.data.get("path") or ev.data.get("artifact_path")
                if isinstance(path, str) and path:
                    produced_paths.add(path)
            if result is not None:
                for art in result.artifacts:
                    if art.path:
                        produced_paths.add(art.path)
            meta_artifacts = session.metadata.get("artifacts", [])
            if isinstance(meta_artifacts, list):
                for item in meta_artifacts:
                    if isinstance(item, str) and item:
                        produced_paths.add(item)

            missing = [path for path in expected_list if path not in produced_paths]
            if missing:
                alerts.append(
                    _make_alert(
                        "missing_artifacts",
                        "error",
                        f"Expected artifacts missing: {', '.join(missing)}.",
                        {"missing_artifacts": missing},
                    )
                )

        return alerts

    def detect_deadlocks(
        self,
        sessions: Sequence[ExecutionSession] | None = None,
        subtasks: Sequence[SubtaskNode] | None = None,
        now: datetime | None = None,
    ) -> list[WatchdogAlert]:
        """Detect dependency cycles, blocked DAG states, and stalled-session deadlocks."""
        current_time = _ensure_utc(now or _utc_now())
        alerts: list[WatchdogAlert] = []
        subtask_list = list(subtasks or [])
        session_list = list(sessions or [])

        by_id = {node.subtask_id: node for node in subtask_list}

        # 1. Cycle detection in subtask dependency graph
        visit_state: dict[str, int] = {}  # 0=unvisited, 1=visiting, 2=visited
        reported_cycles: set[str] = set()

        def _dfs(node_id: str, stack: list[str]) -> None:
            visit_state[node_id] = 1
            node = by_id.get(node_id)
            if node is not None:
                for dep_id in node.dependencies:
                    if dep_id not in by_id:
                        continue
                    dep_state = visit_state.get(dep_id, 0)
                    if dep_state == 1:
                        cycle_start = stack.index(dep_id) if dep_id in stack else 0
                        cycle = stack[cycle_start:] + [dep_id]
                        cycle_key = "->".join(sorted(set(cycle)))
                        if cycle_key not in reported_cycles:
                            reported_cycles.add(cycle_key)
                            alerts.append(
                                WatchdogAlert(
                                    alert_type="inconsistent_state",
                                    task_id=node.task_id,
                                    subtask_id=node.subtask_id,
                                    severity="critical",
                                    message=f"Dependency cycle detected: {' -> '.join(cycle)}.",
                                    detected_at=current_time,
                                    metadata={"cycle": cycle},
                                )
                            )
                    elif dep_state == 0:
                        _dfs(dep_id, stack + [dep_id])
            visit_state[node_id] = 2

        for node in subtask_list:
            if visit_state.get(node.subtask_id, 0) == 0:
                _dfs(node.subtask_id, [node.subtask_id])

        # 2. Subtasks permanently blocked by failed/cancelled dependencies
        for node in subtask_list:
            if node.status in {"pending", "ready", "awaiting_approval"}:
                blocking = [
                    dep_id
                    for dep_id in node.dependencies
                    if dep_id in by_id and by_id[dep_id].status in {"failed", "cancelled"}
                ]
                if blocking:
                    alerts.append(
                        WatchdogAlert(
                            alert_type="inconsistent_state",
                            task_id=node.task_id,
                            subtask_id=node.subtask_id,
                            severity="error",
                            message=(
                                f"Subtask '{node.subtask_id}' is blocked by failed/cancelled "
                                f"dependencies: {', '.join(blocking)}."
                            ),
                            detected_at=current_time,
                            metadata={"blocking_dependencies": blocking},
                        )
                    )

        # 3. Starvation deadlock: pending/ready subtasks exist, nothing running, none runnable
        if subtask_list:
            running_nodes = [n for n in subtask_list if n.status == "running"]
            waiting_nodes = [n for n in subtask_list if n.status in {"pending", "ready"}]
            if waiting_nodes and not running_nodes and not alerts:
                runnable = [
                    n
                    for n in waiting_nodes
                    if all(
                        dep_id in by_id and by_id[dep_id].status == "completed"
                        for dep_id in n.dependencies
                    )
                ]
                if not runnable:
                    sample = waiting_nodes[0]
                    alerts.append(
                        WatchdogAlert(
                            alert_type="inconsistent_state",
                            task_id=sample.task_id,
                            subtask_id=sample.subtask_id,
                            severity="critical",
                            message="Execution deadlock: waiting subtasks exist with no running or runnable nodes.",
                            detected_at=current_time,
                            metadata={
                                "waiting_subtasks": [n.subtask_id for n in waiting_nodes]
                            },
                        )
                    )

        # 4. Stalled/lost running sessions blocking downstream subtasks
        downstream_map: dict[str, list[str]] = {}
        for node in subtask_list:
            for dep_id in node.dependencies:
                downstream_map.setdefault(dep_id, []).append(node.subtask_id)

        for sess in session_list:
            if sess.status.lower() == "running" and sess.subtask_id in downstream_map:
                sess_alerts = self.inspect_session(sess, now=current_time)
                for alert in sess_alerts:
                    if alert.alert_type in {"stalled_worker", "lost_worker", "timeout_exceeded"}:
                        alert.metadata["blocked_subtasks"] = downstream_map[sess.subtask_id]
                        alerts.append(alert)

        return alerts
