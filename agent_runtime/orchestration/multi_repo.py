"""Multi-repository workspace coordination for Phase 3 orchestration."""

from __future__ import annotations

import inspect
import logging
from typing import Any

logger = logging.getLogger(__name__)

_PROTECTED_BRANCHES = frozenset({"main", "master"})


class RepositoryNotApprovedError(Exception):
    """Raised when a task requests a repository not in the approved registry."""

    def __init__(
        self,
        message: str,
        *,
        unapproved_repo_ids: list[str] | None = None,
    ) -> None:
        self.unapproved_repo_ids: list[str] = list(unapproved_repo_ids or [])
        super().__init__(message)


async def _maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


def _extract_repo_list(raw: Any) -> list[dict[str, Any]]:
    if isinstance(raw, list):
        return [item for item in raw if isinstance(item, dict)]
    if isinstance(raw, dict):
        for key in ("repositories", "repos", "items"):
            val = raw.get(key)
            if isinstance(val, list):
                return [item for item in val if isinstance(item, dict)]
    return []


class MultiRepoCoordinator:
    """Coordinates repository validation, isolated workspace allocation, diff collection, and cleanup."""

    @staticmethod
    def build_idempotency_key(task_id: str, repo_id: str) -> str:
        """Return a deterministic workspace allocation idempotency key."""
        return f"ws-{task_id}-{repo_id}"

    async def validate_repositories(
        self,
        requested_repo_ids: list[str],
        backend_client: Any,
    ) -> list[dict[str, Any]]:
        """Fetch approved repositories and reject any unapproved or inactive repo IDs."""
        if not requested_repo_ids:
            return []

        raw_repos = await _maybe_await(backend_client.list_repositories())
        approved_repos = _extract_repo_list(raw_repos)

        approved_by_id: dict[str, dict[str, Any]] = {}
        for repo in approved_repos:
            repo_id = str(repo.get("repo_id") or "").strip()
            if not repo_id:
                continue
            if repo.get("active", True) is False:
                continue
            approved_by_id[repo_id] = repo

        unapproved: list[str] = []
        validated: list[dict[str, Any]] = []
        for raw_id in requested_repo_ids:
            repo_id = str(raw_id or "").strip()
            if not repo_id or repo_id not in approved_by_id:
                unapproved.append(str(raw_id))
            else:
                validated.append(approved_by_id[repo_id])

        if unapproved:
            raise RepositoryNotApprovedError(
                f"Unapproved repository IDs requested: {', '.join(unapproved)}",
                unapproved_repo_ids=unapproved,
            )

        return validated

    async def allocate_task_workspaces(
        self,
        task_id: str,
        repo_branches: dict[str, str],
        backend_client: Any,
        base_ref: str = "main",
        *,
        sandbox_id: str | None = None,
        actor: str = "agent-2",
    ) -> dict[str, dict[str, Any]]:
        """Allocate isolated workspaces per repository with deterministic idempotency keys."""
        if not task_id or not str(task_id).strip():
            raise ValueError("task_id must be a non-empty string")

        allocations: dict[str, dict[str, Any]] = {}
        for repo_id, working_branch in repo_branches.items():
            clean_repo_id = str(repo_id or "").strip()
            clean_branch = str(working_branch or "").strip()
            if not clean_repo_id:
                raise ValueError("repo_id must be a non-empty string")
            if not clean_branch:
                raise ValueError(
                    f"working_branch for repo '{clean_repo_id}' must be non-empty"
                )
            if clean_branch in _PROTECTED_BRANCHES:
                raise ValueError(
                    f"Protected branch '{clean_branch}' cannot be used as a working branch"
                )

            idempotency_key = self.build_idempotency_key(task_id, clean_repo_id)
            kwargs: dict[str, Any] = {
                "task_id": task_id,
                "repo_id": clean_repo_id,
                "base_ref": base_ref,
                "working_branch": clean_branch,
                "idempotency_key": idempotency_key,
                "actor": actor,
            }
            if sandbox_id is not None:
                kwargs["sandbox_id"] = sandbox_id

            allocation = await _maybe_await(
                backend_client.allocate_workspace(**kwargs)
            )
            if not isinstance(allocation, dict):
                raise TypeError(
                    f"Expected dict from allocate_workspace for '{clean_repo_id}', "
                    f"got {type(allocation).__name__}"
                )
            allocations[clean_repo_id] = allocation

        return allocations

    async def collect_workspace_diffs(
        self,
        allocations: dict[str, dict[str, Any]],
        backend_client: Any,
    ) -> dict[str, dict[str, Any]]:
        """Collect workspace diffs for all allocated repositories for QA inspection."""
        diffs: dict[str, dict[str, Any]] = {}
        for repo_id, allocation in allocations.items():
            workspace_id = str(
                allocation.get("workspace_id") or allocation.get("id") or ""
            ).strip()
            if not workspace_id:
                raise ValueError(f"Missing workspace_id in allocation for '{repo_id}'")

            diff_data = await _maybe_await(
                backend_client.get_workspace_diff(workspace_id)
            )
            if not isinstance(diff_data, dict):
                raise TypeError(
                    f"Expected dict from get_workspace_diff for '{repo_id}', "
                    f"got {type(diff_data).__name__}"
                )
            diffs[repo_id] = diff_data

        return diffs

    async def cleanup_task_workspaces(
        self,
        allocations: dict[str, dict[str, Any]],
        backend_client: Any,
    ) -> None:
        """Clean up all allocated workspaces for a task (best-effort across all repos)."""
        cleanup_fn = (
            getattr(backend_client, "cleanup_workspace", None)
            or getattr(backend_client, "delete_workspace", None)
            or getattr(backend_client, "release_workspace", None)
        )
        if cleanup_fn is None:
            raise AttributeError(
                "backend_client does not implement cleanup_workspace"
            )

        for repo_id, allocation in allocations.items():
            workspace_id = str(
                allocation.get("workspace_id") or allocation.get("id") or ""
            ).strip()
            if not workspace_id:
                logger.warning(
                    "Skipping cleanup for repo '%s': missing workspace_id", repo_id
                )
                continue
            try:
                await _maybe_await(cleanup_fn(workspace_id))
            except Exception as exc:
                logger.warning(
                    "Failed to clean up workspace '%s' for repo '%s': %s",
                    workspace_id,
                    repo_id,
                    exc,
                )
