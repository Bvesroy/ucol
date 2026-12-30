"""Unified Tool & MCP registry with mandatory pre-install security inspection."""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any, Callable, Literal

from pydantic import BaseModel, Field

from agent_runtime.config import AgentRuntimeSettings, redact_secrets
from agent_runtime.execution.schemas import ToolPermission
from agent_runtime.governance.permissions import SENSITIVE_OPERATION_CLASSES

HealthStatus = Literal["healthy", "degraded", "unhealthy", "unknown"]
AvailabilityStatus = Literal["available", "unavailable", "installing", "disabled"]
VerificationStatus = Literal["verified", "unverified", "pending_approval", "rejected"]
RiskLevel = Literal["low", "medium", "high", "critical"]

_SHELL_INJECTION_RE = re.compile(r"(?:[;&|`$<>]|\$\()")
_DANGEROUS_INSTALL_RE = re.compile(r"(?:curl\s+.*\|\s*(?:ba)?sh|wget\s+.*\|\s*(?:ba)?sh|eval\s+)", re.IGNORECASE)
_AI_RECOMMENDERS = frozenset({"ai", "ai_planner", "planner", "agent", "llm", "model"})
_SECRET_KEY_HINTS = ("token", "secret", "password", "api_key", "apikey", "private_key")


class RegistrySecurityError(PermissionError):
    """Raised when a tool or MCP server fails security inspection or lacks authorization."""

    def __init__(self, message: str, inspection: SecurityInspectionResult | None = None) -> None:
        super().__init__(message)
        self.inspection = inspection


class ToolRegistryEntry(BaseModel):
    """Metadata, security posture, and runtime status for a tool or MCP server."""

    name: str
    description: str = ""
    version: str = "0.1.0"
    source: str = ""
    install_method: str = "builtin"
    dependencies: list[str] = Field(default_factory=list)
    required_permissions: list[ToolPermission] = Field(default_factory=list)
    supported_environments: list[str] = Field(default_factory=lambda: ["linux"])
    health_status: HealthStatus = "unknown"
    availability: AvailabilityStatus = "available"
    config: dict[str, Any] = Field(default_factory=dict)
    verification_status: VerificationStatus = "unverified"
    enabled: bool = True
    is_mcp: bool = False

    provenance: str = ""
    recommended_by: str = ""
    installed: bool = False
    approved_by: str | None = None
    approved_at: datetime | None = None
    last_health_check_at: datetime | None = None


class SecurityInspectionResult(BaseModel):
    """Outcome of the mandatory pre-install security pipeline."""

    allowed: bool
    risk_level: RiskLevel
    findings: list[str] = Field(default_factory=list)
    requires_approval: bool = False


