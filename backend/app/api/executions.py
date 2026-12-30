"""Authenticated Phase 2 execution session, event, log, and artifact API endpoints."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query, Response
from fastapi import status as http_status
from sqlalchemy.orm import Session

from app.api.sandboxes import get_sandbox_manager
from app.dependencies import get_db, require_internal_auth
from app.schemas.execution import (
    Artifact,
    ExecutionEvent,
    ExecutionEventCreate,
    ExecutionLogsResponse,
    ExecutionSession,
    ExecutionStatus,
    ExecutionTask,
    RecoveryResponse,
)
from app.services import execution_service
from app.services.sandbox_manager import SandboxManager

router = APIRouter(
    prefix="/api/v1/executions",
    tags=["executions"],
    dependencies=[require_internal_auth],
)


@router.post("", response_model=ExecutionSession, status_code=http_status.HTTP_201_CREATED)
def submit_execution(
    payload: ExecutionTask,
    response: Response,
    db: Session = Depends(get_db),
    manager: SandboxManager = Depends(get_sandbox_manager),
) -> ExecutionSession:
    """Submit an ExecutionTask idempotently to run in a selected sandbox."""
    session, created = execution_service.submit_execution(db, payload, manager)
    response.status_code = (
        http_status.HTTP_201_CREATED if created else http_status.HTTP_200_OK
    )
    return session


@router.get("", response_model=list[ExecutionSession])
def list_executions(
    task_id: str | None = Query(default=None),
    status: ExecutionStatus | None = Query(default=None),
    limit: int = Query(default=20, ge=1, le=100),
    db: Session = Depends(get_db),
) -> list[ExecutionSession]:
    """List ExecutionSession records with optional task_id and status filters."""
    return execution_service.list_executions(
        db=db,
        task_id=task_id,
        status=status,
        limit=limit,
    )


@router.get("/{session_id}", response_model=ExecutionSession)
def get_execution(
    session_id: str,
    db: Session = Depends(get_db),
) -> ExecutionSession:
    """Fetch a single ExecutionSession by ID."""
    return execution_service.get_execution(db, session_id)


@router.post("/{session_id}/cancel", response_model=ExecutionSession)
def cancel_execution(
    session_id: str,
    db: Session = Depends(get_db),
    manager: SandboxManager = Depends(get_sandbox_manager),
) -> ExecutionSession:
    """Idempotently cancel an active execution session and release its sandbox."""
    return execution_service.cancel_execution(db, session_id, manager)


@router.post("/{session_id}/recover", response_model=RecoveryResponse)
def recover_execution(
    session_id: str,
    db: Session = Depends(get_db),
    manager: SandboxManager = Depends(get_sandbox_manager),
) -> RecoveryResponse:
    """Evaluate recovery eligibility and safely resume from checkpoint when eligible."""
    return execution_service.recover_execution(db, session_id, manager)


@router.post(
    "/{session_id}/events",
    response_model=ExecutionEvent,
    status_code=http_status.HTTP_201_CREATED,
)
def append_execution_event(
    session_id: str,
    payload: ExecutionEventCreate,
    response: Response,
    db: Session = Depends(get_db),
) -> ExecutionEvent:
    """Append an ExecutionEvent idempotently by idempotency_key."""
    event, created = execution_service.append_execution_event(db, session_id, payload)
    response.status_code = (
        http_status.HTTP_201_CREATED if created else http_status.HTTP_200_OK
    )
    return event


@router.get("/{session_id}/events", response_model=list[ExecutionEvent])
def list_execution_events(
    session_id: str,
    limit: int = Query(default=50, ge=1, le=500),
    db: Session = Depends(get_db),
) -> list[ExecutionEvent]:
    """List chronological ExecutionEvent records for a session."""
    return execution_service.list_execution_events(db, session_id, limit=limit)


@router.get("/{session_id}/logs", response_model=ExecutionLogsResponse)
def get_execution_logs(
    session_id: str,
    db: Session = Depends(get_db),
) -> ExecutionLogsResponse:
    """Return captured redacted stdout/stderr logs for an execution session."""
    return execution_service.get_execution_logs(db, session_id)


@router.get("/{session_id}/artifacts", response_model=list[Artifact])
def list_artifacts(
    session_id: str,
    db: Session = Depends(get_db),
) -> list[Artifact]:
    """List artifacts produced by an execution session."""
    return execution_service.list_artifacts(db, session_id)


@router.get("/{session_id}/artifacts/{artifact_id}", response_model=Artifact)
def get_artifact(
    session_id: str,
    artifact_id: str,
    db: Session = Depends(get_db),
) -> Artifact:
    """Fetch metadata and content/preview for a single artifact."""
    return execution_service.get_artifact(db, session_id, artifact_id)
