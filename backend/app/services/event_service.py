"""Append-only task lifecycle event service."""

from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.task import Task
from app.models.task_event import TaskEvent
from app.services.state_machine import TaskNotFoundError


def append_event(
    db: Session,
    task_id: str,
    event_type: str,
    message: str,
    data: dict[str, Any] | None = None,
    *,
    commit: bool = True,
) -> TaskEvent:
    """Append a new immutable event to a task's timeline."""
    if db.get(Task, task_id) is None:
        raise TaskNotFoundError(task_id)

    event = TaskEvent(
        task_id=task_id,
        event_type=event_type,
        message=message,
        data=data,
    )
    db.add(event)
    if commit:
        db.commit()
        db.refresh(event)
    else:
        db.flush()
    return event


def list_events(db: Session, task_id: str) -> list[TaskEvent]:
    """Return all events for a task in chronological order (created_at ASC)."""
    if db.get(Task, task_id) is None:
        raise TaskNotFoundError(task_id)

    stmt = (
        select(TaskEvent)
        .where(TaskEvent.task_id == task_id)
        .order_by(TaskEvent.created_at.asc(), TaskEvent.id.asc())
    )
    return list(db.execute(stmt).scalars().all())


__all__ = ["append_event", "list_events"]
