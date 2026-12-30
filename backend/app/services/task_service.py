"""Task lifecycle service and future Phase 2+ integration protocol stubs."""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any, Protocol, runtime_checkable

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.task import Task, TaskStatus
from app.schemas.task import TaskCreateRequest
from app.services.event_service import append_event
from app.services.state_machine import (
    InvalidStateTransitionError,
    PlanValidationError,
    TaskNotFoundError,
    normalize_status,
    validate_transition,
)


def create_task(db: Session, payload: TaskCreateRequest) -> tuple[Task, bool]:
    """Create a new task or return an existing one for a matching idempotency_key.

    Returns (task, created) where created is True for a newly inserted task
    and False when deduplicated by idempotency_key.
    """
    if payload.idempotency_key is not None:
        existing = db.execute(
            select(Task).where(Task.idempotency_key == payload.idempotency_key)
        ).scalar_one_or_none()
        if existing is not None:
            return existing, False

    task = Task(
        source=payload.source,
        external_user_id=payload.external_user_id,
        input_text=payload.input_text,
        status=TaskStatus.RECEIVED.value,
        idempotency_key=payload.idempotency_key,
    )

    try:
        db.add(task)
        db.flush()
        append_event(
            db,
            task.id,
            event_type="task_created",
            message="Task created",
            data={
                "source": task.source,
                "external_user_id": task.external_user_id,
            },
            commit=False,
        )
        db.commit()
        db.refresh(task)
        return task, True
    except IntegrityError:
        db.rollback()
        if payload.idempotency_key is not None:
            existing = db.execute(
                select(Task).where(Task.idempotency_key == payload.idempotency_key)
            ).scalar_one_or_none()
            if existing is not None:
                return existing, False
        raise


def get_task(db: Session, task_id: str) -> Task:
    """Retrieve a task by ID or raise TaskNotFoundError."""
    task = db.get(Task, task_id)
    if task is None:
        raise TaskNotFoundError(task_id)
    return task


def list_tasks(
    db: Session,
    external_user_id: str | None = None,
    status: TaskStatus | str | None = None,
    limit: int = 20,
) -> list[Task]:
    """List tasks ordered newest-first with optional user and status filters."""
    stmt = select(Task)
    if external_user_id is not None:
        stmt = stmt.where(Task.external_user_id == external_user_id)
    if status is not None:
        normalized = normalize_status(status)
        stmt = stmt.where(Task.status == normalized.value)

    stmt = stmt.order_by(Task.created_at.desc(), Task.id.desc()).limit(limit)
    return list(db.execute(stmt).scalars().all())


def transition_task(
    db: Session,
    task_id: str,
    to_status: TaskStatus | str,
    message: str | None = "",
    data: dict[str, Any] | None = None,
) -> Task:
    """Transition a task to a new lifecycle state and record a status_transition event."""
    task = get_task(db, task_id)
    target = normalize_status(to_status)

    changed = validate_transition(task.status, target, allow_idempotent=True)
    if not changed:
        return task

    previous_status = task.status
    task.status = target.value

    event_message = (
        message
        if message
        else f"Transitioned from {previous_status} to {target.value}"
    )
    event_data: dict[str, Any] = {
        "from_status": previous_status,
        "to_status": target.value,
    }
    if data:
        event_data.update(data)

    append_event(
        db,
        task.id,
        event_type="status_transition",
        message=event_message,
        data=event_data,
        commit=False,
    )
    db.commit()
    db.refresh(task)
    return task


