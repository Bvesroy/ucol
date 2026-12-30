"""Authenticated sandbox discovery and provider capability API endpoints."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query

from app.dependencies import require_internal_auth
from app.schemas.execution import ProviderCapabilityReport, SandboxProfile
from app.services.sandbox_manager import SandboxManager

router = APIRouter(
    prefix="/api/v1/sandboxes",
    tags=["sandboxes"],
    dependencies=[require_internal_auth],
)

_default_sandbox_manager = SandboxManager()


def get_sandbox_manager() -> SandboxManager:
    """Provide the shared SandboxManager instance."""
    return _default_sandbox_manager


@router.get("", response_model=list[SandboxProfile])
def list_sandboxes(
    provider: str | None = Query(default=None),
    refresh: bool = Query(default=False),
    manager: SandboxManager = Depends(get_sandbox_manager),
) -> list[SandboxProfile]:
    """List discovered SandboxProfile entries across registered providers."""
    return manager.list_profiles(provider=provider, refresh=refresh)


@router.get("/providers", response_model=list[ProviderCapabilityReport])
def list_provider_capabilities(
    refresh: bool = Query(default=False),
    manager: SandboxManager = Depends(get_sandbox_manager),
) -> list[ProviderCapabilityReport]:
    """Return provider capability matrix and health status."""
    return manager.get_provider_reports(refresh=refresh)
