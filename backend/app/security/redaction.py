"""Secret redaction and execution policy enforcement."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from app.schemas.execution import ExecutionTask

_CREDENTIAL_SCOPE_MARKERS = (
    "credential",
    "secret",
    "token",
    ".ssh",
    ".aws",
    ".config/instabox",
    ".config/altare",
    "keychain",
)

_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    # Authorization: Bearer <token> or bare Bearer <token>
    (re.compile(r"(?i)\b(Bearer\s+)[A-Za-z0-9\-._~+/]+=*"), r"\1[REDACTED]"),
    # Provider / API key prefixes
    (re.compile(r"\bibk_[A-Za-z0-9_\-]{6,}"), "[REDACTED]"),
    (re.compile(r"\bsk-(?:proj-|ant-api\d+-|svcacct-)?[A-Za-z0-9_\-]{8,}"), "[REDACTED]"),
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9_]{8,}"), "[REDACTED]"),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{8,}"), "[REDACTED]"),
    (re.compile(r"\bAIza[0-9A-Za-z\-_]{10,}"), "[REDACTED]"),
    # URLs with embedded credentials: scheme://user:password@host
    (re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*://[^:\s/@]+:)([^@\s]+)(@)"), r"\1[REDACTED]\3"),
    # Key-value & environment variable secrets (password=, token=, secret=, API_KEY=, *_TOKEN=, etc.)
    (
        re.compile(
            r"(?i)\b([A-Z0-9_]*(?:PASSWORD|PASSWD|SECRET|TOKEN|API_KEY|ACCESS_KEY|PRIVATE_KEY|AUTH_KEY|CLIENT_SECRET))"
            r"(\s*[=:]\s*)(?:\"[^\"\n]*\"|'[^'\n]*'|[^\s,;\"'`]+)"
        ),
        r"\1\2[REDACTED]",
    ),
)


class PermissionDeniedError(Exception):
    """Raised when an execution task violates security or approval policy."""

    def __init__(
        self,
        message: str,
        code: str = "permission_denied",
        details: Any = None,
    ) -> None:
        self.message = message
        self.code = code
        self.details = details
        super().__init__(self.message)


def redact_secrets(text: str) -> str:
    """Redact Bearer tokens, provider keys, and environment/key-value secrets from text."""
    if not text:
        return text
    redacted = text
    for pattern, replacement in _SECRET_PATTERNS:
        redacted = pattern.sub(replacement, redacted)
    return redacted


def _enum_value(value: Any) -> str:
    return value.value if hasattr(value, "value") else str(value)


def enforce_execution_policy(task: ExecutionTask) -> None:
    """Validate execution task permissions, working directory, and timeout bounds.

    Raises PermissionDeniedError on any unapproved privileged/destructive/external
    operation, credential/infra change, path traversal in working_dir, or out-of-bounds
    timeout_sec.
    """
    working_dir = getattr(task, "working_dir", "") or ""
    if not working_dir.strip() or "\x00" in working_dir:
        raise PermissionDeniedError(
            "working_dir must be a non-empty valid path",
            details={"working_dir": working_dir},
        )
    parts = [part for part in working_dir.replace("\\", "/").split("/") if part]
    if ".." in parts:
        raise PermissionDeniedError(
            "working_dir must not contain '..' path traversal",
            details={"working_dir": working_dir},
        )

    reqs = getattr(task, "resource_requirements", None)
    timeout_sec = getattr(reqs, "timeout_sec", 300) if reqs is not None else 300
    if timeout_sec < 1 or timeout_sec > 3600:
        raise PermissionDeniedError(
            f"timeout_sec must be between 1 and 3600, got {timeout_sec}",
            details={"timeout_sec": timeout_sec},
        )

    flags = getattr(task, "approval_flags", None)
    destructive_approved = bool(getattr(flags, "destructive_approved", False))
    credential_access_approved = bool(getattr(flags, "credential_access_approved", False))
    external_publish_approved = bool(getattr(flags, "external_publish_approved", False))
    infra_change_approved = bool(getattr(flags, "infra_change_approved", False))

    metadata = getattr(task, "metadata", None) or {}

    # Check metadata-level operation markers
    if metadata.get("destructive") and not destructive_approved:
        raise PermissionDeniedError(
            "Destructive operation requires destructive_approved=True",
            details={"operation_class": "destructive"},
        )
    if metadata.get("privileged") and not infra_change_approved:
        raise PermissionDeniedError(
            "Privileged operation requires infra_change_approved=True",
            details={"operation_class": "privileged"},
        )
    if metadata.get("external_side_effect") and not external_publish_approved:
        raise PermissionDeniedError(
            "External side-effect operation requires external_publish_approved=True",
            details={"operation_class": "external_side_effect"},
        )
    if (metadata.get("credential_access") or metadata.get("requires_credential_access")) and not credential_access_approved:
        raise PermissionDeniedError(
            "Credential access operation requires credential_access_approved=True",
            details={"operation": "credential_access"},
        )
    if (metadata.get("infra_change") or metadata.get("requires_infra_change")) and not infra_change_approved:
        raise PermissionDeniedError(
            "Infrastructure change operation requires infra_change_approved=True",
            details={"operation": "infra_change"},
        )

    # Check per-tool permissions
    for perm in getattr(task, "tool_permissions", None) or []:
        op_class = _enum_value(getattr(perm, "operation_class", "reversible")).lower()
        tool_name = str(getattr(perm, "tool_name", ""))
        allowed_scopes = [str(s).lower() for s in (getattr(perm, "allowed_scopes", None) or [])]

        if op_class == "destructive" and not destructive_approved:
            raise PermissionDeniedError(
                f"Tool '{tool_name}' requests unapproved destructive operation",
                details={"tool_name": tool_name, "operation_class": op_class},
            )
        if op_class == "privileged" and not infra_change_approved:
            raise PermissionDeniedError(
                f"Tool '{tool_name}' requests unapproved privileged operation",
                details={"tool_name": tool_name, "operation_class": op_class},
            )
        if op_class == "external_side_effect" and not external_publish_approved:
            raise PermissionDeniedError(
                f"Tool '{tool_name}' requests unapproved external_side_effect operation",
                details={"tool_name": tool_name, "operation_class": op_class},
            )

        scope_text = f"{tool_name.lower()} {' '.join(allowed_scopes)}"
        if any(marker in scope_text for marker in _CREDENTIAL_SCOPE_MARKERS) and not credential_access_approved:
            raise PermissionDeniedError(
                f"Tool '{tool_name}' accesses credentials without credential_access_approved=True",
                details={"tool_name": tool_name, "allowed_scopes": allowed_scopes},
            )

        if getattr(perm, "requires_approval", False) and not any(
            (
                destructive_approved,
                credential_access_approved,
                external_publish_approved,
                infra_change_approved,
                bool(metadata.get("approved")),
            )
        ):
            raise PermissionDeniedError(
                f"Tool '{tool_name}' requires explicit approval",
                details={"tool_name": tool_name, "operation_class": op_class},
            )
