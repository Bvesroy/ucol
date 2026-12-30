"""Execution lifecycle service: policy enforcement, sandbox allocation, worker run, events, logs, and artifacts."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import logging
from pathlib import Path, PurePosixPath
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.execution import (
    ArtifactModel,
    ExecutionEventModel,
    ExecutionSessionModel,
)
from app.models.task import Task
from app.schemas.execution import (
    ApprovalFlags,
    Artifact,
    CommandResult,
    ExecutionEvent,
    ExecutionEventCreate,
    ExecutionLogsResponse,
    ExecutionResult,
    ExecutionSession,
    ExecutionStatus,
    ExecutionTask,
    RecoveryEligibility,
    RecoveryResponse,
    ResourceRequirements,
    ToolPermission,
    WorkerType,
)
from app.security.redaction import enforce_execution_policy, redact_secrets
from app.security.repo_policy import ArtifactIntegrityError
from app.services.checkpoint_service import CheckpointService
from app.services.sandbox_manager import SandboxManager
from app.services.state_machine import InvalidStateTransitionError, TaskNotFoundError
from app.workers import OpenClawWorker, OpenCodeWorker, ShellWorker
from app.workers.base import ExecutionWorker, WorkerRunResult

logger = logging.getLogger(__name__)

MAX_TAIL_CHARS = 4000
MAX_LOG_RESPONSE_CHARS = 65536
ARTIFACTS_BASE_DIR = Path("data/artifacts")

_TERMINAL_STATUSES = {
    ExecutionStatus.SUCCEEDED.value,
    ExecutionStatus.FAILED.value,
    ExecutionStatus.CANCELLED.value,
    ExecutionStatus.TIMED_OUT.value,
}


def utcnow() -> datetime:
    """Return the current UTC timestamp."""
    return datetime.now(timezone.utc)


def _tail_redacted(text: str | None, max_chars: int = MAX_TAIL_CHARS) -> str:
    if not text:
        return ""
    redacted = redact_secrets(text)
    if len(redacted) <= max_chars:
        return redacted
    return redacted[-max_chars:]


def _redact_error(error: dict[str, Any] | str | None) -> dict[str, Any] | str | None:
    if error is None:
        return None
    if isinstance(error, str):
        return redact_secrets(error)
    return {k: (redact_secrets(v) if isinstance(v, str) else v) for k, v in error.items()}


def _to_execution_session(row: ExecutionSessionModel) -> ExecutionSession:
    result_obj = (
        ExecutionResult.model_validate(row.result)
        if isinstance(row.result, dict)
        else None
    )
    return ExecutionSession(
        schema_version="2.0",
        session_id=row.session_id,
        task_id=row.task_id,
        subtask_id=row.subtask_id,
        idempotency_key=row.idempotency_key,
        sandbox_id=row.sandbox_id,
        provider=row.provider,
        worker_type=WorkerType(row.worker_type),
        status=ExecutionStatus(row.status),
        started_at=row.started_at,
        last_heartbeat_at=row.last_heartbeat_at,
        checkpoint_id=row.checkpoint_id,
        result=result_obj,
        metadata=dict(row.metadata_json or {}),
    )


def _get_session_or_raise(db: Session, session_id: str) -> ExecutionSessionModel:
    row = db.get(ExecutionSessionModel, session_id)
    if row is None:
        raise TaskNotFoundError(
            session_id,
            message=f"Execution session '{session_id}' not found",
        )
    return row


def _select_worker(worker_type: WorkerType) -> ExecutionWorker:
    if worker_type == WorkerType.OPENCODE:
        return OpenCodeWorker()
    if worker_type == WorkerType.OPENCLAW:
        return OpenClawWorker()
    if worker_type == WorkerType.SHELL:
        return ShellWorker()
    raise ValueError(f"Unsupported worker_type: {worker_type}")


def _safe_artifact_relpath(raw_path: str) -> Path:
    posix = PurePosixPath(raw_path.replace("\\", "/"))
    parts = [p for p in posix.parts if p not in ("", "/", ".", "..")]
    if not parts:
        return Path("artifact.bin")
    return Path(*parts)


def _persist_artifacts(
    db: Session,
    session_id: str,
    task_id: str,
    collected: list[Any],
) -> list[Artifact]:
    if not collected:
        return []

    session_dir = (ARTIFACTS_BASE_DIR / session_id).resolve()
    session_dir.mkdir(parents=True, exist_ok=True)
    saved: list[Artifact] = []

    for item in collected:
        rel_path = _safe_artifact_relpath(str(getattr(item, "path", "artifact.bin")))
        target_path = (session_dir / rel_path).resolve()
        if session_dir not in target_path.parents and target_path != session_dir:
            continue
        target_path.parent.mkdir(parents=True, exist_ok=True)

        content_bytes: bytes = getattr(item, "content", b"") or b""
        if isinstance(content_bytes, str):
            content_bytes = content_bytes.encode("utf-8", errors="replace")
        target_path.write_bytes(content_bytes)
        actual_sha256 = hashlib.sha256(content_bytes).hexdigest()
        declared_sha256 = str(getattr(item, "sha256", "") or "").strip().lower()
        if declared_sha256 and declared_sha256 != actual_sha256:
            target_path.unlink(missing_ok=True)
            raise ValueError(
                f"Artifact SHA-256 mismatch for {rel_path}: declared={declared_sha256}, actual={actual_sha256}"
            )

        content_type = str(
            getattr(item, "content_type", "application/octet-stream")
            or "application/octet-stream"
        )
        raw_preview = getattr(item, "preview", None)
        preview = redact_secrets(raw_preview) if isinstance(raw_preview, str) else None

        text_content: str | None = None
        if content_type.startswith("text/") or content_type in {
            "application/json",
            "application/javascript",
        }:
            text_content = redact_secrets(
                content_bytes.decode("utf-8", errors="replace")
            )

        model = ArtifactModel(
            session_id=session_id,
            task_id=task_id,
            path=str(getattr(item, "path", rel_path.as_posix())),
            sha256=actual_sha256,
            size_bytes=len(content_bytes),
            content_type=content_type,
            preview=preview,
            content=text_content,
        )
        db.add(model)
        db.flush()
        saved.append(
            Artifact.model_validate(model).model_copy(
                update={
                    "integrity_status": "verified",
                    "verified_sha256": actual_sha256,
                    "verified_size_bytes": len(content_bytes),
                    "verified_at": utcnow(),
                    "verification_source": "backend_disk_sha256",
                }
            )
        )

    return saved


def append_execution_event(
    db: Session,
    session_id: str,
    payload: ExecutionEventCreate,
    *,
    commit: bool = True,
) -> tuple[ExecutionEvent, bool]:
    """Append an execution event idempotently by idempotency_key."""
    session = _get_session_or_raise(db, session_id)

    if payload.idempotency_key is not None:
        existing = db.execute(
            select(ExecutionEventModel).where(
                ExecutionEventModel.session_id == session_id,
                ExecutionEventModel.idempotency_key == payload.idempotency_key,
            )
        ).scalar_one_or_none()
        if existing is not None:
            return ExecutionEvent.model_validate(existing), False

    event = ExecutionEventModel(
        session_id=session_id,
        task_id=session.task_id,
        event_type=payload.event_type,
        message=redact_secrets(payload.message),
        data=payload.data,
        idempotency_key=payload.idempotency_key,
    )

    try:
        db.add(event)
        if payload.event_type == "worker.heartbeat":
            session.last_heartbeat_at = utcnow()
        if commit:
            db.commit()
            db.refresh(event)
        else:
            db.flush()
        return ExecutionEvent.model_validate(event), True
    except IntegrityError:
        db.rollback()
        if payload.idempotency_key is not None:
            existing = db.execute(
                select(ExecutionEventModel).where(
                    ExecutionEventModel.session_id == session_id,
                    ExecutionEventModel.idempotency_key == payload.idempotency_key,
                )
            ).scalar_one_or_none()
            if existing is not None:
                return ExecutionEvent.model_validate(existing), False
        raise


def list_execution_events(
    db: Session,
    session_id: str,
    limit: int = 50,
) -> list[ExecutionEvent]:
    """Return chronological execution events for a session."""
    _get_session_or_raise(db, session_id)
    stmt = (
        select(ExecutionEventModel)
        .where(ExecutionEventModel.session_id == session_id)
        .order_by(ExecutionEventModel.created_at.asc(), ExecutionEventModel.id.asc())
        .limit(limit)
    )
    rows = db.execute(stmt).scalars().all()
    return [ExecutionEvent.model_validate(row) for row in rows]


def submit_execution(
    db: Session,
    task: ExecutionTask,
    manager: SandboxManager,
) -> tuple[ExecutionSession, bool]:
    """Submit an ExecutionTask idempotently, reserve a sandbox, run worker, and release."""
    existing = db.execute(
        select(ExecutionSessionModel).where(
            ExecutionSessionModel.idempotency_key == task.idempotency_key
        )
    ).scalar_one_or_none()
    if existing is not None:
        return _to_execution_session(existing), False

    enforce_execution_policy(task)

    if db.get(Task, task.task_id) is None:
        raise TaskNotFoundError(task.task_id)

    profile = manager.select_sandbox(task, db=db)

    session = ExecutionSessionModel(
        task_id=task.task_id,
        subtask_id=task.subtask_id,
        idempotency_key=task.idempotency_key,
        sandbox_id=profile.profile_id,
        provider=profile.provider,
        worker_type=task.worker_type.value,
        status=ExecutionStatus.PENDING.value,
        objective=task.objective,
        instructions=task.instructions,
        working_dir=task.working_dir,
        repo_url=task.repo_url,
        required_tools=list(task.required_tools),
        tool_permissions=[p.model_dump(mode="json") for p in task.tool_permissions],
        resource_requirements=task.resource_requirements.model_dump(mode="json"),
        approval_flags=task.approval_flags.model_dump(mode="json"),
        checkpoint_id=task.checkpoint_id,
        preferred_provider=task.preferred_provider,
        metadata_json=dict(task.metadata),
    )

    try:
        db.add(session)
        db.commit()
        db.refresh(session)
    except IntegrityError:
        db.rollback()
        existing = db.execute(
            select(ExecutionSessionModel).where(
                ExecutionSessionModel.idempotency_key == task.idempotency_key
            )
        ).scalar_one_or_none()
        if existing is not None:
            return _to_execution_session(existing), False
        raise

    session_id = session.session_id

    def emit_cb(event_type: str, message: str, data: dict[str, Any] | None = None) -> None:
        append_execution_event(
            db,
            session_id,
            ExecutionEventCreate(
                event_type=event_type,
                message=message,
                data=data,
            ),
            commit=True,
        )

    emit_cb(
        "sandbox.requested",
        f"Requested sandbox {profile.profile_id} ({profile.provider})",
        {"profile_id": profile.profile_id, "provider": profile.provider},
    )

    manager.reserve_sandbox(
        db,
        session_id,
        profile,
        lease_sec=max(task.resource_requirements.timeout_sec, 60),
    )

    try:
        session.status = ExecutionStatus.ALLOCATING.value
        db.commit()

        provider = manager.get_provider(profile.provider)
        alloc_info = provider.allocate(profile.resource_id, session_id)
        if isinstance(alloc_info, dict) and alloc_info.get("sandbox_id"):
            session.sandbox_id = str(alloc_info["sandbox_id"])

        emit_cb(
            "sandbox.allocated",
            f"Allocated sandbox {session.sandbox_id}",
            {"sandbox_id": session.sandbox_id, "provider": profile.provider},
        )

        now = utcnow()
        session.status = ExecutionStatus.READY.value
        session.started_at = now
        session.last_heartbeat_at = now
        db.commit()

        emit_cb(
            "sandbox.ready",
            f"Sandbox {session.sandbox_id} ready for {task.worker_type.value} worker",
            {"sandbox_id": session.sandbox_id},
        )

        session.status = ExecutionStatus.RUNNING.value
        db.commit()

        worker = _select_worker(task.worker_type)
        worker_result: WorkerRunResult = worker.run(
            task,
            provider,
            profile.resource_id,
            emit_cb,
        )

        redacted_stdout = redact_secrets(worker_result.stdout or "")
        redacted_stderr = redact_secrets(worker_result.stderr or "")
        session.stdout_log = redacted_stdout
        session.stderr_log = redacted_stderr

        saved_artifacts = _persist_artifacts(
            db,
            session_id,
            task.task_id,
            worker_result.artifacts,
        )

        redacted_commands = [
            CommandResult(
                command=redact_secrets(cmd.command),
                exit_code=cmd.exit_code,
                duration_sec=cmd.duration_sec,
                stdout_tail=_tail_redacted(cmd.stdout_tail),
                stderr_tail=_tail_redacted(cmd.stderr_tail),
            )
            for cmd in worker_result.command_results
        ]

        exec_result = ExecutionResult(
            schema_version="2.0",
            session_id=session_id,
            task_id=task.task_id,
            status=worker_result.status,
            exit_code=worker_result.exit_code,
            stdout_tail=_tail_redacted(redacted_stdout),
            stderr_tail=_tail_redacted(redacted_stderr),
            artifacts=saved_artifacts,
            command_results=redacted_commands,
            error=_redact_error(worker_result.error),
            duration_sec=float(worker_result.duration_sec or 0.0),
        )

        session.status = worker_result.status.value
        session.result = exec_result.model_dump(mode="json")
        session.last_heartbeat_at = utcnow()
        db.commit()
        db.refresh(session)
    except Exception as exc:
        logger.exception("Execution session %s failed: %s", session_id, exc)
        redacted_msg = redact_secrets(str(exc))
        failure_result = ExecutionResult(
            schema_version="2.0",
            session_id=session_id,
            task_id=task.task_id,
            status=ExecutionStatus.FAILED,
            exit_code=None,
            stdout_tail=_tail_redacted(session.stdout_log),
            stderr_tail=_tail_redacted(session.stderr_log),
            artifacts=[],
            command_results=[],
            error=redacted_msg,
            duration_sec=0.0,
        )
        session.status = ExecutionStatus.FAILED.value
        session.result = failure_result.model_dump(mode="json")
        session.last_heartbeat_at = utcnow()
        db.commit()
        db.refresh(session)

        event_name = (
            "sandbox.failed"
            if session.started_at is None
            else "worker.failed"
        )
        emit_cb(event_name, redacted_msg, {"error": redacted_msg})
    finally:
        released_count = manager.release_sandbox(db, session_id)
        if released_count >= 0:
            emit_cb(
                "sandbox.released",
                f"Released sandbox {session.sandbox_id}",
                {"sandbox_id": session.sandbox_id, "released_count": released_count},
            )

    return _to_execution_session(session), True


def get_execution(db: Session, session_id: str) -> ExecutionSession:
    """Return an ExecutionSession by session_id."""
    row = _get_session_or_raise(db, session_id)
    return _to_execution_session(row)


def list_executions(
    db: Session,
    task_id: str | None = None,
    status: ExecutionStatus | str | None = None,
    limit: int = 20,
) -> list[ExecutionSession]:
    """List execution sessions ordered newest-first with optional filters."""
    stmt = select(ExecutionSessionModel)
    if task_id is not None:
        stmt = stmt.where(ExecutionSessionModel.task_id == task_id)
    if status is not None:
        status_val = status.value if isinstance(status, ExecutionStatus) else str(status)
        stmt = stmt.where(ExecutionSessionModel.status == status_val)

    stmt = stmt.order_by(
        ExecutionSessionModel.created_at.desc(),
        ExecutionSessionModel.session_id.desc(),
    ).limit(limit)
    rows = db.execute(stmt).scalars().all()
    return [_to_execution_session(row) for row in rows]


def cancel_execution(
    db: Session,
    session_id: str,
    manager: SandboxManager,
) -> ExecutionSession:
    """Idempotently cancel an execution session, terminate sandbox, and release reservation."""
    row = _get_session_or_raise(db, session_id)

    if row.status == ExecutionStatus.CANCELLED.value:
        manager.release_sandbox(db, session_id)
        return _to_execution_session(row)

    if row.status in _TERMINAL_STATUSES:
        raise InvalidStateTransitionError(
            row.status,
            ExecutionStatus.CANCELLED.value,
            f"Cannot cancel execution session in terminal '{row.status}' state",
        )

    if row.provider and row.sandbox_id:
        resource_id = (
            row.sandbox_id.split(":", 1)[1]
            if ":" in row.sandbox_id
            else row.sandbox_id
        )
        try:
            provider = manager.get_provider(row.provider)
            provider.terminate(resource_id)
        except Exception as exc:
            logger.warning(
                "Best-effort terminate failed for session %s (%s): %s",
                session_id,
                row.sandbox_id,
                exc,
            )

    released_count = manager.release_sandbox(db, session_id)
    row.status = ExecutionStatus.CANCELLED.value
    row.updated_at = utcnow()
    db.commit()
    db.refresh(row)

    append_execution_event(
        db,
        session_id,
        ExecutionEventCreate(
            event_type="sandbox.released",
            message=f"Execution cancelled and sandbox {row.sandbox_id} released",
            data={"sandbox_id": row.sandbox_id, "released_count": released_count},
        ),
        commit=True,
    )
    return _to_execution_session(row)


def _task_from_session(row: ExecutionSessionModel) -> ExecutionTask:
    return ExecutionTask(
        schema_version="2.0",
        task_id=row.task_id,
        subtask_id=row.subtask_id,
        idempotency_key=row.idempotency_key,
        objective=row.objective,
        instructions=row.instructions,
        worker_type=WorkerType(row.worker_type),
        repo_url=row.repo_url,
        working_dir=row.working_dir,
        required_tools=list(row.required_tools or []),
        tool_permissions=[
            ToolPermission.model_validate(p) for p in (row.tool_permissions or [])
        ],
        resource_requirements=ResourceRequirements.model_validate(
            row.resource_requirements or {}
        ),
        approval_flags=ApprovalFlags.model_validate(row.approval_flags or {}),
        checkpoint_id=row.checkpoint_id,
        preferred_provider=row.preferred_provider,
        metadata=dict(row.metadata_json or {}),
    )


def recover_execution(
    db: Session,
    session_id: str,
    manager: SandboxManager,
) -> RecoveryResponse:
    """Evaluate recovery eligibility and safely resume from checkpoint when eligible."""
    row = _get_session_or_raise(db, session_id)
    task = _task_from_session(row)
    eligibility = CheckpointService().evaluate_recovery(row, task)

    if eligibility == RecoveryEligibility.SAFE_TO_RETRY:
        meta = dict(task.metadata or {})
        attempt = int(meta.get("attempt") or 1) + 1
        meta["attempt"] = attempt
        meta["recovered_from_session_id"] = session_id

        retry_task = task.model_copy(
            update={
                "idempotency_key": f"{row.idempotency_key}:retry:{attempt}",
                "checkpoint_id": row.checkpoint_id,
                "metadata": meta,
            }
        )
        new_session, _ = submit_execution(db, retry_task, manager)
        return RecoveryResponse(
            schema_version="2.0",
            session_id=session_id,
            task_id=row.task_id,
            eligibility=eligibility,
            resumed=True,
            new_session_id=new_session.session_id,
            checkpoint_id=row.checkpoint_id,
            reason="Session is safe to retry and was resumed from checkpoint",
        )

    reasons = {
        RecoveryEligibility.REQUIRES_MANUAL_APPROVAL: (
            "Task involves destructive or external side-effect operations and requires manual approval"
        ),
        RecoveryEligibility.CANNOT_RETRY: (
            f"Session in '{row.status}' state or at max retry attempts cannot be retried"
        ),
        RecoveryEligibility.REQUIRES_VERIFICATION: (
            "Session was interrupted mid-command or disconnected and requires verification before retry"
        ),
    }
    return RecoveryResponse(
        schema_version="2.0",
        session_id=session_id,
        task_id=row.task_id,
        eligibility=eligibility,
        resumed=False,
        new_session_id=None,
        checkpoint_id=row.checkpoint_id,
        reason=reasons.get(eligibility, "Recovery is not eligible"),
    )


def get_execution_logs(db: Session, session_id: str) -> ExecutionLogsResponse:
    """Return redacted stdout and stderr logs for an execution session."""
    row = _get_session_or_raise(db, session_id)
    stdout = redact_secrets(row.stdout_log or "")
    stderr = redact_secrets(row.stderr_log or "")
    truncated = len(stdout) > MAX_LOG_RESPONSE_CHARS or len(stderr) > MAX_LOG_RESPONSE_CHARS
    return ExecutionLogsResponse(
        session_id=session_id,
        stdout=stdout[-MAX_LOG_RESPONSE_CHARS:] if len(stdout) > MAX_LOG_RESPONSE_CHARS else stdout,
        stderr=stderr[-MAX_LOG_RESPONSE_CHARS:] if len(stderr) > MAX_LOG_RESPONSE_CHARS else stderr,
        truncated=truncated,
    )


def _verify_and_build_artifact(session_id: str, row: ArtifactModel) -> Artifact:
    """Re-verify an artifact's on-disk bytes against DB metadata and return a verified Artifact."""
    rel_path = _safe_artifact_relpath(row.path)
    target_path = ARTIFACTS_BASE_DIR / session_id / rel_path
    if not target_path.is_file():
        raise ArtifactIntegrityError(
            f"Artifact file missing on disk for '{row.path}'",
            code="artifact_missing_on_disk",
            details={
                "session_id": session_id,
                "artifact_id": row.artifact_id,
                "path": row.path,
            },
        )
    disk_bytes = target_path.read_bytes()
    actual_sha256 = hashlib.sha256(disk_bytes).hexdigest()
    actual_size = len(disk_bytes)
    expected_sha256 = (row.sha256 or "").lower()
    if actual_sha256 != expected_sha256 or actual_size != row.size_bytes:
        raise ArtifactIntegrityError(
            f"Artifact integrity check failed for '{row.artifact_id}' in session '{session_id}'",
            code="artifact_integrity_mismatch",
            details={
                "session_id": session_id,
                "artifact_id": row.artifact_id,
                "path": row.path,
                "expected_sha256": expected_sha256,
                "actual_sha256": actual_sha256,
                "expected_size_bytes": row.size_bytes,
                "actual_size_bytes": actual_size,
            },
        )
    return Artifact.model_validate(row).model_copy(
        update={
            "integrity_status": "verified",
            "verified_sha256": actual_sha256,
            "verified_size_bytes": actual_size,
            "verified_at": utcnow(),
            "verification_source": "backend_disk_sha256",
        }
    )


