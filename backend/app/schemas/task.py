"""Pydantic v2 schemas for task endpoints."""

from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.models.task import TaskStatus


class TaskCreate(BaseModel):
    """Payload to create a new planning task."""

    source: str = Field(min_length=1, max_length=64)
    external_user_id: str = Field(min_length=1, max_length=128)
    input_text: str = Field(min_length=1, max_length=10000)
    idempotency_key: str | None = Field(default=None, max_length=255)


class TaskResponse(BaseModel):
    """Serialized task representation."""

    model_config = ConfigDict(from_attributes=True)

    id: str
    source: str
    external_user_id: str
    input_text: str
    status: TaskStatus
    plan: dict[str, Any] | None = None
    review: dict[str, Any] | None = None
    error: dict[str, Any] | None = None
    idempotency_key: str | None = None
    created_at: datetime
    updated_at: datetime


class TaskListResponse(BaseModel):
    """Paginated/bounded list of serialized tasks."""

    items: list[TaskResponse]
    total: int


class TaskTransitionRequest(BaseModel):
    """Payload to transition a task to a new lifecycle status."""

    to_status: TaskStatus
    message: str | None = Field(default=None, max_length=4000)
    data: dict[str, Any] | None = None


class TaskPlanRequest(BaseModel):
    """Payload to atomically store plan and review results and mark planned."""

    plan: dict[str, Any]
    review: dict[str, Any]

    @field_validator("plan", "review")
    @classmethod
    def validate_non_empty_dict(cls, value: dict[str, Any]) -> dict[str, Any]:
        """Ensure plan and review payloads are non-empty dictionaries."""
        if not value:
            raise ValueError("must be a non-empty dictionary")
        return value


class TaskFailRequest(BaseModel):
    """Payload to mark a task as failed with structured error details."""

    error_code: str = Field(min_length=1, max_length=64)
    message: str = Field(min_length=1, max_length=4000)


TaskCreateRequest = TaskCreate
TaskPlanStoreRequest = TaskPlanRequest
