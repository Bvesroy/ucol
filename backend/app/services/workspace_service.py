"""Repository workspace lifecycle service executing all Git operations inside sandboxes."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import logging
from pathlib import Path, PurePosixPath
import shlex
import shutil
from typing import Any
import uuid

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import get_settings
from app.models.task import Task
from app.models.workspace import (
    PublishApprovalModel,
    RepositoryModel,
    WorkspaceAuditEventModel,
    WorkspaceModel,
)
from app.providers.base import ExecutionOutput, SandboxProviderAdapter
from app.schemas.execution import ExecutionTask
from app.schemas.workspace import (
    ApprovalStatus,
    ChangedFileItem,
    PublishApprovalConfirmRequest,
    PublishApprovalCreateRequest,
    PublishApprovalResponse,
    PublishApprovalRevokeRequest,
    RepositoryRegisterRequest,
    RepositorySpec,
    WorkspaceAuditEvent,
    WorkspaceCheckoutRequest,
    WorkspaceCleanupResponse,
    WorkspaceCommitRequest,
    WorkspaceCommitResponse,
    WorkspaceCreateRequest,
    WorkspaceDiffResponse,
    WorkspacePublishRequest,
    WorkspacePublishResponse,
    WorkspaceResponse,
    WorkspaceStatus,
    WorkspaceStatusResponse,
)
from app.security.redaction import redact_secrets
from app.security.repo_policy import (
    RepositoryPolicyError,
    WorkspaceConflictError,
    WorkspaceNotFoundError,
    build_scoped_git_env,
    scrub_git_output,
    validate_repository_url,
    validate_working_branch_policy,
)
from app.services.sandbox_manager import ResourceUnavailableError, SandboxManager

logger = logging.getLogger(__name__)

DEFAULT_WORKSPACE_BASE_DIR = "/tmp/ucol_workspaces"
DEFAULT_MAX_DIFF_CHARS = 32768
DEFAULT_GIT_TIMEOUT_SEC = 120
VALID_APPROVER_ROLES: frozenset[str] = frozenset({"admin", "operator"})

_PORCELAIN_STATUS_MAP: dict[str, str] = {
    "M": "modified",
    "A": "added",
    "D": "deleted",
    "R": "renamed",
    "C": "copied",
    "U": "unmerged",
    "?": "untracked",
}


def utcnow() -> datetime:
    """Return the current UTC timestamp."""
    return datetime.now(timezone.utc)


def _as_utc(dt: datetime) -> datetime:
    """Normalize naive datetimes (e.g. from SQLite) to UTC-aware datetimes."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _to_repository_spec(row: RepositoryModel) -> RepositorySpec:
    return RepositorySpec(
        schema_version="3.0",
        repo_id=row.repo_id,
        name=row.name,
        remote_url=row.remote_url,
        host=row.host,
        default_branch=row.default_branch,
        allowed_branches=list(row.allowed_branches or []),
        requires_publish_approval=bool(row.requires_publish_approval),
        active=bool(row.active),
        created_at=row.created_at,
    )


