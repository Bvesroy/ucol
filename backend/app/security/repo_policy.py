"""Repository URL, branch protection, publish approval, and credential-scoping policies."""

from __future__ import annotations

from collections.abc import Iterable
import fnmatch
import os
from typing import Any
from urllib.parse import urlparse

from app.security.redaction import redact_secrets

DEFAULT_ALLOWED_HOSTS: tuple[str, ...] = ("github.com",)

_PROTECTED_BRANCHES: frozenset[str] = frozenset(
    {
        "main",
        "master",
        "refs/heads/main",
        "refs/heads/master",
    }
)

_FORBIDDEN_BRANCH_SUBSTRINGS: tuple[str, ...] = (
    "..",
    "~",
    "^",
    ":",
    "\\",
    "?",
    "*",
    "[",
    "@{",
    "//",
    "\x00",
)


class RepositoryPolicyError(Exception):
    """Raised when a repository, branch, or publish operation violates policy (HTTP 403)."""

    def __init__(
        self,
        message: str,
        code: str = "repository_policy_error",
        details: Any = None,
    ) -> None:
        self.message = message
        self.code = code
        self.details = details
        super().__init__(self.message)


class WorkspaceNotFoundError(Exception):
    """Raised when a workspace or repository cannot be found (HTTP 404)."""

    def __init__(
        self,
        message: str,
        code: str = "workspace_not_found",
        details: Any = None,
    ) -> None:
        self.message = message
        self.code = code
        self.details = details
        super().__init__(self.message)


class WorkspaceConflictError(Exception):
    """Raised when a workspace operation conflicts with current workspace state (HTTP 409)."""

    def __init__(
        self,
        message: str,
        code: str = "workspace_conflict",
        details: Any = None,
    ) -> None:
        self.message = message
        self.code = code
        self.details = details
        super().__init__(self.message)


class ArtifactIntegrityError(ValueError):
    """Raised when an artifact's on-disk bytes are missing or fail integrity verification (HTTP 409)."""

    def __init__(
        self,
        message: str,
        code: str = "artifact_integrity_error",
        details: Any = None,
    ) -> None:
        self.message = message
        self.code = code
        self.details = details
        super().__init__(self.message)


def _has_path_traversal(path: str) -> bool:
    parts = [part for part in path.replace("\\", "/").split("/") if part]
    return ".." in parts


def validate_repository_url(
    remote_url: str,
    allowed_hosts: Iterable[str] | None = None,
    allow_local_bare: bool = False,
) -> tuple[str, str]:
    """Validate and normalize a repository remote URL against scheme and host allowlists.

    Enforces ``https://`` or ``ssh://git@`` for approved hosts (default ``github.com``).
    Rejects ``file://``, ``ext::``, ``javascript:``, embedded credentials, path traversal
    (``..``), and unapproved hosts. When ``allow_local_bare=True`` or
    ``UCOL_ALLOW_LOCAL_GIT_REMOTES=1``, local bare repository paths / ``file://`` URLs
    are permitted for isolated testing.

    Returns ``(normalized_url, host)``.
    """
    if not isinstance(remote_url, str) or not remote_url.strip() or "\x00" in remote_url:
        raise RepositoryPolicyError(
            "Repository URL must be a non-empty valid string",
            code="invalid_repository_url",
        )

    cleaned = remote_url.strip()
    lowered = cleaned.lower()

    if lowered.startswith(("ext::", "javascript:", "data:", "vbscript:")):
        raise RepositoryPolicyError(
            f"Unsafe repository URL scheme is forbidden: '{cleaned}'",
            code="unsafe_repository_url",
        )

    local_allowed = allow_local_bare or os.environ.get("UCOL_ALLOW_LOCAL_GIT_REMOTES") == "1"

    # Handle local bare paths (absolute path or file://)
    if lowered.startswith("file://") or cleaned.startswith("/"):
        if not local_allowed:
            raise RepositoryPolicyError(
                "Local file:// or filesystem repository URLs are not permitted",
                code="unsafe_repository_url",
                details={"remote_url": cleaned},
            )
        local_path = cleaned[7:] if lowered.startswith("file://") else cleaned
        if not local_path or _has_path_traversal(local_path):
            raise RepositoryPolicyError(
                "Local repository path must not contain '..' traversal",
                code="unsafe_repository_url",
                details={"remote_url": cleaned},
            )
        return cleaned, "local"

    parsed = urlparse(cleaned)
    scheme = (parsed.scheme or "").lower()
    if scheme not in {"https", "ssh"}:
        raise RepositoryPolicyError(
            f"Unsupported repository URL scheme '{scheme or 'none'}'; only https:// or ssh://git@ are allowed",
            code="unsafe_repository_url",
            details={"scheme": scheme},
        )

    if scheme == "https" and (parsed.username is not None or parsed.password is not None):
        raise RepositoryPolicyError(
            "Repository URL must not embed credentials",
            code="unsafe_repository_url",
        )

    if scheme == "ssh":
        if parsed.username != "git" or parsed.password is not None:
            raise RepositoryPolicyError(
                "SSH repository URLs must use ssh://git@ without an embedded password",
                code="unsafe_repository_url",
            )

    host = (parsed.hostname or "").lower()
    if not host:
        raise RepositoryPolicyError(
            "Repository URL must include a valid hostname",
            code="invalid_repository_url",
        )

    hosts = {h.lower().strip() for h in (allowed_hosts or DEFAULT_ALLOWED_HOSTS) if h and h.strip()}
    if host not in hosts:
        raise RepositoryPolicyError(
            f"Repository host '{host}' is not in the approved host allowlist",
            code="unapproved_repository_host",
            details={"host": host, "allowed_hosts": sorted(hosts)},
        )

    if not parsed.path or parsed.path == "/" or _has_path_traversal(parsed.path):
        raise RepositoryPolicyError(
            "Repository URL path is invalid or contains '..' traversal",
            code="unsafe_repository_url",
        )

    return cleaned, host


