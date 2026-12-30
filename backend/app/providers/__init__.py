"""Sandbox provider adapters for Phase 2 execution."""

from app.providers.altare_provider import AltareProvider
from app.providers.base import (
    CollectedArtifact,
    ExecutionOutput,
    ProvisionSpec,
    SandboxProviderAdapter,
)
from app.providers.docker_provider import DockerProvider
from app.providers.instabox_provider import InstaboxProvider
from app.providers.smolvm_provider import SmolVMProvider

__all__ = [
    "AltareProvider",
    "CollectedArtifact",
    "DockerProvider",
    "ExecutionOutput",
    "InstaboxProvider",
    "ProvisionSpec",
    "SandboxProviderAdapter",
    "SmolVMProvider",
]
