"""Domain services for task lifecycle, events, and state transitions."""

from app.services.event_service import append_event, list_events
from app.services.state_machine import (
    ALLOWED_TRANSITIONS,
    ConflictError,
    InvalidStateTransitionError,
    PlanValidationError,
    TaskNotFoundError,
    can_transition,
    get_allowed_transitions,
    normalize_status,
    validate_transition,
)
from app.services.task_service import (
    create_task,
    fail_task,
    get_task,
    list_tasks,
    store_plan_and_review,
    transition_task,
)

__all__ = [
    "ALLOWED_TRANSITIONS",
    "ConflictError",
    "InvalidStateTransitionError",
    "PlanValidationError",
    "TaskNotFoundError",
    "append_event",
    "can_transition",
    "create_task",
    "fail_task",
    "get_allowed_transitions",
    "get_task",
    "list_events",
    "list_tasks",
    "normalize_status",
    "store_plan_and_review",
    "transition_task",
    "validate_transition",
]
