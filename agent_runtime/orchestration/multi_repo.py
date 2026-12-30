"""Multi-repository workspace coordination for Phase 3 orchestration."""

from __future__ import annotations

import asyncio
import inspect
import logging
from typing import Any

from agent_runtime.execution.schemas import Artifact, ExecutionResult, RepoEvidence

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
        max_concurrent: int = 4,
    ) -> dict[str, dict[str, Any]]:
        """Allocate isolated workspaces per repository concurrently with fail-closed cleanup."""
        if not task_id or not str(task_id).strip():
            raise ValueError("task_id must be a non-empty string")
        if not repo_branches:
            return {}

        validated_inputs: list[tuple[str, str]] = []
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
            validated_inputs.append((clean_repo_id, clean_branch))

        semaphore = asyncio.Semaphore(max(1, max_concurrent))

        async def _allocate_one(
            clean_repo_id: str, clean_branch: str
        ) -> tuple[str, dict[str, Any]]:
            async with semaphore:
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
                workspace_id = str(
                    allocation.get("workspace_id") or allocation.get("id") or ""
                ).strip()
                if not workspace_id:
                    raise ValueError(
                        f"Backend allocate_workspace for '{clean_repo_id}' did not confirm workspace_id"
                    )
                return clean_repo_id, allocation

        results = await asyncio.gather(
            *[
                _allocate_one(clean_repo_id, clean_branch)
                for clean_repo_id, clean_branch in validated_inputs
            ],
            return_exceptions=True,
        )

        allocations: dict[str, dict[str, Any]] = {}
        errors: list[tuple[str, BaseException]] = []
        for (clean_repo_id, _), result in zip(validated_inputs, results):
            if isinstance(result, BaseException):
                errors.append((clean_repo_id, result))
            else:
                repo_key, allocation = result
                allocations[repo_key] = allocation

        if errors:
            if allocations:
                try:
                    await self.cleanup_task_workspaces(allocations, backend_client)
                except Exception as cleanup_exc:
                    logger.warning(
                        "Best-effort cleanup after partial workspace allocation failure "
                        "encountered an error: %s",
                        cleanup_exc,
                    )
            failed_summary = ", ".join(
                f"{repo_id}: {exc}" for repo_id, exc in errors
            )
            raise RuntimeError(
                f"Workspace allocation failed for task '{task_id}' "
                f"({failed_summary}); rolled back {len(allocations)} partial allocation(s)"
            ) from errors[0][1]

        return allocations

    async def collect_workspace_diffs(
        self,
        allocations: dict[str, dict[str, Any]],
        backend_client: Any,
        *,
        max_concurrent: int = 4,
    ) -> dict[str, dict[str, Any]]:
        """Collect workspace diffs and metadata for all allocated repositories for QA inspection."""
        if not allocations:
            return {}

        semaphore = asyncio.Semaphore(max(1, max_concurrent))

        async def _collect_one(
            repo_id: str, allocation: dict[str, Any]
        ) -> tuple[str, dict[str, Any]]:
            workspace_id = str(
                allocation.get("workspace_id") or allocation.get("id") or ""
            ).strip()
            if not workspace_id:
                raise ValueError(f"Missing workspace_id in allocation for '{repo_id}'")

            async with semaphore:
                diff_data = await _maybe_await(
                    backend_client.get_workspace_diff(workspace_id)
                )
                status_data: dict[str, Any] = {}
                get_status_fn = getattr(backend_client, "get_workspace_status", None)
                if callable(get_status_fn):
                    try:
                        raw_status = await _maybe_await(get_status_fn(workspace_id))
                        if isinstance(raw_status, dict):
                            status_data = raw_status
                    except Exception as exc:
                        logger.debug(
                            "get_workspace_status(%s) skipped: %s", workspace_id, exc
                        )
                workspace_meta: dict[str, Any] = {}
                get_workspace_fn = getattr(backend_client, "get_workspace", None)
                if callable(get_workspace_fn):
                    try:
                        raw_meta = await _maybe_await(get_workspace_fn(workspace_id))
                        if isinstance(raw_meta, dict):
                            workspace_meta = raw_meta
                    except Exception as exc:
                        logger.debug(
                            "get_workspace(%s) skipped: %s", workspace_id, exc
                        )
            if not isinstance(diff_data, dict):
                raise TypeError(
                    f"Expected dict from get_workspace_diff for '{repo_id}', "
                    f"got {type(diff_data).__name__}"
                )

            enriched = {**workspace_meta, **status_data, **diff_data}
            enriched.setdefault("workspace_id", workspace_id)
            enriched.setdefault("repo_id", repo_id)
            if allocation.get("branch"):
                enriched.setdefault("branch", allocation["branch"])
            if allocation.get("base_commit"):
                enriched.setdefault("base_commit", allocation["base_commit"])
            if allocation.get("status"):
                enriched.setdefault("status", allocation["status"])
            return repo_id, enriched

        collected = await asyncio.gather(
            *[
                _collect_one(repo_id, allocation)
                for repo_id, allocation in allocations.items()
            ]
        )
        return dict(collected)

    @staticmethod
    def build_repo_evidence(
        *,
        repo_id: str,
        allocation: dict[str, Any],
        diff_data: dict[str, Any],
        results: list[ExecutionResult] | None = None,
        logs: list[dict[str, Any]] | None = None,
        artifacts: list[Artifact] | None = None,
        acceptance_criteria: list[str] | None = None,
    ) -> RepoEvidence:
        """Construct a RepoEvidence record from workspace allocation, diff, and execution outputs."""
        workspace_id = str(
            diff_data.get("workspace_id")
            or allocation.get("workspace_id")
            or allocation.get("id")
            or ""
        ).strip()
        branch = str(
            diff_data.get("branch")
            or diff_data.get("working_branch")
            or allocation.get("branch")
            or allocation.get("working_branch")
            or ""
        ).strip()
        actual_commit_sha = str(
            diff_data.get("head_commit")
            or diff_data.get("actual_commit_sha")
            or ""
        ).strip()
        base_commit_sha = str(
            diff_data.get("base_commit")
            or diff_data.get("base_commit_sha")
            or allocation.get("base_commit")
            or ""
        ).strip()

        raw_changed = diff_data.get("changed_files") or []
        changed_files: list[str] = []
        if isinstance(raw_changed, list):
            for entry in raw_changed:
                if isinstance(entry, str) and entry.strip():
                    changed_files.append(entry.strip())
                elif isinstance(entry, dict) and entry.get("path"):
                    changed_files.append(str(entry["path"]).strip())

        git_diff = str(
            diff_data.get("diff")
            or diff_data.get("git_diff")
            or diff_data.get("diff_summary")
            or ""
        )

        test_commands: list[str] = []
        command_exit_codes: dict[str, int] = {}
        for res in results or []:
            for cmd in res.command_results:
                test_commands.append(cmd.command)
                command_exit_codes[cmd.command] = cmd.exit_code
            if not res.command_results and res.exit_code is not None:
                command_exit_codes[f"subtask:{res.session_id}"] = res.exit_code

        merged_logs: dict[str, Any] = {}
        for idx, log_entry in enumerate(logs or []):
            if isinstance(log_entry, dict):
                for k, v in log_entry.items():
                    if k in merged_logs and isinstance(merged_logs[k], str) and isinstance(v, str):
                        merged_logs[k] = f"{merged_logs[k]}\n{v}"
                    else:
                        merged_logs[k if k not in merged_logs else f"{k}_{idx}"] = v

        return RepoEvidence(
            repo_id=repo_id,
            workspace_id=workspace_id,
            branch=branch,
            actual_commit_sha=actual_commit_sha,
            base_commit_sha=base_commit_sha,
            changed_files=changed_files,
            git_diff=git_diff,
            test_commands=test_commands,
            command_exit_codes=command_exit_codes,
            test_logs=merged_logs or "",
            artifacts=list(artifacts or []),
            acceptance_criteria=list(acceptance_criteria or []),
        )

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
