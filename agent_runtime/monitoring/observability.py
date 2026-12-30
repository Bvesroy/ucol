"""Observability metrics collection and external integration hooks for Phase 2."""

from __future__ import annotations

import json
import logging
from collections.abc import Sequence
from typing import Any, Protocol, runtime_checkable

from agent_runtime.execution.schemas import (
    ExecutionMetricsReport,
    ExecutionResult,
    ExecutionSession,
)
from agent_runtime.monitoring.watchdog import WatchdogAlert

logger = logging.getLogger(__name__)

_FAILURE_VERDICTS = {"VERIFICATION_FAILED", "INSUFFICIENT_EVIDENCE"}


class MetricsCollector:
    """Collects execution, recovery, QA, utilization, tool, and resource metrics."""

    def __init__(self) -> None:
        self.total_executions: int = 0
        self.successful_executions: int = 0
        self.failed_executions: int = 0
        self.recovery_count: int = 0
        self.verification_failures: int = 0
        self._durations: list[float] = []
        self._active_sessions: dict[str, dict[str, str]] = {}
        self.worker_utilization: dict[str, dict[str, Any]] = {}
        self.sandbox_utilization: dict[str, dict[str, Any]] = {}
        self.tool_usage: dict[str, int] = {}
        self.resource_consumption: dict[str, Any] = {
            "total_cpu_cores_requested": 0.0,
            "total_ram_mb_requested": 0,
            "total_disk_mb_requested": 0,
            "peak_cpu_cores": 0.0,
            "peak_ram_mb": 0,
            "peak_disk_mb": 0,
            "sessions": {},
        }

    def _ensure_worker_bucket(self, worker_key: str) -> dict[str, Any]:
        return self.worker_utilization.setdefault(
            worker_key,
            {
                "executions": 0,
                "active": 0,
                "failures": 0,
                "total_duration_sec": 0.0,
            },
        )

    def _ensure_sandbox_bucket(self, sandbox_key: str) -> dict[str, Any]:
        return self.sandbox_utilization.setdefault(
            sandbox_key,
            {
                "executions": 0,
                "active": 0,
                "failures": 0,
                "total_duration_sec": 0.0,
            },
        )

    def record_execution_start(
        self,
        session: ExecutionSession,
        required_tools: Sequence[str] | None = None,
        resource_requirements: dict[str, Any] | None = None,
    ) -> None:
        """Record the start of an execution session."""
        worker_key = session.worker_type or "unknown"
        sandbox_key = session.sandbox_id or session.provider or "unknown"

        self._active_sessions[session.session_id] = {
            "worker_key": worker_key,
            "sandbox_key": sandbox_key,
        }

        worker_bucket = self._ensure_worker_bucket(worker_key)
        worker_bucket["active"] += 1

        sandbox_bucket = self._ensure_sandbox_bucket(sandbox_key)
        sandbox_bucket["active"] += 1

        for tool in required_tools or []:
            self.record_tool_usage(tool, count=1)

        if resource_requirements:
            self.record_resource_consumption(
                cpu_cores=float(resource_requirements.get("cpu_cores", 0.0) or 0.0),
                ram_mb=int(resource_requirements.get("ram_mb", 0) or 0),
                disk_mb=int(resource_requirements.get("disk_mb", 0) or 0),
                session_id=session.session_id,
            )

    def record_execution_result(
        self,
        result: ExecutionResult,
        worker_type: str = "",
        sandbox_id: str = "",
        tools_used: Sequence[str] | None = None,
        resource_usage: dict[str, Any] | None = None,
    ) -> None:
        """Record the completion outcome and utilization of an execution."""
        self.total_executions += 1
        if result.status == "succeeded":
            self.successful_executions += 1
        else:
            self.failed_executions += 1

        self._durations.append(max(0.0, float(result.duration_sec)))

        active_info = self._active_sessions.pop(result.session_id, {})
        worker_key = worker_type or active_info.get("worker_key", "unknown")
        sandbox_key = sandbox_id or active_info.get("sandbox_key", "unknown")

        worker_bucket = self._ensure_worker_bucket(worker_key)
        worker_bucket["executions"] += 1
        worker_bucket["active"] = max(0, worker_bucket["active"] - (1 if active_info else 0))
        worker_bucket["total_duration_sec"] += max(0.0, float(result.duration_sec))
        if result.status != "succeeded":
            worker_bucket["failures"] += 1

        sandbox_bucket = self._ensure_sandbox_bucket(sandbox_key)
        sandbox_bucket["executions"] += 1
        sandbox_bucket["active"] = max(0, sandbox_bucket["active"] - (1 if active_info else 0))
        sandbox_bucket["total_duration_sec"] += max(0.0, float(result.duration_sec))
        if result.status != "succeeded":
            sandbox_bucket["failures"] += 1

        for tool in tools_used or []:
            self.record_tool_usage(tool, count=1)

        if resource_usage:
            self.record_resource_consumption(
                cpu_cores=float(resource_usage.get("cpu_cores", 0.0) or 0.0),
                ram_mb=int(resource_usage.get("ram_mb", 0) or 0),
                disk_mb=int(resource_usage.get("disk_mb", 0) or 0),
                session_id=result.session_id,
            )

    def record_recovery(self, action: str = "", category: str = "") -> None:
        """Increment the recovery counter."""
        self.recovery_count += 1

    def record_verification(self, verdict: str) -> None:
        """Record a QA verification verdict."""
        if verdict in _FAILURE_VERDICTS:
            self.verification_failures += 1

    def record_tool_usage(self, tool_name: str, count: int = 1) -> None:
        """Increment usage count for a tool."""
        if not tool_name or count <= 0:
            return
        self.tool_usage[tool_name] = self.tool_usage.get(tool_name, 0) + count

    def record_resource_consumption(
        self,
        cpu_cores: float = 0.0,
        ram_mb: int = 0,
        disk_mb: int = 0,
        session_id: str = "",
    ) -> None:
        """Record resource consumption and update totals and peaks."""
        self.resource_consumption["total_cpu_cores_requested"] += max(0.0, cpu_cores)
        self.resource_consumption["total_ram_mb_requested"] += max(0, ram_mb)
        self.resource_consumption["total_disk_mb_requested"] += max(0, disk_mb)

        self.resource_consumption["peak_cpu_cores"] = max(
            self.resource_consumption["peak_cpu_cores"], max(0.0, cpu_cores)
        )
        self.resource_consumption["peak_ram_mb"] = max(
            self.resource_consumption["peak_ram_mb"], max(0, ram_mb)
        )
        self.resource_consumption["peak_disk_mb"] = max(
            self.resource_consumption["peak_disk_mb"], max(0, disk_mb)
        )
        if session_id:
            self.resource_consumption["sessions"][session_id] = {
                "cpu_cores": cpu_cores,
                "ram_mb": ram_mb,
                "disk_mb": disk_mb,
            }

    @property
    def average_duration_sec(self) -> float:
        """Return mean execution duration in seconds."""
        if not self._durations:
            return 0.0
        return sum(self._durations) / len(self._durations)

    def export_report(self) -> ExecutionMetricsReport:
        """Export aggregated metrics as an ExecutionMetricsReport model."""
        return ExecutionMetricsReport(
            total_executions=self.total_executions,
            successful_executions=self.successful_executions,
            failed_executions=self.failed_executions,
            recovery_count=self.recovery_count,
            verification_failures=self.verification_failures,
            average_duration_sec=round(self.average_duration_sec, 4),
            worker_utilization=dict(self.worker_utilization),
            sandbox_utilization=dict(self.sandbox_utilization),
            tool_usage=dict(self.tool_usage),
        )

    def export_dict(self) -> dict[str, Any]:
        """Export metrics including resource consumption as a machine-readable dict."""
        payload = self.export_report().model_dump()
        payload["resource_consumption"] = dict(self.resource_consumption)
        return payload

    def export_json(self, indent: int = 2) -> str:
        """Export metrics including resource consumption as a JSON string."""
        return json.dumps(self.export_dict(), indent=indent, default=str)


