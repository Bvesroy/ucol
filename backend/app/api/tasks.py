"""Authenticated task management API endpoints."""

from fastapi import APIRouter, Depends, Query, Response
from fastapi import status as http_status
from sqlalchemy.orm import Session

from app.dependencies import get_db, require_internal_auth
from app.models.task import TaskStatus
from app.schemas.event import TaskEventCreateRequest, TaskEventResponse
from app.schemas.task import (
    TaskCreateRequest,
    TaskFailRequest,
    TaskPlanStoreRequest,
    TaskResponse,
    TaskTransitionRequest,
)
from app.services import event_service, task_service
from app.services.state_machine import InvalidStateTransitionError

router = APIRouter(
    prefix="/api/v1/tasks",
    tags=["tasks"],
    dependencies=[require_internal_auth],
)


@router.post("", response_model=TaskResponse, status_code=http_status.HTTP_201_CREATED)
def create_task(
    payload: TaskCreateRequest,
    response: Response,
    db: Session = Depends(get_db),
) -> TaskResponse:
    """Create a new task or return the existing task for an idempotency key."""
    task, created = task_service.create_task(db, payload)
    response.status_code = (
        http_status.HTTP_201_CREATED if created else http_status.HTTP_200_OK
    )
    return TaskResponse.model_validate(task)


@router.get("/{task_id}", response_model=TaskResponse)
def get_task(task_id: str, db: Session = Depends(get_db)) -> TaskResponse:
    """Fetch a single task by ID."""
    task = task_service.get_task(db, task_id)
    return TaskResponse.model_validate(task)


@router.get("", response_model=list[TaskResponse])
def list_tasks(
    external_user_id: str | None = None,
    status: TaskStatus | None = None,
    limit: int = Query(default=20, ge=1, le=100),
    db: Session = Depends(get_db),
) -> list[TaskResponse]:
    """List tasks with optional user and status filters."""
    tasks = task_service.list_tasks(
        db=db,
        external_user_id=external_user_id,
        status=status,
        limit=limit,
    )
    return [TaskResponse.model_validate(task) for task in tasks]


@router.post("/{task_id}/transition", response_model=TaskResponse)
def transition_task(
    task_id: str,
    payload: TaskTransitionRequest,
    db: Session = Depends(get_db),
) -> TaskResponse:
    """Transition a task to a valid next state."""
    if payload.to_status == TaskStatus.PLANNED:
        current = task_service.get_task(db, task_id)
        raise InvalidStateTransitionError(
            current_status=current.status,
            target_status=TaskStatus.PLANNED,
            message="Direct transition to 'planned' is not allowed; use POST /api/v1/tasks/{task_id}/plan",
        )
    task = task_service.transition_task(
        db,
        task_id,
        payload.to_status,
        message=payload.message or "",
        data=payload.data,
    )
    return TaskResponse.model_validate(task)


@router.post("/{task_id}/plan", response_model=TaskResponse)
def store_plan(
    task_id: str,
    payload: TaskPlanStoreRequest,
    db: Session = Depends(get_db),
) -> TaskResponse:
    """Store plan and review results and mark the task as planned."""
    task = task_service.store_plan_and_review(
        db,
        task_id,
        plan=payload.plan,
        review=payload.review,
    )
    return TaskResponse.model_validate(task)


@router.post(
    "/{task_id}/events",
    response_model=TaskEventResponse,
    status_code=http_status.HTTP_201_CREATED,
)
def record_event(
    task_id: str,
    payload: TaskEventCreateRequest,
    db: Session = Depends(get_db),
) -> TaskEventResponse:
    """Append an event to a task's timeline."""
    event = event_service.append_event(
        db,
        task_id,
        event_type=payload.event_type,
        message=payload.message,
        data=payload.data,
    )
    return TaskEventResponse.model_validate(event)


@router.get("/{task_id}/events", response_model=list[TaskEventResponse])
def list_events(
    task_id: str,
    db: Session = Depends(get_db),
) -> list[TaskEventResponse]:
    """List chronological events for a task."""
    events = event_service.list_events(db, task_id)
    return [TaskEventResponse.model_validate(event) for event in events]


@router.post("/{task_id}/fail", response_model=TaskResponse)
def fail_task(
    task_id: str,
    payload: TaskFailRequest,
    db: Session = Depends(get_db),
) -> TaskResponse:
    """Transition an active task to failed with error details."""
    task = task_service.fail_task(
        db,
        task_id,
        error_code=payload.error_code,
        message=payload.message,
    )
    return TaskResponse.model_validate(task)
