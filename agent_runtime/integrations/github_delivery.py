"""Approval-gated GitHub delivery manager with trusted server-side approval."""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

from agent_runtime.governance.permissions import PermissionDeniedError, PermissionManager, Role

logger = logging.getLogger(__name__)

_PROTECTED_BRANCHES: frozenset[str] = frozenset(
    {"main", "master", "refs/heads/main", "refs/heads/master"}
)
_ALLOWED_PUBLISH_ROLES: frozenset[str] = frozenset({"admin", "operator"})


class GitHubDeliveryError(Exception):
    """Raised when a GitHub workspace publish operation violates delivery policy."""


class PublishApprovalError(PermissionDeniedError):
    """Raised when external publish lacks required approval or role authorization."""


class GitHubDeliveryManager:
    """Executes server-approved workspace publishes; never auto-merges or fabricates PRs."""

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
        role: Role | str,
        branch: str,
        commit_sha: str,
        confirmation_id: str,
        approval_source: str,
        auto_merge: bool = False,
    ) -> None:
        if auto_merge:
            raise GitHubDeliveryError(
                "Auto-merge is strictly forbidden; published branches require human PR review."
            )

        normalized_branch = branch.strip()
        if not normalized_branch:
            raise GitHubDeliveryError("Branch name is required for publish.")
        if normalized_branch in _PROTECTED_BRANCHES:
            raise GitHubDeliveryError(
                f"Cannot publish protected branch {normalized_branch!r}."
            )

        normalized_role = str(role).strip().lower()
        if normalized_role not in _ALLOWED_PUBLISH_ROLES:
            raise PublishApprovalError(
                f"Role {role!r} is not authorized to publish; requires 'admin' or 'operator'."
            )

        if not actor or not actor.strip():
            raise PublishApprovalError("Actor identity is required for publish.")

        allowed, role_reason = self._permission_manager.verify_role_action(
            actor, normalized_role, "execute"  # type: ignore[arg-type]
        )
        if not allowed:
            raise PublishApprovalError(role_reason)

        can_approve, approve_reason = self._permission_manager.verify_role_action(
            actor, normalized_role, "approve"  # type: ignore[arg-type]
        )
        if not can_approve:
            raise PublishApprovalError(approve_reason)

        if not commit_sha or not commit_sha.strip():
            raise PublishApprovalError(
                "A concrete commit_sha is required for trusted publish approval."
            )

        if not confirmation_id or not confirmation_id.strip():
            raise PublishApprovalError(
                "A trusted human confirmation_id is required for publish."
            )

        if not approval_source or not approval_source.strip():
            raise PublishApprovalError(
                "approval_source is required for trusted publish confirmation."
            )

    def _record_audit(
        self,
        *,
        action: str,
        task_id: str,
        workspace_id: str,
        repo_id: str,
        branch: str,
        commit_sha: str,
        actor: str,
        role: str,
        approval_id: str,
        approval_source: str,
        confirmation_id: str,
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
            "commit_sha": commit_sha,
            "actor": actor,
            "role": role,
            "approval_id": approval_id,
            "approval_source": approval_source,
            "confirmation_id": confirmation_id,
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
        commit_sha: str,
        actor: str,
        role: Role | str = "operator",
        confirmation_id: str,
        approval_source: str = "telegram",
        base_branch: str = "main",
        title: str = "",
        summary: str = "",
        auto_merge: bool = False,
    ) -> dict[str, Any]:
        """Validate permissions and build a non-auto-merging publish plan."""
        self._validate_publish_gate(
            actor=actor,
            role=role,
            branch=branch,
            commit_sha=commit_sha,
            confirmation_id=confirmation_id,
            approval_source=approval_source,
            auto_merge=auto_merge,
        )
        idempotency_key = f"pub-{task_id}-{workspace_id}-{branch}-{commit_sha[:12]}"
        self._record_audit(
            action="prepare_publish",
            task_id=task_id,
            workspace_id=workspace_id,
            repo_id=repo_id,
            branch=branch,
            commit_sha=commit_sha,
            actor=actor,
            role=str(role),
            approval_id="",
            approval_source=approval_source,
            confirmation_id=confirmation_id,
            status="prepared",
        )
        return {
            "task_id": task_id,
            "workspace_id": workspace_id,
            "repo_id": repo_id,
            "branch": branch,
            "commit_sha": commit_sha,
            "base_branch": base_branch,
            "actor": actor,
            "role": str(role),
            "approval_source": approval_source,
            "confirmation_id": confirmation_id,
            "title": title or f"UCOL delivery for {task_id}",
            "summary": summary,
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
        repo_id: str,
        branch: str,
        commit_sha: str,
        actor: str,
        role: Role | str,
        confirmation_id: str,
        approval_source: str = "telegram",
        confirmation_message_id: str | None = None,
        idempotency_key: str | None = None,
        auto_merge: bool = False,
    ) -> dict[str, Any]:
        """Request and confirm server-side approval, publish workspace, and audit."""
        self._validate_publish_gate(
            actor=actor,
            role=role,
            branch=branch,
            commit_sha=commit_sha,
            confirmation_id=confirmation_id,
            approval_source=approval_source,
            auto_merge=auto_merge,
        )
        resolved_key = (
            idempotency_key
            or f"pub-{task_id}-{workspace_id}-{commit_sha[:12]}"
        )
        normalized_role = str(role).strip().lower()
        resolved_msg_id = confirmation_message_id or confirmation_id

        approval_req = await backend_client.request_workspace_approval(
            workspace_id,
            task_id=task_id,
            repo_id=repo_id,
            branch=branch,
            commit_sha=commit_sha,
            requested_by=actor,
        )
        approval_id = str(
            (approval_req or {}).get("approval_id") or ""
        ).strip()
        if not approval_id:
            raise PublishApprovalError(
                "Backend failed to issue a server-side approval_id."
            )

        confirmed = await backend_client.confirm_approval(
            approval_id,
            approver_id=actor,
            approver_role=normalized_role,
            approval_source=approval_source,
            confirmation_message_id=resolved_msg_id,
            decision="approved",
        )
        confirmed_status = str((confirmed or {}).get("status", "approved")).lower()
        if confirmed_status != "approved":
            raise PublishApprovalError(
                f"Server-side approval {approval_id} not approved (status={confirmed_status!r})."
            )

        response = await backend_client.publish_workspace(
            workspace_id,
            approval_id=approval_id,
            actor=actor,
            idempotency_key=resolved_key,
            expected_commit_sha=commit_sha,
        )
        result = dict(response) if isinstance(response, dict) else {"result": response}
        result["approval_id"] = approval_id
        result["auto_merge"] = False
        result["requires_human_review"] = True

        self._record_audit(
            action="execute_publish",
            task_id=task_id,
            workspace_id=workspace_id,
            repo_id=repo_id or str(result.get("repo_id", "")),
            branch=branch or str(result.get("branch", "")),
            commit_sha=commit_sha,
            actor=actor,
            role=normalized_role,
            approval_id=approval_id,
            approval_source=approval_source,
            confirmation_id=confirmation_id,
            status=str(result.get("status", "published")),
            details={
                "idempotency_key": resolved_key,
                "confirmation_message_id": resolved_msg_id,
            },
        )

        if hasattr(backend_client, "record_event"):
            try:
                await backend_client.record_event(
                    task_id,
                    "github_delivery.published",
                    message=(
                        f"Published workspace {workspace_id} by {actor} "
                        f"(approval_id={approval_id}, auto_merge=False, human review required)"
                    ),
                    data={
                        "workspace_id": workspace_id,
                        "repo_id": repo_id or result.get("repo_id", ""),
                        "branch": branch or result.get("branch", ""),
                        "commit_sha": commit_sha,
                        "approval_id": approval_id,
                        "approval_source": approval_source,
                        "confirmation_id": confirmation_id,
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
