"""Pydantic v2 schemas for task event endpoints."""

from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class TaskEventCreate(BaseModel):
    """Payload to append an event to a task's timeline."""

    event_type: str = Field(min_length=1, max_length=64)
    message: str = Field(min_length=1, max_length=4000)
    data: dict[str, Any] | None = None


class TaskEventResponse(BaseModel):
    """Serialized task event representation."""

    model_config = ConfigDict(from_attributes=True)

    id: str
    task_id: str
    event_type: str
    message: str
    data: dict[str, Any] | None = None
    created_at: datetime


class TaskEventListResponse(BaseModel):
    """List of serialized task events."""

    items: list[TaskEventResponse]
    total: int


TaskEventCreateRequest = TaskEventCreate