class ToolMCPRegistry:
    """Unified registry for local tools and MCP servers with security governance."""

    def __init__(
        self,
        *,
        allowlist: set[str] | list[str] | None = None,
        denylist: set[str] | list[str] | None = None,
        require_allowlist_for_mcp: bool = True,
        settings: AgentRuntimeSettings | None = None,
    ) -> None:
        self.allowlist: set[str] = {name.strip() for name in (allowlist or []) if name.strip()}
        self.denylist: set[str] = {name.strip() for name in (denylist or []) if name.strip()}
        self.require_allowlist_for_mcp = require_allowlist_for_mcp
        self._settings = settings
        self._entries: dict[str, ToolRegistryEntry] = {}

    # ------------------------------------------------------------------
    # Allowlist / Denylist management
    # ------------------------------------------------------------------

    def add_to_allowlist(self, name: str) -> None:
        """Add a tool or MCP server name to the explicit allowlist."""
        cleaned = name.strip()
        if cleaned in self.denylist:
            raise RegistrySecurityError(
                f"Cannot allowlist {cleaned!r} while it is present in denylist."
            )
        self.allowlist.add(cleaned)

    def remove_from_allowlist(self, name: str) -> None:
        """Remove a tool or MCP server name from the allowlist."""
        self.allowlist.discard(name.strip())

    def add_to_denylist(self, name: str) -> None:
        """Add a tool or MCP server name to the denylist and disable it if registered."""
        cleaned = name.strip()
        self.denylist.add(cleaned)
        self.allowlist.discard(cleaned)
        entry = self._entries.get(cleaned)
        if entry is not None:
            entry.enabled = False
            entry.availability = "disabled"
            entry.verification_status = "rejected"

    def remove_from_denylist(self, name: str) -> None:
        """Remove a tool or MCP server name from the denylist."""
        self.denylist.discard(name.strip())

    def is_allowlisted(self, name: str) -> bool:
        return name.strip() in self.allowlist

    def is_denylisted(self, name: str) -> bool:
        return name.strip() in self.denylist

    # ------------------------------------------------------------------
    # Discovery & lookup
    # ------------------------------------------------------------------

    def get_tool(self, name: str) -> ToolRegistryEntry | None:
        """Return a registered entry by name, or None."""
        return self._entries.get(name.strip())

    def list_tools(
        self,
        *,
        is_mcp: bool | None = None,
        only_enabled: bool = False,
        only_available: bool = False,
    ) -> list[ToolRegistryEntry]:
        """List registered tools/MCP servers with optional filters."""
        results: list[ToolRegistryEntry] = []
        for entry in self._entries.values():
            if is_mcp is not None and entry.is_mcp != is_mcp:
                continue
            if only_enabled and not entry.enabled:
                continue
            if only_available and entry.availability != "available":
                continue
            results.append(entry)
        return results

    def discover(
        self,
        query: str = "",
        *,
        is_mcp: bool | None = None,
        environment: str | None = None,
        only_enabled: bool = False,
        only_available: bool = False,
    ) -> list[ToolRegistryEntry]:
        """Discover registered tools/MCP servers matching query and environment."""
        q = query.strip().lower()
        matches: list[ToolRegistryEntry] = []
        for entry in self.list_tools(
            is_mcp=is_mcp,
            only_enabled=only_enabled,
            only_available=only_available,
        ):
            if environment and environment not in entry.supported_environments:
                continue
            if q and q not in entry.name.lower() and q not in entry.description.lower():
                continue
            matches.append(entry)
        return matches

    # ------------------------------------------------------------------
    # Registration & mandatory pre-install security pipeline
    # ------------------------------------------------------------------

    def inspect_for_install(self, entry: ToolRegistryEntry) -> SecurityInspectionResult:
        """Run the mandatory pre-install security pipeline without mutating state.

        Pipeline:
        1. Inspect source
        2. Validate provenance
        3. Check dependencies
        4. Identify requested permissions
        5. Run security checks
        6. Check allowlist / denylist
        7. Determine explicit authorization requirement
        """
        findings: list[str] = []
        risk_rank = 0  # 0=low, 1=medium, 2=high, 3=critical
        requires_approval = False
        blocked = False

        def escalate(level: int, msg: str, *, need_approval: bool = False, block: bool = False) -> None:
            nonlocal risk_rank, requires_approval, blocked
            risk_rank = max(risk_rank, level)
            findings.append(redact_secrets(msg, self._settings))
            if need_approval:
                requires_approval = True
            if block:
                blocked = True

        name = entry.name.strip()
        source = entry.source.strip()
        recommender = entry.recommended_by.strip().lower()

        # 1. Inspect source
        if not source and entry.install_method != "builtin":
            escalate(2, "Missing source URI for non-builtin tool/MCP server.", need_approval=True)
        elif source.startswith("http://"):
            escalate(2, f"Insecure non-TLS source URL: {source}", need_approval=True)
        elif _SHELL_INJECTION_RE.search(source):
            escalate(3, f"Suspicious shell metacharacters in source: {source}", need_approval=True, block=True)

        # 2. Validate provenance
        if recommender in _AI_RECOMMENDERS:
            escalate(
                2,
                f"Entry was AI-recommended ({entry.recommended_by!r}); auto-trust is prohibited.",
                need_approval=True,
            )
        if entry.is_mcp and entry.verification_status != "verified" and not entry.provenance:
            escalate(
                2,
                "MCP server lacks verified provenance.",
                need_approval=True,
            )
        elif entry.verification_status in {"unverified", "pending_approval"} and entry.install_method != "builtin":
            escalate(1, f"Verification status is {entry.verification_status!r}.", need_approval=True)
        elif entry.verification_status == "rejected":
            escalate(3, "Entry verification_status is 'rejected'.", need_approval=True, block=True)

        # 3. Check dependencies
        for dep in entry.dependencies:
            if _SHELL_INJECTION_RE.search(dep):
                escalate(
                    3,
                    f"Suspicious shell metacharacters in dependency {dep!r}.",
                    need_approval=True,
                    block=True,
                )
            elif "==" not in dep and "@" not in dep and entry.install_method in {"pip", "uv", "npm"}:
                escalate(1, f"Unpinned dependency {dep!r}.", need_approval=False)

        # 4. Identify requested permissions
        for perm in entry.required_permissions:
            if perm.operation_class in SENSITIVE_OPERATION_CLASSES:
                level = 3 if perm.operation_class == "destructive" else 2
                escalate(
                    level,
                    f"Requests sensitive permission {perm.tool_name!r} ({perm.operation_class}).",
                    need_approval=True,
                )
            if any(scope in {"*", "/", "/*"} for scope in perm.allowed_scopes):
                escalate(
                    2,
                    f"Requests overly broad scope {perm.allowed_scopes!r} on {perm.tool_name!r}.",
                    need_approval=True,
                )

        # 5. Security checks (install method & config hygiene)
        if _DANGEROUS_INSTALL_RE.search(entry.install_method) or _DANGEROUS_INSTALL_RE.search(source):
            escalate(
                3,
                "Dangerous pipe-to-shell or eval install pattern detected.",
                need_approval=True,
                block=True,
            )
        for cfg_key in entry.config:
            if any(hint in cfg_key.lower() for hint in _SECRET_KEY_HINTS):
                val = str(entry.config[cfg_key])
                if val and not val.startswith("${") and val != "[REDACTED]":
                    escalate(
                        1,
                        f"Config key {cfg_key!r} appears to hold a literal secret; prefer env ref.",
                        need_approval=False,
                    )

        # 6. Check allowlist / denylist
        if self.is_denylisted(name):
            escalate(3, f"{name!r} is explicitly denylisted.", need_approval=True, block=True)
        elif not self.is_allowlisted(name):
            if entry.is_mcp and self.require_allowlist_for_mcp:
                escalate(
                    2,
                    f"MCP server {name!r} is not on the explicit allowlist.",
                    need_approval=True,
                )
            elif entry.install_method != "builtin":
                escalate(
                    1,
                    f"External tool {name!r} is not on the explicit allowlist.",
                    need_approval=True,
                )

        risk_levels: tuple[RiskLevel, ...] = ("low", "medium", "high", "critical")
        return SecurityInspectionResult(
            allowed=not blocked,
            risk_level=risk_levels[risk_rank],
            findings=findings,
            requires_approval=requires_approval,
        )

    def register_tool(
        self,
        entry: ToolRegistryEntry,
        *,
        approved_by: str | None = None,
    ) -> ToolRegistryEntry:
        """Register a tool or MCP server without bypassing security rules.

        AI-recommended or unverified MCP servers are never auto-trusted or auto-enabled.
        """
        name = entry.name.strip()
        if self.is_denylisted(name):
            raise RegistrySecurityError(f"Cannot register denylisted tool/MCP server: {name!r}.")

        inspection = self.inspect_for_install(entry)
        if not inspection.allowed:
            raise RegistrySecurityError(
                f"Registration blocked for {name!r}: {'; '.join(inspection.findings)}",
                inspection=inspection,
            )

        stored = entry.model_copy(deep=True)
        stored.name = name

        if inspection.requires_approval and not (approved_by and approved_by.strip()):
            stored.enabled = False
            stored.availability = "disabled"
            stored.verification_status = "pending_approval"
        elif approved_by and approved_by.strip():
            stored.approved_by = approved_by.strip()
            stored.approved_at = datetime.now(timezone.utc)
            if stored.verification_status in {"unverified", "pending_approval"}:
                stored.verification_status = "verified"

        self._entries[name] = stored
        return stored

    def install_tool(
        self,
        entry: ToolRegistryEntry,
        *,
        approved_by: str | None = None,
    ) -> tuple[ToolRegistryEntry, SecurityInspectionResult]:
        """Execute mandatory pre-install security pipeline and install if authorized."""
        inspection = self.inspect_for_install(entry)
        if not inspection.allowed:
            raise RegistrySecurityError(
                f"Installation blocked for {entry.name!r}: {'; '.join(inspection.findings)}",
                inspection=inspection,
            )

        if inspection.requires_approval and not (approved_by and approved_by.strip()):
            raise RegistrySecurityError(
                f"Explicit authorization required to install {entry.name!r}: "
                f"{'; '.join(inspection.findings)}",
                inspection=inspection,
            )

        installed_entry = entry.model_copy(deep=True)
        installed_entry.name = entry.name.strip()
        installed_entry.installed = True
        installed_entry.availability = "available"
        installed_entry.enabled = True
        if approved_by and approved_by.strip():
            installed_entry.approved_by = approved_by.strip()
            installed_entry.approved_at = datetime.now(timezone.utc)
        if installed_entry.verification_status in {"unverified", "pending_approval"}:
            installed_entry.verification_status = "verified"

        self._entries[installed_entry.name] = installed_entry
        return installed_entry, inspection

    # ------------------------------------------------------------------
    # Lifecycle: configuration, health, versions, enable/disable, removal
    # ------------------------------------------------------------------

    def configure_tool(
        self,
        name: str,
        config: dict[str, Any],
        *,
        merge: bool = True,
    ) -> ToolRegistryEntry:
        """Update configuration for a registered tool or MCP server."""
        entry = self._require_entry(name)
        if merge:
            entry.config = {**entry.config, **config}
        else:
            entry.config = dict(config)
        return entry

    def check_health(
        self,
        name: str,
        *,
        probe: Callable[[ToolRegistryEntry], tuple[HealthStatus, AvailabilityStatus]] | None = None,
    ) -> ToolRegistryEntry:
        """Run a health check (or custom probe) and update health_status and availability."""
        entry = self._require_entry(name)
        if not entry.enabled:
            entry.availability = "disabled"
            entry.last_health_check_at = datetime.now(timezone.utc)
            return entry

        if probe is not None:
            health, availability = probe(entry)
            entry.health_status = health
            entry.availability = availability
        elif entry.health_status == "unknown":
            entry.health_status = "healthy" if entry.availability == "available" else "unhealthy"
        entry.last_health_check_at = datetime.now(timezone.utc)
        return entry

    def update_version(
        self,
        name: str,
        version: str,
        *,
        approved_by: str | None = None,
    ) -> ToolRegistryEntry:
        """Update tool/MCP version; re-verifies sensitive/MCP entries."""
        entry = self._require_entry(name)
        if (entry.is_mcp or self._has_sensitive_permissions(entry)) and not (
            approved_by and approved_by.strip()
        ):
            raise RegistrySecurityError(
                f"Explicit authorization required to update version of {entry.name!r}."
            )
        entry.version = version.strip()
        if approved_by and approved_by.strip():
            entry.approved_by = approved_by.strip()
            entry.approved_at = datetime.now(timezone.utc)
        return entry

    def enable_tool(
        self,
        name: str,
        *,
        approved_by: str | None = None,
    ) -> ToolRegistryEntry:
        """Enable a registered tool/MCP server after security verification."""
        entry = self._require_entry(name)
        if self.is_denylisted(entry.name):
            raise RegistrySecurityError(f"Cannot enable denylisted entry {entry.name!r}.")

        inspection = self.inspect_for_install(entry)
        if not inspection.allowed:
            raise RegistrySecurityError(
                f"Cannot enable {entry.name!r}: {'; '.join(inspection.findings)}",
                inspection=inspection,
            )
        if (
            inspection.requires_approval or entry.verification_status == "pending_approval"
        ) and not (approved_by and approved_by.strip()):
            raise RegistrySecurityError(
                f"Explicit authorization required to enable {entry.name!r}.",
                inspection=inspection,
            )

        entry.enabled = True
        entry.availability = "available"
        if approved_by and approved_by.strip():
            entry.approved_by = approved_by.strip()
            entry.approved_at = datetime.now(timezone.utc)
            if entry.verification_status in {"unverified", "pending_approval"}:
                entry.verification_status = "verified"
        return entry

    def disable_tool(self, name: str) -> ToolRegistryEntry:
        """Disable a registered tool or MCP server."""
        entry = self._require_entry(name)
        entry.enabled = False
        entry.availability = "disabled"
        return entry

    def remove_tool(self, name: str) -> bool:
        """Remove a tool or MCP server from the registry."""
        return self._entries.pop(name.strip(), None) is not None

    def assign_permissions(
        self,
        name: str,
        permissions: list[ToolPermission],
        *,
        approved_by: str | None = None,
    ) -> ToolRegistryEntry:
        """Assign required permissions to a registered tool or MCP server."""
        entry = self._require_entry(name)
        has_sensitive = any(p.operation_class in SENSITIVE_OPERATION_CLASSES for p in permissions)
        if has_sensitive and not (approved_by and approved_by.strip()):
            raise RegistrySecurityError(
                f"Explicit authorization required to assign sensitive permissions to {entry.name!r}."
            )
        entry.required_permissions = list(permissions)
        if approved_by and approved_by.strip():
            entry.approved_by = approved_by.strip()
            entry.approved_at = datetime.now(timezone.utc)
        return entry

    def _require_entry(self, name: str) -> ToolRegistryEntry:
        cleaned = name.strip()
        entry = self._entries.get(cleaned)
        if entry is None:
            raise KeyError(f"Tool/MCP entry not found: {cleaned!r}")
        return entry

    @staticmethod
    def _has_sensitive_permissions(entry: ToolRegistryEntry) -> bool:
        return any(
            p.operation_class in SENSITIVE_OPERATION_CLASSES for p in entry.required_permissions
        )