def validate_branch_name(branch: str) -> str:
    """Validate a working/commit/publish branch name and reject protected branches."""
    if not isinstance(branch, str):
        raise RepositoryPolicyError(
            "Branch name must be a string",
            code="invalid_branch_name",
        )

    cleaned = branch.strip()
    if not cleaned:
        raise RepositoryPolicyError(
            "Branch name must not be empty",
            code="invalid_branch_name",
        )

    if any(ch.isspace() for ch in cleaned):
        raise RepositoryPolicyError(
            f"Branch name '{cleaned}' must not contain whitespace",
            code="invalid_branch_name",
        )

    if cleaned.startswith("-") or cleaned.startswith("/") or cleaned.endswith("/"):
        raise RepositoryPolicyError(
            f"Branch name '{cleaned}' has an invalid prefix or suffix",
            code="invalid_branch_name",
        )

    if cleaned.endswith(".") or cleaned.endswith(".lock"):
        raise RepositoryPolicyError(
            f"Branch name '{cleaned}' has an invalid trailing dot or .lock suffix",
            code="invalid_branch_name",
        )

    for forbidden in _FORBIDDEN_BRANCH_SUBSTRINGS:
        if forbidden in cleaned:
            raise RepositoryPolicyError(
                f"Branch name '{cleaned}' contains forbidden sequence '{forbidden}'",
                code="invalid_branch_name",
            )

    if cleaned.lower() in _PROTECTED_BRANCHES:
        raise RepositoryPolicyError(
            f"Branch '{cleaned}' is protected and cannot be used as a working, commit, or publish target",
            code="protected_branch",
            details={"branch": cleaned},
        )

    return cleaned


def matches_allowed_branches(branch: str, patterns: list[str] | None) -> bool:
    """Return True if branch matches at least one allowed glob pattern (or if patterns is empty)."""
    if not patterns:
        return True
    return any(fnmatch.fnmatchcase(branch, pattern) for pattern in patterns)


def validate_working_branch_policy(branch: str, allowed_branches: list[str] | None) -> str:
    """Validate branch name safety, protected-branch exclusion, and allowed_branches policy."""
    cleaned = validate_branch_name(branch)
    if not matches_allowed_branches(cleaned, allowed_branches):
        raise RepositoryPolicyError(
            f"Branch '{cleaned}' is not permitted by repository allowed_branches policy",
            code="branch_not_allowed",
            details={"branch": cleaned, "allowed_branches": list(allowed_branches or [])},
        )
    return cleaned


def enforce_publish_approval(approval_flags: Any) -> None:
    """Raise RepositoryPolicyError unless external_publish_approved is explicitly True."""
    approved = False
    if isinstance(approval_flags, dict):
        approved = approval_flags.get("external_publish_approved") is True
    elif approval_flags is not None:
        approved = getattr(approval_flags, "external_publish_approved", False) is True

    if not approved:
        raise RepositoryPolicyError(
            "External publish requires approval_flags.external_publish_approved=True",
            code="publish_approval_required",
        )


def build_scoped_git_env(token: str | None = None, host: str = "github.com") -> dict[str, str]:
    """Build a transient environment dict for Git subprocesses inside a sandbox.

    Always disables interactive prompts (GIT_TERMINAL_PROMPT=0) and isolates
    system/global git configuration (GIT_CONFIG_NOSYSTEM=1, GIT_CONFIG_GLOBAL=/dev/null).
    When a token is provided, injects a host-scoped HTTPS Authorization header via
    GIT_CONFIG_* without persisting or logging the secret.
    """
    env: dict[str, str] = {
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
    }
    if token:
        normalized_host = (host or "").strip().lower()
        if (
            not normalized_host
            or normalized_host == "local"
            or any(ch.isspace() for ch in normalized_host)
            or any(ch in normalized_host for ch in ("/", "\\", "@", ":"))
        ):
            raise RepositoryPolicyError(
                f"Invalid host '{host}' for scoped Git credentials",
                code="invalid_repository_url",
            )
        env["GIT_CONFIG_COUNT"] = "1"
        env["GIT_CONFIG_KEY_0"] = f"http.https://{normalized_host}/.extraheader"
        env["GIT_CONFIG_VALUE_0"] = f"AUTHORIZATION: bearer {token}"
    return env


def scrub_git_output(text: str, extra_secrets: Iterable[str] | None = None) -> str:
    """Redact known secret patterns and any transient tokens from Git output."""
    if not text:
        return text
    scrubbed = redact_secrets(text)
    if extra_secrets:
        for secret in extra_secrets:
            if secret:
                scrubbed = scrubbed.replace(secret, "[REDACTED]")
    return scrubbed
