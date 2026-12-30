"""Checkpoint persistence, heartbeat tracking, stale session detection, and recovery evaluation."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any
import uuid

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.execution import ExecutionSessionModel
from app.schemas.execution import (
    ExecutionStatus,
    ExecutionTask,
    RecoveryEligibility,
)
from app.services.state_machine import TaskNotFoundError

_ACTIVE_EXECUTION_STATUSES = (
    ExecutionStatus.PENDING.value,
    ExecutionStatus.ALLOCATING.value,
    ExecutionStatus.READY.value,
    ExecutionStatus.RUNNING.value,
)

_DISCONNECT_MARKERS = (
    "disconnect",
    "disconnected",
    "connection lost",
    "connection reset",
    "ssh",
    "unreachable",
    "broken pipe",
    "vm died",
    "sandbox lost",
)


def utcnow() -> datetime:
    """Return the current UTC timestamp."""
    return datetime.now(timezone.utc)


def _as_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


class CheckpointService:
    """Manages execution checkpoints, heartbeats, stale session detection, and recovery policy."""

    def save_checkpoint(
        self,
        db: Session,
        session_id: str,
        checkpoint_data: dict[str, Any],
    ) -> str:
        """Persist checkpoint metadata on an execution session and return its checkpoint_id."""
        session = db.get(ExecutionSessionModel, session_id)
        if session is None:
            raise TaskNotFoundError(
                session_id,
                message=f"Execution session '{session_id}' not found",
            )

        checkpoint_id = str(
            checkpoint_data.get("checkpoint_id") or f"ckpt-{uuid.uuid4()}"
        )
        now = utcnow()
        meta = dict(session.metadata_json or {})
        meta["checkpoint"] = {
            **checkpoint_data,
            "checkpoint_id": checkpoint_id,
            "saved_at": now.isoformat(),
        }
        session.checkpoint_id = checkpoint_id
        session.metadata_json = meta
        session.updated_at = now
        db.commit()
        db.refresh(session)
        return checkpoint_id

    def record_heartbeat(self, db: Session, session_id: str) -> datetime:
        """Update last_heartbeat_at for an active execution session."""
        session = db.get(ExecutionSessionModel, session_id)
        if session is None:
            raise TaskNotFoundError(
                session_id,
                message=f"Execution session '{session_id}' not found",
            )

        now = utcnow()
        session.last_heartbeat_at = now
        session.updated_at = now
        db.commit()
        db.refresh(session)
        return now

    def detect_stale_sessions(
        self,
        db: Session,
        heartbeat_timeout_sec: int = 120,
    ) -> list[ExecutionSessionModel]:
        """Return active execution sessions whose heartbeat has exceeded the timeout."""
        cutoff = utcnow() - timedelta(seconds=max(heartbeat_timeout_sec, 1))
        active_sessions = (
            db.execute(
                select(ExecutionSessionModel).where(
                    ExecutionSessionModel.status.in_(_ACTIVE_EXECUTION_STATUSES)
                )
            )
            .scalars()
            .all()
        )

        stale: list[ExecutionSessionModel] = []
        for session in active_sessions:
            ref_time = (
                _as_utc(session.last_heartbeat_at)
                or _as_utc(session.started_at)
                or _as_utc(session.created_at)
            )
            if ref_time is not None and ref_time < cutoff:
                stale.append(session)
        return stale

    def evaluate_recovery(
        self,
        session: ExecutionSessionModel,
        task: ExecutionTask,
        max_attempts: int = 3,
    ) -> RecoveryEligibility:
        """Determine whether an interrupted/failed execution session can be safely retried."""
        status_val = str(session.status).lower()
        if status_val in {
            ExecutionStatus.CANCELLED.value,
            ExecutionStatus.SUCCEEDED.value,
        }:
            return RecoveryEligibility.CANNOT_RETRY

        session_meta = dict(session.metadata_json or {})
        task_meta = dict(task.metadata or {})
        attempt = int(
            session_meta.get("attempt")
            or task_meta.get("attempt")
            or 1
        )
        if attempt >= max_attempts:
            return RecoveryEligibility.CANNOT_RETRY

        # Destructive or external side-effect tasks always require manual approval before retry
        for perm in task.tool_permissions:
            op_class = (
                perm.operation_class.value
                if hasattr(perm.operation_class, "value")
                else str(perm.operation_class)
            ).lower()
            if op_class in {"destructive", "external_side_effect"}:
                return RecoveryEligibility.REQUIRES_MANUAL_APPROVAL

        if task_meta.get("destructive") or task_meta.get("external_side_effect"):
            return RecoveryEligibility.REQUIRES_MANUAL_APPROVAL

        # VM disconnection mid-command requires state verification before retrying
        if session_meta.get("disconnected_mid_command"):
            return RecoveryEligibility.REQUIRES_VERIFICATION

        result_error = ""
        if isinstance(session.result, dict) and session.result.get("error"):
            result_error = str(session.result.get("error")).lower()
        meta_error = str(session_meta.get("error", "")).lower()
        combined_error = f"{result_error} {meta_error}"
        if any(marker in combined_error for marker in _DISCONNECT_MARKERS):
            return RecoveryEligibility.REQUIRES_VERIFICATION

        if status_val == ExecutionStatus.RUNNING.value:
            return RecoveryEligibility.REQUIRES_VERIFICATION

        return RecoveryEligibility.SAFE_TO_RETRY
