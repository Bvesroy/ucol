"""Shell execution worker for Python, JS/TS, Git, and shell commands inside a sandbox."""

from __future__ import annotations

import time
from typing import TYPE_CHECKING

from app.schemas.execution import CommandResult, ExecutionStatus, ExecutionTask
from app.workers.base import (
    EventEmitter,
    ExecutionWorker,
    WorkerRunResult,
    bounded_timeout,
)

if TYPE_CHECKING:
    from app.providers.base import SandboxProviderAdapter


def _resolve_shell_commands(task: ExecutionTask) -> list[str]:
    """Extract ordered shell commands from task metadata or instructions."""
    metadata = task.metadata or {}
    commands: list[str] = []
    raw_commands = metadata.get("commands")
    if isinstance(raw_commands, list):
        commands.extend(str(c).strip() for c in raw_commands if str(c).strip())
    single_cmd = metadata.get("command")
    if isinstance(single_cmd, str) and single_cmd.strip():
        commands.append(single_cmd.strip())
    script = metadata.get("script")
    if isinstance(script, str) and script.strip():
        commands.append(script.strip())
    if not commands and task.instructions and task.instructions.strip():
        commands.append(task.instructions.strip())
    return commands


class ShellWorker(ExecutionWorker):
    """Worker that runs build, test, git, and shell commands inside the allocated sandbox."""

    worker_type = "shell"

    def run(
        self,
        task: ExecutionTask,
        provider: SandboxProviderAdapter,
        resource_id: str,
        emit_event: EventEmitter | None,
    ) -> WorkerRunResult:
        started_at = time.monotonic()
        command_results: list[CommandResult] = []
        stdout_chunks: list[str] = []
        stderr_chunks: list[str] = []

        self.emit(
            emit_event,
            "worker.started",
            f"ShellWorker started for task {task.task_id}",
            {"worker_type": self.worker_type, "resource_id": resource_id},
        )

        try:
            working_dir = self.validate_sandbox(provider, resource_id, task.working_dir)
        except ValueError as exc:
            self.emit(emit_event, "worker.failed", str(exc), {"error": str(exc)})
            return WorkerRunResult(
                status=ExecutionStatus.FAILED,
                exit_code=1,
                error=str(exc),
                duration_sec=time.monotonic() - started_at,
            )

        cap_ok, cap_reason = self.check_provider_exec_capability(provider)
        if not cap_ok:
            msg = cap_reason or "Sandbox provider does not support execution"
            self.emit(emit_event, "worker.failed", msg, {"error": msg})
            return WorkerRunResult(
                status=ExecutionStatus.FAILED,
                exit_code=1,
                error=msg,
                duration_sec=time.monotonic() - started_at,
            )

        commands = _resolve_shell_commands(task)
        if not commands:
            msg = "No shell commands provided in task.metadata or task.instructions"
            self.emit(emit_event, "worker.failed", msg, {"error": msg})
            return WorkerRunResult(
                status=ExecutionStatus.FAILED,
                exit_code=1,
                error=msg,
                duration_sec=time.monotonic() - started_at,
            )

        timeout_sec = bounded_timeout(task)

        try:
            prep_output = self.prepare_working_dir(provider, resource_id, working_dir, timeout_sec=min(30, timeout_sec))
            if prep_output.exit_code != 0:
                msg = f"Failed to prepare working directory {working_dir}: {prep_output.stderr.strip()}"
                self.emit(emit_event, "worker.failed", msg, {"exit_code": prep_output.exit_code})
                return WorkerRunResult(
                    status=ExecutionStatus.FAILED,
                    exit_code=int(prep_output.exit_code),
                    stdout=prep_output.stdout,
                    stderr=prep_output.stderr,
                    error=msg,
                    duration_sec=time.monotonic() - started_at,
                )

            missing_tools = self.check_required_tools(task, provider, resource_id, working_dir)
            if missing_tools:
                msg = f"Missing required tools in sandbox: {', '.join(missing_tools)}"
                self.emit(emit_event, "worker.failed", msg, {"missing_tools": missing_tools})
                return WorkerRunResult(
                    status=ExecutionStatus.FAILED,
                    exit_code=127,
                    error=msg,
                    duration_sec=time.monotonic() - started_at,
                )

            total = len(commands)
            for idx, cmd in enumerate(commands, start=1):
                self.emit(
                    emit_event,
                    "worker.heartbeat",
                    f"Executing command {idx}/{total}",
                    {"index": idx, "total": total, "command": cmd},
                )
                output = self.run_command_step(
                    provider,
                    resource_id,
                    cmd,
                    working_dir,
                    timeout_sec,
                    emit_event,
                    command_results,
                )
                if output.stdout:
                    stdout_chunks.append(output.stdout)
                if output.stderr:
                    stderr_chunks.append(output.stderr)
                if output.exit_code != 0:
                    timed_out = bool(getattr(output, "timed_out", False))
                    status = ExecutionStatus.TIMED_OUT if timed_out else ExecutionStatus.FAILED
                    msg = (
                        f"Command timed out after {timeout_sec}s: {cmd}"
                        if timed_out
                        else f"Command failed with exit code {output.exit_code}: {cmd}"
                    )
                    self.emit(
                        emit_event,
                        "worker.failed",
                        msg,
                        {"exit_code": output.exit_code, "command": cmd, "timed_out": timed_out},
                    )
                    artifacts = self.collect_and_emit_artifacts(provider, resource_id, working_dir, emit_event)
                    return WorkerRunResult(
                        status=status,
                        exit_code=int(output.exit_code),
                        stdout="\n".join(stdout_chunks),
                        stderr="\n".join(stderr_chunks),
                        command_results=command_results,
                        artifacts=artifacts,
                        error=msg,
                        duration_sec=time.monotonic() - started_at,
                    )

            artifacts = self.collect_and_emit_artifacts(provider, resource_id, working_dir, emit_event)
            self.emit(
                emit_event,
                "worker.progress",
                f"ShellWorker completed {total} command(s)",
                {"commands": total, "artifacts": len(artifacts)},
            )
            return WorkerRunResult(
                status=ExecutionStatus.SUCCEEDED,
                exit_code=0,
                stdout="\n".join(stdout_chunks),
                stderr="\n".join(stderr_chunks),
                command_results=command_results,
                artifacts=artifacts,
                error=None,
                duration_sec=time.monotonic() - started_at,
            )
        except Exception as exc:
            msg = f"ShellWorker execution error: {exc}"
            self.emit(emit_event, "worker.failed", msg, {"error": str(exc)})
            return WorkerRunResult(
                status=ExecutionStatus.FAILED,
                exit_code=1,
                stdout="\n".join(stdout_chunks),
                stderr="\n".join(stderr_chunks),
                command_results=command_results,
                error=msg,
                duration_sec=time.monotonic() - started_at,
            )
