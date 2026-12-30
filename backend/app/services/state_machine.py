"""Task lifecycle state machine and domain exceptions."""

from __future__ import annotations

from typing import Any

from app.models.task import TaskStatus


class TaskNotFoundError(Exception):
    """Raised when a requested task does not exist."""

    def __init__(self, task_id: str, message: str | None = None) -> None:
        self.task_id = task_id
        self.message = message or f"Task '{task_id}' not found"
        super().__init__(self.message)


class InvalidStateTransitionError(Exception):
    """Raised when a task state transition is not permitted."""

    def __init__(
        self,
        current_status: TaskStatus | str,
        target_status: TaskStatus | str,
        message: str | None = None,
    ) -> None:
        self.current_status = (
            current_status.value
            if isinstance(current_status, TaskStatus)
            else str(current_status)
        )
        self.target_status = (
            target_status.value
            if isinstance(target_status, TaskStatus)
            else str(target_status)
        )
        self.message = (
            message
            or f"Invalid state transition from '{self.current_status}' to '{self.target_status}'"
        )
        super().__init__(self.message)


class PlanValidationError(Exception):
    """Raised when a plan or review payload fails domain validation."""

    def __init__(self, message: str, details: Any = None) -> None:
        self.message = message
        self.details = details
        super().__init__(self.message)


class ConflictError(Exception):
    """Raised on conflicting state or resource operations."""

    def __init__(self, message: str, details: Any = None) -> None:
        self.message = message
        self.details = details
        super().__init__(self.message)


ALLOWED_TRANSITIONS: dict[TaskStatus, frozenset[TaskStatus]] = {
    TaskStatus.RECEIVED: frozenset({TaskStatus.PLANNING, TaskStatus.FAILED}),
    TaskStatus.PLANNING: frozenset({TaskStatus.REVIEWING, TaskStatus.FAILED}),
    TaskStatus.REVIEWING: frozenset({TaskStatus.PLANNED, TaskStatus.FAILED}),
    TaskStatus.PLANNED: frozenset(),
    TaskStatus.FAILED: frozenset(),
}


def normalize_status(status: TaskStatus | str) -> TaskStatus:
    """Convert a TaskStatus or string into a TaskStatus enum member."""
    if isinstance(status, TaskStatus):
        return status
    try:
        return TaskStatus(status)
    except ValueError as exc:
        raise InvalidStateTransitionError(
            current_status=str(status),
            target_status=str(status),
            message=f"Unknown task status '{status}'",
        ) from exc


def get_allowed_transitions(current_status: TaskStatus | str) -> frozenset[TaskStatus]:
    """Return the set of valid next states for a given status."""
    current = normalize_status(current_status)
    return ALLOWED_TRANSITIONS[current]


def can_transition(
    current_status: TaskStatus | str,
    target_status: TaskStatus | str,
    *,
    allow_idempotent: bool = False,
) -> bool:
    """Return True if transitioning from current_status to target_status is permitted."""
    current = normalize_status(current_status)
    target = normalize_status(target_status)
    if current == target:
        return allow_idempotent
    return target in ALLOWED_TRANSITIONS[current]


def validate_transition(
    current_status: TaskStatus | str,
    target_status: TaskStatus | str,
    *,
    allow_idempotent: bool = True,
) -> bool:
    """Validate a task state transition.

    Returns True when a state change should occur, False when current == target
    and allow_idempotent is True (no-op), or raises InvalidStateTransitionError.
    """
    current = normalize_status(current_status)
    target = normalize_status(target_status)

    if current == target:
        if allow_idempotent:
            return False
        raise InvalidStateTransitionError(
            current,
            target,
            f"Task is already in '{current.value}' state",
        )

    if target not in ALLOWED_TRANSITIONS[current]:
        raise InvalidStateTransitionError(current, target)

    return True


__all__ = [
    "ALLOWED_TRANSITIONS",
    "ConflictError",
    "InvalidStateTransitionError",
    "PlanValidationError",
    "TaskNotFoundError",
    "can_transition",
    "get_allowed_transitions",
    "normalize_status",
    "validate_transition",
]
