"""Versioned Pydantic v2 schemas for Phase 2 execution, orchestration, QA, and recovery."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field

SCHEMA_VERSION = "2.0"

OperationClass = Literal[
    "read_only",
    "reversible",
    "privileged",
    "destructive",
    "external_side_effect",
]

RuntimeType = Literal["opencode", "openclaw", "shell"]

SubtaskStatus = Literal[
    "pending",
    "ready",
    "awaiting_approval",
    "running",
    "completed",
    "failed",
    "cancelled",
    "skipped",
]

QAVerdict = Literal[
    "VERIFIED_SUCCESS",
    "VERIFIED_PARTIAL",
    "VERIFICATION_FAILED",
    "INSUFFICIENT_EVIDENCE",
]

RecoveryAction = Literal[
    "retry",
    "reallocate_and_resume",
    "replan",
    "escalate",
    "abort",
]


class ToolPermission(BaseModel):
    """Permission policy for a single tool during execution."""

    tool_name: str
    operation_class: OperationClass = "read_only"
    requires_approval: bool = False
    allowed_scopes: list[str] = Field(default_factory=list)


class ResourceRequirements(BaseModel):
    """Compute and isolation requirements for an execution task."""

    os: str = "linux"
    cpu_cores: float = Field(default=1.0, gt=0)
    ram_mb: int = Field(default=512, gt=0)
    disk_mb: int = Field(default=1024, gt=0)
    network: bool | str = False
    timeout_sec: int = Field(default=300, gt=0)
    isolation_level: str = "container"


class ApprovalFlags(BaseModel):
    """Safety and human-approval flags gating privileged execution."""

    require_user_approval: bool = False
    allow_network: bool = False
    allow_destructive_commands: bool = False
    approved_by: str | None = None
    approved_at: datetime | None = None


class ExecutionTask(BaseModel):
    """Versioned contract describing a unit of work sent to an execution backend."""

    schema_version: str = SCHEMA_VERSION
    task_id: str
    subtask_id: str = ""
    plan_id: str = ""
    step_id: str = ""
    objective: str = ""
    instructions: str = ""
    repo_url: str | None = None
    workspace: str = ""
    runtime_type: RuntimeType = "shell"
    required_tools: list[str] = Field(default_factory=list)
    tool_permissions: list[ToolPermission] = Field(default_factory=list)
    resource_requirements: ResourceRequirements = Field(
        default_factory=ResourceRequirements
    )
    approval_flags: ApprovalFlags = Field(default_factory=ApprovalFlags)
    idempotency_key: str | None = None
    checkpoint_id: str | None = None
    workspace_id: str | None = None
    repo_id: str | None = None


class SandboxProfile(BaseModel):
    """Capability and health profile for an available execution sandbox."""

    profile_id: str
    provider: str
    resource_id: str = ""
    os: str = "linux"
    arch: str = "x86_64"
    cpu_cores: float = Field(default=1.0, gt=0)
    ram_mb: int = Field(default=512, gt=0)
    disk_mb: int = Field(default=1024, gt=0)
    network_policy: str = "none"
    isolation_level: str = "container"
    capabilities: list[str] | dict[str, str] = Field(default_factory=list)
    health_status: str = "healthy"


SandboxCapability = SandboxProfile


class ExecutionSession(BaseModel):
    """Runtime state of an active or completed execution session."""

    session_id: str
    task_id: str
    subtask_id: str = ""
    sandbox_id: str = ""
    provider: str = ""
    worker_type: str = "shell"
    status: str = "pending"
    started_at: datetime | None = None
    last_heartbeat_at: datetime | None = None
    checkpoint_id: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class Artifact(BaseModel):
    """File or output artifact produced by an execution session."""

    artifact_id: str
    session_id: str
    task_id: str
    path: str
    sha256: str = ""
    size_bytes: int = Field(default=0, ge=0)
    content_type: str = "application/octet-stream"
    preview: str | None = None
    created_at: datetime | None = None
    integrity_status: str = "unknown"
    verified_sha256: str = ""
    verified_size_bytes: int = Field(default=0, ge=0)
    verified_at: datetime | None = None
    verification_source: str = ""
    content_bytes: bytes | None = Field(default=None, exclude=True)
    integrity_status: str = "unknown"
    verified_sha256: str = ""
    verified_size_bytes: int = Field(default=0, ge=0)
    verified_at: datetime | None = None
    verification_source: str = ""
    content_bytes: bytes | None = Field(default=None, exclude=True)


class CommandResult(BaseModel):
    """Outcome of a single command executed inside a session."""

    command: str
    exit_code: int
    stdout_tail: str = ""
    stderr_tail: str = ""
    duration_sec: float = Field(default=0.0, ge=0.0)


class ExecutionResult(BaseModel):
    """Final result returned when an execution session finishes."""

    session_id: str
    task_id: str
    status: Literal["succeeded", "failed", "cancelled", "timed_out"]
    exit_code: int | None = None
    stdout_tail: str = ""
    stderr_tail: str = ""
    artifacts: list[Artifact] = Field(default_factory=list)
    command_results: list[CommandResult] = Field(default_factory=list)
    error: str | None = None
    duration_sec: float = Field(default=0.0, ge=0.0)


class ExecutionEvent(BaseModel):
    """Structured event emitted during an execution session."""

    id: str
    session_id: str
    task_id: str
    event_type: str
    message: str = ""
    data: dict[str, Any] = Field(default_factory=dict)
    idempotency_key: str | None = None
    created_at: datetime | None = None


class SubtaskNode(BaseModel):
    """DAG node representing a subtask tracked by the Phase 2 orchestrator."""

    subtask_id: str
    task_id: str
    title: str
    description: str = ""
    dependencies: list[str] = Field(default_factory=list)
    required_tools: list[str] = Field(default_factory=list)
    acceptance_criteria: list[str] = Field(default_factory=list)
    runtime_type: RuntimeType = "shell"
    operation_class: OperationClass = "reversible"
    condition_expr: str | None = None
    status: SubtaskStatus = "pending"
    assigned_worker_id: str | None = None
    sandbox_id: str | None = None
    session_id: str | None = None
    checkpoint_id: str | None = None
    attempt_count: int = Field(default=0, ge=0)
    idempotency_key: str | None = None
    repo_id: str = ""
    workspace_id: str = ""
    error: str | None = None
    repo_id: str = ""
    workspace_id: str = ""


class QAReport(BaseModel):
    """Verification report produced by the QA verifier for a task or subtask."""

    task_id: str
    subtask_id: str = ""
    verdict: QAVerdict
    checked_artifacts: list[str] = Field(default_factory=list)
    checks_passed: list[str] = Field(default_factory=list)
    checks_failed: list[str] = Field(default_factory=list)
    missing_requirements: list[str] = Field(default_factory=list)
    evidence_summary: str = ""
    recommendations: list[str] = Field(default_factory=list)
    created_at: datetime | None = None


class RecoveryDecision(BaseModel):
    """Recovery action chosen after a subtask execution or verification failure."""

    action: RecoveryAction
    failure_category: str = ""
    reason: str = ""
    backoff_seconds: float = Field(default=0.0, ge=0.0)
    checkpoint_id: str | None = None


class ExecutionMetricsReport(BaseModel):
    """Aggregated execution, recovery, and utilization metrics."""

    total_executions: int = Field(default=0, ge=0)
    successful_executions: int = Field(default=0, ge=0)
    failed_executions: int = Field(default=0, ge=0)
    recovery_count: int = Field(default=0, ge=0)
    verification_failures: int = Field(default=0, ge=0)
    average_duration_sec: float = Field(default=0.0, ge=0.0)
    worker_utilization: dict[str, Any] = Field(default_factory=dict)
    sandbox_utilization: dict[str, Any] = Field(default_factory=dict)
    tool_usage: dict[str, int] = Field(default_factory=dict)


# ------------------------------------------------------------------
# Phase 3: Multi-Repository Workspace, Git Delivery, Queue & Outbox
# ------------------------------------------------------------------


class RepositoryConfig(BaseModel):
    """Configuration and governance policy for an approved repository."""

    repo_id: str
    name: str
    remote_url: str
    default_branch: str = "main"
    allowed_branches: list[str] = Field(default_factory=list)
    requires_publish_approval: bool = True
    capabilities: list[str] | dict[str, str] = Field(default_factory=dict)


class WorkspaceAllocation(BaseModel):
    """Allocated isolated repository workspace for a task."""

    workspace_id: str
    task_id: str
    repo_id: str
    branch: str
    base_ref: str = "main"
    base_commit: str = ""
    path: str = ""
    status: str = "allocated"
    created_at: datetime | None = None


class WorkspaceDiffStatus(BaseModel):
    """Git status and diff summary for an allocated workspace."""

    workspace_id: str
    repo_id: str
    branch: str
    head_commit: str = ""
    changed_files: list[str] = Field(default_factory=list)
    dirty: bool = False
    diff_summary: str = ""


class RepoEvidence(BaseModel):
    """Per-repository execution, diff, test, and artifact evidence for QA."""

    repo_id: str
    workspace_id: str = ""
    branch: str = ""
    actual_commit_sha: str = ""
    base_commit_sha: str = ""
    changed_files: list[str] = Field(default_factory=list)
    git_diff: str = ""
    test_commands: list[str] = Field(default_factory=list)
    command_exit_codes: dict[str, int] = Field(default_factory=dict)
    test_logs: str | dict[str, Any] = ""
    artifacts: list[Artifact] = Field(default_factory=list)
    acceptance_criteria: list[str] = Field(default_factory=list)
    waived_tests: list[str] = Field(default_factory=list)


class RepoEvidence(BaseModel):
    """Per-repository execution and verification evidence for multi-repo QA."""

    repo_id: str
    workspace_id: str = ""
    branch: str = ""
    actual_commit_sha: str = ""
    base_commit_sha: str = ""
    changed_files: list[str] = Field(default_factory=list)
    git_diff: str = ""
    test_commands: list[str] = Field(default_factory=list)
    command_exit_codes: list[int] | dict[str, int] = Field(default_factory=list)
    test_logs: str | dict[str, Any] | list[str] = ""
    artifacts: list[Artifact | dict[str, Any]] = Field(default_factory=list)
    acceptance_criteria: list[str] = Field(default_factory=list)
    waived_tests: list[str] = Field(default_factory=list)


class GitHubPublishResult(BaseModel):
    """Outcome of publishing a workspace branch to a remote repository."""

    repo_id: str
    branch: str
    commit_sha: str = ""
    remote_ref: str = ""
    pr_url: str | None = None
    status: str = "published"
    requires_merge_approval: bool = True


class QueueItem(BaseModel):
    """Persistent execution queue item for scheduled or prioritized work."""

    queue_id: str
    task_id: str
    subtask_id: str = ""
    priority: int = 100
    status: str = "queued"
    attempt_count: int = Field(default=0, ge=0)
    available_at: datetime | None = None
    idempotency_key: str = ""
    payload: dict[str, Any] = Field(default_factory=dict)


class OutboxEvent(BaseModel):
    """Transactional outbox event for reliable external webhook/API delivery."""

    outbox_id: str
    destination: str
    event_type: str
    task_id: str
    idempotency_key: str
    payload: dict[str, Any] = Field(default_factory=dict)
    status: str = "pending"
    attempt_count: int = Field(default=0, ge=0)
    last_error: str | None = None
