"""Primary OpenCode execution worker running inside an allocated sandbox."""

from __future__ import annotations

import json
import shlex
import time
from typing import TYPE_CHECKING, Any

from app.schemas.execution import CommandResult, ExecutionStatus, ExecutionTask
from app.workers.base import (
    EventEmitter,
    ExecutionWorker,
    WorkerRunResult,
    bounded_timeout,
)

if TYPE_CHECKING:
    from app.providers.base import SandboxProviderAdapter


def _build_opencode_prompt(task: ExecutionTask) -> str:
    """Construct a structured prompt for `opencode run --format json`."""
    parts = [f"Objective: {task.objective}"]
    if task.instructions:
        parts.append(f"Instructions: {task.instructions}")
    if task.repo_url:
        parts.append(f"Repository: {task.repo_url}")
    if task.working_dir:
        parts.append(f"Working directory: {task.working_dir}")
    return "\n\n".join(parts)


def _extract_structured_commands(task: ExecutionTask) -> list[str]:
    """Extract explicit commands from task.metadata if provided."""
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
    return commands


def _extract_verify_commands(task: ExecutionTask) -> list[str]:
    """Extract optional post-opencode verification commands from task.metadata."""
    metadata = task.metadata or {}
    raw = metadata.get("verify_commands")
    if isinstance(raw, list):
        return [str(c).strip() for c in raw if str(c).strip()]
    return []


def _has_opencode_execution_evidence(stdout: str) -> bool:
    """Inspect `opencode run --format json` output for real tool/command execution evidence."""
    if not stdout:
        return False
    for line in stdout.splitlines():
        line = line.strip()
        if not line or not line.startswith("{"):
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict):
            continue
        event_type = str(event.get("type", "")).lower()
        # OpenCode JSON stream emits tool_use / step_finish / command events when tools actually ran.
        if event_type in {"tool_use", "tool_result", "command", "file_edit", "patch"}:
            return True
        part = event.get("part")
        if isinstance(part, dict) and str(part.get("type", "")).lower() in {
            "tool",
            "tool-invocation",
            "tool_use",
            "patch",
        }:
            return True
    return False


class OpenCodeWorker(ExecutionWorker):
    """Primary worker that executes coding tasks inside the sandbox via OpenCode or structured commands."""

    worker_type = "opencode"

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
            f"OpenCodeWorker started for task {task.task_id}",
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

            self.emit(
                emit_event,
                "worker.heartbeat",
                "Checking required workspace tools",
                {"working_dir": working_dir},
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

            has_opencode = self.probe_tool(provider, resource_id, "opencode", working_dir)
            structured_commands = _extract_structured_commands(task)
            verify_commands = _extract_verify_commands(task)

            self.emit(
                emit_event,
                "worker.progress",
                "Executing task in sandbox" if has_opencode else "Executing structured sandbox commands",
                {"opencode_available": has_opencode, "working_dir": working_dir},
            )

            opencode_has_tool_evidence = False
            if has_opencode:
                prompt = _build_opencode_prompt(task)
                cmd = f"opencode run --format json {shlex.quote(prompt)}"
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
                        f"opencode run timed out after {timeout_sec}s"
                        if timed_out
                        else f"opencode run failed with exit code {output.exit_code}"
                    )
                    self.emit(emit_event, "worker.failed", msg, {"exit_code": output.exit_code, "timed_out": timed_out})
                    return WorkerRunResult(
                        status=status,
                        exit_code=int(output.exit_code),
                        stdout="\n".join(stdout_chunks),
                        stderr="\n".join(stderr_chunks),
                        command_results=command_results,
                        error=msg,
                        duration_sec=time.monotonic() - started_at,
                    )
                opencode_has_tool_evidence = _has_opencode_execution_evidence(output.stdout)

                # Run any explicit follow-up or verification commands inside the sandbox.
                for extra_cmd in [*structured_commands, *verify_commands]:
                    self.emit(emit_event, "worker.heartbeat", f"Running verification: {extra_cmd}", {})
                    extra_out = self.run_command_step(
                        provider,
                        resource_id,
                        extra_cmd,
                        working_dir,
                        timeout_sec,
                        emit_event,
                        command_results,
                    )
                    if extra_out.stdout:
                        stdout_chunks.append(extra_out.stdout)
                    if extra_out.stderr:
                        stderr_chunks.append(extra_out.stderr)
                    if extra_out.exit_code != 0:
                        timed_out = bool(getattr(extra_out, "timed_out", False))
                        status = ExecutionStatus.TIMED_OUT if timed_out else ExecutionStatus.FAILED
                        msg = (
                            f"Verification command timed out after {timeout_sec}s: {extra_cmd}"
                            if timed_out
                            else f"Verification command failed with exit code {extra_out.exit_code}: {extra_cmd}"
                        )
                        self.emit(emit_event, "worker.failed", msg, {"exit_code": extra_out.exit_code, "timed_out": timed_out})
                        return WorkerRunResult(
                            status=status,
                            exit_code=int(extra_out.exit_code),
                            stdout="\n".join(stdout_chunks),
                            stderr="\n".join(stderr_chunks),
                            command_results=command_results,
                            error=msg,
                            duration_sec=time.monotonic() - started_at,
                        )
            elif structured_commands:
                for cmd in [*structured_commands, *verify_commands]:
                    self.emit(emit_event, "worker.heartbeat", f"Executing command: {cmd}", {})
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
                        self.emit(emit_event, "worker.failed", msg, {"exit_code": output.exit_code, "timed_out": timed_out})
                        return WorkerRunResult(
                            status=status,
                            exit_code=int(output.exit_code),
                            stdout="\n".join(stdout_chunks),
                            stderr="\n".join(stderr_chunks),
                            command_results=command_results,
                            error=msg,
                            duration_sec=time.monotonic() - started_at,
                        )
            else:
                msg = (
                    "opencode CLI is not available in the sandbox and no structured "
                    "commands were provided in task.metadata"
                )
                self.emit(emit_event, "worker.failed", msg, {"opencode_available": False})
                return WorkerRunResult(
                    status=ExecutionStatus.FAILED,
                    exit_code=127,
                    error=msg,
                    duration_sec=time.monotonic() - started_at,
                )

            artifacts = self.collect_and_emit_artifacts(provider, resource_id, working_dir, emit_event)

            # Never treat AI text alone as proof of execution: require real command/file/test evidence.
            has_real_evidence = bool(
                artifacts
                or structured_commands
                or verify_commands
                or opencode_has_tool_evidence
            )
            if not has_real_evidence:
                msg = (
                    "OpenCode returned no verifiable execution evidence "
                    "(no file artifacts, tool events, or verification commands)"
                )
                self.emit(emit_event, "worker.failed", msg, {"evidence_missing": True})
                return WorkerRunResult(
                    status=ExecutionStatus.FAILED,
                    exit_code=1,
                    stdout="\n".join(stdout_chunks),
                    stderr="\n".join(stderr_chunks),
                    command_results=command_results,
                    artifacts=artifacts,
                    error=msg,
                    duration_sec=time.monotonic() - started_at,
                )

            self.emit(
                emit_event,
                "worker.progress",
                "OpenCodeWorker completed with verified execution evidence",
                {"commands": len(command_results), "artifacts": len(artifacts)},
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
            msg = f"OpenCodeWorker execution error: {exc}"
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
