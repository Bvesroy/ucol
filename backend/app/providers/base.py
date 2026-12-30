"""Base classes and data models for sandbox provider adapters."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
import hashlib
import mimetypes
from typing import Any

from app.schemas.execution import CapabilityStatus, SandboxProfile


@dataclass(slots=True)
class ProvisionSpec:
    """Specification for provisioning a new sandbox instance."""

    name: str | None = None
    image: str | None = None
    os: str = "linux"
    arch: str | None = None
    cpu_cores: int = 1
    ram_mb: int = 512
    disk_mb: int = 1024
    network_policy: str = "restricted"
    working_dir: str = "/workspace"
    env: dict[str, str] = field(default_factory=dict)
    checkpoint_id: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class ExecutionOutput:
    """Structured result of executing a command inside a sandbox."""

    exit_code: int
    stdout: str
    stderr: str
    duration_sec: float
    timed_out: bool = False
    command: str = ""


@dataclass(slots=True)
class CollectedArtifact:
    """Artifact retrieved from a sandbox after execution."""

    path: str
    content: bytes
    size_bytes: int
    sha256: str
    content_type: str = "application/octet-stream"
    preview: str = ""

    @classmethod
    def from_bytes(cls, path: str, content: bytes) -> CollectedArtifact:
        """Build a CollectedArtifact with computed sha256, content_type, and preview."""
        digest = hashlib.sha256(content).hexdigest()
        guessed, _ = mimetypes.guess_type(path)
        if not guessed:
            if path.endswith(".py"):
                guessed = "text/x-python"
            elif path.endswith((".txt", ".md", ".log", ".json", ".yaml", ".yml")):
                guessed = "text/plain"
            else:
                guessed = "application/octet-stream"

        preview = ""
        if guessed.startswith("text/") or guessed in {"application/json", "application/javascript"}:
            try:
                preview = content[:500].decode("utf-8", errors="replace")
            except Exception:
                preview = ""

        return cls(
            path=path,
            content=content,
            size_bytes=len(content),
            sha256=digest,
            content_type=guessed,
            preview=preview,
        )


class SandboxProviderAdapter(ABC):
    """Abstract interface for all Phase 2 sandbox execution providers."""

    provider_name: str = "base"

    @abstractmethod
    def discover(self) -> list[SandboxProfile]:
        """Discover available sandbox profiles for this provider."""

    @abstractmethod
    def capabilities(self) -> dict[str, CapabilityStatus]:
        """Return verified/unsupported/unknown/temporarily_unavailable capability states."""

    @abstractmethod
    def health_check(self) -> dict[str, Any]:
        """Check provider health and return a structured status dictionary."""

    @abstractmethod
    def list_resources(self) -> list[dict[str, Any]]:
        """List raw underlying resources (VMs, containers, profiles, accounts)."""

    @abstractmethod
    def provision(self, spec: ProvisionSpec) -> SandboxProfile:
        """Provision a new sandbox resource matching the specification."""

    @abstractmethod
    def allocate(self, resource_id: str, session_id: str) -> dict[str, Any]:
        """Allocate/start an existing sandbox resource for an execution session."""

    @abstractmethod
    def connect(self, resource_id: str) -> dict[str, Any]:
        """Return connection metadata or verify connectivity to the resource."""

    @abstractmethod
    def execute(
        self,
        resource_id: str,
        command: str | list[str],
        *,
        working_dir: str | None = None,
        env: dict[str, str] | None = None,
        timeout_sec: int = 300,
    ) -> ExecutionOutput:
        """Execute a command inside the sandbox resource with a hard timeout."""

    @abstractmethod
    def collect_artifacts(
        self,
        resource_id: str,
        paths: list[str] | None = None,
        *,
        working_dir: str = "/workspace",
    ) -> list[CollectedArtifact]:
        """Collect output artifacts from the sandbox resource."""

    @abstractmethod
    def checkpoint(self, resource_id: str, label: str | None = None) -> dict[str, Any]:
        """Create a checkpoint/snapshot of the sandbox resource if supported."""

    @abstractmethod
    def terminate(self, resource_id: str) -> bool:
        """Stop or delete a sandbox resource."""
