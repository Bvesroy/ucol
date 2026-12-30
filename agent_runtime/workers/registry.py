"""Worker registry and requirement-based least-privilege worker selection."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Literal

from pydantic import BaseModel, Field

from agent_runtime.execution.schemas import (
    OperationClass,
    ResourceRequirements,
    SandboxProfile,
    SubtaskNode,
    ToolPermission,
)

WorkerType = Literal[
    "opencode",
    "openclaw",
    "coding",
    "research",
    "testing",
    "documentation",
]

HealthStatus = Literal["healthy", "degraded", "unhealthy"]

_OPERATION_RANK: dict[OperationClass, int] = {
    "read_only": 0,
    "reversible": 1,
    "privileged": 2,
    "destructive": 3,
    "external_side_effect": 4,
}


class WorkerNotFoundError(LookupError):
    """Raised when a worker ID is not registered."""


class WorkerSelectionError(RuntimeError):
    """Raised when no registered worker satisfies subtask and sandbox requirements."""


class WorkerHistoryEntry(BaseModel):
    """Execution history record for a worker."""

    task_id: str
    subtask_id: str = ""
    session_id: str
    status: str
    duration_sec: float = Field(default=0.0, ge=0.0)
    timestamp: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class WorkerProfile(BaseModel):
    """Capability, health, permission, and resource profile for an execution worker."""

    worker_id: str
    worker_type: WorkerType
    capabilities: list[str] = Field(default_factory=list)
    supported_runtimes: list[str] = Field(default_factory=list)
    current_session_id: str | None = None
    health_status: HealthStatus = "healthy"
    available: bool = True
    max_permissions: list[ToolPermission] = Field(default_factory=list)
    resource_requirements: ResourceRequirements = Field(
        default_factory=ResourceRequirements
    )
    execution_history: list[WorkerHistoryEntry] = Field(default_factory=list)


def _default_worker_profiles() -> list[WorkerProfile]:
    """Build the default set of seeded worker profiles."""
    return [
        WorkerProfile(
            worker_id="worker-opencode-default",
            worker_type="opencode",
            capabilities=[
                "coding",
                "refactoring",
                "testing",
                "debugging",
                "shell",
                "file_read",
                "file_write",
                "git",
            ],
            supported_runtimes=["opencode", "shell"],
            max_permissions=[
                ToolPermission(tool_name="read_file", operation_class="read_only"),
                ToolPermission(tool_name="list_dir", operation_class="read_only"),
                ToolPermission(tool_name="search_code", operation_class="read_only"),
                ToolPermission(tool_name="write_file", operation_class="reversible"),
                ToolPermission(tool_name="edit_file", operation_class="reversible"),
                ToolPermission(tool_name="run_command", operation_class="reversible"),
                ToolPermission(tool_name="git", operation_class="reversible"),
            ],
            resource_requirements=ResourceRequirements(
                os="linux",
                cpu_cores=2.0,
                ram_mb=2048,
                disk_mb=4096,
                network=False,
                timeout_sec=600,
                isolation_level="container",
            ),
        ),
        WorkerProfile(
            worker_id="worker-openclaw-default",
            worker_type="openclaw",
            capabilities=[
                "research",
                "web_browse",
                "automation",
                "shell",
                "file_read",
                "file_write",
            ],
            supported_runtimes=["openclaw", "shell"],
            max_permissions=[
                ToolPermission(tool_name="read_file", operation_class="read_only"),
                ToolPermission(tool_name="list_dir", operation_class="read_only"),
                ToolPermission(tool_name="web_fetch", operation_class="read_only"),
                ToolPermission(tool_name="web_search", operation_class="read_only"),
                ToolPermission(tool_name="write_file", operation_class="reversible"),
                ToolPermission(tool_name="run_command", operation_class="reversible"),
            ],
            resource_requirements=ResourceRequirements(
                os="linux",
                cpu_cores=2.0,
                ram_mb=2048,
                disk_mb=4096,
                network=True,
                timeout_sec=600,
                isolation_level="container",
            ),
        ),
        WorkerProfile(
            worker_id="worker-coding-default",
            worker_type="coding",
            capabilities=[
                "coding",
                "refactoring",
                "debugging",
                "file_read",
                "file_write",
                "shell",
                "git",
            ],
            supported_runtimes=["shell", "opencode"],
            max_permissions=[
                ToolPermission(tool_name="read_file", operation_class="read_only"),
                ToolPermission(tool_name="list_dir", operation_class="read_only"),
                ToolPermission(tool_name="search_code", operation_class="read_only"),
                ToolPermission(tool_name="write_file", operation_class="reversible"),
                ToolPermission(tool_name="edit_file", operation_class="reversible"),
                ToolPermission(tool_name="run_command", operation_class="reversible"),
                ToolPermission(tool_name="git", operation_class="reversible"),
            ],
            resource_requirements=ResourceRequirements(
                os="linux",
                cpu_cores=2.0,
                ram_mb=1024,
                disk_mb=2048,
                network=False,
                timeout_sec=300,
                isolation_level="container",
            ),
        ),
        WorkerProfile(
            worker_id="worker-research-default",
            worker_type="research",
            capabilities=[
                "research",
                "analysis",
                "summarization",
                "file_read",
                "web_search",
                "web_fetch",
            ],
            supported_runtimes=["shell", "openclaw"],
            max_permissions=[
                ToolPermission(tool_name="read_file", operation_class="read_only"),
                ToolPermission(tool_name="list_dir", operation_class="read_only"),
                ToolPermission(tool_name="search_code", operation_class="read_only"),
                ToolPermission(tool_name="web_search", operation_class="read_only"),
                ToolPermission(tool_name="web_fetch", operation_class="read_only"),
            ],
            resource_requirements=ResourceRequirements(
                os="linux",
                cpu_cores=1.0,
                ram_mb=512,
                disk_mb=1024,
                network=True,
                timeout_sec=300,
                isolation_level="container",
            ),
        ),
        WorkerProfile(
            worker_id="worker-testing-default",
            worker_type="testing",
            capabilities=[
                "testing",
                "verification",
                "qa",
                "file_read",
                "shell",
            ],
            supported_runtimes=["shell", "opencode"],
            max_permissions=[
                ToolPermission(tool_name="read_file", operation_class="read_only"),
                ToolPermission(tool_name="list_dir", operation_class="read_only"),
                ToolPermission(tool_name="search_code", operation_class="read_only"),
                ToolPermission(tool_name="run_command", operation_class="reversible"),
                ToolPermission(tool_name="pytest", operation_class="read_only"),
            ],
            resource_requirements=ResourceRequirements(
                os="linux",
                cpu_cores=2.0,
                ram_mb=1024,
                disk_mb=2048,
                network=False,
                timeout_sec=300,
                isolation_level="container",
            ),
        ),
        WorkerProfile(
            worker_id="worker-documentation-default",
            worker_type="documentation",
            capabilities=[
                "documentation",
                "markdown",
                "file_read",
                "file_write",
            ],
            supported_runtimes=["shell", "opencode"],
            max_permissions=[
                ToolPermission(tool_name="read_file", operation_class="read_only"),
                ToolPermission(tool_name="list_dir", operation_class="read_only"),
                ToolPermission(tool_name="search_code", operation_class="read_only"),
                ToolPermission(tool_name="write_file", operation_class="reversible"),
                ToolPermission(tool_name="edit_file", operation_class="reversible"),
            ],
            resource_requirements=ResourceRequirements(
                os="linux",
                cpu_cores=1.0,
                ram_mb=512,
                disk_mb=1024,
                network=False,
                timeout_sec=300,
                isolation_level="container",
            ),
        ),
    ]


def _needs_network(network: bool | str) -> bool:
    if isinstance(network, bool):
        return network
    return network.strip().lower() not in ("", "false", "none", "disabled")


def _sandbox_compatible(
    worker_reqs: ResourceRequirements,
    sandbox: SandboxProfile,
    task_reqs: ResourceRequirements | None = None,
) -> bool:
    if sandbox.health_status == "unhealthy":
        return False

    effective_os = task_reqs.os if task_reqs is not None else worker_reqs.os
    if effective_os and sandbox.os and effective_os.lower() != sandbox.os.lower():
        return False

    if worker_reqs.os and sandbox.os and worker_reqs.os.lower() != sandbox.os.lower():
        return False

    min_cpu = max(worker_reqs.cpu_cores, task_reqs.cpu_cores if task_reqs else 0.0)
    min_ram = max(worker_reqs.ram_mb, task_reqs.ram_mb if task_reqs else 0)
    min_disk = max(worker_reqs.disk_mb, task_reqs.disk_mb if task_reqs else 0)

    if sandbox.cpu_cores < min_cpu or sandbox.ram_mb < min_ram or sandbox.disk_mb < min_disk:
        return False

    if (_needs_network(worker_reqs.network) or (task_reqs and _needs_network(task_reqs.network))) and (
        sandbox.network_policy.strip().lower() in ("none", "disabled", "deny")
    ):
        return False

    return True


def _compute_scoped_permissions(
    task_permissions: list[ToolPermission],
    worker_max_permissions: list[ToolPermission],
) -> list[ToolPermission] | None:
    """Return the least-privilege intersection, or None if a required tool is unsupported."""
    max_by_name = {perm.tool_name: perm for perm in worker_max_permissions}
    scoped: list[ToolPermission] = []

    for req in task_permissions:
        max_perm = max_by_name.get(req.tool_name)
        if max_perm is None:
            return None

        req_rank = _OPERATION_RANK[req.operation_class]
        max_rank = _OPERATION_RANK[max_perm.operation_class]
        scoped_op = req.operation_class if req_rank <= max_rank else max_perm.operation_class

        if req.allowed_scopes and max_perm.allowed_scopes:
            allowed_scopes = [s for s in req.allowed_scopes if s in max_perm.allowed_scopes]
        elif max_perm.allowed_scopes:
            allowed_scopes = list(max_perm.allowed_scopes)
        elif req.allowed_scopes:
            allowed_scopes = list(req.allowed_scopes)
        else:
            allowed_scopes = []

        scoped.append(
            ToolPermission(
                tool_name=req.tool_name,
                operation_class=scoped_op,
                requires_approval=req.requires_approval or max_perm.requires_approval,
                allowed_scopes=allowed_scopes,
            )
        )

    return scoped


class WorkerRegistry:
    """In-memory registry of execution workers with requirement-based selection."""

    def __init__(self, *, seed_defaults: bool = True) -> None:
        self._workers: dict[str, WorkerProfile] = {}
        if seed_defaults:
            for profile in _default_worker_profiles():
                self._workers[profile.worker_id] = profile

    def register_worker(
        self,
        profile: WorkerProfile,
        *,
        overwrite: bool = False,
    ) -> WorkerProfile:
        """Register a new worker profile (or replace an existing one if overwrite=True)."""
        if profile.worker_id in self._workers and not overwrite:
            raise ValueError(f"Worker '{profile.worker_id}' is already registered")
        stored = profile.model_copy(deep=True)
        self._workers[stored.worker_id] = stored
        return stored.model_copy(deep=True)

    def get_worker(self, worker_id: str) -> WorkerProfile:
        """Return a copy of the registered worker profile."""
        worker = self._workers.get(worker_id)
        if worker is None:
            raise WorkerNotFoundError(f"Worker '{worker_id}' not found")
        return worker.model_copy(deep=True)

    def list_workers(
        self,
        *,
        worker_type: WorkerType | None = None,
        available_only: bool = False,
        healthy_only: bool = False,
    ) -> list[WorkerProfile]:
        """List registered workers matching optional filters."""
        results: list[WorkerProfile] = []
        for worker in self._workers.values():
            if worker_type is not None and worker.worker_type != worker_type:
                continue
            if available_only and (not worker.available or worker.current_session_id is not None):
                continue
            if healthy_only and worker.health_status != "healthy":
                continue
            results.append(worker.model_copy(deep=True))
        return results

    def update_health(
        self,
        worker_id: str,
        health_status: HealthStatus,
        *,
        available: bool | None = None,
    ) -> WorkerProfile:
        """Update a worker's health status and optionally its availability."""
        worker = self._workers.get(worker_id)
        if worker is None:
            raise WorkerNotFoundError(f"Worker '{worker_id}' not found")

        worker.health_status = health_status
        if available is not None:
            worker.available = available
        elif health_status == "unhealthy":
            worker.available = False

        return worker.model_copy(deep=True)

    def assign_session(self, worker_id: str, session_id: str) -> WorkerProfile:
        """Mark a worker as busy with the given execution session."""
        worker = self._workers.get(worker_id)
        if worker is None:
            raise WorkerNotFoundError(f"Worker '{worker_id}' not found")
        if worker.health_status == "unhealthy":
            raise ValueError(f"Cannot assign session to unhealthy worker '{worker_id}'")
        if not worker.available or worker.current_session_id is not None:
            raise ValueError(
                f"Worker '{worker_id}' is not available (current_session_id={worker.current_session_id})"
            )

        worker.current_session_id = session_id
        worker.available = False
        return worker.model_copy(deep=True)

    def release_session(
        self,
        worker_id: str,
        session_id: str | None = None,
    ) -> WorkerProfile:
        """Release a worker's active session and mark it available if healthy."""
        worker = self._workers.get(worker_id)
        if worker is None:
            raise WorkerNotFoundError(f"Worker '{worker_id}' not found")
        if session_id is not None and worker.current_session_id != session_id:
            raise ValueError(
                f"Worker '{worker_id}' is assigned to '{worker.current_session_id}', not '{session_id}'"
            )

        worker.current_session_id = None
        if worker.health_status != "unhealthy":
            worker.available = True
        return worker.model_copy(deep=True)

    def record_history(
        self,
        worker_id: str,
        entry: WorkerHistoryEntry,
    ) -> WorkerProfile:
        """Append an execution history entry to a worker profile."""
        worker = self._workers.get(worker_id)
        if worker is None:
            raise WorkerNotFoundError(f"Worker '{worker_id}' not found")
        worker.execution_history.append(entry.model_copy(deep=True))
        return worker.model_copy(deep=True)

    def select_worker(
        self,
        subtask: SubtaskNode,
        sandbox: SandboxProfile | None = None,
        *,
        required_capabilities: list[str] | None = None,
        required_permissions: list[ToolPermission] | None = None,
        resource_requirements: ResourceRequirements | None = None,
    ) -> tuple[WorkerProfile, list[ToolPermission]]:
        """Select the best-matching available worker and compute least-privilege permissions."""
        if required_permissions is not None:
            task_permissions = required_permissions
        else:
            requires_approval = subtask.operation_class in (
                "privileged",
                "destructive",
                "external_side_effect",
            )
            task_permissions = [
                ToolPermission(
                    tool_name=tool_name,
                    operation_class=subtask.operation_class,
                    requires_approval=requires_approval,
                )
                for tool_name in subtask.required_tools
            ]

        req_caps = set(required_capabilities or [])
        candidates: list[tuple[tuple[int, int, int, int], WorkerProfile, list[ToolPermission]]] = []

        for worker in self._workers.values():
            if not worker.available or worker.current_session_id is not None:
                continue
            if worker.health_status == "unhealthy":
                continue
            if subtask.runtime_type not in worker.supported_runtimes:
                continue

            worker_caps = set(worker.capabilities) | {worker.worker_type}
            if req_caps and not req_caps.issubset(worker_caps):
                continue

            if resource_requirements is not None:
                if (
                    worker.resource_requirements.os
                    and resource_requirements.os
                    and worker.resource_requirements.os.lower()
                    != resource_requirements.os.lower()
                ):
                    continue
                if worker.resource_requirements.timeout_sec < resource_requirements.timeout_sec:
                    continue

            if sandbox is not None and not _sandbox_compatible(
                worker.resource_requirements, sandbox, resource_requirements
            ):
                continue

            scoped_permissions = _compute_scoped_permissions(
                task_permissions, worker.max_permissions
            )
            if scoped_permissions is None:
                continue

            # Rank: healthy (0) > degraded (1), exact runtime/type match (0) > other (1),
            # fewer recent failures, and tighter permission footprint.
            health_rank = 0 if worker.health_status == "healthy" else 1
            type_match_rank = 0 if worker.worker_type == subtask.runtime_type else 1
            failure_count = sum(
                1 for h in worker.execution_history if h.status in ("failed", "timed_out")
            )
            excess_perm_count = len(worker.max_permissions) - len(scoped_permissions)

            score = (health_rank, type_match_rank, failure_count, excess_perm_count)
            candidates.append((score, worker, scoped_permissions))

        if not candidates:
            raise WorkerSelectionError(
                f"No suitable worker found for subtask '{subtask.subtask_id}' "
                f"(runtime={subtask.runtime_type}, tools={subtask.required_tools})"
            )

        candidates.sort(key=lambda item: item[0])
        _, best_worker, best_permissions = candidates[0]
        return best_worker.model_copy(deep=True), best_permissions
