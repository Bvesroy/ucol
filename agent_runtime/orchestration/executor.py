"""Phase 2 ExecutionOrchestrator coordinating DAG scheduling, workers, QA, and recovery."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import inspect
import logging
from typing import Any
import uuid

from agent_runtime.agents.schemas import ExecutionPlan
from agent_runtime.api_client.backend_client import BackendClient
from agent_runtime.config import AgentRuntimeSettings, redact_secrets
from agent_runtime.execution.schemas import (
    ApprovalFlags,
    Artifact,
    CommandResult,
    ExecutionEvent,
    ExecutionResult,
    ExecutionSession,
    ExecutionTask,
    RepoEvidence,
    SandboxProfile,
    SubtaskNode,
    ToolPermission,
)
from agent_runtime.governance.permissions import (
    PermissionDeniedError,
    PermissionManager,
    Role,
)
from agent_runtime.governance.registry import ToolMCPRegistry
from agent_runtime.monitoring.observability import MetricsCollector
from agent_runtime.monitoring.watchdog import ExecutionMonitor, Watchdog
from agent_runtime.orchestration.dag import DependencyGraphEngine
from agent_runtime.orchestration.feedback import (
    PlannerFeedbackLoop,
    ReplanLimitExceededError,
)
from agent_runtime.orchestration.multi_repo import MultiRepoCoordinator
from agent_runtime.orchestration.store import ExecutionStore
from agent_runtime.qa.verifier import IndependentQAAgent
from agent_runtime.recovery.manager import RecoveryManager
from agent_runtime.workers.registry import WorkerRegistry

logger = logging.getLogger(__name__)

_TERMINAL_SESSION_STATUSES = frozenset(
    {"succeeded", "completed", "failed", "cancelled", "timed_out"}
)
_CRITICAL_ALERT_TYPES = frozenset(
    {"lost_worker", "timeout_exceeded", "unresponsive_sandbox"}
)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _parse_plan(raw_plan: Any) -> ExecutionPlan:
    if isinstance(raw_plan, ExecutionPlan):
        return raw_plan
    if isinstance(raw_plan, dict):
        return ExecutionPlan.model_validate(raw_plan)
    if isinstance(raw_plan, str):
        return ExecutionPlan.model_validate_json(raw_plan)
    raise ValueError(f"Unsupported plan type: {type(raw_plan).__name__}")


def _to_sandbox_profile(raw: dict[str, Any] | SandboxProfile) -> SandboxProfile:
    if isinstance(raw, SandboxProfile):
        return raw
    data = dict(raw)
    if "profile_id" not in data:
        data["profile_id"] = str(data.get("id") or data.get("sandbox_id") or "default")
    if "provider" not in data:
        data["provider"] = str(data.get("type") or "local")
    return SandboxProfile.model_validate(data)


def _normalize_result_status(
    status: str,
) -> str:
    lowered = status.strip().lower()
    if lowered in {"completed", "succeeded"}:
        return "succeeded"
    if lowered in {"failed", "cancelled", "timed_out"}:
        return lowered
    return "failed"


class ExecutionOrchestrator:
    """Coordinates Phase 2 subtask execution, governance, monitoring, QA, and recovery."""

    def __init__(
        self,
        settings: AgentRuntimeSettings,
        backend_client: BackendClient,
        store: ExecutionStore,
        dag_engine: DependencyGraphEngine | None = None,
        worker_registry: WorkerRegistry | None = None,
        tool_registry: ToolMCPRegistry | None = None,
        permission_manager: PermissionManager | None = None,
        monitor: ExecutionMonitor | None = None,
        watchdog: Watchdog | None = None,
        recovery_manager: RecoveryManager | None = None,
        qa_agent: IndependentQAAgent | None = None,
        feedback_loop: PlannerFeedbackLoop | None = None,
        metrics_collector: MetricsCollector | None = None,
        notifier: Any | None = None,
        multi_repo: MultiRepoCoordinator | None = None,
    ) -> None:
        self.settings = settings
        self.backend_client = backend_client
        self.store = store
        self.dag_engine = dag_engine or DependencyGraphEngine()
        self.worker_registry = worker_registry or WorkerRegistry()
        self.tool_registry = tool_registry or ToolMCPRegistry(settings=settings)
        self.permission_manager = permission_manager or PermissionManager()
        self.monitor = monitor or ExecutionMonitor()
        self.watchdog = watchdog or Watchdog(
            heartbeat_timeout_sec=settings.watchdog_heartbeat_timeout_sec,
            task_timeout_sec=settings.watchdog_task_timeout_sec,
        )
        self.recovery_manager = recovery_manager or RecoveryManager()
        self.qa_agent = qa_agent or IndependentQAAgent()
        self.feedback_loop = feedback_loop
        self.metrics_collector = metrics_collector or MetricsCollector()
        self.notifier = notifier
        self.multi_repo = multi_repo or MultiRepoCoordinator()

    # ------------------------------------------------------------------
    # Public orchestration API
    # ------------------------------------------------------------------

    async def start_execution(
        self,
        *,
        task_id: str,
        owner_user_id: str,
        plan: ExecutionPlan | None = None,
        auto_approve: bool = False,
        accept_partial: bool = False,
        poll_interval_sec: float = 0.1,
        repo_branches: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Execute or resume a task DAG through scheduling, execution, QA, and recovery."""
        self.store.init_db()

        resolved_plan, user_request = await self._load_plan_and_request(task_id, plan)
        existing_run = self.store.get_run(task_id)
        existing_subtasks = self.store.list_subtasks(task_id)

        if existing_run is not None and existing_subtasks:
            self.store.update_run_status(task_id, "running")
            nodes = existing_subtasks
        else:
            nodes = self.dag_engine.decompose_plan(task_id, resolved_plan)
            self.dag_engine.validate_dag(nodes)
            self.store.create_or_get_run(
                task_id=task_id,
                plan=resolved_plan,
                status="running",
                owner_user_id=owner_user_id,
            )
            self.store.upsert_subtasks(task_id, nodes)

        resolved_repo_branches = self._extract_repo_branches(
            task_id=task_id,
            plan=resolved_plan,
            nodes=nodes,
            explicit_repo_branches=repo_branches,
        )
        allocations: dict[str, dict[str, Any]] = {}
        if resolved_repo_branches:
            await self.multi_repo.validate_repositories(
                list(resolved_repo_branches.keys()),
                self.backend_client,
            )
            allocations = await self.multi_repo.allocate_task_workspaces(
                task_id,
                resolved_repo_branches,
                self.backend_client,
                max_concurrent=self.settings.max_concurrent_executions,
            )
            nodes = self._bind_subtask_workspaces(nodes, allocations)
            self.store.upsert_subtasks(task_id, nodes)
            await self._emit_notification(
                "environment_allocated",
                task_id,
                {
                    "task_id": task_id,
                    "repo_ids": list(allocations.keys()),
                    "workspace_ids": {
                        rid: str(
                            alloc.get("workspace_id") or alloc.get("id") or ""
                        )
                        for rid, alloc in allocations.items()
                    },
                },
            )

        await self._emit_notification(
            "task_started",
            task_id,
            {
                "task_id": task_id,
                "owner_user_id": owner_user_id,
                "subtask_count": len(self.store.list_subtasks(task_id)),
            },
        )
        await self._safe_transition_task(task_id, "executing", "Execution started")

        subtask_evidence: dict[str, dict[str, Any]] = {}
        final_status = "running"
        while True:
            run = self.store.get_run(task_id)
            if run is not None and run["status"] == "cancelled":
                final_status = "cancelled"
                break

            nodes = self.store.list_subtasks(task_id)
            if not nodes:
                final_status = "completed"
                self.store.update_run_status(task_id, final_status)
                break

            if all(n.status in {"completed", "skipped"} for n in nodes):
                final_status = "completed"
                self.store.update_run_status(task_id, final_status)
                break

            eligible = self.store.get_ready_subtasks(
                task_id, max_concurrent=self.settings.max_concurrent_executions
            )
            if not eligible:
                has_awaiting = any(n.status == "awaiting_approval" for n in nodes)
                has_running = any(n.status == "running" for n in nodes)
                if has_awaiting and not has_running:
                    final_status = "awaiting_approval"
                    self.store.update_run_status(task_id, final_status)
                    break
                if not has_running:
                    final_status = (
                        "cancelled"
                        if any(n.status == "cancelled" for n in nodes)
                        and not any(n.status == "failed" for n in nodes)
                        else "failed"
                    )
                    self.store.update_run_status(task_id, final_status)
                    break
                await asyncio.sleep(poll_interval_sec)
                continue

            to_run: list[tuple[SubtaskNode, list[ToolPermission], ApprovalFlags]] = []
            for subtask in eligible:
                task_perms = self._build_task_permissions(subtask)
                approval_flags = self._build_approval_flags(
                    task_id=task_id,
                    subtask=subtask,
                    owner_user_id=owner_user_id,
                    auto_approve=auto_approve,
                )

                needs_approval, reason = self.permission_manager.requires_explicit_approval(
                    subtask.operation_class,
                    task_perms,
                    approval_flags,
                )
                if needs_approval:
                    gate_id = f"gate-{task_id}-{subtask.subtask_id}-{uuid.uuid4().hex[:8]}"
                    self.store.create_approval_gate(
                        gate_id=gate_id,
                        task_id=task_id,
                        subtask_id=subtask.subtask_id,
                        operation_class=subtask.operation_class,
                        requested_permissions={
                            "tools": [p.model_dump() for p in task_perms],
                            "reason": reason,
                        },
                    )
                    self.store.update_subtask_status(
                        task_id, subtask.subtask_id, "awaiting_approval"
                    )
                    await self._emit_notification(
                        "approval_required",
                        task_id,
                        {
                            "task_id": task_id,
                            "subtask_id": subtask.subtask_id,
                            "gate_id": gate_id,
                            "operation_class": subtask.operation_class,
                            "reason": reason,
                        },
                    )
                    continue

                to_run.append((subtask, task_perms, approval_flags))

            if not to_run:
                continue

            current_plan = _parse_plan(
                (self.store.get_run(task_id) or {}).get("plan") or resolved_plan
            )
            await asyncio.gather(
                *[
                    self._execute_subtask(
                        task_id=task_id,
                        subtask=subtask,
                        task_permissions=task_perms,
                        approval_flags=approval_flags,
                        plan=current_plan,
                        user_request=user_request,
                        accept_partial=accept_partial,
                        poll_interval_sec=poll_interval_sec,
                        subtask_evidence=subtask_evidence,
                    )
                    for subtask, task_perms, approval_flags in to_run
                ]
            )

        multi_repo_qa_report: dict[str, Any] | None = None
        repo_evidence_models: dict[str, RepoEvidence] = {}
        if final_status == "completed" and allocations:
            qa_report, repo_evidence_models = await self._verify_multi_repo_task(
                task_id=task_id,
                nodes=self.store.list_subtasks(task_id),
                allocations=allocations,
                expected_repo_branches=resolved_repo_branches,
                subtask_evidence=subtask_evidence,
            )
            multi_repo_qa_report = qa_report.model_dump()
            self.metrics_collector.record_verification(qa_report.verdict)
            if qa_report.verdict != "VERIFIED_SUCCESS" and not (
                qa_report.verdict == "VERIFIED_PARTIAL" and accept_partial
            ):
                final_status = "failed"
                self.store.update_run_status(task_id, final_status)
                await self._emit_notification(
                    "verification_failed",
                    task_id,
                    {
                        "task_id": task_id,
                        "verdict": qa_report.verdict,
                        "checks_failed": qa_report.checks_failed,
                        "evidence_summary": qa_report.evidence_summary,
                    },
                )

        if final_status == "completed":
            await self._emit_notification(
                "task_completed",
                task_id,
                {
                    "task_id": task_id,
                    "status": final_status,
                    "metrics": self.metrics_collector.export_dict(),
                },
            )
            await self._safe_transition_task(task_id, "completed", "All subtasks verified")
        elif final_status == "failed":
            await self._safe_fail_task(task_id, "One or more subtasks failed")

        response: dict[str, Any] = {
            "task_id": task_id,
            "status": final_status,
            "subtasks": [s.model_dump() for s in self.store.list_subtasks(task_id)],
            "pending_approvals": self.store.list_pending_approvals(task_id),
            "metrics": self.metrics_collector.export_dict(),
        }
        if repo_evidence_models:
            response["repo_evidence"] = {
                rid: ev.model_dump() for rid, ev in repo_evidence_models.items()
            }
        if multi_repo_qa_report is not None:
            response["multi_repo_qa_report"] = multi_repo_qa_report
        return response

    async def approve_gate(
        self,
        *,
        gate_id: str,
        approved: bool,
        decided_by: str,
    ) -> dict[str, Any]:
        """Resolve an approval gate and unblock or cancel the gated subtask."""
        self.store.init_db()
        status = "approved" if approved else "rejected"
        gate = self.store.resolve_approval_gate(
            gate_id=gate_id,
            status=status,
            decided_by=decided_by,
        )
        task_id = gate["task_id"]
        subtask_id = gate.get("subtask_id")

        self.store.record_audit(
            task_id=task_id,
            actor=decided_by,
            action="approval_gate_resolved",
            subtask_id=subtask_id,
            details={"gate_id": gate_id, "approved": approved, "status": status},
        )

        if subtask_id:
            if approved:
                self.store.update_subtask_status(task_id, subtask_id, "ready")
            else:
                self.store.update_subtask_status(
                    task_id,
                    subtask_id,
                    "cancelled",
                    error=f"Approval rejected by {decided_by}",
                )

        return gate

    async def cancel_execution(
        self,
        *,
        task_id: str,
        user_id: str,
        role: Role | None = None,
    ) -> dict[str, Any]:
        """Verify ownership, cancel active backend sessions, and mark run cancelled."""
        self.store.init_db()
        run = self.store.get_run(task_id)
        if run is None:
            raise KeyError(f"Execution run not found: {task_id}")

        allowed, reason = self.permission_manager.verify_session_ownership(
            user_id,
            run.get("owner_user_id") or "",
            role=role,
        )
        if not allowed:
            raise PermissionDeniedError(reason)

        cancelled_sessions: list[str] = []
        for subtask in self.store.list_subtasks(task_id):
            if subtask.status in {"completed", "skipped", "cancelled"}:
                continue
            if subtask.session_id and subtask.status == "running":
                try:
                    await self.backend_client.cancel_execution(subtask.session_id)
                    cancelled_sessions.append(subtask.session_id)
                except Exception as exc:  # pragma: no cover - defensive
                    logger.warning(
                        "Failed to cancel session %s: %s",
                        subtask.session_id,
                        redact_secrets(str(exc), self.settings),
                    )
            if subtask.assigned_worker_id:
                try:
                    self.worker_registry.release_session(subtask.assigned_worker_id)
                except Exception:
                    pass
            self.store.update_subtask_status(
                task_id,
                subtask.subtask_id,
                "cancelled",
                error=f"Cancelled by {user_id}",
            )

        self.store.update_run_status(task_id, "cancelled")
        await self._emit_notification(
            "task_cancelled",
            task_id,
            {
                "task_id": task_id,
                "cancelled_by": user_id,
                "cancelled_sessions": cancelled_sessions,
            },
        )
        return {
            "task_id": task_id,
            "status": "cancelled",
            "cancelled_sessions": cancelled_sessions,
        }

    async def retry_task(
        self,
        *,
        task_id: str,
        user_id: str,
        role: Role | None = None,
        auto_approve: bool = False,
    ) -> dict[str, Any]:
        """Verify ownership, reset failed/cancelled subtasks, and re-run execution."""
        self.store.init_db()
        run = self.store.get_run(task_id)
        if run is None:
            raise KeyError(f"Execution run not found: {task_id}")

        allowed, reason = self.permission_manager.verify_session_ownership(
            user_id,
            run.get("owner_user_id") or "",
            role=role,
        )
        if not allowed:
            raise PermissionDeniedError(reason)

        for subtask in self.store.list_subtasks(task_id):
            if subtask.status in {"failed", "cancelled"}:
                self.store.update_subtask_status(
                    task_id,
                    subtask.subtask_id,
                    "pending",
                    error="",
                )

        self.store.update_run_status(task_id, "running")
        plan = _parse_plan(run["plan"]) if run.get("plan") else None
        owner_id = run.get("owner_user_id") or user_id
        return await self.start_execution(
            task_id=task_id,
            owner_user_id=owner_id,
            plan=plan,
            auto_approve=auto_approve,
        )

    async def get_task_execution_status(self, *, task_id: str) -> dict[str, Any]:
        """Return current run status, subtasks, pending approvals, and metrics."""
        self.store.init_db()
        run = self.store.get_run(task_id)
        if run is None:
            raise KeyError(f"Execution run not found: {task_id}")

        subtasks = self.store.list_subtasks(task_id)
        pending_approvals = self.store.list_pending_approvals(task_id)
        return {
            "task_id": task_id,
            "status": run["status"],
            "owner_user_id": run.get("owner_user_id"),
            "replan_count": run.get("replan_count", 0),
            "subtasks": [s.model_dump() for s in subtasks],
            "pending_approvals": pending_approvals,
            "metrics": self.metrics_collector.export_dict(),
        }

    async def get_task_logs(self, *, task_id: str) -> dict[str, Any]:
        """Aggregate backend session logs and orchestrator audit logs for a task."""
        self.store.init_db()
        subtasks = self.store.list_subtasks(task_id)
        sessions: dict[str, Any] = {}
        for subtask in subtasks:
            if not subtask.session_id:
                continue
            try:
                sessions[subtask.session_id] = await self.backend_client.get_execution_logs(
                    subtask.session_id
                )
            except Exception as exc:
                sessions[subtask.session_id] = {
                    "error": redact_secrets(str(exc), self.settings)
                }

        return {
            "task_id": task_id,
            "sessions": sessions,
            "audit_log": self.store.get_audit_log(task_id),
        }

    async def get_task_artifacts(self, *, task_id: str) -> list[dict[str, Any]]:
        """Collect deduplicated artifacts across all execution sessions of a task."""
        self.store.init_db()
        subtasks = self.store.list_subtasks(task_id)
        seen: set[tuple[str, str]] = set()
        collected: list[dict[str, Any]] = []

        for subtask in subtasks:
            if not subtask.session_id:
                continue
            try:
                items = await self.backend_client.get_execution_artifacts(subtask.session_id)
            except Exception as exc:
                logger.warning(
                    "Failed to fetch artifacts for session %s: %s",
                    subtask.session_id,
                    redact_secrets(str(exc), self.settings),
                )
                continue
            for item in items:
                key = (str(item.get("artifact_id", "")), str(item.get("path", "")))
                if key not in seen:
                    seen.add(key)
                    collected.append(item)

        return collected

    # ------------------------------------------------------------------
    # Internal execution & recovery helpers
    # ------------------------------------------------------------------

    async def _load_plan_and_request(
        self, task_id: str, plan: ExecutionPlan | None
    ) -> tuple[ExecutionPlan, str]:
        if plan is not None:
            return plan, plan.objective

        task_data = await self.backend_client.get_task(task_id)
        raw_plan = (
            task_data.get("plan")
            or task_data.get("execution_plan")
            or task_data.get("plan_json")
        )
        if raw_plan is None:
            raise ValueError(f"Task '{task_id}' has no execution plan")
        parsed = _parse_plan(raw_plan)
        user_request = str(
            task_data.get("input_text")
            or task_data.get("raw_input")
            or task_data.get("title")
            or parsed.objective
        )
        return parsed, user_request

    @staticmethod
    def _build_task_permissions(subtask: SubtaskNode) -> list[ToolPermission]:
        requires_approval = subtask.operation_class in {
            "privileged",
            "destructive",
            "external_side_effect",
        }
        return [
            ToolPermission(
                tool_name=tool_name,
                operation_class=subtask.operation_class,
                requires_approval=requires_approval,
            )
            for tool_name in subtask.required_tools
        ]

    def _build_approval_flags(
        self,
        *,
        task_id: str,
        subtask: SubtaskNode,
        owner_user_id: str,
        auto_approve: bool,
    ) -> ApprovalFlags:
        if auto_approve:
            return ApprovalFlags(
                require_user_approval=False,
                allow_network=True,
                allow_destructive_commands=(subtask.operation_class == "destructive"),
                approved_by=f"auto:{owner_user_id}",
                approved_at=_utc_now(),
            )

        # Check if this subtask already has an approved gate in the audit log.
        if subtask.status == "ready":
            for entry in reversed(self.store.get_audit_log(task_id)):
                if (
                    entry.get("action") == "approval_gate_resolved"
                    and entry.get("subtask_id") == subtask.subtask_id
                    and entry.get("details", {}).get("approved") is True
                ):
                    return ApprovalFlags(
                        require_user_approval=False,
                        allow_network=True,
                        allow_destructive_commands=(
                            subtask.operation_class == "destructive"
                        ),
                        approved_by=str(entry.get("actor") or owner_user_id),
                        approved_at=_utc_now(),
                    )

        return ApprovalFlags(
            require_user_approval=self.dag_engine.requires_manual_approval(subtask),
            allow_network=False,
            allow_destructive_commands=False,
        )

    async def _select_sandbox(self) -> SandboxProfile:
        raw_sandboxes = await self.backend_client.list_sandboxes()
        profiles = [_to_sandbox_profile(item) for item in raw_sandboxes]
        healthy = [p for p in profiles if p.health_status != "unhealthy"]
        if not healthy:
            raise RuntimeError("No healthy execution sandbox available")
        return healthy[0]

    async def _execute_subtask(
        self,
        *,
        task_id: str,
        subtask: SubtaskNode,
        task_permissions: list[ToolPermission],
        approval_flags: ApprovalFlags,
        plan: ExecutionPlan,
        user_request: str,
        accept_partial: bool,
        poll_interval_sec: float,
        subtask_evidence: dict[str, dict[str, Any]] | None = None,
    ) -> None:
        worker_id: str | None = None
        session_id: str | None = None

        try:
            sandbox = await self._select_sandbox()
            worker, scoped_perms = self.worker_registry.select_worker(
                subtask,
                sandbox=sandbox,
                required_permissions=task_permissions,
            )
            validated_perms = self.permission_manager.validate_worker_permissions(
                scoped_perms,
                task_permissions,
                approval_flags,
            )

            attempt = subtask.attempt_count + 1
            exec_task = ExecutionTask(
                task_id=task_id,
                subtask_id=subtask.subtask_id,
                plan_id=task_id,
                step_id=subtask.subtask_id,
                objective=plan.objective,
                instructions=subtask.description or subtask.title,
                runtime_type=subtask.runtime_type,
                required_tools=list(subtask.required_tools),
                tool_permissions=validated_perms,
                resource_requirements=worker.resource_requirements,
                approval_flags=approval_flags,
                idempotency_key=(
                    subtask.idempotency_key
                    or f"{task_id}:{subtask.subtask_id}:attempt:{attempt}"
                ),
                checkpoint_id=subtask.checkpoint_id,
                workspace_id=subtask.workspace_id or None,
                repo_id=subtask.repo_id or None,
            )

            session_data = await self.backend_client.create_execution(exec_task)
            session_id = str(
                session_data.get("session_id") or session_data.get("id") or ""
            )
            if not session_id:
                raise RuntimeError("Backend create_execution did not return session_id")

            worker_id = worker.worker_id
            self.worker_registry.assign_session(worker_id, session_id)
            self.store.update_subtask_status(
                task_id,
                subtask.subtask_id,
                "running",
                assigned_worker_id=worker_id,
                sandbox_id=sandbox.profile_id,
                session_id=session_id,
                attempt_count=attempt,
            )

            session = ExecutionSession(
                session_id=session_id,
                task_id=task_id,
                subtask_id=subtask.subtask_id,
                sandbox_id=sandbox.profile_id,
                provider=sandbox.provider,
                worker_type=worker.worker_type,
                status=str(session_data.get("status") or "running"),
                started_at=_utc_now(),
                checkpoint_id=subtask.checkpoint_id,
            )
            self.monitor.register_session(session)
            self.metrics_collector.record_execution_start(
                session,
                required_tools=subtask.required_tools,
                resource_requirements=worker.resource_requirements.model_dump(),
            )

            await self._emit_notification(
                "environment_allocated",
                task_id,
                {
                    "task_id": task_id,
                    "subtask_id": subtask.subtask_id,
                    "sandbox_id": sandbox.profile_id,
                    "provider": sandbox.provider,
                },
            )
            await self._emit_notification(
                "worker_started",
                task_id,
                {
                    "task_id": task_id,
                    "subtask_id": subtask.subtask_id,
                    "worker_id": worker_id,
                    "session_id": session_id,
                },
            )

            exec_data = await self._poll_session(
                task_id=task_id,
                subtask_id=subtask.subtask_id,
                session=session,
                sandbox=sandbox,
                poll_interval_sec=poll_interval_sec,
            )

            result = self._build_execution_result(task_id, session_id, exec_data)
            raw_logs = await self.backend_client.get_execution_logs(session_id)
            logs = (
                raw_logs
                if isinstance(raw_logs, dict)
                else {"output": "" if raw_logs is None else str(raw_logs)}
            )
            raw_artifacts = await self.backend_client.get_execution_artifacts(session_id)
            artifacts = [Artifact.model_validate(a) for a in raw_artifacts]

            self.monitor.record_result(result)
            self.metrics_collector.record_execution_result(
                result,
                worker_type=worker.worker_type,
                sandbox_id=sandbox.profile_id,
                tools_used=subtask.required_tools,
            )

            await self._emit_notification(
                "verification_started",
                task_id,
                {
                    "task_id": task_id,
                    "subtask_id": subtask.subtask_id,
                    "session_id": session_id,
                },
            )
            qa_report = self.qa_agent.verify_subtask(
                subtask, result, logs, artifacts
            )
            self.metrics_collector.record_verification(qa_report.verdict)

            if subtask_evidence is not None:
                subtask_evidence[subtask.subtask_id] = {
                    "repo_id": subtask.repo_id,
                    "workspace_id": subtask.workspace_id,
                    "result": result,
                    "logs": logs,
                    "artifacts": artifacts,
                    "acceptance_criteria": list(subtask.acceptance_criteria),
                }

            if qa_report.verdict == "VERIFIED_SUCCESS" or (
                qa_report.verdict == "VERIFIED_PARTIAL" and accept_partial
            ):
                self.store.update_subtask_status(
                    task_id,
                    subtask.subtask_id,
                    "completed",
                    session_id=session_id,
                )
                return

            error_msg = result.error or qa_report.evidence_summary
            await self._handle_failure(
                task_id=task_id,
                subtask_id=subtask.subtask_id,
                session_id=session_id,
                error=error_msg,
                result=result,
                logs=logs,
                qa_verdict=qa_report.verdict,
                plan=plan,
                user_request=user_request,
            )

        except Exception as exc:
            error_msg = redact_secrets(str(exc), self.settings)
            logger.exception(
                "Subtask %s/%s failed with exception: %s",
                task_id,
                subtask.subtask_id,
                error_msg,
            )
            await self._handle_failure(
                task_id=task_id,
                subtask_id=subtask.subtask_id,
                session_id=session_id,
                error=error_msg,
                result=None,
                logs={},
                qa_verdict=None,
                plan=plan,
                user_request=user_request,
            )
        finally:
            if worker_id is not None and session_id is not None:
                try:
                    self.worker_registry.release_session(worker_id, session_id)
                except Exception:
                    pass

    async def _poll_session(
        self,
        *,
        task_id: str,
        subtask_id: str,
        session: ExecutionSession,
        sandbox: SandboxProfile,
        poll_interval_sec: float,
    ) -> dict[str, Any]:
        seen_event_ids: set[str] = set()
        collected_events: list[ExecutionEvent] = []

        while True:
            exec_data = await self.backend_client.get_execution(session.session_id)
            raw_events = await self.backend_client.get_execution_events(
                session.session_id
            )

            for raw_ev in raw_events:
                ev = ExecutionEvent.model_validate(raw_ev)
                if ev.id not in seen_event_ids:
                    seen_event_ids.add(ev.id)
                    collected_events.append(ev)
                    self.monitor.record_event(ev)

            status = str(exec_data.get("status") or session.status).lower()
            session.status = status
            if exec_data.get("checkpoint_id"):
                session.checkpoint_id = str(exec_data["checkpoint_id"])
                self.store.save_checkpoint(
                    task_id, subtask_id, str(exec_data["checkpoint_id"])
                )
            self.monitor.register_session(session)

            alerts = self.watchdog.inspect_session(
                session,
                events=collected_events,
                sandbox_profile=sandbox,
            )
            await self._emit_notification(
                "progress_updated",
                task_id,
                {
                    "task_id": task_id,
                    "subtask_id": subtask_id,
                    "session_id": session.session_id,
                    "status": status,
                    "event_count": len(collected_events),
                    "alert_count": len(alerts),
                },
            )

            critical_alerts = [
                a for a in alerts if a.alert_type in _CRITICAL_ALERT_TYPES
            ]
            if critical_alerts:
                return {
                    **exec_data,
                    "status": "timed_out"
                    if any(a.alert_type == "timeout_exceeded" for a in critical_alerts)
                    else "failed",
                    "error": "; ".join(a.message for a in critical_alerts),
                }

            if status in _TERMINAL_SESSION_STATUSES:
                return exec_data

            await asyncio.sleep(poll_interval_sec)

    @staticmethod
    def _build_execution_result(
        task_id: str,
        session_id: str,
        exec_data: dict[str, Any],
    ) -> ExecutionResult:
        raw_result = exec_data.get("result")
        source = raw_result if isinstance(raw_result, dict) else exec_data
        raw_status = str(source.get("status") or exec_data.get("status") or "failed")
        cmd_results = [
            CommandResult.model_validate(c)
            for c in source.get("command_results", [])
            if isinstance(c, dict)
        ]
        artifacts = [
            Artifact.model_validate(a)
            for a in source.get("artifacts", [])
            if isinstance(a, dict)
        ]
        return ExecutionResult(
            session_id=session_id,
            task_id=task_id,
            status=_normalize_result_status(raw_status),  # type: ignore[arg-type]
            exit_code=source.get("exit_code"),
            stdout_tail=str(source.get("stdout_tail") or ""),
            stderr_tail=str(source.get("stderr_tail") or ""),
            artifacts=artifacts,
            command_results=cmd_results,
            error=source.get("error"),
            duration_sec=float(source.get("duration_sec") or 0.0),
        )

    async def _handle_failure(
        self,
        *,
        task_id: str,
        subtask_id: str,
        session_id: str | None,
        error: str,
        result: ExecutionResult | None,
        logs: dict[str, Any],
        qa_verdict: str | None,
        plan: ExecutionPlan,
        user_request: str,
    ) -> None:
        await self._emit_notification(
            "failure_detected",
            task_id,
            {
                "task_id": task_id,
                "subtask_id": subtask_id,
                "session_id": session_id,
                "qa_verdict": qa_verdict,
                "error": error,
            },
        )

        current_subtask = self.store.get_subtask(task_id, subtask_id)
        if current_subtask is None:
            return

        decision = self.recovery_manager.evaluate_failure(
            current_subtask,
            error=error,
            result=result,
            attempt_count=current_subtask.attempt_count,
            max_retries=self.settings.max_execution_retries,
            base_delay_sec=self.settings.retry_base_delay_sec,
        )
        self.metrics_collector.record_recovery(
            action=decision.action,
            category=decision.failure_category,
        )
        await self._emit_notification(
            "recovery_initiated",
            task_id,
            {
                "task_id": task_id,
                "subtask_id": subtask_id,
                "action": decision.action,
                "category": decision.failure_category,
                "reason": decision.reason,
            },
        )

        if decision.action in {"retry", "reallocate_and_resume"}:
            if decision.backoff_seconds > 0:
                await asyncio.sleep(decision.backoff_seconds)
            if decision.checkpoint_id:
                self.store.save_checkpoint(task_id, subtask_id, decision.checkpoint_id)
            self.store.update_subtask_status(
                task_id, subtask_id, "ready", error=error
            )
            return

        if decision.action == "replan" and self.feedback_loop is not None:
            run = self.store.get_run(task_id)
            replan_count = int(run.get("replan_count", 0)) if run else 0
            completed = [
                n for n in self.store.list_subtasks(task_id) if n.status == "completed"
            ]
            try:
                new_plan, review = await self.feedback_loop.replan_after_failure(
                    user_request=user_request,
                    original_plan=plan,
                    failed_subtask=current_subtask,
                    completed_subtasks=completed,
                    error_summary=error,
                    redacted_logs=logs,
                    max_replan_cycles=self.settings.max_replan_cycles,
                    current_replan_count=replan_count,
                )
                if review.verdict != "blocked":
                    new_nodes = self.dag_engine.decompose_plan(task_id, new_plan)
                    new_ids = {node.subtask_id for node in new_nodes}
                    if subtask_id not in new_ids:
                        self.store.update_subtask_status(
                            task_id,
                            subtask_id,
                            "skipped",
                            error=f"Replaced by replan cycle {replan_count + 1}",
                        )
                    completed_by_id = {c.subtask_id: c for c in completed}
                    merged_nodes = [
                        completed_by_id.get(node.subtask_id, node) for node in new_nodes
                    ]
                    self.store.upsert_subtasks(task_id, merged_nodes)
                    self.store.update_run_status(
                        task_id,
                        "running",
                        replan_count=replan_count + 1,
                        plan=new_plan,
                    )
                    return
            except (ReplanLimitExceededError, Exception) as exc:
                error = f"{error}; replan failed: {redact_secrets(str(exc), self.settings)}"

        self.store.update_subtask_status(
            task_id,
            subtask_id,
            "failed",
            error=f"{error} ({decision.reason})" if decision.reason else error,
        )

    async def _emit_notification(
        self,
        event_type: str,
        task_id: str,
        payload: dict[str, Any],
    ) -> None:
        try:
            self.store.record_audit(
                task_id=task_id,
                actor="orchestrator",
                action=event_type,
                subtask_id=payload.get("subtask_id"),
                details=payload,
            )
        except Exception as exc:
            logger.debug("Audit record failed for %s: %s", event_type, exc)

        if self.notifier is not None:
            try:
                if callable(self.notifier):
                    res = self.notifier(event_type, payload)
                elif hasattr(self.notifier, "notify"):
                    res = self.notifier.notify(event_type, payload)
                elif hasattr(self.notifier, "emit"):
                    res = self.notifier.emit(event_type, payload)
                else:
                    res = None
                if inspect.isawaitable(res):
                    await res
            except Exception as exc:
                logger.warning(
                    "Notifier failed on %s: %s",
                    event_type,
                    redact_secrets(str(exc), self.settings),
                )

        if hasattr(self.backend_client, "record_event"):
            try:
                await self.backend_client.record_event(
                    task_id, event_type, data=payload
                )
            except Exception as exc:
                logger.debug("Backend record_event skipped on %s: %s", event_type, exc)

    async def _safe_transition_task(
        self, task_id: str, to_status: str, reason: str
    ) -> None:
        if hasattr(self.backend_client, "transition_task"):
            try:
                await self.backend_client.transition_task(
                    task_id, to_status, reason=reason
                )
            except Exception as exc:
                logger.debug("Backend transition_task(%s) skipped: %s", to_status, exc)

    async def _safe_fail_task(self, task_id: str, error_message: str) -> None:
        if hasattr(self.backend_client, "fail_task"):
            try:
                await self.backend_client.fail_task(task_id, error_message)
            except Exception as exc:
                logger.debug("Backend fail_task skipped: %s", exc)

    # ------------------------------------------------------------------
    # Multi-repository workspace & QA helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _extract_repo_branches(
        *,
        task_id: str,
        plan: ExecutionPlan,
        nodes: list[SubtaskNode],
        explicit_repo_branches: dict[str, str] | None = None,
    ) -> dict[str, str]:
        """Collect requested repository IDs and working branches from explicit args, plan, or nodes."""
        repo_branches: dict[str, str] = {}
        if explicit_repo_branches:
            for repo_id, branch in explicit_repo_branches.items():
                clean_id = str(repo_id or "").strip()
                if clean_id:
                    repo_branches[clean_id] = (
                        str(branch or "").strip() or f"agent/{task_id}/{clean_id}"
                    )

        plan_branches = getattr(plan, "repo_branches", None)
        if isinstance(plan_branches, dict):
            for repo_id, branch in plan_branches.items():
                clean_id = str(repo_id or "").strip()
                if clean_id and clean_id not in repo_branches:
                    repo_branches[clean_id] = (
                        str(branch or "").strip() or f"agent/{task_id}/{clean_id}"
                    )

        for attr_name in ("repositories", "repo_ids"):
            raw_repos = getattr(plan, attr_name, None)
            if isinstance(raw_repos, list):
                for item in raw_repos:
                    if isinstance(item, str) and item.strip():
                        clean_id = item.strip()
                        repo_branches.setdefault(clean_id, f"agent/{task_id}/{clean_id}")
                    elif isinstance(item, dict):
                        clean_id = str(item.get("repo_id") or "").strip()
                        if clean_id:
                            branch = str(
                                item.get("branch") or item.get("working_branch") or ""
                            ).strip()
                            repo_branches.setdefault(
                                clean_id, branch or f"agent/{task_id}/{clean_id}"
                            )

        for node in nodes:
            clean_id = str(node.repo_id or "").strip()
            if clean_id and clean_id not in repo_branches:
                repo_branches[clean_id] = f"agent/{task_id}/{clean_id}"

        return repo_branches

    @staticmethod
    def _bind_subtask_workspaces(
        nodes: list[SubtaskNode],
        allocations: dict[str, dict[str, Any]],
    ) -> list[SubtaskNode]:
        """Bind each repo-specific subtask to its allocated workspace_id and repo_id."""
        if not allocations:
            return nodes

        single_repo_id: str | None = None
        single_workspace_id: str | None = None
        if len(allocations) == 1:
            single_repo_id, single_alloc = next(iter(allocations.items()))
            single_workspace_id = str(
                single_alloc.get("workspace_id") or single_alloc.get("id") or ""
            ).strip()

        bound: list[SubtaskNode] = []
        for node in nodes:
            repo_id = str(node.repo_id or "").strip()
            if repo_id and repo_id in allocations:
                ws_id = str(
                    allocations[repo_id].get("workspace_id")
                    or allocations[repo_id].get("id")
                    or ""
                ).strip()
                bound.append(
                    node.model_copy(update={"repo_id": repo_id, "workspace_id": ws_id})
                )
            elif not repo_id and single_repo_id and single_workspace_id:
                bound.append(
                    node.model_copy(
                        update={
                            "repo_id": single_repo_id,
                            "workspace_id": single_workspace_id,
                        }
                    )
                )
            else:
                bound.append(node)
        return bound

    @staticmethod
    def _build_qa_repo_evidence_payload(repo_ev: RepoEvidence) -> dict[str, Any]:
        """Convert RepoEvidence into the dict structure accepted by IndependentQAAgent."""
        return {
            "repo_id": repo_ev.repo_id,
            "workspace_id": repo_ev.workspace_id,
            "branch": repo_ev.branch,
            "commit_sha": repo_ev.actual_commit_sha,
            "base_commit_sha": repo_ev.base_commit_sha,
            "changed_files": list(repo_ev.changed_files),
            "diff": repo_ev.git_diff,
            "test_commands": list(repo_ev.test_commands),
            "exit_codes": list(repo_ev.command_exit_codes.values()),
            "logs": repo_ev.test_logs,
            "artifacts": list(repo_ev.artifacts),
            "acceptance_criteria": list(repo_ev.acceptance_criteria),
            "waived_tests": list(repo_ev.waived_tests),
        }

    async def _verify_multi_repo_task(
        self,
        *,
        task_id: str,
        nodes: list[SubtaskNode],
        allocations: dict[str, dict[str, Any]],
        expected_repo_branches: dict[str, str],
        subtask_evidence: dict[str, dict[str, Any]],
    ) -> tuple[Any, dict[str, RepoEvidence]]:
        """Collect per-repo diffs and evidence, then run IndependentQAAgent.verify_multi_repo_delivery."""
        workspace_diffs = await self.multi_repo.collect_workspace_diffs(
            allocations,
            self.backend_client,
            max_concurrent=self.settings.max_concurrent_executions,
        )

        repo_evidence_models: dict[str, RepoEvidence] = {}
        all_results: list[ExecutionResult] = []
        all_commands: list[CommandResult] = []
        all_artifacts: list[Artifact] = []

        for repo_id, allocation in allocations.items():
            ws_id = str(
                allocation.get("workspace_id") or allocation.get("id") or ""
            ).strip()
            repo_results: list[ExecutionResult] = []
            repo_logs: list[dict[str, Any]] = []
            repo_artifacts: list[Artifact] = []
            repo_criteria: list[str] = []

            for ev_data in subtask_evidence.values():
                if ev_data.get("repo_id") == repo_id or (
                    ws_id and ev_data.get("workspace_id") == ws_id
                ):
                    res = ev_data.get("result")
                    if isinstance(res, ExecutionResult):
                        repo_results.append(res)
                        all_results.append(res)
                        all_commands.extend(res.command_results)
                    log_entry = ev_data.get("logs")
                    if isinstance(log_entry, dict):
                        repo_logs.append(log_entry)
                    arts = ev_data.get("artifacts") or []
                    repo_artifacts.extend(arts)
                    all_artifacts.extend(arts)
                    repo_criteria.extend(ev_data.get("acceptance_criteria") or [])

            repo_evidence_models[repo_id] = self.multi_repo.build_repo_evidence(
                repo_id=repo_id,
                allocation=allocation,
                diff_data=workspace_diffs.get(repo_id, {}),
                results=repo_results,
                logs=repo_logs,
                artifacts=repo_artifacts,
                acceptance_criteria=repo_criteria,
            )

        all_succeeded = bool(all_results) and all(
            r.status == "succeeded" and (r.exit_code is None or r.exit_code == 0)
            for r in all_results
        )
        agg_result = ExecutionResult(
            session_id=f"multi-repo-{task_id}",
            task_id=task_id,
            status="succeeded" if all_succeeded else "failed",
            exit_code=0 if all_succeeded else 1,
            command_results=all_commands,
            artifacts=all_artifacts,
        )
        summary_subtask = (
            nodes[0]
            if nodes
            else SubtaskNode(
                subtask_id=f"{task_id}-multi-repo",
                task_id=task_id,
                title="Multi-repo delivery verification",
            )
        )
        qa_payload = {
            rid: self._build_qa_repo_evidence_payload(rev)
            for rid, rev in repo_evidence_models.items()
        }

        verify_fn = self.qa_agent.verify_multi_repo_delivery
        sig = inspect.signature(verify_fn)
        kwargs: dict[str, Any] = {
            "task_id": task_id,
            "subtask": summary_subtask,
            "result": agg_result,
            "workspace_diffs": workspace_diffs,
            "expected_repo_branches": expected_repo_branches,
        }
        if "required_repos" in sig.parameters:
            kwargs["required_repos"] = list(allocations.keys())
        if "repo_evidence" in sig.parameters:
            kwargs["repo_evidence"] = qa_payload

        qa_report = verify_fn(**kwargs)
        return qa_report, repo_evidence_models
