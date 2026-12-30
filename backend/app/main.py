"""FastAPI application entrypoint."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
import logging
from typing import Any

from fastapi import FastAPI, HTTPException, Request, status
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app.api import executions, health, repositories, sandboxes, tasks, workspaces
from app.config import get_settings
from app.database import init_db
from app.security.redaction import PermissionDeniedError
from app.security.repo_policy import (
    ArtifactIntegrityError,
    RepositoryPolicyError,
    WorkspaceConflictError,
    WorkspaceNotFoundError,
)
from app.services.sandbox_manager import ResourceUnavailableError
from app.services.state_machine import (
    InvalidStateTransitionError,
    PlanValidationError,
    TaskNotFoundError,
)


def _configure_logging(log_level: str) -> None:
    level = getattr(logging, log_level.upper(), logging.INFO)
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )


def _error_response(
    status_code: int,
    code: str,
    message: str,
    details: Any = None,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content={
            "error": {
                "code": code,
                "message": message,
                "details": details,
            }
        },
        headers=headers,
    )


settings = get_settings()
_configure_logging(settings.LOG_LEVEL)
logger = logging.getLogger("app.main")


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    """Initialize database schema on application startup."""
    logger.info("Initializing backend service (env=%s)", settings.APP_ENV)
    init_db()
    yield
    logger.info("Shutting down backend service")


app = FastAPI(
    title="Personal AI Agent Backend",
    version="0.1.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=list(settings.CORS_ORIGINS),
    allow_credentials=True,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type"],
)


@app.exception_handler(TaskNotFoundError)
async def task_not_found_handler(
    _request: Request, exc: TaskNotFoundError
) -> JSONResponse:
    return _error_response(
        status_code=status.HTTP_404_NOT_FOUND,
        code="task_not_found",
        message=exc.message,
        details={"task_id": exc.task_id},
    )


@app.exception_handler(InvalidStateTransitionError)
async def invalid_state_transition_handler(
    _request: Request, exc: InvalidStateTransitionError
) -> JSONResponse:
    return _error_response(
        status_code=status.HTTP_409_CONFLICT,
        code="invalid_state_transition",
        message=exc.message,
        details={
            "current_status": exc.current_status,
            "target_status": exc.target_status,
        },
    )


@app.exception_handler(PlanValidationError)
async def plan_validation_handler(
    _request: Request, exc: PlanValidationError
) -> JSONResponse:
    return _error_response(
        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
        code="plan_validation_error",
        message=exc.message,
        details=exc.details,
    )


@app.exception_handler(PermissionDeniedError)
async def permission_denied_handler(
    _request: Request, exc: PermissionDeniedError
) -> JSONResponse:
    return _error_response(
        status_code=status.HTTP_403_FORBIDDEN,
        code=exc.code,
        message=exc.message,
        details=exc.details,
    )


@app.exception_handler(ResourceUnavailableError)
async def resource_unavailable_handler(
    _request: Request, exc: ResourceUnavailableError
) -> JSONResponse:
    return _error_response(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        code=exc.code,
        message=exc.message,
        details=exc.details,
    )


@app.exception_handler(RepositoryPolicyError)
async def repository_policy_handler(
    _request: Request, exc: RepositoryPolicyError
) -> JSONResponse:
    return _error_response(
        status_code=status.HTTP_403_FORBIDDEN,
        code=exc.code,
        message=exc.message,
        details=exc.details,
    )


@app.exception_handler(WorkspaceNotFoundError)
async def workspace_not_found_handler(
    _request: Request, exc: WorkspaceNotFoundError
) -> JSONResponse:
    return _error_response(
        status_code=status.HTTP_404_NOT_FOUND,
        code=exc.code,
        message=exc.message,
        details=exc.details,
    )


@app.exception_handler(WorkspaceConflictError)
async def workspace_conflict_handler(
    _request: Request, exc: WorkspaceConflictError
) -> JSONResponse:
    return _error_response(
        status_code=status.HTTP_409_CONFLICT,
        code=exc.code,
        message=exc.message,
        details=exc.details,
    )


@app.exception_handler(ArtifactIntegrityError)
async def artifact_integrity_handler(
    _request: Request, exc: ArtifactIntegrityError
) -> JSONResponse:
    return _error_response(
        status_code=status.HTTP_409_CONFLICT,
        code=exc.code,
        message=exc.message,
        details=exc.details,
    )


@app.exception_handler(HTTPException)
async def http_exception_handler(
    _request: Request, exc: HTTPException
) -> JSONResponse:
    return _error_response(
        status_code=exc.status_code,
        code=f"http_{exc.status_code}",
        message=str(exc.detail),
        details=None,
        headers=dict(exc.headers) if exc.headers else None,
    )


@app.exception_handler(RequestValidationError)
async def request_validation_handler(
    _request: Request, exc: RequestValidationError
) -> JSONResponse:
    return _error_response(
        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
        code="validation_error",
        message="Request validation failed",
        details=jsonable_encoder(exc.errors()),
    )


app.include_router(health.router)
app.include_router(tasks.router)
app.include_router(sandboxes.router)
app.include_router(executions.router)
app.include_router(repositories.router)
app.include_router(workspaces.router)
app.include_router(workspaces.approvals_router)
