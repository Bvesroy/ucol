"""RBAC policies, sliding-window rate limiting, and least-privilege permission enforcement."""

from __future__ import annotations

import threading
import time
from collections import defaultdict, deque
from typing import Literal

from pydantic import BaseModel, Field

from agent_runtime.execution.schemas import ApprovalFlags, OperationClass, ToolPermission

Role = Literal["admin", "operator", "viewer"]

OPERATION_RISK_LEVELS: dict[OperationClass, int] = {
    "read_only": 0,
    "reversible": 1,
    "privileged": 2,
    "external_side_effect": 3,
    "destructive": 4,
}

SENSITIVE_OPERATION_CLASSES: frozenset[OperationClass] = frozenset(
    {"privileged", "destructive", "external_side_effect"}
)

_VIEWER_ACTIONS: frozenset[str] = frozenset(
    {
        "read",
        "view",
        "status",
        "list",
        "logs",
        "artifacts",
        "inspect",
        "discover",
        "health_check",
    }
)

_OPERATOR_ACTIONS: frozenset[str] = _VIEWER_ACTIONS | frozenset(
    {
        "execute",
        "run",
        "create_task",
        "cancel",
        "retry",
        "resume",
        "approve",
    }
)

_ADMIN_ACTIONS: frozenset[str] = _OPERATOR_ACTIONS | frozenset(
    {
        "register",
        "install",
        "uninstall",
        "remove",
        "configure",
        "enable",
        "disable",
        "update_version",
        "manage_permissions",
        "manage_roles",
        "manage_allowlist",
        "manage_denylist",
        "admin",
    }
)

ROLE_DEFAULT_ACTIONS: dict[Role, frozenset[str]] = {
    "viewer": _VIEWER_ACTIONS,
    "operator": _OPERATOR_ACTIONS,
    "admin": _ADMIN_ACTIONS,
}

ROLE_MAX_OPERATION_CLASS: dict[Role, OperationClass] = {
    "viewer": "read_only",
    "operator": "destructive",
    "admin": "destructive",
}


class PermissionDeniedError(PermissionError):
    """Raised when a user or role is not authorized to perform an action."""


class PermissionEscalationError(PermissionError):
    """Raised when requested permissions exceed authorized task or approval bounds."""


class UserRolePolicy(BaseModel):
    """Authorization policy bound to a user and role."""

    user_id: str
    role: Role = "viewer"
    allowed_actions: set[str] = Field(default_factory=set)
    denied_actions: set[str] = Field(default_factory=set)
    allowed_operation_classes: set[OperationClass] = Field(
        default_factory=lambda: {"read_only"}
    )
    rate_limit_per_minute: int | None = Field(default=None, ge=1)

    @classmethod
    def for_role(
        cls,
        user_id: str | int,
        role: Role,
        *,
        rate_limit_per_minute: int | None = None,
    ) -> UserRolePolicy:
        """Construct a policy populated with default actions for the given role."""
        if role == "viewer":
            allowed_ops: set[OperationClass] = {"read_only"}
        elif role == "operator":
            allowed_ops = {
                "read_only",
                "reversible",
                "privileged",
                "external_side_effect",
                "destructive",
            }
        else:
            allowed_ops = {
                "read_only",
                "reversible",
                "privileged",
                "external_side_effect",
                "destructive",
            }

        return cls(
            user_id=str(user_id),
            role=role,
            allowed_actions=set(ROLE_DEFAULT_ACTIONS[role]),
            allowed_operation_classes=allowed_ops,
            rate_limit_per_minute=rate_limit_per_minute,
        )


