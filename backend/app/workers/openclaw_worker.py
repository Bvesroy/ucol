"""Secondary OpenClaw worker with explicit capability probing and fail-closed behavior."""

from __future__ import annotations

import shlex
import time
from typing import TYPE_CHECKING

from app.schemas.execution import CapabilityStatus, CommandResult, ExecutionStatus, ExecutionTask
from app.workers.base import (
    EventEmitter,
    ExecutionWorker,
    WorkerRunResult,
    bounded_timeout,
)

if TYPE_CHECKING:
    from app.providers.base import SandboxProviderAdapter


class OpenClawWorker(ExecutionWorker):
    """Secondary worker that probes OpenClaw availability and fails explicitly if unsupported."""

    worker_type = "openclaw"

    def probe(
        self,
        provider: SandboxProviderAdapter,
        resource_id: str,
        working_dir: str = "/workspace",
    ) -> CapabilityStatus:
        """Probe whether `openclaw` is installed and usable inside the sandbox."""
        cap_ok, _ = self.check_provider_exec_capability(provider)
        if not cap_ok:
            return CapabilityStatus.TEMPORARILY_UNAVAILABLE
        if self.probe_tool(provider, resource_id, "openclaw", working_dir):
            return CapabilityStatus.VERIFIED
        return CapabilityStatus.UNSUPPORTED

    def run(
        self,
        task: ExecutionTask,
        provider: SandboxProviderAdapter,
        resource_id: str,
        emit_event: EventEmitter | None,
    ) -> WorkerRunResult:
        started_at = time.monotonic()
        command_results: list[CommandResult] = []

        self.emit(
            emit_event,
            "worker.started",
            f"OpenClawWorker started for task {task.task_id}",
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

        try:
            capability = self.probe(provider, resource_id, working_dir)
            if capability != CapabilityStatus.VERIFIED:
                msg = (
                    f"OpenClawWorker cannot run: openclaw capability is "
                    f"{capability.value} in sandbox {resource_id}"
                )
                self.emit(
                    emit_event,
                    "worker.failed",
                    msg,
                    {"capability_status": capability.value},
                )
                return WorkerRunResult(
                    status=ExecutionStatus.FAILED,
                    exit_code=127,
                    error=msg,
                    duration_sec=time.monotonic() - started_at,
                )

            timeout_sec = bounded_timeout(task)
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

            prompt = task.instructions or task.objective
            cmd = f"openclaw run {shlex.quote(prompt)}"
            self.emit(emit_event, "worker.progress", "Executing task via openclaw", {"working_dir": working_dir})
            output = self.run_command_step(
                provider,
                resource_id,
                cmd,
                working_dir,
                timeout_sec,
                emit_event,
                command_results,
            )
            if output.exit_code != 0:
                msg = f"openclaw exited with {output.exit_code}"
                self.emit(emit_event, "worker.failed", msg, {"exit_code": output.exit_code})
                return WorkerRunResult(
                    status=ExecutionStatus.FAILED,
                    exit_code=int(output.exit_code),
                    stdout=output.stdout,
                    stderr=output.stderr,
                    command_results=command_results,
                    error=msg,
                    duration_sec=time.monotonic() - started_at,
                )

            artifacts = self.collect_and_emit_artifacts(provider, resource_id, working_dir, emit_event)
            return WorkerRunResult(
                status=ExecutionStatus.SUCCEEDED,
                exit_code=0,
                stdout=output.stdout,
                stderr=output.stderr,
                command_results=command_results,
                artifacts=artifacts,
                error=None,
                duration_sec=time.monotonic() - started_at,
            )
        except Exception as exc:
            msg = f"OpenClawWorker execution error: {exc}"
            self.emit(emit_event, "worker.failed", msg, {"error": str(exc)})
            return WorkerRunResult(
                status=ExecutionStatus.FAILED,
                exit_code=1,
                command_results=command_results,
                error=msg,
                duration_sec=time.monotonic() - started_at,
            )
