"""Pydantic v2 schemas for Phase 2 execution, sandbox, event, artifact, and recovery contracts."""

from __future__ import annotations

from datetime import datetime
from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class CapabilityStatus(str, Enum):
    """Availability/verification state for a sandbox capability."""

    VERIFIED = "verified"
    UNSUPPORTED = "unsupported"
    UNKNOWN = "unknown"
    TEMPORARILY_UNAVAILABLE = "temporarily_unavailable"


class OperationClass(str, Enum):
    """Risk classification for tool operations."""

    READ_ONLY = "read_only"
    REVERSIBLE = "reversible"
    PRIVILEGED = "privileged"
    DESTRUCTIVE = "destructive"
    EXTERNAL_SIDE_EFFECT = "external_side_effect"


class WorkerType(str, Enum):
    """Supported execution worker runtimes."""

    OPENCODE = "opencode"
    OPENCLAW = "openclaw"
    SHELL = "shell"


class ExecutionStatus(str, Enum):
    """Lifecycle states for an execution session."""

    PENDING = "pending"
    ALLOCATING = "allocating"
    READY = "ready"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"
    TIMED_OUT = "timed_out"


class RecoveryEligibility(str, Enum):
    """Eligibility classification for recovering an execution session."""

    SAFE_TO_RETRY = "safe_to_retry"
    REQUIRES_MANUAL_APPROVAL = "requires_manual_approval"
    CANNOT_RETRY = "cannot_retry"
    REQUIRES_VERIFICATION = "requires_verification"


class ToolPermission(BaseModel):
    """Permission grant and scope for a tool within an execution."""

    tool_name: str = Field(min_length=1, max_length=128)
    operation_class: OperationClass = OperationClass.REVERSIBLE
    requires_approval: bool = False
    allowed_scopes: list[str] = Field(default_factory=list)


class ResourceRequirements(BaseModel):
    """Compute, network, isolation, and timeout requirements for an execution."""

    os: str = Field(default="linux", min_length=1, max_length=64)
    cpu_cores: int = Field(default=1, ge=1, le=128)
    ram_mb: int = Field(default=512, ge=64)
    disk_mb: int = Field(default=1024, ge=64)
    network_policy: str = Field(default="restricted", min_length=1, max_length=64)
    isolation_level: str = Field(
        default="container_or_microvm", min_length=1, max_length=64
    )
    timeout_sec: int = Field(default=300, ge=1, le=86400)


class ApprovalFlags(BaseModel):
    """Explicit approval gates for high-risk execution operations."""

    destructive_approved: bool = False
    credential_access_approved: bool = False
    external_publish_approved: bool = False
    infra_change_approved: bool = False


class ExecutionTask(BaseModel):
    """Submission payload for executing a task or subtask inside a sandbox."""

    schema_version: Literal["2.0"] = "2.0"
    task_id: str = Field(min_length=1, max_length=64)
    subtask_id: str = Field(min_length=1, max_length=128)
    idempotency_key: str = Field(min_length=1, max_length=255)
    objective: str = Field(min_length=1, max_length=4000)
    instructions: str = Field(min_length=1, max_length=32000)
    worker_type: WorkerType = WorkerType.OPENCODE
    repo_url: str | None = Field(default=None, max_length=2048)
    workspace_id: str | None = Field(default=None, max_length=64)
    repo_id: str | None = Field(default=None, max_length=128)
    working_dir: str = Field(default="/workspace", min_length=1, max_length=1024)
    required_tools: list[str] = Field(default_factory=list)
    tool_permissions: list[ToolPermission] = Field(default_factory=list)
    resource_requirements: ResourceRequirements = Field(
        default_factory=ResourceRequirements
    )
    approval_flags: ApprovalFlags = Field(default_factory=ApprovalFlags)
    checkpoint_id: str | None = Field(default=None, max_length=255)
    preferred_provider: str | None = Field(default=None, max_length=64)
    metadata: dict[str, Any] = Field(default_factory=dict)