class RateLimiter:
    """Thread-safe sliding-window per-user rate limiter."""

    def __init__(
        self,
        rate_limit_per_minute: int = 30,
        *,
        window_seconds: float = 60.0,
    ) -> None:
        if rate_limit_per_minute < 1:
            raise ValueError("rate_limit_per_minute must be >= 1")
        if window_seconds <= 0:
            raise ValueError("window_seconds must be > 0")
        self.rate_limit_per_minute = rate_limit_per_minute
        self.window_seconds = window_seconds
        self._events: dict[str, deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    def _prune(self, bucket: deque[float], cutoff: float) -> None:
        while bucket and bucket[0] <= cutoff:
            bucket.popleft()

    def allow(
        self,
        user_id: str | int,
        *,
        limit_override: int | None = None,
        now: float | None = None,
    ) -> bool:
        """Record a request if under the sliding-window limit; return True if allowed."""
        key = str(user_id)
        limit = limit_override if limit_override is not None else self.rate_limit_per_minute
        if limit < 1:
            return False
        current = time.monotonic() if now is None else now
        cutoff = current - self.window_seconds

        with self._lock:
            bucket = self._events[key]
            self._prune(bucket, cutoff)
            if len(bucket) >= limit:
                return False
            bucket.append(current)
            return True

    def remaining(
        self,
        user_id: str | int,
        *,
        limit_override: int | None = None,
        now: float | None = None,
    ) -> int:
        """Return the number of remaining requests in the current window."""
        key = str(user_id)
        limit = limit_override if limit_override is not None else self.rate_limit_per_minute
        current = time.monotonic() if now is None else now
        cutoff = current - self.window_seconds

        with self._lock:
            bucket = self._events[key]
            self._prune(bucket, cutoff)
            return max(0, limit - len(bucket))

    def reset(self, user_id: str | int | None = None) -> None:
        """Clear recorded timestamps for one user or all users."""
        with self._lock:
            if user_id is None:
                self._events.clear()
            else:
                self._events.pop(str(user_id), None)


class PermissionManager:
    """Centralizes RBAC verification, session ownership, and least-privilege checks."""

    OPERATION_CLASSES: tuple[OperationClass, ...] = (
        "read_only",
        "reversible",
        "privileged",
        "destructive",
        "external_side_effect",
    )

    def __init__(self, policies: dict[str, UserRolePolicy] | None = None) -> None:
        self._policies: dict[str, UserRolePolicy] = dict(policies or {})

    def register_policy(self, policy: UserRolePolicy) -> None:
        """Register or update a UserRolePolicy."""
        self._policies[str(policy.user_id)] = policy

    def get_policy(self, user_id: str | int) -> UserRolePolicy | None:
        """Return the registered policy for user_id, if any."""
        return self._policies.get(str(user_id))

    @staticmethod
    def classify_operation_risk(operation_class: OperationClass) -> int:
        """Return numeric risk tier for an OperationClass."""
        return OPERATION_RISK_LEVELS[operation_class]

    @staticmethod
    def is_sensitive_operation(operation_class: OperationClass) -> bool:
        """Return True for privileged, destructive, or external_side_effect operations."""
        return operation_class in SENSITIVE_OPERATION_CLASSES

    def verify_role_action(
        self,
        user_id: str | int,
        role: Role,
        action: str,
    ) -> tuple[bool, str]:
        """Verify whether user_id with role is permitted to perform action."""
        uid = str(user_id).strip()
        normalized_action = action.strip().lower()
        if not uid:
            return False, "Missing user_id for role verification."
        if not normalized_action:
            return False, "Missing action for role verification."

        policy = self._policies.get(uid)
        if policy is not None:
            if policy.role != role:
                return (
                    False,
                    f"Role mismatch for user {uid}: expected {policy.role!r}, got {role!r}.",
                )
            if normalized_action in policy.denied_actions:
                return (
                    False,
                    f"Action {normalized_action!r} is explicitly denied for user {uid}.",
                )
            allowed_actions = policy.allowed_actions or ROLE_DEFAULT_ACTIONS[role]
        else:
            allowed_actions = ROLE_DEFAULT_ACTIONS.get(role, frozenset())

        if normalized_action in allowed_actions:
            return True, f"Role {role!r} is authorized for action {normalized_action!r}."
        return (
            False,
            f"Role {role!r} is not authorized for action {normalized_action!r}.",
        )

    def verify_session_ownership(
        self,
        user_id: str | int,
        run_owner_id: str | int,
        *,
        role: Role | None = None,
    ) -> tuple[bool, str]:
        """Verify that user_id owns the session/run (or is an explicit admin)."""
        uid = str(user_id).strip()
        owner = str(run_owner_id).strip()
        if not uid or not owner:
            return False, "Both user_id and run_owner_id must be non-empty."
        if uid == owner:
            return True, "User is the owner of the execution session."
        if role == "admin":
            return True, "Admin role override permitted for session access."
        return (
            False,
            f"Session ownership check failed: user {uid!r} does not own session owned by {owner!r}.",
        )

    def validate_worker_permissions(
        self,
        requested: list[ToolPermission],
        task_required: list[ToolPermission],
        approval_flags: ApprovalFlags,
    ) -> list[ToolPermission]:
        """Enforce least-privilege worker permissions.

        Guarantees a planning agent or worker cannot silently grant additional tools,
        elevate operation_class, widen allowed_scopes, or bypass approval flags beyond
        what is explicitly authorized in task_required and approval_flags.
        """
        authorized_by_tool: dict[str, ToolPermission] = {}
        for perm in task_required:
            existing = authorized_by_tool.get(perm.tool_name)
            if existing is None:
                authorized_by_tool[perm.tool_name] = perm
            else:
                # Merge duplicate entries conservatively: lowest risk & intersected scopes.
                lower_risk_op = (
                    perm.operation_class
                    if OPERATION_RISK_LEVELS[perm.operation_class]
                    <= OPERATION_RISK_LEVELS[existing.operation_class]
                    else existing.operation_class
                )
                merged_scopes = _intersect_scopes(existing.allowed_scopes, perm.allowed_scopes)
                authorized_by_tool[perm.tool_name] = ToolPermission(
                    tool_name=perm.tool_name,
                    operation_class=lower_risk_op,
                    requires_approval=existing.requires_approval or perm.requires_approval,
                    allowed_scopes=merged_scopes,
                )

        validated: list[ToolPermission] = []
        for req in requested:
            auth = authorized_by_tool.get(req.tool_name)
            if auth is None:
                raise PermissionEscalationError(
                    f"Unauthorized tool permission requested: {req.tool_name!r} is not in task_required."
                )

            req_risk = OPERATION_RISK_LEVELS[req.operation_class]
            auth_risk = OPERATION_RISK_LEVELS[auth.operation_class]
            if req_risk > auth_risk:
                raise PermissionEscalationError(
                    f"Permission escalation denied for {req.tool_name!r}: requested "
                    f"{req.operation_class!r} exceeds authorized {auth.operation_class!r}."
                )

            if auth.allowed_scopes:
                if not req.allowed_scopes:
                    raise PermissionEscalationError(
                        f"Scope escalation denied for {req.tool_name!r}: empty scopes cannot "
                        f"broaden restricted scopes {auth.allowed_scopes!r}."
                    )
                extra_scopes = [s for s in req.allowed_scopes if s not in auth.allowed_scopes]
                if extra_scopes:
                    raise PermissionEscalationError(
                        f"Scope escalation denied for {req.tool_name!r}: {extra_scopes!r} "
                        f"outside authorized scopes {auth.allowed_scopes!r}."
                    )
                scoped_list = list(req.allowed_scopes)
            else:
                scoped_list = list(req.allowed_scopes)

            if req.operation_class == "destructive" and not approval_flags.allow_destructive_commands:
                raise PermissionEscalationError(
                    f"Destructive permission for {req.tool_name!r} denied: "
                    "approval_flags.allow_destructive_commands is False."
                )

            if (
                req.operation_class == "external_side_effect"
                and not approval_flags.allow_network
                and not approval_flags.approved_by
            ):
                raise PermissionEscalationError(
                    f"External side-effect permission for {req.tool_name!r} denied: "
                    "network/external action is not authorized in approval_flags."
                )

            if auth.requires_approval and not req.requires_approval and not approval_flags.approved_by:
                raise PermissionEscalationError(
                    f"Approval bypass denied for {req.tool_name!r}: cannot drop requires_approval=True."
                )

            validated.append(
                ToolPermission(
                    tool_name=req.tool_name,
                    operation_class=req.operation_class,
                    requires_approval=req.requires_approval or auth.requires_approval,
                    allowed_scopes=scoped_list,
                )
            )

        return validated

    def requires_explicit_approval(
        self,
        operation_class: OperationClass,
        permissions: list[ToolPermission],
        approval_flags: ApprovalFlags,
    ) -> tuple[bool, str]:
        """Determine whether explicit human approval is required before execution."""
        already_approved = bool(approval_flags.approved_by and approval_flags.approved_by.strip())

        highest_op: OperationClass = operation_class
        approval_flagged_tools: list[str] = []
        for perm in permissions:
            if OPERATION_RISK_LEVELS[perm.operation_class] > OPERATION_RISK_LEVELS[highest_op]:
                highest_op = perm.operation_class
            if perm.requires_approval:
                approval_flagged_tools.append(perm.tool_name)

        if highest_op == "destructive":
            if already_approved and approval_flags.allow_destructive_commands:
                return False, f"Destructive operation approved by {approval_flags.approved_by}."
            return True, "Destructive operation requires explicit user approval and allow_destructive_commands=True."

        if highest_op == "external_side_effect":
            if already_approved:
                return False, f"External side-effect operation approved by {approval_flags.approved_by}."
            return True, "External side-effect operation requires explicit user approval."

        if highest_op == "privileged":
            if already_approved:
                return False, f"Privileged operation approved by {approval_flags.approved_by}."
            return True, "Privileged operation requires explicit user approval."

        if approval_flagged_tools:
            if already_approved:
                return False, f"Tool approval satisfied by {approval_flags.approved_by}."
            return (
                True,
                f"Tools require explicit approval: {', '.join(approval_flagged_tools)}.",
            )

        if approval_flags.require_user_approval:
            if already_approved:
                return False, f"User approval satisfied by {approval_flags.approved_by}."
            return True, "Task approval_flags.require_user_approval is True."

        return False, f"Operation class {highest_op!r} does not require explicit approval."


def _intersect_scopes(a: list[str], b: list[str]) -> list[str]:
    if not a:
        return list(b)
    if not b:
        return list(a)
    b_set = set(b)
    return [scope for scope in a if scope in b_set]