def list_artifacts(db: Session, session_id: str) -> list[Artifact]:
    """List all artifacts persisted for an execution session, verifying on-disk integrity."""
    _get_session_or_raise(db, session_id)
    stmt = (
        select(ArtifactModel)
        .where(ArtifactModel.session_id == session_id)
        .order_by(ArtifactModel.created_at.asc(), ArtifactModel.artifact_id.asc())
    )
    rows = db.execute(stmt).scalars().all()
    return [_verify_and_build_artifact(session_id, row) for row in rows]


def verify_artifact_integrity(session_id: str, row: ArtifactModel) -> bool:
    """Verify recorded SHA-256 and size against the actual artifact bytes on disk."""
    rel_path = _safe_artifact_relpath(row.path)
    target_path = ARTIFACTS_BASE_DIR / session_id / rel_path
    if not target_path.is_file():
        return False
    disk_bytes = target_path.read_bytes()
    actual_sha256 = hashlib.sha256(disk_bytes).hexdigest()
    return actual_sha256 == (row.sha256 or "").lower() and len(disk_bytes) == row.size_bytes


def get_artifact(db: Session, session_id: str, artifact_id: str) -> Artifact:
    """Fetch a single artifact for an execution session and verify on-disk integrity."""
    _get_session_or_raise(db, session_id)
    row = db.execute(
        select(ArtifactModel).where(
            ArtifactModel.session_id == session_id,
            ArtifactModel.artifact_id == artifact_id,
        )
    ).scalar_one_or_none()
    if row is None:
        raise TaskNotFoundError(
            artifact_id,
            message=f"Artifact '{artifact_id}' not found for session '{session_id}'",
        )
    return _verify_and_build_artifact(session_id, row)


__all__ = [
    "append_execution_event",
    "cancel_execution",
    "get_artifact",
    "get_execution",
    "get_execution_logs",
    "list_artifacts",
    "list_execution_events",
    "list_executions",
    "recover_execution",
    "submit_execution",
]
