"""Base worker interface, result model, and shared sandbox execution helpers."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import PurePosixPath
import shlex
from typing import TYPE_CHECKING, Any, Callable

from app.schemas.execution import CapabilityStatus, CommandResult, ExecutionStatus, ExecutionTask

if TYPE_CHECKING:
    from app.providers.base import CollectedArtifact, ExecutionOutput, SandboxProviderAdapter

EventEmitter = Callable[[str, str, dict[str, Any] | None], Any]

MAX_TAIL_CHARS = 4000
DEFAULT_WORKING_DIR = "/workspace"
MAX_TIMEOUT_SEC = 3600


@dataclass
class WorkerRunResult:
    """Structured outcome returned by an ExecutionWorker run."""

    status: ExecutionStatus
    exit_code: int
    stdout: str = ""
    stderr: str = ""
    command_results: list[CommandResult] = field(default_factory=list)
    artifacts: list[CollectedArtifact] = field(default_factory=list)
    error: str | None = None
    duration_sec: float = 0.0


def tail_text(text: str, max_chars: int = MAX_TAIL_CHARS) -> str:
    """Return at most the trailing max_chars of text."""
    if not text:
        return ""
    if len(text) <= max_chars:
        return text
    return text[-max_chars:]


def validate_working_dir(working_dir: str | None) -> str:
    """Validate and normalize a sandbox working directory path."""
    raw = (working_dir or DEFAULT_WORKING_DIR).strip()
    if not raw:
        raw = DEFAULT_WORKING_DIR
    path = PurePosixPath(raw)
    if not path.is_absolute():
        raise ValueError(f"working_dir must be an absolute POSIX path: {raw!r}")
    if ".." in path.parts:
        raise ValueError(f"working_dir must not contain '..' traversal: {raw!r}")
    return str(path)


def bounded_timeout(task: ExecutionTask) -> int:
    """Extract a bounded execution timeout in seconds from task requirements."""
    timeout = getattr(task.resource_requirements, "timeout_sec", 300) or 300
    return max(1, min(int(timeout), MAX_TIMEOUT_SEC))


def make_command_result(command: str, output: ExecutionOutput) -> CommandResult:
    """Convert a provider ExecutionOutput into a contract CommandResult."""
    return CommandResult(
        command=command,
        exit_code=int(output.exit_code),
        duration_sec=float(getattr(output, "duration_sec", 0.0) or 0.0),
        stdout_tail=tail_text(getattr(output, "stdout", "") or ""),
        stderr_tail=tail_text(getattr(output, "stderr", "") or ""),
    )


class ExecutionWorker(ABC):
    """Abstract base class for sandboxed task execution workers."""

    worker_type: str = "base"

    @abstractmethod
    def run(
        self,
        task: ExecutionTask,
        provider: SandboxProviderAdapter,
        resource_id: str,
        emit_event: EventEmitter | None,
    ) -> WorkerRunResult:
        """Execute a task inside the allocated sandbox via provider.execute()."""

    @staticmethod
    def emit(
        emit_event: EventEmitter | None,
        event_type: str,
        message: str,
        data: dict[str, Any] | None = None,
    ) -> None:
        """Safely emit an execution event if a callback is provided."""
        if emit_event is None:
            return
        emit_event(event_type, message, data or {})

    @staticmethod
    def validate_sandbox(
        provider: SandboxProviderAdapter,
        resource_id: str,
        working_dir: str | None,
    ) -> str:
        """Validate provider, resource_id, and working_dir before execution."""
        if provider is None:
            raise ValueError("Sandbox provider adapter is required")
        if not resource_id or not resource_id.strip():
            raise ValueError("Sandbox resource_id is required")
        return validate_working_dir(working_dir)

    @staticmethod
    def check_provider_exec_capability(provider: SandboxProviderAdapter) -> tuple[bool, str | None]:
        """Check whether the provider supports command execution."""
        caps_fn = getattr(provider, "capabilities", None)
        if not callable(caps_fn):
            return True, None
        caps = caps_fn()
        if isinstance(caps, dict):
            exec_cap = caps.get("exec")
            if exec_cap in (
                CapabilityStatus.UNSUPPORTED,
                CapabilityStatus.UNSUPPORTED.value,
                CapabilityStatus.TEMPORARILY_UNAVAILABLE,
                CapabilityStatus.TEMPORARILY_UNAVAILABLE.value,
            ):
                return False, f"Provider exec capability is {exec_cap}"
        return True, None

    _LOGICAL_TOOL_BINARIES = {
        "run_command": "sh",
        "read_file": "sh",
        "write_file": "sh",
        "edit_file": "sh",
        "list_dir": "sh",
        "search_code": "sh",
    }

    @classmethod
    def probe_tool(
        cls,
        provider: SandboxProviderAdapter,
        resource_id: str,
        tool_name: str,
        working_dir: str,
        timeout_sec: int = 15,
    ) -> bool:
        """Probe whether a tool binary (or mapped logical tool) is available inside the sandbox."""
        binary_name = cls._LOGICAL_TOOL_BINARIES.get(tool_name, tool_name)
        cmd = f"command -v {shlex.quote(binary_name)}"
        output = provider.execute(
            resource_id,
            cmd,
            working_dir=working_dir,
            timeout_sec=timeout_sec,
        )
        return output.exit_code == 0

    def check_required_tools(
        self,
        task: ExecutionTask,
        provider: SandboxProviderAdapter,
        resource_id: str,
        working_dir: str,
    ) -> list[str]:
        """Return a list of required tools missing inside the sandbox."""
        missing: list[str] = []
        for tool in task.required_tools or []:
            tool_name = str(tool).strip()
            if not tool_name:
                continue
            if not self.probe_tool(provider, resource_id, tool_name, working_dir):
                missing.append(tool_name)
        return missing

    @staticmethod
    def prepare_working_dir(
        provider: SandboxProviderAdapter,
        resource_id: str,
        working_dir: str,
        timeout_sec: int = 30,
    ) -> ExecutionOutput:
        """Create the working directory inside the sandbox."""
        cmd = f"mkdir -p {shlex.quote(working_dir)}"
        return provider.execute(
            resource_id,
            cmd,
            working_dir="/",
            timeout_sec=timeout_sec,
        )

    def run_command_step(
        self,
        provider: SandboxProviderAdapter,
        resource_id: str,
        command: str,
        working_dir: str,
        timeout_sec: int,
        emit_event: EventEmitter | None,
        command_results: list[CommandResult],
    ) -> ExecutionOutput:
        """Execute a single command in the sandbox and emit completion event."""
        output = provider.execute(
            resource_id,
            command,
            working_dir=working_dir,
            timeout_sec=timeout_sec,
        )
        cmd_result = make_command_result(command, output)
        command_results.append(cmd_result)
        self.emit(
            emit_event,
            "worker.command_completed",
            f"Command {command} exited with {output.exit_code}",
            {
                "command": command,
                "exit_code": int(output.exit_code),
                "duration_sec": cmd_result.duration_sec,
            },
        )
        return output

    def collect_and_emit_artifacts(
        self,
        provider: SandboxProviderAdapter,
        resource_id: str,
        working_dir: str,
        emit_event: EventEmitter | None,
        paths: list[str] | None = None,
    ) -> list[CollectedArtifact]:
        """Collect artifacts from the sandbox and emit artifact.created events."""
        collect_fn = getattr(provider, "collect_artifacts", None)
        if not callable(collect_fn):
            return []
        artifacts = list(collect_fn(resource_id, paths=paths, working_dir=working_dir) or [])
        for artifact in artifacts:
            self.emit(
                emit_event,
                "artifact.created",
                f"Artifact created: {artifact.path}",
                {
                    "path": artifact.path,
                    "size_bytes": getattr(artifact, "size_bytes", 0),
                    "sha256": getattr(artifact, "sha256", ""),
                },
            )
        return artifacts