def _to_workspace_response(row: WorkspaceModel) -> WorkspaceResponse:
    return WorkspaceResponse(
        schema_version="3.0",
        workspace_id=row.workspace_id,
        task_id=row.task_id,
        repo_id=row.repo_id,
        remote_url=row.remote_url,
        sandbox_id=row.sandbox_id,
        provider=row.provider,
        workspace_path=row.workspace_path,
        base_ref=row.base_ref,
        working_branch=row.working_branch,
        base_commit=row.base_commit,
        head_commit=row.head_commit,
        status=WorkspaceStatus(row.status),
        error=row.error,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _to_audit_event(row: WorkspaceAuditEventModel) -> WorkspaceAuditEvent:
    return WorkspaceAuditEvent(
        id=row.id,
        workspace_id=row.workspace_id,
        task_id=row.task_id,
        repo_id=row.repo_id,
        branch=row.branch,
        commit_sha=row.commit_sha,
        actor=row.actor,
        approval_granted=bool(row.approval_granted),
        operation=row.operation,
        message=row.message,
        idempotency_key=row.idempotency_key,
        created_at=row.created_at,
    )


def _to_publish_approval_response(row: PublishApprovalModel) -> PublishApprovalResponse:
    return PublishApprovalResponse(
        schema_version="3.2",
        approval_id=row.approval_id,
        task_id=row.task_id,
        workspace_id=row.workspace_id,
        repo_id=row.repo_id,
        branch=row.branch,
        commit_sha=row.commit_sha,
        requested_by=row.requested_by,
        approver_id=row.approver_id,
        approver_role=row.approver_role,
        approval_source=row.approval_source,
        confirmation_ref=row.confirmation_ref,
        status=ApprovalStatus(row.status),
        expires_at=_as_utc(row.expires_at),
        consumed_at=_as_utc(row.consumed_at) if row.consumed_at is not None else None,
        idempotency_key=row.idempotency_key,
        created_at=_as_utc(row.created_at),
        updated_at=_as_utc(row.updated_at),
    )


def _validate_ref_string(ref: str) -> str:
    if not isinstance(ref, str) or not ref.strip():
        raise RepositoryPolicyError("Git ref must be a non-empty string", code="invalid_git_ref")
    cleaned = ref.strip()
    if (
        cleaned != ref
        or cleaned.startswith("-")
        or ".." in cleaned
        or any(ch.isspace() for ch in cleaned)
        or "\x00" in cleaned
        or any(ch in cleaned for ch in ("~", "^", ":", "\\"))
    ):
        raise RepositoryPolicyError(
            f"Git ref '{ref}' contains disallowed characters",
            code="invalid_git_ref",
            details={"ref": ref},
        )
    return cleaned


def _validate_relative_paths(files: list[str]) -> list[str]:
    validated: list[str] = []
    for raw in files:
        if not isinstance(raw, str) or not raw.strip() or "\x00" in raw:
            raise RepositoryPolicyError("File path must be a non-empty string", code="invalid_file_path")
        if raw.startswith("/") or raw.startswith("\\"):
            raise RepositoryPolicyError(
                f"Absolute file path '{raw}' is not permitted",
                code="invalid_file_path",
            )
        parts = [p for p in raw.replace("\\", "/").split("/") if p]
        if ".." in parts:
            raise RepositoryPolicyError(
                f"Path traversal '..' in '{raw}' is not permitted",
                code="invalid_file_path",
            )
        validated.append(raw)
    return validated


def _parse_porcelain_status(output: str) -> list[ChangedFileItem]:
    items: list[ChangedFileItem] = []
    for line in output.splitlines():
        if len(line) < 4:
            continue
        code = line[:2]
        path = line[3:].strip()
        if " -> " in path:
            path = path.split(" -> ", 1)[1].strip()
        if not path:
            continue
        if code == "??":
            status = "untracked"
        else:
            primary = next((ch for ch in code if ch != " "), "M")
            status = _PORCELAIN_STATUS_MAP.get(primary, "modified")
        items.append(ChangedFileItem(path=path, status=status))
    return items


def _parse_ls_remote_sha(output: str, expected_ref: str) -> str | None:
    """Extract the commit SHA matching expected_ref from `git ls-remote` output."""
    for line in output.splitlines():
        parts = line.strip().split()
        if len(parts) >= 2 and parts[1] == expected_ref:
            return parts[0]
    return None


def _git_cmd_prefix(
    *,
    workspace_path: str | None = None,
    is_local_repo: bool = False,
    network: bool = False,
) -> list[str]:
    """Build a hardened git command prefix, restricting redirects/protocols on network calls."""
    cmd = ["git"]
    if workspace_path is not None:
        cmd.extend(["-C", workspace_path])
    if network and not is_local_repo:
        cmd.extend(
            [
                "-c",
                "http.followRedirects=false",
                "-c",
                "protocol.file.allow=never",
                "-c",
                "protocol.ext.allow=never",
            ]
        )
    return cmd


class WorkspaceService:
    """Manages approved repositories and isolated sandbox Git workspaces."""

    def __init__(
        self,
        sandbox_manager: SandboxManager | None = None,
        *,
        workspace_base_dir: str = DEFAULT_WORKSPACE_BASE_DIR,
        max_diff_chars: int = DEFAULT_MAX_DIFF_CHARS,
        git_timeout_sec: int = DEFAULT_GIT_TIMEOUT_SEC,
    ) -> None:
        self.sandbox_manager = sandbox_manager or SandboxManager()
        self._workspace_base_dir = workspace_base_dir.rstrip("/") or DEFAULT_WORKSPACE_BASE_DIR
        self._max_diff_chars = max_diff_chars
        self._git_timeout_sec = git_timeout_sec

    def _get_workspace_or_raise(self, db: Session, workspace_id: str) -> WorkspaceModel:
        row = db.get(WorkspaceModel, workspace_id)
        if row is None:
            raise WorkspaceNotFoundError(
                f"Workspace '{workspace_id}' not found",
                details={"workspace_id": workspace_id},
            )
        return row

    def _get_active_repo_or_raise(self, db: Session, repo_id: str) -> RepositoryModel:
        repo = db.get(RepositoryModel, repo_id)
        if repo is None:
            raise WorkspaceNotFoundError(
                f"Repository '{repo_id}' not found",
                code="repository_not_found",
                details={"repo_id": repo_id},
            )
        if not repo.active:
            raise RepositoryPolicyError(
                f"Repository '{repo_id}' is inactive",
                code="repository_inactive",
                details={"repo_id": repo_id},
            )
        return repo

    def _get_approval_or_raise(self, db: Session, approval_id: str) -> PublishApprovalModel:
        row = db.get(PublishApprovalModel, approval_id)
        if row is None:
            raise WorkspaceNotFoundError(
                f"Publish approval '{approval_id}' not found",
                code="approval_not_found",
                details={"approval_id": approval_id},
            )
        return row

    def _get_event_by_idempotency(
        self, db: Session, workspace_id: str, idempotency_key: str
    ) -> WorkspaceAuditEventModel | None:
        return (
            db.execute(
                select(WorkspaceAuditEventModel).where(
                    WorkspaceAuditEventModel.workspace_id == workspace_id,
                    WorkspaceAuditEventModel.idempotency_key == idempotency_key,
                )
            )
            .scalars()
            .first()
        )

    def _record_audit_event(
        self,
        db: Session,
        workspace: WorkspaceModel,
        *,
        operation: str,
        actor: str,
        message: str,
        approval_granted: bool = False,
        commit_sha: str | None = None,
        idempotency_key: str | None = None,
    ) -> WorkspaceAuditEventModel:
        event = WorkspaceAuditEventModel(
            workspace_id=workspace.workspace_id,
            task_id=workspace.task_id,
            repo_id=workspace.repo_id,
            branch=workspace.working_branch,
            commit_sha=commit_sha if commit_sha is not None else workspace.head_commit,
            actor=actor,
            approval_granted=approval_granted,
            operation=operation,
            message=redact_secrets(message),
            idempotency_key=idempotency_key,
            created_at=utcnow(),
        )
        db.add(event)
        return event

    def _resolve_sandbox_for_create(
        self,
        db: Session,
        payload: WorkspaceCreateRequest,
        manager: SandboxManager,
    ) -> tuple[str, str, str]:
        """Return (provider_name, resource_id, stored_sandbox_id)."""
        if payload.sandbox_id:
            profiles = manager.discover_all()
            for profile in profiles:
                if profile.profile_id == payload.sandbox_id or profile.resource_id == payload.sandbox_id:
                    return profile.provider, profile.resource_id, profile.profile_id
            if ":" in payload.sandbox_id:
                prov_name, res_id = payload.sandbox_id.split(":", 1)
                manager.get_provider(prov_name)
                return prov_name, res_id, payload.sandbox_id
            raise ResourceUnavailableError(
                f"Requested sandbox '{payload.sandbox_id}' was not found",
                details={"sandbox_id": payload.sandbox_id},
            )

        selection_task = ExecutionTask(
            task_id=payload.task_id,
            subtask_id=f"workspace-{payload.repo_id}",
            idempotency_key=f"ws-select-{payload.idempotency_key}",
            objective=f"Allocate workspace for repository {payload.repo_id}",
            instructions="Clone and manage git workspace inside sandbox",
            working_dir="/tmp",
        )
        profile = manager.select_sandbox(selection_task, db=db)
        return profile.provider, profile.resource_id, profile.profile_id

    def _resolve_provider_and_resource(
        self,
        workspace: WorkspaceModel,
        manager: SandboxManager,
    ) -> tuple[SandboxProviderAdapter, str]:
        if not workspace.provider or not workspace.sandbox_id:
            raise WorkspaceConflictError(
                f"Workspace '{workspace.workspace_id}' has no allocated sandbox",
                details={"workspace_id": workspace.workspace_id},
            )
        provider = manager.get_provider(workspace.provider)
        resource_id = workspace.sandbox_id
        for profile in manager.discover_all():
            if profile.provider == workspace.provider and (
                profile.profile_id == workspace.sandbox_id
                or profile.resource_id == workspace.sandbox_id
            ):
                resource_id = profile.resource_id
                break
        else:
            prefix = f"{workspace.provider}:"
            if resource_id.startswith(prefix):
                resource_id = resource_id[len(prefix) :]
        return provider, resource_id

    def _run_sandbox_cmd(
        self,
        provider: SandboxProviderAdapter,
        resource_id: str,
        cmd: list[str],
        *,
        working_dir: str | None = None,
        env: dict[str, str] | None = None,
        extra_secrets: list[str] | None = None,
        check: bool = True,
    ) -> ExecutionOutput:
        cmd_str = shlex.join(cmd)
        output = provider.execute(
            resource_id,
            cmd_str,
            working_dir=working_dir,
            env=env,
            timeout_sec=self._git_timeout_sec,
        )
        if check and (output.timed_out or output.exit_code != 0):
            err_detail = scrub_git_output(
                output.stderr or output.stdout or f"exit code {output.exit_code}",
                extra_secrets=extra_secrets,
            )
            raise WorkspaceConflictError(
                f"Sandbox git command failed: {err_detail.strip()}",
                code="git_command_failed",
                details={
                    "exit_code": output.exit_code,
                    "timed_out": output.timed_out,
                },
            )
        return output

    def _verify_safe_workspace_path(self, workspace: WorkspaceModel) -> str:
        path = PurePosixPath(workspace.workspace_path)
        base = PurePosixPath(self._workspace_base_dir)
        if ".." in path.parts or not path.is_absolute() or path.parent != base:
            raise RepositoryPolicyError(
                "Workspace path is outside the isolated workspace directory",
                code="unsafe_workspace_path",
                details={"workspace_path": workspace.workspace_path},
            )
        return str(path)

    def _resolve_and_verify_remote(
        self,
        db: Session,
        workspace: WorkspaceModel,
        provider: SandboxProviderAdapter,
        resource_id: str,
        actor: str = "system",
    ) -> tuple[str, str, bool]:
        """Validate persisted repository URL and verify sandbox git origin matches it."""
        repo = self._get_active_repo_or_raise(db, workspace.repo_id)
        is_local_repo = repo.host == "local"
        allowed_hosts = None if is_local_repo else (repo.host,)
        trusted_url, detected_host = validate_repository_url(
            repo.remote_url,
            allowed_hosts=allowed_hosts,
            allow_local_bare=is_local_repo,
        )

        remote_out = self._run_sandbox_cmd(
            provider,
            resource_id,
            ["git", "-C", workspace.workspace_path, "remote", "get-url", "origin"],
            check=False,
        )
        actual_url = remote_out.stdout.strip() if remote_out.exit_code == 0 else ""
        ws_url_mismatch = bool(
            workspace.remote_url and workspace.remote_url.strip() != trusted_url
        )
        if remote_out.exit_code != 0 or actual_url != trusted_url or ws_url_mismatch:
            reported_actual = actual_url or (
                workspace.remote_url.strip() if ws_url_mismatch and workspace.remote_url else "<missing>"
            )
            self._record_audit_event(
                db,
                workspace,
                operation="security_remote_mismatch",
                actor=actor,
                message=scrub_git_output(
                    f"Remote URL mismatch for origin: expected '{trusted_url}', got '{reported_actual}'"
                ),
                approval_granted=False,
            )
            db.commit()
            raise RepositoryPolicyError(
                "Workspace git remote 'origin' does not match approved repository URL",
                code="remote_url_mismatch",
                details={
                    "workspace_id": workspace.workspace_id,
                    "expected_url": trusted_url,
                    "actual_url": scrub_git_output(reported_actual),
                },
            )

        return trusted_url, detected_host, (detected_host == "local")

    def _verify_current_branch(
        self,
        db: Session,
        workspace: WorkspaceModel,
        provider: SandboxProviderAdapter,
        resource_id: str,
        repo: RepositoryModel,
        *,
        actor: str,
        expected_branch: str | None = None,
    ) -> str:
        """Enforce branch policy and reject detached HEAD or branch drift in sandbox."""
        target_branch = validate_working_branch_policy(
            expected_branch if expected_branch is not None else workspace.working_branch,
            list(repo.allowed_branches or []),
        )
        branch_out = self._run_sandbox_cmd(
            provider,
            resource_id,
            ["git", "-C", workspace.workspace_path, "rev-parse", "--abbrev-ref", "HEAD"],
        )
        current_branch = branch_out.stdout.strip()
        if current_branch == "HEAD" or current_branch != target_branch:
            self._record_audit_event(
                db,
                workspace,
                operation="security_branch_mismatch",
                actor=actor,
                message=scrub_git_output(
                    f"Branch mismatch: expected '{target_branch}', got '{current_branch or '<empty>'}'"
                ),
                approval_granted=False,
            )
            db.commit()
            raise RepositoryPolicyError(
                f"Workspace HEAD branch '{current_branch}' is detached or does not match '{target_branch}'",
                code="branch_mismatch",
                details={
                    "workspace_id": workspace.workspace_id,
                    "expected_branch": target_branch,
                    "actual_branch": current_branch,
                },
            )
        validate_working_branch_policy(current_branch, list(repo.allowed_branches or []))
        return target_branch

    def register_repository(
        self,
        db: Session,
        payload: RepositoryRegisterRequest,
        *,
        allowed_hosts: tuple[str, ...] | list[str] | set[str] | None = None,
        allow_local_bare: bool = False,
    ) -> tuple[RepositorySpec, bool]:
        """Validate and register (or update) an approved repository."""
        normalized_url, detected_host = validate_repository_url(
            payload.remote_url,
            allowed_hosts=allowed_hosts,
            allow_local_bare=allow_local_bare,
        )
        if payload.host and payload.host.lower() != detected_host.lower():
            raise RepositoryPolicyError(
                f"Declared host '{payload.host}' does not match URL host '{detected_host}'",
                code="repository_host_mismatch",
            )

        existing = db.get(RepositoryModel, payload.repo_id)
        if existing is not None:
            existing.name = payload.name
            existing.remote_url = normalized_url
            existing.host = detected_host
            existing.default_branch = payload.default_branch
            existing.allowed_branches = list(payload.allowed_branches)
            existing.requires_publish_approval = payload.requires_publish_approval
            existing.active = payload.active
            existing.updated_at = utcnow()
            db.commit()
            db.refresh(existing)
            return _to_repository_spec(existing), False

        now = utcnow()
        row = RepositoryModel(
            repo_id=payload.repo_id,
            name=payload.name,
            remote_url=normalized_url,
            host=detected_host,
            default_branch=payload.default_branch,
            allowed_branches=list(payload.allowed_branches),
            requires_publish_approval=payload.requires_publish_approval,
            active=payload.active,
            created_at=now,
            updated_at=now,
        )
        db.add(row)
        db.commit()
        db.refresh(row)
        return _to_repository_spec(row), True

    def list_repositories(
        self, db: Session, *, active_only: bool = True
    ) -> list[RepositorySpec]:
        """List registered repositories."""
        stmt = select(RepositoryModel)
        if active_only:
            stmt = stmt.where(RepositoryModel.active.is_(True))
        stmt = stmt.order_by(RepositoryModel.created_at.asc())
        rows = db.execute(stmt).scalars().all()
        return [_to_repository_spec(r) for r in rows]

    def _raise_if_failed_workspace(self, existing: WorkspaceModel) -> None:
        if existing.status == WorkspaceStatus.FAILED.value:
            raise WorkspaceConflictError(
                f"Workspace '{existing.workspace_id}' failed provisioning",
                code="workspace_failed",
                details={
                    "workspace_id": existing.workspace_id,
                    "status": existing.status,
                    "error": existing.error,
                },
            )

    def create_workspace(
        self,
        db: Session,
        payload: WorkspaceCreateRequest,
        *,
        manager: SandboxManager | None = None,
        token: str | None = None,
        allow_local_bare: bool = False,
    ) -> tuple[WorkspaceResponse, bool]:
        """Idempotently allocate a sandbox workspace, clone repo, pin base_ref, and create working_branch."""
        existing = (
            db.execute(
                select(WorkspaceModel).where(
                    WorkspaceModel.idempotency_key == payload.idempotency_key
                )
            )
            .scalars()
            .first()
        )
        if existing is not None:
            self._raise_if_failed_workspace(existing)
            return _to_workspace_response(existing), False

        task = db.get(Task, payload.task_id)
        if task is None:
            raise WorkspaceNotFoundError(
                f"Task '{payload.task_id}' not found",
                code="task_not_found",
            )

        repo = self._get_active_repo_or_raise(db, payload.repo_id)

        is_local_repo = allow_local_bare or repo.host == "local"
        allowed_hosts = None if is_local_repo else (repo.host,)
        normalized_url, detected_host = validate_repository_url(
            repo.remote_url,
            allowed_hosts=allowed_hosts,
            allow_local_bare=is_local_repo,
        )

        working_branch = validate_working_branch_policy(
            payload.working_branch, list(repo.allowed_branches or [])
        )
        base_ref = _validate_ref_string(payload.base_ref)

        mgr = manager or self.sandbox_manager
        provider_name, resource_id, stored_sandbox_id = self._resolve_sandbox_for_create(
            db, payload, mgr
        )
        provider = mgr.get_provider(provider_name)

        workspace_id = str(uuid.uuid4())
        workspace_path = f"{self._workspace_base_dir}/{workspace_id}"
        now = utcnow()
        workspace = WorkspaceModel(
            workspace_id=workspace_id,
            task_id=payload.task_id,
            repo_id=payload.repo_id,
            remote_url=normalized_url,
            sandbox_id=stored_sandbox_id,
            provider=provider_name,
            workspace_path=workspace_path,
            base_ref=base_ref,
            working_branch=working_branch,
            status=WorkspaceStatus.CLONING.value,
            idempotency_key=payload.idempotency_key,
            created_at=now,
            updated_at=now,
        )
        try:
            db.add(workspace)
            db.commit()
            db.refresh(workspace)
        except IntegrityError:
            db.rollback()
            existing = (
                db.execute(
                    select(WorkspaceModel).where(
                        WorkspaceModel.idempotency_key == payload.idempotency_key
                    )
                )
                .scalars()
                .first()
            )
            if existing is not None:
                self._raise_if_failed_workspace(existing)
                return _to_workspace_response(existing), False
            raise

        git_env = build_scoped_git_env(token, host=detected_host)
        secrets = [token] if token else None
        clone_cmd = _git_cmd_prefix(is_local_repo=(detected_host == "local"), network=True) + [
            "clone",
            normalized_url,
            workspace_path,
        ]
        try:
            allocate_fn = getattr(provider, "allocate", None)
            if callable(allocate_fn):
                allocate_fn(resource_id, workspace_id)
            self._run_sandbox_cmd(
                provider,
                resource_id,
                ["mkdir", "-p", self._workspace_base_dir],
            )
            self._run_sandbox_cmd(
                provider,
                resource_id,
                clone_cmd,
                env=git_env,
                extra_secrets=secrets,
            )
            self._run_sandbox_cmd(
                provider,
                resource_id,
                ["git", "-C", workspace_path, "checkout", base_ref],
                env=git_env,
                extra_secrets=secrets,
            )
            self._run_sandbox_cmd(
                provider,
                resource_id,
                ["git", "-C", workspace_path, "checkout", "-B", working_branch],
                env=git_env,
                extra_secrets=secrets,
            )
            rev_out = self._run_sandbox_cmd(
                provider,
                resource_id,
                ["git", "-C", workspace_path, "rev-parse", "HEAD"],
            )
            head_sha = rev_out.stdout.strip()
        except Exception as exc:
            # Clean up any partial workspace directory strictly inside workspace_base_dir
            try:
                safe_ws_path = self._verify_safe_workspace_path(workspace)
                self._run_sandbox_cmd(
                    provider,
                    resource_id,
                    ["rm", "-rf", safe_ws_path],
                    check=False,
                )
            except Exception:
                pass
            workspace.status = WorkspaceStatus.FAILED.value
            workspace.error = {
                "code": getattr(exc, "code", "workspace_clone_failed"),
                "message": scrub_git_output(str(exc), extra_secrets=secrets),
            }
            workspace.updated_at = utcnow()
            self._record_audit_event(
                db,
                workspace,
                operation="create_failed",
                actor=payload.actor,
                message=scrub_git_output(str(exc), extra_secrets=secrets),
                approval_granted=False,
            )
            db.commit()
            raise

        workspace.base_commit = head_sha
        workspace.head_commit = head_sha
        workspace.status = WorkspaceStatus.READY.value
        workspace.updated_at = utcnow()
        self._record_audit_event(
            db,
            workspace,
            operation="create",
            actor=payload.actor,
            message=f"Cloned {repo.repo_id} at {base_ref} onto {working_branch}",
            approval_granted=False,
            commit_sha=head_sha,
            idempotency_key=f"create:{payload.idempotency_key}",
        )
        db.commit()
        db.refresh(workspace)
        return _to_workspace_response(workspace), True

    def get_workspace(self, db: Session, workspace_id: str) -> WorkspaceResponse:
        """Fetch a single workspace by ID."""
        row = self._get_workspace_or_raise(db, workspace_id)
        return _to_workspace_response(row)

    def list_workspaces(
        self,
        db: Session,
        *,
        task_id: str | None = None,
        repo_id: str | None = None,
        limit: int = 20,
    ) -> list[WorkspaceResponse]:
        """List workspaces with optional task_id and repo_id filters."""
        stmt = select(WorkspaceModel)
        if task_id:
            stmt = stmt.where(WorkspaceModel.task_id == task_id)
        if repo_id:
            stmt = stmt.where(WorkspaceModel.repo_id == repo_id)
        stmt = stmt.order_by(WorkspaceModel.created_at.desc()).limit(max(1, min(limit, 100)))
        rows = db.execute(stmt).scalars().all()
        return [_to_workspace_response(r) for r in rows]

    def checkout_ref(
        self,
        db: Session,
        workspace_id: str,
        payload: WorkspaceCheckoutRequest,
        *,
        manager: SandboxManager | None = None,
        token: str | None = None,
    ) -> WorkspaceResponse:
        """Fetch from verified remote and checkout a permitted working branch inside the sandbox."""
        workspace = self._get_workspace_or_raise(db, workspace_id)
        if workspace.status in {
            WorkspaceStatus.PENDING.value,
            WorkspaceStatus.CLONING.value,
            WorkspaceStatus.CLEANED.value,
            WorkspaceStatus.FAILED.value,
        }:
            raise WorkspaceConflictError(
                f"Cannot checkout ref on workspace in '{workspace.status}' state",
                details={"workspace_id": workspace_id, "status": workspace.status},
            )

        if self._get_event_by_idempotency(db, workspace_id, payload.idempotency_key) is not None:
            return _to_workspace_response(workspace)

        repo = self._get_active_repo_or_raise(db, workspace.repo_id)
        target_branch = validate_working_branch_policy(
            payload.ref, list(repo.allowed_branches or [])
        )

        mgr = manager or self.sandbox_manager
        provider, resource_id = self._resolve_provider_and_resource(workspace, mgr)
        trusted_url, host, is_local_repo = self._resolve_and_verify_remote(
            db, workspace, provider, resource_id, actor=payload.actor
        )

        git_env = build_scoped_git_env(token, host=host)
        secrets = [token] if token else None

        fetch_cmd = _git_cmd_prefix(
            workspace_path=workspace.workspace_path,
            is_local_repo=is_local_repo,
            network=True,
        ) + ["fetch", trusted_url, "+refs/heads/*:refs/remotes/origin/*"]
        self._run_sandbox_cmd(
            provider,
            resource_id,
            fetch_cmd,
            env=git_env,
            extra_secrets=secrets,
            check=False,
        )
        checkout_cmd = (
            ["git", "-C", workspace.workspace_path, "checkout", "-b", target_branch]
            if payload.create_branch
            else ["git", "-C", workspace.workspace_path, "checkout", target_branch]
        )
        self._run_sandbox_cmd(
            provider,
            resource_id,
            checkout_cmd,
            env=git_env,
            extra_secrets=secrets,
        )
        self._verify_current_branch(
            db,
            workspace,
            provider,
            resource_id,
            repo,
            actor=payload.actor,
            expected_branch=target_branch,
        )
        head_sha = self._run_sandbox_cmd(
            provider,
            resource_id,
            ["git", "-C", workspace.workspace_path, "rev-parse", "HEAD"],
        ).stdout.strip()

        workspace.working_branch = target_branch
        workspace.head_commit = head_sha
        workspace.status = WorkspaceStatus.READY.value
        workspace.updated_at = utcnow()
        self._record_audit_event(
            db,
            workspace,
            operation="checkout",
            actor=payload.actor,
            message=f"Checked out {target_branch}",
            approval_granted=False,
            commit_sha=head_sha,
            idempotency_key=payload.idempotency_key,
        )
        db.commit()
        db.refresh(workspace)
        return _to_workspace_response(workspace)

    def get_status(
        self,
        db: Session,
        workspace_id: str,
        *,
        manager: SandboxManager | None = None,
    ) -> WorkspaceStatusResponse:
        """Inspect git status --porcelain, HEAD, and ahead/behind counts inside the sandbox."""
        workspace = self._get_workspace_or_raise(db, workspace_id)
        if workspace.status == WorkspaceStatus.CLEANED.value:
            raise WorkspaceConflictError(
                f"Workspace '{workspace_id}' has been cleaned",
                details={"workspace_id": workspace_id},
            )

        mgr = manager or self.sandbox_manager
        provider, resource_id = self._resolve_provider_and_resource(workspace, mgr)

        porcelain_out = self._run_sandbox_cmd(
            provider,
            resource_id,
            ["git", "-C", workspace.workspace_path, "status", "--porcelain"],
        )
        head_out = self._run_sandbox_cmd(
            provider,
            resource_id,
            ["git", "-C", workspace.workspace_path, "rev-parse", "HEAD"],
        )
        branch_out = self._run_sandbox_cmd(
            provider,
            resource_id,
            ["git", "-C", workspace.workspace_path, "rev-parse", "--abbrev-ref", "HEAD"],
        )
        counts_out = self._run_sandbox_cmd(
            provider,
            resource_id,
            ["git", "-C", workspace.workspace_path, "rev-list", "--left-right", "--count", "HEAD...@{upstream}"],
            check=False,
        )

        changed_files = _parse_porcelain_status(porcelain_out.stdout)
        dirty = len(changed_files) > 0
        head_sha = head_out.stdout.strip() or workspace.head_commit
        branch = branch_out.stdout.strip() or workspace.working_branch

        ahead = 0
        behind = 0
        if counts_out.exit_code == 0 and counts_out.stdout.strip():
            parts = counts_out.stdout.strip().split()
            if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
                ahead = int(parts[0])
                behind = int(parts[1])

        workspace.head_commit = head_sha
        if dirty and workspace.status == WorkspaceStatus.READY.value:
            workspace.status = WorkspaceStatus.DIRTY.value
        elif not dirty and workspace.status == WorkspaceStatus.DIRTY.value:
            workspace.status = WorkspaceStatus.READY.value
        workspace.updated_at = utcnow()
        db.commit()

        return WorkspaceStatusResponse(
            workspace_id=workspace.workspace_id,
            repo_id=workspace.repo_id,
            branch=branch,
            head_commit=head_sha,
            dirty=dirty,
            changed_files=changed_files,
            ahead=ahead,
            behind=behind,
        )

    def get_diff(
        self,
        db: Session,
        workspace_id: str,
        *,
        manager: SandboxManager | None = None,
        max_chars: int | None = None,
    ) -> WorkspaceDiffResponse:
        """Return bounded, secret-redacted Git diff from the sandbox."""
        workspace = self._get_workspace_or_raise(db, workspace_id)
        if workspace.status == WorkspaceStatus.CLEANED.value:
            raise WorkspaceConflictError(
                f"Workspace '{workspace_id}' has been cleaned",
                details={"workspace_id": workspace_id},
            )

        mgr = manager or self.sandbox_manager
        provider, resource_id = self._resolve_provider_and_resource(workspace, mgr)

        diff_target = workspace.base_commit or "HEAD"
        diff_out = self._run_sandbox_cmd(
            provider,
            resource_id,
            ["git", "-C", workspace.workspace_path, "diff", diff_target],
        )
        head_out = self._run_sandbox_cmd(
            provider,
            resource_id,
            ["git", "-C", workspace.workspace_path, "rev-parse", "HEAD"],
        )

        redacted = redact_secrets(diff_out.stdout)
        limit = max_chars if max_chars is not None else self._max_diff_chars
        truncated = len(redacted) > limit
        bounded = redacted[:limit] if truncated else redacted

        return WorkspaceDiffResponse(
            workspace_id=workspace.workspace_id,
            branch=workspace.working_branch,
            base_commit=workspace.base_commit,
            head_commit=head_out.stdout.strip() or workspace.head_commit,
            diff=bounded,
            truncated=truncated,
        )

    def commit_changes(
        self,
        db: Session,
        workspace_id: str,
        payload: WorkspaceCommitRequest,
        *,
        manager: SandboxManager | None = None,
    ) -> WorkspaceCommitResponse:
        """Stage and commit changes on a permitted working branch inside the sandbox."""
        workspace = self._get_workspace_or_raise(db, workspace_id)
        if workspace.status in {
            WorkspaceStatus.PENDING.value,
            WorkspaceStatus.CLONING.value,
            WorkspaceStatus.CLEANED.value,
            WorkspaceStatus.FAILED.value,
        }:
            raise WorkspaceConflictError(
                f"Cannot commit on workspace in '{workspace.status}' state",
                details={"workspace_id": workspace_id, "status": workspace.status},
            )

        existing_event = self._get_event_by_idempotency(
            db, workspace_id, payload.idempotency_key
        )
        if existing_event is not None:
            return WorkspaceCommitResponse(
                workspace_id=workspace.workspace_id,
                repo_id=workspace.repo_id,
                branch=workspace.working_branch,
                commit_sha=existing_event.commit_sha or workspace.head_commit or "",
                changed_files=list(payload.files),
                status=WorkspaceStatus.COMMITTED,
            )

        repo = self._get_active_repo_or_raise(db, workspace.repo_id)
        validate_working_branch_policy(
            workspace.working_branch, list(repo.allowed_branches or [])
        )
        safe_files = _validate_relative_paths(list(payload.files or []))

        mgr = manager or self.sandbox_manager
        provider, resource_id = self._resolve_provider_and_resource(workspace, mgr)
        self._verify_current_branch(
            db,
            workspace,
            provider,
            resource_id,
            repo,
            actor=payload.actor,
        )

        if safe_files:
            add_cmd = ["git", "-C", workspace.workspace_path, "add", "--", *safe_files]
        else:
            add_cmd = ["git", "-C", workspace.workspace_path, "add", "-A"]
        self._run_sandbox_cmd(provider, resource_id, add_cmd)

        staged_out = self._run_sandbox_cmd(
            provider,
            resource_id,
            ["git", "-C", workspace.workspace_path, "diff", "--cached", "--name-only"],
        )
        staged_files = [line.strip() for line in staged_out.stdout.splitlines() if line.strip()]
        if not staged_files:
            raise WorkspaceConflictError(
                "No staged changes to commit",
                code="empty_commit",
                details={"workspace_id": workspace_id},
            )

        commit_env = {
            "GIT_AUTHOR_NAME": payload.actor,
            "GIT_AUTHOR_EMAIL": f"{payload.actor}@ucol.local",
            "GIT_COMMITTER_NAME": payload.actor,
            "GIT_COMMITTER_EMAIL": f"{payload.actor}@ucol.local",
        }
        self._run_sandbox_cmd(
            provider,
            resource_id,
            ["git", "-C", workspace.workspace_path, "commit", "-m", payload.message],
            env=commit_env,
        )
        commit_sha = self._run_sandbox_cmd(
            provider,
            resource_id,
            ["git", "-C", workspace.workspace_path, "rev-parse", "HEAD"],
        ).stdout.strip()

        workspace.head_commit = commit_sha
        workspace.status = WorkspaceStatus.COMMITTED.value
        workspace.updated_at = utcnow()
        self._record_audit_event(
            db,
            workspace,
            operation="commit",
            actor=payload.actor,
            message=redact_secrets(payload.message),
            approval_granted=False,
            commit_sha=commit_sha,
            idempotency_key=payload.idempotency_key,
        )
        db.commit()
        db.refresh(workspace)

        return WorkspaceCommitResponse(
            workspace_id=workspace.workspace_id,
            repo_id=workspace.repo_id,
            branch=workspace.working_branch,
            commit_sha=commit_sha,
            changed_files=staged_files,
            status=WorkspaceStatus.COMMITTED,
        )

    def request_publish_approval(
        self,
        db: Session,
        workspace_id: str,
        payload: PublishApprovalCreateRequest,
    ) -> tuple[PublishApprovalResponse, bool]:
        """Idempotently create a server-side publish approval bound to workspace, branch, and commit."""
        existing = (
            db.execute(
                select(PublishApprovalModel).where(
                    PublishApprovalModel.idempotency_key == payload.idempotency_key
                )
            )
            .scalars()
            .first()
        )
        if existing is not None:
            if existing.workspace_id != workspace_id:
                raise WorkspaceConflictError(
                    "Approval idempotency_key belongs to a different workspace",
                    code="approval_idempotency_conflict",
                    details={"approval_id": existing.approval_id, "workspace_id": workspace_id},
                )
            return _to_publish_approval_response(existing), False

        workspace = self._get_workspace_or_raise(db, workspace_id)
        if workspace.status in {
            WorkspaceStatus.PENDING.value,
            WorkspaceStatus.CLONING.value,
            WorkspaceStatus.CLEANED.value,
            WorkspaceStatus.FAILED.value,
        }:
            raise WorkspaceConflictError(
                f"Cannot request publish approval for workspace in '{workspace.status}' state",
                code="invalid_workspace_state",
                details={"workspace_id": workspace_id, "status": workspace.status},
            )

        repo = self._get_active_repo_or_raise(db, workspace.repo_id)
        branch = validate_working_branch_policy(
            workspace.working_branch, list(repo.allowed_branches or [])
        )

        commit_sha = (payload.commit_sha or workspace.head_commit or "").strip()
        if not commit_sha:
            raise WorkspaceConflictError(
                "Workspace has no commit SHA to bind publish approval",
                code="missing_commit_sha",
                details={"workspace_id": workspace_id},
            )
        if workspace.head_commit and commit_sha != workspace.head_commit:
            raise WorkspaceConflictError(
                "Requested commit_sha does not match workspace head_commit",
                code="commit_sha_mismatch",
                details={
                    "workspace_id": workspace_id,
                    "expected_commit_sha": workspace.head_commit,
                    "provided_commit_sha": commit_sha,
                },
            )

        now = utcnow()
        approval = PublishApprovalModel(
            approval_id=str(uuid.uuid4()),
            task_id=workspace.task_id,
            workspace_id=workspace.workspace_id,
            repo_id=workspace.repo_id,
            branch=branch,
            commit_sha=commit_sha,
            requested_by=payload.actor,
            status=ApprovalStatus.REQUESTED.value,
            expires_at=now + timedelta(seconds=payload.ttl_sec),
            idempotency_key=payload.idempotency_key,
            created_at=now,
            updated_at=now,
        )
        try:
            db.add(approval)
            db.flush()
        except IntegrityError:
            db.rollback()
            existing = (
                db.execute(
                    select(PublishApprovalModel).where(
                        PublishApprovalModel.idempotency_key == payload.idempotency_key
                    )
                )
                .scalars()
                .first()
            )
            if existing is not None:
                if existing.workspace_id != workspace_id:
                    raise WorkspaceConflictError(
                        "Approval idempotency_key belongs to a different workspace",
                        code="approval_idempotency_conflict",
                    )
                return _to_publish_approval_response(existing), False
            raise

        self._record_audit_event(
            db,
            workspace,
            operation="approval_requested",
            actor=payload.actor,
            message=f"Requested publish approval {approval.approval_id} for {branch}@{commit_sha}",
            approval_granted=False,
            commit_sha=commit_sha,
            idempotency_key=f"apr_req:{payload.idempotency_key}",
        )
        db.commit()
        db.refresh(approval)
        return _to_publish_approval_response(approval), True

    def confirm_publish_approval(
        self,
        db: Session,
        approval_id: str,
        payload: PublishApprovalConfirmRequest,
    ) -> PublishApprovalResponse:
        """Confirm or reject a pending publish approval after validating role, commit, and TTL."""
        approval = self._get_approval_or_raise(db, approval_id)
        workspace = self._get_workspace_or_raise(db, approval.workspace_id)

        approver_id = payload.approver_id.strip()
        approval_source = payload.approval_source.strip()
        if payload.approver_role not in VALID_APPROVER_ROLES:
            raise RepositoryPolicyError(
                f"Approver role '{payload.approver_role}' is not authorized to confirm publish approvals",
                code="invalid_approver_role",
                details={"approver_role": payload.approver_role},
            )
        if not approver_id or not approval_source:
            raise RepositoryPolicyError(
                "approver_id and approval_source must be non-empty",
                code="invalid_approver_metadata",
            )

        settings = get_settings()
        admin_ids = set(settings.approved_admin_ids)
        operator_ids = set(settings.approved_operator_ids)
        if admin_ids or operator_ids or settings.require_server_approver_registry:
            if payload.approver_role == "admin":
                authorized = approver_id in admin_ids
            else:
                authorized = approver_id in (operator_ids | admin_ids)
            if not authorized:
                raise RepositoryPolicyError(
                    f"Approver '{approver_id}' is not authorized for role '{payload.approver_role}' in server approver registry",
                    code="unverified_approver_identity",
                    details={"approver_id": approver_id, "approver_role": payload.approver_role},
                )
            trust_mode = "server_approver_registry"
        else:
            trust_mode = "delegated_identity_boundary"

        now = utcnow()
        if _as_utc(approval.expires_at) <= now:
            if approval.status in {
                ApprovalStatus.REQUESTED.value,
                ApprovalStatus.APPROVED.value,
            }:
                approval.status = ApprovalStatus.EXPIRED.value
                approval.updated_at = now
                self._record_audit_event(
                    db,
                    workspace,
                    operation="approval_expired",
                    actor=approver_id,
                    message=f"Publish approval {approval_id} expired before confirmation",
                    approval_granted=False,
                    commit_sha=approval.commit_sha,
                )
                db.commit()
            raise RepositoryPolicyError(
                f"Publish approval '{approval_id}' has expired",
                code="approval_expired",
                details={"approval_id": approval_id},
            )

        if approval.status == ApprovalStatus.EXPIRED.value:
            raise RepositoryPolicyError(
                f"Publish approval '{approval_id}' has expired",
                code="approval_expired",
                details={"approval_id": approval_id},
            )
        if approval.status == ApprovalStatus.REVOKED.value:
            raise RepositoryPolicyError(
                f"Publish approval '{approval_id}' has been revoked",
                code="approval_revoked",
                details={"approval_id": approval_id},
            )
        if approval.status != ApprovalStatus.REQUESTED.value:
            raise WorkspaceConflictError(
                f"Publish approval '{approval_id}' cannot be confirmed from '{approval.status}' state",
                code="approval_state_conflict",
                details={"approval_id": approval_id, "status": approval.status},
            )

        if payload.commit_sha is not None and payload.commit_sha.strip() != approval.commit_sha:
            raise RepositoryPolicyError(
                "Provided commit_sha does not match approval commit_sha",
                code="approval_commit_mismatch",
                details={
                    "approval_id": approval_id,
                    "expected_commit_sha": approval.commit_sha,
                    "provided_commit_sha": payload.commit_sha.strip(),
                },
            )

        next_status = (
            ApprovalStatus.APPROVED.value
            if payload.decision == "approved"
            else ApprovalStatus.REJECTED.value
        )
        approval.status = next_status
        approval.approver_id = approver_id
        approval.approver_role = payload.approver_role
        approval.approval_source = approval_source
        approval.confirmation_ref = payload.confirmation_ref
        approval.updated_at = now

        self._record_audit_event(
            db,
            workspace,
            operation=f"approval_{payload.decision}",
            actor=approver_id,
            message=(
                f"Publish approval {approval_id} {payload.decision} by "
                f"{payload.approver_role}:{approver_id} via {approval_source} "
                f"(trust_mode={trust_mode})"
            ),
            approval_granted=(payload.decision == "approved"),
            commit_sha=approval.commit_sha,
        )
        db.commit()
        db.refresh(approval)
        return _to_publish_approval_response(approval)

    def revoke_publish_approval(
        self,
        db: Session,
        approval_id: str,
        payload: PublishApprovalRevokeRequest,
    ) -> PublishApprovalResponse:
        """Revoke a requested or approved publish approval."""
        approval = self._get_approval_or_raise(db, approval_id)
        workspace = self._get_workspace_or_raise(db, approval.workspace_id)

        if approval.status not in {
            ApprovalStatus.REQUESTED.value,
            ApprovalStatus.APPROVED.value,
        }:
            raise WorkspaceConflictError(
                f"Cannot revoke publish approval in '{approval.status}' state",
                code="approval_state_conflict",
                details={"approval_id": approval_id, "status": approval.status},
            )

        now = utcnow()
        approval.status = ApprovalStatus.REVOKED.value
        approval.updated_at = now
        reason_text = payload.reason.strip() if payload.reason and payload.reason.strip() else "Revoked by actor"
        self._record_audit_event(
            db,
            workspace,
            operation="approval_revoked",
            actor=payload.actor,
            message=f"Publish approval {approval_id} revoked: {reason_text}",
            approval_granted=False,
            commit_sha=approval.commit_sha,
        )
        db.commit()
        db.refresh(approval)
        return _to_publish_approval_response(approval)

    def get_publish_approval(self, db: Session, approval_id: str) -> PublishApprovalResponse:
        """Fetch a single publish approval by ID."""
        row = self._get_approval_or_raise(db, approval_id)
        return _to_publish_approval_response(row)

    def list_workspace_approvals(
        self, db: Session, workspace_id: str, *, limit: int = 100
    ) -> list[PublishApprovalResponse]:
        """List publish approvals for a workspace, newest first."""
        self._get_workspace_or_raise(db, workspace_id)
        rows = (
            db.execute(
                select(PublishApprovalModel)
                .where(PublishApprovalModel.workspace_id == workspace_id)
                .order_by(PublishApprovalModel.created_at.desc())
                .limit(max(1, min(limit, 500)))
            )
            .scalars()
            .all()
        )
        return [_to_publish_approval_response(r) for r in rows]

    def _validate_and_claim_approval(
        self,
        db: Session,
        workspace: WorkspaceModel,
        approval_id: str,
        working_branch: str,
        head_sha: str,
        expected_commit_sha: str | None,
    ) -> PublishApprovalModel:
        """Validate server-side approval bindings and atomically transition approved -> consuming."""
        approval = db.get(PublishApprovalModel, approval_id)
        if approval is None:
            raise RepositoryPolicyError(
                f"Publish approval '{approval_id}' not found",
                code="publish_approval_required",
                details={"approval_id": approval_id},
            )
        if approval.workspace_id != workspace.workspace_id:
            raise RepositoryPolicyError(
                "Publish approval is bound to a different workspace",
                code="approval_workspace_mismatch",
                details={"approval_id": approval_id, "workspace_id": workspace.workspace_id},
            )
        if approval.repo_id != workspace.repo_id:
            raise RepositoryPolicyError(
                "Publish approval is bound to a different repository",
                code="approval_repo_mismatch",
                details={"approval_id": approval_id, "repo_id": workspace.repo_id},
            )
        if approval.branch != working_branch:
            raise RepositoryPolicyError(
                "Publish approval is bound to a different branch",
                code="approval_branch_mismatch",
                details={
                    "approval_id": approval_id,
                    "approved_branch": approval.branch,
                    "working_branch": working_branch,
                },
            )
        if approval.commit_sha != head_sha or (
            expected_commit_sha is not None and approval.commit_sha != expected_commit_sha
        ):
            raise RepositoryPolicyError(
                "Publish approval is bound to a different commit SHA",
                code="approval_commit_mismatch",
                details={
                    "approval_id": approval_id,
                    "approved_commit_sha": approval.commit_sha,
                    "head_commit": head_sha,
                },
            )

        now = utcnow()
        if _as_utc(approval.expires_at) <= now:
            if approval.status in {
                ApprovalStatus.REQUESTED.value,
                ApprovalStatus.APPROVED.value,
            }:
                approval.status = ApprovalStatus.EXPIRED.value
                approval.updated_at = now
                self._record_audit_event(
                    db,
                    workspace,
                    operation="approval_expired",
                    actor="system",
                    message=f"Publish approval {approval_id} expired before publish",
                    approval_granted=False,
                    commit_sha=head_sha,
                )
                db.commit()
            raise RepositoryPolicyError(
                f"Publish approval '{approval_id}' has expired",
                code="approval_expired",
                details={"approval_id": approval_id},
            )

        if approval.status in {
            ApprovalStatus.REQUESTED.value,
            ApprovalStatus.REJECTED.value,
            ApprovalStatus.REVOKED.value,
            ApprovalStatus.EXPIRED.value,
        }:
            raise RepositoryPolicyError(
                f"Publish approval '{approval_id}' is in '{approval.status}' state and not approved",
                code=f"approval_{approval.status}",
                details={"approval_id": approval_id, "status": approval.status},
            )
        if approval.status in {
            ApprovalStatus.CONSUMING.value,
            ApprovalStatus.CONSUMED.value,
            ApprovalStatus.FAILED.value,
        }:
            raise WorkspaceConflictError(
                f"Publish approval '{approval_id}' has already been used or failed ('{approval.status}')",
                code=f"approval_{approval.status}",
                details={"approval_id": approval_id, "status": approval.status},
            )

        if (
            approval.approver_role not in VALID_APPROVER_ROLES
            or not approval.approver_id
            or not approval.approval_source
        ):
            raise RepositoryPolicyError(
                "Publish approval lacks valid approver authorization",
                code="invalid_approver_role",
                details={"approval_id": approval_id},
            )

        # Atomic conditional state transition approved -> consuming
        claim_stmt = (
            update(PublishApprovalModel)
            .where(
                PublishApprovalModel.approval_id == approval_id,
                PublishApprovalModel.workspace_id == workspace.workspace_id,
                PublishApprovalModel.branch == working_branch,
                PublishApprovalModel.commit_sha == head_sha,
                PublishApprovalModel.status == ApprovalStatus.APPROVED.value,
                PublishApprovalModel.expires_at > now,
            )
            .values(
                status=ApprovalStatus.CONSUMING.value,
                updated_at=now,
            )
            .execution_options(synchronize_session=False)
        )
        result = db.execute(claim_stmt)
        if result.rowcount != 1:
            db.rollback()
            raise WorkspaceConflictError(
                f"Publish approval '{approval_id}' could not be atomically claimed",
                code="approval_consume_conflict",
                details={"approval_id": approval_id},
            )
        db.commit()
        return approval

    def publish_changes(
        self,
        db: Session,
        workspace_id: str,
        payload: WorkspacePublishRequest,
        *,
        manager: SandboxManager | None = None,
        token: str | None = None,
    ) -> WorkspacePublishResponse:
        """Push the permitted working branch to the verified remote after atomic approval consumption."""
        workspace = self._get_workspace_or_raise(db, workspace_id)

        existing_event = self._get_event_by_idempotency(
            db, workspace_id, payload.idempotency_key
        )
        if existing_event is not None and existing_event.operation == "publish":
            branch = existing_event.branch or workspace.working_branch
            return WorkspacePublishResponse(
                workspace_id=workspace.workspace_id,
                repo_id=workspace.repo_id,
                branch=branch,
                commit_sha=existing_event.commit_sha or workspace.head_commit or "",
                remote_ref=f"refs/heads/{branch}",
                status=WorkspaceStatus.PUBLISHED,
            )

        if workspace.status in {
            WorkspaceStatus.PENDING.value,
            WorkspaceStatus.CLONING.value,
            WorkspaceStatus.CLEANED.value,
            WorkspaceStatus.FAILED.value,
        }:
            raise WorkspaceConflictError(
                f"Cannot publish workspace in '{workspace.status}' state",
                details={"workspace_id": workspace_id, "status": workspace.status},
            )

        mgr = manager or self.sandbox_manager
        provider, resource_id = self._resolve_provider_and_resource(workspace, mgr)
        trusted_url, host, is_local_repo = self._resolve_and_verify_remote(
            db, workspace, provider, resource_id, actor=payload.actor
        )
        repo = self._get_active_repo_or_raise(db, workspace.repo_id)
        working_branch = self._verify_current_branch(
            db,
            workspace,
            provider,
            resource_id,
            repo,
            actor=payload.actor,
        )

        # Require completely clean worktree (no unstaged, staged, or untracked files)
        porcelain_out = self._run_sandbox_cmd(
            provider,
            resource_id,
            ["git", "-C", workspace.workspace_path, "status", "--porcelain"],
        )
        if porcelain_out.stdout.strip():
            raise WorkspaceConflictError(
                "Workspace has uncommitted or untracked changes and cannot be published",
                code="dirty_worktree",
                details={"workspace_id": workspace_id},
            )

        head_sha = self._run_sandbox_cmd(
            provider,
            resource_id,
            ["git", "-C", workspace.workspace_path, "rev-parse", "HEAD"],
        ).stdout.strip()
        if not head_sha:
            raise WorkspaceConflictError(
                "Unable to resolve workspace HEAD commit",
                code="missing_commit_sha",
                details={"workspace_id": workspace_id},
            )
        if workspace.head_commit and head_sha != workspace.head_commit:
            raise WorkspaceConflictError(
                "Workspace HEAD commit does not match recorded head_commit",
                code="head_commit_mismatch",
                details={
                    "workspace_id": workspace_id,
                    "expected_head_commit": workspace.head_commit,
                    "actual_head_commit": head_sha,
                },
            )

        expected_sha = payload.expected_commit_sha.strip() if payload.expected_commit_sha else None
        if expected_sha is not None and head_sha != expected_sha:
            raise WorkspaceConflictError(
                "Workspace HEAD commit does not match expected_commit_sha",
                code="expected_commit_mismatch",
                details={
                    "workspace_id": workspace_id,
                    "expected_commit_sha": expected_sha,
                    "actual_head_commit": head_sha,
                },
            )

        self._validate_and_claim_approval(
            db,
            workspace,
            payload.approval_id,
            working_branch,
            head_sha,
            expected_sha,
        )

        git_env = build_scoped_git_env(token, host=host)
        secrets = [token] if token else None
        remote_ref = f"refs/heads/{working_branch}"
        ls_remote_cmd = _git_cmd_prefix(
            workspace_path=workspace.workspace_path,
            is_local_repo=is_local_repo,
            network=True,
        ) + ["ls-remote", trusted_url, remote_ref]
        push_cmd = _git_cmd_prefix(
            workspace_path=workspace.workspace_path,
            is_local_repo=is_local_repo,
            network=True,
        ) + ["push", trusted_url, f"HEAD:{remote_ref}"]

        try:
            # Pre-push reconciliation check: if a prior crash already pushed head_sha, do not re-push
            pre_ls = self._run_sandbox_cmd(
                provider,
                resource_id,
                ls_remote_cmd,
                env=git_env,
                extra_secrets=secrets,
            )
            pre_remote_sha = _parse_ls_remote_sha(pre_ls.stdout, remote_ref)
            if pre_remote_sha != head_sha:
                self._run_sandbox_cmd(
                    provider,
                    resource_id,
                    push_cmd,
                    env=git_env,
                    extra_secrets=secrets,
                )
                post_ls = self._run_sandbox_cmd(
                    provider,
                    resource_id,
                    ls_remote_cmd,
                    env=git_env,
                    extra_secrets=secrets,
                )
                post_remote_sha = _parse_ls_remote_sha(post_ls.stdout, remote_ref)
                if post_remote_sha != head_sha:
                    raise WorkspaceConflictError(
                        f"Post-push verification failed: remote ref '{remote_ref}' is '{post_remote_sha or '<missing>'}', expected '{head_sha}'",
                        code="publish_verification_failed",
                        details={
                            "workspace_id": workspace_id,
                            "remote_ref": remote_ref,
                            "expected_commit_sha": head_sha,
                            "actual_commit_sha": post_remote_sha,
                        },
                    )
        except Exception as exc:
            now_fail = utcnow()
            db.execute(
                update(PublishApprovalModel)
                .where(
                    PublishApprovalModel.approval_id == payload.approval_id,
                    PublishApprovalModel.status == ApprovalStatus.CONSUMING.value,
                )
                .values(
                    status=ApprovalStatus.FAILED.value,
                    updated_at=now_fail,
                )
                .execution_options(synchronize_session=False)
            )
            self._record_audit_event(
                db,
                workspace,
                operation="publish_failed",
                actor=payload.actor,
                message=scrub_git_output(str(exc), extra_secrets=secrets),
                approval_granted=True,
                commit_sha=head_sha,
            )
            db.commit()
            raise

        now_done = utcnow()
        db.execute(
            update(PublishApprovalModel)
            .where(
                PublishApprovalModel.approval_id == payload.approval_id,
                PublishApprovalModel.status == ApprovalStatus.CONSUMING.value,
            )
            .values(
                status=ApprovalStatus.CONSUMED.value,
                consumed_at=now_done,
                updated_at=now_done,
            )
            .execution_options(synchronize_session=False)
        )
        workspace.head_commit = head_sha
        workspace.status = WorkspaceStatus.PUBLISHED.value
        workspace.updated_at = now_done
        self._record_audit_event(
            db,
            workspace,
            operation="publish",
            actor=payload.actor,
            message=f"Pushed {working_branch} to {host} with approval {payload.approval_id}",
            approval_granted=True,
            commit_sha=head_sha,
            idempotency_key=payload.idempotency_key,
        )
        db.commit()
        db.refresh(workspace)

        return WorkspacePublishResponse(
            workspace_id=workspace.workspace_id,
            repo_id=workspace.repo_id,
            branch=working_branch,
            commit_sha=head_sha,
            remote_ref=remote_ref,
            status=WorkspaceStatus.PUBLISHED,
        )

    def cleanup_workspace(
        self,
        db: Session,
        workspace_id: str,
        *,
        actor: str = "system",
        manager: SandboxManager | None = None,
    ) -> WorkspaceCleanupResponse:
        """Safely delete only the isolated workspace directory inside the sandbox and mark cleaned."""
        workspace = self._get_workspace_or_raise(db, workspace_id)
        if workspace.status == WorkspaceStatus.CLEANED.value:
            return WorkspaceCleanupResponse(
                workspace_id=workspace.workspace_id,
                repo_id=workspace.repo_id,
                status=WorkspaceStatus.CLEANED,
                cleaned=True,
                message="Workspace already cleaned",
            )

        safe_path = self._verify_safe_workspace_path(workspace)
        mgr = manager or self.sandbox_manager
        provider, resource_id = self._resolve_provider_and_resource(workspace, mgr)
        self._run_sandbox_cmd(provider, resource_id, ["rm", "-rf", safe_path])

        workspace.status = WorkspaceStatus.CLEANED.value
        workspace.updated_at = utcnow()
        self._record_audit_event(
            db,
            workspace,
            operation="cleanup",
            actor=actor,
            message=f"Cleaned isolated workspace directory {safe_path}",
            approval_granted=False,
            idempotency_key=f"cleanup:{workspace_id}",
        )
        db.commit()

        return WorkspaceCleanupResponse(
            workspace_id=workspace.workspace_id,
            repo_id=workspace.repo_id,
            status=WorkspaceStatus.CLEANED,
            cleaned=True,
            message="Workspace cleaned",
        )

    def list_audit_events(
        self, db: Session, workspace_id: str, limit: int = 100
    ) -> list[WorkspaceAuditEvent]:
        """List chronological audit events for a workspace."""
        self._get_workspace_or_raise(db, workspace_id)
        rows = (
            db.execute(
                select(WorkspaceAuditEventModel)
                .where(WorkspaceAuditEventModel.workspace_id == workspace_id)
                .order_by(WorkspaceAuditEventModel.created_at.asc())
                .limit(max(1, min(limit, 500)))
            )
            .scalars()
            .all()
        )
        return [_to_audit_event(r) for r in rows]

    def _cleanup_orphaned_workspace_dirs(self, db: Session) -> None:
        """Remove orphaned directories strictly inside workspace_base_dir on startup."""
        base_path = Path(self._workspace_base_dir)
        if not base_path.exists() or not base_path.is_dir() or base_path.is_symlink():
            return

        resolved_base = base_path.resolve()
        expected_parent = PurePosixPath(self._workspace_base_dir)
        active_rows = (
            db.execute(
                select(WorkspaceModel).where(
                    WorkspaceModel.status.notin_(
                        [WorkspaceStatus.FAILED.value, WorkspaceStatus.CLEANED.value]
                    )
                )
            )
            .scalars()
            .all()
        )
        active_names = {
            PurePosixPath(row.workspace_path).name
            for row in active_rows
            if PurePosixPath(row.workspace_path).parent == expected_parent
        }

        for entry in base_path.iterdir():
            if entry.is_symlink() or not entry.is_dir():
                continue
            try:
                resolved_entry = entry.resolve()
            except OSError:
                continue
            if resolved_entry.parent != resolved_base:
                continue
            if entry.name not in active_names:
                shutil.rmtree(resolved_entry, ignore_errors=True)

    def recover_workspaces_on_startup(
        self, db: Session, *, manager: SandboxManager | None = None
    ) -> int:
        """Mark interrupted pending/cloning workspaces failed and clean orphaned dirs idempotently."""
        rows = (
            db.execute(
                select(WorkspaceModel).where(
                    WorkspaceModel.status.in_(
                        [WorkspaceStatus.PENDING.value, WorkspaceStatus.CLONING.value]
                    )
                )
            )
            .scalars()
            .all()
        )
        mgr = manager or self.sandbox_manager
        now = utcnow()
        for row in rows:
            row.status = WorkspaceStatus.FAILED.value
            row.error = {
                "code": "interrupted_on_startup",
                "message": "Workspace provisioning was interrupted by server restart",
            }
            row.updated_at = now
            if self._get_event_by_idempotency(db, row.workspace_id, f"recovery:{row.workspace_id}") is None:
                self._record_audit_event(
                    db,
                    row,
                    operation="recovery_failed",
                    actor="system",
                    message="Workspace provisioning interrupted by server restart; marked failed",
                    approval_granted=False,
                    idempotency_key=f"recovery:{row.workspace_id}",
                )
            try:
                safe_path = self._verify_safe_workspace_path(row)
                provider, resource_id = self._resolve_provider_and_resource(row, mgr)
                self._run_sandbox_cmd(provider, resource_id, ["rm", "-rf", safe_path], check=False)
            except Exception:
                pass

        if rows:
            db.commit()

        self._cleanup_orphaned_workspace_dirs(db)
        return len(rows)