@runtime_checkable
class ExternalIntegrationHook(Protocol):
    """Protocol for optional external workflow/issue-tracker integrations (Plane, n8n)."""

    name: str

    def on_task_started(
        self, task_id: str, metadata: dict[str, Any] | None = None
    ) -> None:
        """Notify external system when a task starts."""

    def on_task_completed(
        self,
        task_id: str,
        result: ExecutionResult,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        """Notify external system when a task finishes."""

    def on_alert(self, alert: WatchdogAlert) -> None:
        """Forward a watchdog alert to an external system."""

    def on_metrics_snapshot(self, report: ExecutionMetricsReport) -> None:
        """Publish an aggregated metrics snapshot to an external system."""


class NullPlaneHook:
    """No-op Plane integration adapter used when Plane integration is disabled."""

    name: str = "plane"
    enabled: bool = False

    def on_task_started(
        self, task_id: str, metadata: dict[str, Any] | None = None
    ) -> None:
        logger.debug("NullPlaneHook.on_task_started skipped for task_id=%s", task_id)

    def on_task_completed(
        self,
        task_id: str,
        result: ExecutionResult,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        logger.debug(
            "NullPlaneHook.on_task_completed skipped for task_id=%s status=%s",
            task_id,
            result.status,
        )

    def on_alert(self, alert: WatchdogAlert) -> None:
        logger.debug(
            "NullPlaneHook.on_alert skipped for alert_type=%s task_id=%s",
            alert.alert_type,
            alert.task_id,
        )

    def on_metrics_snapshot(self, report: ExecutionMetricsReport) -> None:
        logger.debug(
            "NullPlaneHook.on_metrics_snapshot skipped total_executions=%d",
            report.total_executions,
        )


class NullN8nHook:
    """No-op n8n webhook/workflow integration adapter used when n8n is disabled."""

    name: str = "n8n"
    enabled: bool = False

    def on_task_started(
        self, task_id: str, metadata: dict[str, Any] | None = None
    ) -> None:
        logger.debug("NullN8nHook.on_task_started skipped for task_id=%s", task_id)

    def on_task_completed(
        self,
        task_id: str,
        result: ExecutionResult,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        logger.debug(
            "NullN8nHook.on_task_completed skipped for task_id=%s status=%s",
            task_id,
            result.status,
        )

    def on_alert(self, alert: WatchdogAlert) -> None:
        logger.debug(
            "NullN8nHook.on_alert skipped for alert_type=%s task_id=%s",
            alert.alert_type,
            alert.task_id,
        )

    def on_metrics_snapshot(self, report: ExecutionMetricsReport) -> None:
        logger.debug(
            "NullN8nHook.on_metrics_snapshot skipped total_executions=%d",
            report.total_executions,
        )
