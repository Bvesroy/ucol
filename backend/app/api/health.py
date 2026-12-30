"""Public health check endpoint."""

from fastapi import APIRouter, status
from fastapi.responses import JSONResponse

from app.database import check_db_connection

router = APIRouter(tags=["health"])


@router.get("/health")
def health_check() -> JSONResponse:
    """Verify application and database connectivity without authentication."""
    if check_db_connection():
        return JSONResponse(
            status_code=status.HTTP_200_OK,
            content={"status": "ok", "database": "connected"},
        )
    return JSONResponse(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        content={"status": "error", "database": "unreachable"},
    )