def store_plan_and_review(
    db: Session,
    task_id: str,
    plan: dict[str, Any],
    review: dict[str, Any],
) -> Task:
    """Atomically store plan and review artifacts and transition reviewing -> planned."""
    if not isinstance(plan, dict) or not plan:
        raise PlanValidationError("plan must be a non-empty dictionary")
    if not isinstance(review, dict) or not review:
        raise PlanValidationError("review must be a non-empty dictionary")

    task = get_task(db, task_id)
    if task.status != TaskStatus.REVIEWING.value:
        raise InvalidStateTransitionError(
            task.status,
            TaskStatus.PLANNED,
            f"Cannot store plan and review when task is in '{task.status}' state; expected 'reviewing'",
        )

    task.plan = plan
    task.review = review
    task.status = TaskStatus.PLANNED.value

    append_event(
        db,
        task.id,
        event_type="plan_stored",
        message="Plan and review stored; task marked as planned",
        data={
            "from_status": TaskStatus.REVIEWING.value,
            "to_status": TaskStatus.PLANNED.value,
        },
        commit=False,
    )
    db.commit()
    db.refresh(task)
    return task


def fail_task(
    db: Session,
    task_id: str,
    error_code: str,
    message: str,
) -> Task:
    """Transition an active task to failed, persist structured error, and record task_failed."""
    task = get_task(db, task_id)
    error_payload = {"error_code": error_code, "message": message}

    if task.status == TaskStatus.FAILED.value:
        if task.error == error_payload:
            return task
        raise InvalidStateTransitionError(
            task.status,
            TaskStatus.FAILED,
            "Task is already in terminal 'failed' state with a different error",
        )

    validate_transition(task.status, TaskStatus.FAILED, allow_idempotent=False)

    previous_status = task.status
    task.status = TaskStatus.FAILED.value
    task.error = error_payload

    append_event(
        db,
        task.id,
        event_type="task_failed",
        message=message,
        data={
            "from_status": previous_status,
            "to_status": TaskStatus.FAILED.value,
            "error_code": error_code,
        },
        commit=False,
    )
    db.commit()
    db.refresh(task)
    return task


# ---------------------------------------------------------------------------
# Phase 2+ Integration Protocol / Interface Stubs (not implemented in Phase 1)
# ---------------------------------------------------------------------------


@runtime_checkable
class RedisQueueProtocol(Protocol):
    """Protocol for future Redis-backed task queue dispatch."""

    async def enqueue_task(self, task_id: str, payload: dict[str, Any]) -> None: ...


@runtime_checkable
class PlaneIntegrationProtocol(Protocol):
    """Protocol for future Plane project/issue synchronization."""

    async def sync_task_issue(
        self, task_id: str, status: str, metadata: dict[str, Any] | None = None
    ) -> None: ...


@runtime_checkable
class N8nWorkflowProtocol(Protocol):
    """Protocol for future n8n automation webhook triggers."""

    async def trigger_workflow(self, event: str, payload: dict[str, Any]) -> None: ...


class BaseSandboxProvider(ABC):
    """Abstract interface for future isolated execution sandbox providers."""

    @abstractmethod
    async def provision(self, task_id: str, config: dict[str, Any] | None = None) -> str:
        """Provision a sandbox environment and return its identifier."""

    @abstractmethod
    async def teardown(self, sandbox_id: str) -> None:
        """Destroy a previously provisioned sandbox environment."""


@runtime_checkable
class McpRegistryProtocol(Protocol):
    """Protocol for future MCP tool discovery and invocation."""

    async def list_tools(self) -> list[dict[str, Any]]: ...

    async def invoke_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]: ...


class BaseTaskWatchdog(ABC):
    """Abstract interface for future stuck-task / timeout watchdog monitoring."""

    @abstractmethod
    async def scan_stale_tasks(self) -> list[str]:
        """Return IDs of tasks exceeding their execution/planning SLA."""


__all__ = [
    "BaseSandboxProvider",
    "BaseTaskWatchdog",
    "McpRegistryProtocol",
    "N8nWorkflowProtocol",
    "PlaneIntegrationProtocol",
    "RedisQueueProtocol",
    "create_task",
    "fail_task",
    "get_task",
    "list_tasks",
    "store_plan_and_review",
    "transition_task",
]