class SandboxProfile(BaseModel):
    """Discovered sandbox runtime profile and its verified capabilities."""

    model_config = ConfigDict(from_attributes=True)

    schema_version: Literal["2.0"] = "2.0"
    profile_id: str
    provider: str
    resource_id: str
    os: str
    arch: str
    cpu_cores: int = Field(ge=1)
    ram_mb: int = Field(ge=1)
    disk_mb: int = Field(ge=1)
    network_policy: str
    isolation_level: str
    capabilities: dict[str, CapabilityStatus] = Field(default_factory=dict)
    health_status: str
    availability: str
    cost_hint: str | None = None


class Artifact(BaseModel):
    """Metadata and preview/content for a file artifact produced during execution."""

    model_config = ConfigDict(from_attributes=True)

    artifact_id: str
    session_id: str
    task_id: str
    path: str
    sha256: str
    size_bytes: int = Field(ge=0)
    content_type: str
    preview: str | None = None
    content: str | None = None
    integrity_status: str = "verified"
    verified_sha256: str | None = None
    verified_size_bytes: int | None = Field(default=None, ge=0)
    verified_at: datetime | None = None
    verification_source: str = "backend_disk_sha256"
    created_at: datetime


class CommandResult(BaseModel):
    """Outcome of a single command executed inside a sandbox."""

    command: str
    exit_code: int
    duration_sec: float = Field(ge=0.0)
    stdout_tail: str = Field(default="", max_length=4000)
    stderr_tail: str = Field(default="", max_length=4000)


class ExecutionResult(BaseModel):
    """Aggregated outcome of an execution session."""

    model_config = ConfigDict(from_attributes=True)

    schema_version: Literal["2.0"] = "2.0"
    session_id: str
    task_id: str
    status: ExecutionStatus
    exit_code: int | None = None
    stdout_tail: str = Field(default="", max_length=4000)
    stderr_tail: str = Field(default="", max_length=4000)
    artifacts: list[Artifact] = Field(default_factory=list)
    command_results: list[CommandResult] = Field(default_factory=list)
    error: dict[str, Any] | str | None = None
    duration_sec: float = Field(default=0.0, ge=0.0)


class ExecutionSession(BaseModel):
    """Serialized execution session state and optional result."""

    model_config = ConfigDict(from_attributes=True)

    schema_version: Literal["2.0"] = "2.0"
    session_id: str
    task_id: str
    subtask_id: str
    idempotency_key: str
    sandbox_id: str | None = None
    provider: str | None = None
    worker_type: WorkerType
    status: ExecutionStatus
    started_at: datetime | None = None
    last_heartbeat_at: datetime | None = None
    checkpoint_id: str | None = None
    result: ExecutionResult | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class ExecutionEvent(BaseModel):
    """Serialized execution lifecycle event."""

    model_config = ConfigDict(from_attributes=True)

    id: str
    session_id: str
    task_id: str
    event_type: str
    message: str
    data: dict[str, Any] | None = None
    idempotency_key: str | None = None
    created_at: datetime


class ExecutionEventCreate(BaseModel):
    """Payload to idempotently append an execution event."""

    event_type: str = Field(min_length=1, max_length=64)
    message: str = Field(min_length=1, max_length=4000)
    data: dict[str, Any] | None = None
    idempotency_key: str | None = Field(default=None, max_length=255)


class ExecutionLogsResponse(BaseModel):
    """Captured stdout/stderr logs for an execution session."""

    session_id: str
    stdout: str = ""
    stderr: str = ""
    truncated: bool = False


class ProviderCapabilityReport(BaseModel):
    """Capability matrix and health report for a sandbox provider."""

    provider: str
    health_status: str
    capabilities: dict[str, CapabilityStatus] = Field(default_factory=dict)
    profiles_count: int = Field(default=0, ge=0)
    details: dict[str, Any] | None = None


class RecoveryResponse(BaseModel):
    """Result of evaluating or executing session recovery from a checkpoint."""

    schema_version: Literal["2.0"] = "2.0"
    session_id: str
    task_id: str
    eligibility: RecoveryEligibility
    resumed: bool = False
    new_session_id: str | None = None
    checkpoint_id: str | None = None
    reason: str
