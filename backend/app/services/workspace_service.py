"""Repository workspace lifecycle service executing all Git operations inside sandboxes."""

from __future__ import annotations

from datetime import datetime, timezone
import logging
from pathlib import PurePosixPath
import shlex
from typing import Any
import uuid

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.task import Task
from app.models.workspace import (
    RepositoryModel,
    WorkspaceAuditEventModel,
    WorkspaceModel,
)
from app.providers.base import ExecutionOutput, SandboxProviderAdapter
from app.schemas.execution import ExecutionTask
from app.schemas.workspace import (
    ChangedFileItem,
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
    enforce_publish_approval,
    matches_allowed_branches,
    scrub_git_output,
    validate_branch_name,
    validate_repository_url,
)
from app.services.sandbox_manager import ResourceUnavailableError, SandboxManager

logger = logging.getLogger(__name__)

DEFAULT_WORKSPACE_BASE_DIR = "/tmp/ucol_workspaces"
DEFAULT_MAX_DIFF_CHARS = 32768
DEFAULT_GIT_TIMEOUT_SEC = 120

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
            return _to_workspace_response(existing), False

        task = db.get(Task, payload.task_id)
        if task is None:
            raise WorkspaceNotFoundError(
                f"Task '{payload.task_id}' not found",
                code="task_not_found",
            )

        repo = db.get(RepositoryModel, payload.repo_id)
        if repo is None:
            raise WorkspaceNotFoundError(
                f"Repository '{payload.repo_id}' not found",
                code="repository_not_found",
            )
        if not repo.active:
            raise RepositoryPolicyError(
                f"Repository '{payload.repo_id}' is inactive",
                code="repository_inactive",
            )

        is_local_repo = allow_local_bare or repo.host == "local"
        allowed_hosts = None if repo.host == "local" else (repo.host,)
        normalized_url, _ = validate_repository_url(
            repo.remote_url,
            allowed_hosts=allowed_hosts,
            allow_local_bare=is_local_repo,
        )

        working_branch = validate_branch_name(payload.working_branch)
        if not matches_allowed_branches(working_branch, list(repo.allowed_branches or [])):
            raise RepositoryPolicyError(
                f"Branch '{working_branch}' is not permitted by repository allowed_branches",
                code="branch_not_allowed",
                details={
                    "working_branch": working_branch,
                    "allowed_branches": list(repo.allowed_branches or []),
                },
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
                return _to_workspace_response(existing), False
            raise

        git_env = build_scoped_git_env(token)
        secrets = [token] if token else None
        clone_cmd = ["git"]
        if not is_local_repo:
            clone_cmd.extend(
                [
                    "-c",
                    "http.followRedirects=false",
                    "-c",
                    "protocol.file.allow=never",
                    "-c",
                    "protocol.ext.allow=never",
                ]
            )
        clone_cmd.extend(["clone", normalized_url, workspace_path])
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
            # Clean up any partial workspace directory left in the sandbox on failed provisioning
            try:
                if workspace_path.startswith(f"{self._workspace_base_dir}/"):
                    self._run_sandbox_cmd(provider, resource_id, ["rm", "-rf", workspace_path])
            except Exception:
                pass
            workspace.status = WorkspaceStatus.FAILED.value
            workspace.error = {
                "code": getattr(exc, "code", "workspace_clone_failed"),
                "message": scrub_git_output(str(exc), extra_secrets=secrets),
            }
            workspace.updated_at = utcnow()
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
        """Fetch and checkout a ref or working branch inside the sandbox."""
        workspace = self._get_workspace_or_raise(db, workspace_id)
        if workspace.status in {WorkspaceStatus.CLEANED.value, WorkspaceStatus.FAILED.value}:
            raise WorkspaceConflictError(
                f"Cannot checkout ref on workspace in '{workspace.status}' state",
                details={"workspace_id": workspace_id, "status": workspace.status},
            )

        if self._get_event_by_idempotency(db, workspace_id, payload.idempotency_key) is not None:
            return _to_workspace_response(workspace)

        if payload.create_branch:
            target_ref = validate_branch_name(payload.ref)
            repo = db.get(RepositoryModel, workspace.repo_id)
            if repo and not matches_allowed_branches(target_ref, list(repo.allowed_branches or [])):
                raise RepositoryPolicyError(
                    f"Branch '{target_ref}' is not permitted by repository allowed_branches",
                    code="branch_not_allowed",
                )
        else:
            target_ref = _validate_ref_string(payload.ref)

        mgr = manager or self.sandbox_manager
        provider, resource_id = self._resolve_provider_and_resource(workspace, mgr)
        git_env = build_scoped_git_env(token)
        secrets = [token] if token else None

        self._run_sandbox_cmd(
            provider,
            resource_id,
            ["git", "-C", workspace.workspace_path, "fetch", "origin"],
            env=git_env,
            extra_secrets=secrets,
            check=False,
        )
        checkout_cmd = (
            ["git", "-C", workspace.workspace_path, "checkout", "-b", target_ref]
            if payload.create_branch
            else ["git", "-C", workspace.workspace_path, "checkout", target_ref]
        )
        self._run_sandbox_cmd(
            provider,
            resource_id,
            checkout_cmd,
            env=git_env,
            extra_secrets=secrets,
        )
        head_sha = self._run_sandbox_cmd(
            provider,
            resource_id,
            ["git", "-C", workspace.workspace_path, "rev-parse", "HEAD"],
        ).stdout.strip()

        workspace.working_branch = target_ref
        workspace.head_commit = head_sha
        workspace.status = WorkspaceStatus.READY.value
        workspace.updated_at = utcnow()
        self._record_audit_event(
            db,
            workspace,
            operation="checkout",
            actor=payload.actor,
            message=f"Checked out {target_ref}",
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
        """Stage and commit changes on a non-protected working branch inside the sandbox."""
        workspace = self._get_workspace_or_raise(db, workspace_id)
        if workspace.status in {WorkspaceStatus.CLEANED.value, WorkspaceStatus.FAILED.value}:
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

        validate_branch_name(workspace.working_branch)
        safe_files = _validate_relative_paths(list(payload.files or []))

        mgr = manager or self.sandbox_manager
        provider, resource_id = self._resolve_provider_and_resource(workspace, mgr)

        current_branch = self._run_sandbox_cmd(
            provider,
            resource_id,
            ["git", "-C", workspace.workspace_path, "rev-parse", "--abbrev-ref", "HEAD"],
        ).stdout.strip()
        validate_branch_name(current_branch)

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

    def publish_changes(
        self,
        db: Session,
        workspace_id: str,
        payload: WorkspacePublishRequest,
        *,
        manager: SandboxManager | None = None,
        token: str | None = None,
    ) -> WorkspacePublishResponse:
        """Push the non-protected working branch without --force after explicit publish approval."""
        workspace = self._get_workspace_or_raise(db, workspace_id)
        enforce_publish_approval(payload.approval_flags)

        if workspace.status in {WorkspaceStatus.CLEANED.value, WorkspaceStatus.FAILED.value}:
            raise WorkspaceConflictError(
                f"Cannot publish workspace in '{workspace.status}' state",
                details={"workspace_id": workspace_id, "status": workspace.status},
            )

        existing_event = self._get_event_by_idempotency(
            db, workspace_id, payload.idempotency_key
        )
        if existing_event is not None:
            return WorkspacePublishResponse(
                workspace_id=workspace.workspace_id,
                repo_id=workspace.repo_id,
                branch=workspace.working_branch,
                commit_sha=existing_event.commit_sha or workspace.head_commit or "",
                remote_ref=f"refs/heads/{workspace.working_branch}",
                status=WorkspaceStatus.PUBLISHED,
            )

        working_branch = validate_branch_name(workspace.working_branch)

        mgr = manager or self.sandbox_manager
        provider, resource_id = self._resolve_provider_and_resource(workspace, mgr)

        current_branch = self._run_sandbox_cmd(
            provider,
            resource_id,
            ["git", "-C", workspace.workspace_path, "rev-parse", "--abbrev-ref", "HEAD"],
        ).stdout.strip()
        validate_branch_name(current_branch)

        git_env = build_scoped_git_env(token)
        secrets = [token] if token else None
        remote_ref = f"refs/heads/{working_branch}"
        try:
            self._run_sandbox_cmd(
                provider,
                resource_id,
                [
                    "git",
                    "-C",
                    workspace.workspace_path,
                    "-c",
                    "http.followRedirects=false",
                    "push",
                    "origin",
                    f"HEAD:{remote_ref}",
                ],
                env=git_env,
                extra_secrets=secrets,
            )
            commit_sha = self._run_sandbox_cmd(
                provider,
                resource_id,
                ["git", "-C", workspace.workspace_path, "rev-parse", "HEAD"],
            ).stdout.strip()
        except Exception as exc:
            self._record_audit_event(
                db,
                workspace,
                operation="publish_failed",
                actor=payload.actor,
                message=scrub_git_output(str(exc), extra_secrets=secrets),
                approval_granted=True,
                commit_sha=workspace.head_commit,
                idempotency_key=f"fail:{payload.idempotency_key}",
            )
            db.commit()
            raise

        workspace.head_commit = commit_sha
        workspace.status = WorkspaceStatus.PUBLISHED.value
        workspace.updated_at = utcnow()
        self._record_audit_event(
            db,
            workspace,
            operation="publish",
            actor=payload.actor,
            message=f"Pushed {working_branch} to origin",
            approval_granted=True,
            commit_sha=commit_sha,
            idempotency_key=payload.idempotency_key,
        )
        db.commit()
        db.refresh(workspace)

        return WorkspacePublishResponse(
            workspace_id=workspace.workspace_id,
            repo_id=workspace.repo_id,
            branch=working_branch,
            commit_sha=commit_sha,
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

    def recover_workspaces_on_startup(self, db: Session) -> int:
        """Mark interrupted pending/cloning workspaces as failed during startup recovery."""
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
        if not rows:
            return 0
        now = utcnow()
        for row in rows:
            row.status = WorkspaceStatus.FAILED.value
            row.error = {
                "code": "interrupted_on_startup",
                "message": "Workspace provisioning was interrupted by server restart",
            }
            row.updated_at = now
        db.commit()
        return len(rows)
