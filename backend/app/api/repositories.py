"""Authenticated repository registry API endpoints."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query, Response
from fastapi import status as http_status
from sqlalchemy.orm import Session

from app.api.sandboxes import get_sandbox_manager
from app.dependencies import get_db, require_internal_auth
from app.schemas.workspace import RepositoryRegisterRequest, RepositorySpec
from app.services.sandbox_manager import SandboxManager
from app.services.workspace_service import WorkspaceService

router = APIRouter(
    prefix="/api/v1/repositories",
    tags=["repositories"],
    dependencies=[require_internal_auth],
)


def get_workspace_service(
    manager: SandboxManager = Depends(get_sandbox_manager),
) -> WorkspaceService:
    """Provide a WorkspaceService bound to the shared SandboxManager."""
    return WorkspaceService(sandbox_manager=manager)


@router.get("", response_model=list[RepositorySpec])
def list_repositories(
    active_only: bool = Query(default=True),
    db: Session = Depends(get_db),
    service: WorkspaceService = Depends(get_workspace_service),
) -> list[RepositorySpec]:
    """List approved repositories."""
    return service.list_repositories(db, active_only=active_only)


@router.post("", response_model=RepositorySpec, status_code=http_status.HTTP_201_CREATED)
def register_repository(
    payload: RepositoryRegisterRequest,
    response: Response,
    db: Session = Depends(get_db),
    service: WorkspaceService = Depends(get_workspace_service),
) -> RepositorySpec:
    """Register or update an approved repository (201 new, 200 existing)."""
    spec, created = service.register_repository(db, payload)
    response.status_code = (
        http_status.HTTP_201_CREATED if created else http_status.HTTP_200_OK
    )
    return spec
