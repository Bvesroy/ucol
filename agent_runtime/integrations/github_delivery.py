"""Approval-gated GitHub delivery manager with strict human-review enforcement."""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

from agent_runtime.execution.schemas import ApprovalFlags
from agent_runtime.governance.permissions import PermissionDeniedError, PermissionManager, Role

logger = logging.getLogger(__name__)

_PROTECTED_BRANCHES: frozenset[str] = frozenset({"main", "master"})


class GitHubDeliveryError(Exception):
    """Raised when a GitHub workspace publish operation violates delivery policy."""


class PublishApprovalError(PermissionDeniedError):
    """Raised when external publish lacks required approval or role authorization."""


def _is_external_publish_approved(
    approval_flags: ApprovalFlags | dict[str, Any] | None,
) -> bool:
    if approval_flags is None:
        return False
    if isinstance(approval_flags, dict):
        return bool(approval_flags.get("external_publish_approved", False))
    if bool(getattr(approval_flags, "external_publish_approved", False)):
        return True
    return False


class GitHubDeliveryManager:
    """Prepares and executes approval-gated workspace publishes; never auto-merges PRs."""

    def __init__(
        self,
        permission_manager: PermissionManager | None = None,
    ) -> None:
        self._permission_manager = permission_manager or PermissionManager()
        self.audit_log: list[dict[str, Any]] = []

    def _validate_publish_gate(
        self,
        *,
        actor: str,
        role: Role,
        branch: str,
        approval_flags: ApprovalFlags | dict[str, Any] | None,
        approval_token: str | None,
        auto_merge: bool = False,
    ) -> str:
        if auto_merge:
            raise GitHubDeliveryError(
                "Auto-merge is strictly forbidden; published branches require human PR review."
            )

        normalized_branch = branch.strip()
        if normalized_branch in _PROTECTED_BRANCHES:
            raise GitHubDeliveryError(
                f"Cannot publish protected branch {normalized_branch!r}."
            )

        allowed, role_reason = self._permission_manager.verify_role_action(
            actor, role, "execute"
        )
        if not allowed:
            raise PublishApprovalError(role_reason)

        has_flag = _is_external_publish_approved(approval_flags)
        has_token = bool(approval_token and str(approval_token).strip())

        if isinstance(approval_flags, ApprovalFlags) and not has_flag and not has_token:
            needs_approval, approval_reason = (
                self._permission_manager.requires_explicit_approval(
                    "external_side_effect",
                    [],
                    approval_flags,
                )
            )
            if needs_approval:
                raise PublishApprovalError(
                    f"{approval_reason} Set external_publish_approved=True or provide approval_token."
                )

        if not has_flag and not has_token:
            raise PublishApprovalError(
                "External publish denied: requires approval_flags.external_publish_approved=True "
                "or an explicit approval_token."
            )

        return "approval_token" if has_token and not has_flag else "external_publish_approved"

    def _record_audit(
        self,
        *,
        action: str,
        task_id: str,
        workspace_id: str,
        repo_id: str,
        branch: str,
        actor: str,
        approval_method: str,
        status: str,
        details: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        entry = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "action": action,
            "task_id": task_id,
            "workspace_id": workspace_id,
            "repo_id": repo_id,
            "branch": branch,
            "actor": actor,
            "approval_granted": True,
            "approval_method": approval_method,
            "auto_merge": False,
            "status": status,
            "details": dict(details or {}),
        }
        self.audit_log.append(entry)
        return entry

    def prepare_publish(
        self,
        *,
        task_id: str,
        workspace_id: str,
        repo_id: str,
        branch: str,
        actor: str,
        role: Role = "operator",
        approval_flags: ApprovalFlags | dict[str, Any] | None = None,
        approval_token: str | None = None,
        base_branch: str = "main",
        title: str = "",
        summary: str = "",
        auto_merge: bool = False,
    ) -> dict[str, Any]:
        """Validate permissions/approval and build a non-auto-merging publish plan."""
        approval_method = self._validate_publish_gate(
            actor=actor,
            role=role,
            branch=branch,
            approval_flags=approval_flags,
            approval_token=approval_token,
            auto_merge=auto_merge,
        )
        idempotency_key = f"pub-{task_id}-{workspace_id}-{branch}"
        self._record_audit(
            action="prepare_publish",
            task_id=task_id,
            workspace_id=workspace_id,
            repo_id=repo_id,
            branch=branch,
            actor=actor,
            approval_method=approval_method,
            status="prepared",
        )
        return {
            "task_id": task_id,
            "workspace_id": workspace_id,
            "repo_id": repo_id,
            "branch": branch,
            "base_branch": base_branch,
            "actor": actor,
            "title": title or f"UCOL delivery for {task_id}",
            "summary": summary,
            "approval_flags": {"external_publish_approved": True},
            "approval_token_present": bool(approval_token and approval_token.strip()),
            "auto_merge": False,
            "requires_human_review": True,
            "idempotency_key": idempotency_key,
        }

    async def execute_publish(
        self,
        *,
        backend_client: Any,
        task_id: str,
        workspace_id: str,
        actor: str,
        role: Role = "operator",
        repo_id: str = "",
        branch: str = "",
        approval_flags: ApprovalFlags | dict[str, Any] | None = None,
        approval_token: str | None = None,
        idempotency_key: str | None = None,
        auto_merge: bool = False,
    ) -> dict[str, Any]:
        """Enforce publish approval, push workspace via backend_client, and audit."""
        approval_method = self._validate_publish_gate(
            actor=actor,
            role=role,
            branch=branch,
            approval_flags=approval_flags,
            approval_token=approval_token,
            auto_merge=auto_merge,
        )
        resolved_key = idempotency_key or f"pub-{task_id}-{workspace_id}"

        response = await backend_client.publish_workspace(
            workspace_id,
            actor=actor,
            approval_flags={"external_publish_approved": True},
            approval_token=approval_token,
            idempotency_key=resolved_key,
        )
        result = dict(response) if isinstance(response, dict) else {"result": response}
        result["auto_merge"] = False
        result["requires_human_review"] = True

        self._record_audit(
            action="execute_publish",
            task_id=task_id,
            workspace_id=workspace_id,
            repo_id=repo_id or str(result.get("repo_id", "")),
            branch=branch or str(result.get("branch", "")),
            actor=actor,
            approval_method=approval_method,
            status=str(result.get("status", "published")),
            details={"idempotency_key": resolved_key},
        )

        if hasattr(backend_client, "record_event"):
            try:
                await backend_client.record_event(
                    task_id,
                    "github_delivery.published",
                    message=(
                        f"Published workspace {workspace_id} by {actor} "
                        "(auto_merge=False, human review required)"
                    ),
                    data={
                        "workspace_id": workspace_id,
                        "repo_id": repo_id or result.get("repo_id", ""),
                        "branch": branch or result.get("branch", ""),
                        "approval_method": approval_method,
                        "auto_merge": False,
                    },
                )
            except Exception as exc:
                logger.warning(
                    "Failed to record backend publish audit event for task_id=%s: %s",
                    task_id,
                    exc,
                )

        return result

    def get_audit_log(self, task_id: str | None = None) -> list[dict[str, Any]]:
        """Return recorded publish audit entries, optionally filtered by task_id."""
        if task_id is None:
            return list(self.audit_log)
        return [entry for entry in self.audit_log if entry.get("task_id") == task_id]
