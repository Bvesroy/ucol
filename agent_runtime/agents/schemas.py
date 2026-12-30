"""Pydantic v2 schemas for Planner, Lookup/Review, Model Router, and Pipeline."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field


class PlanTask(BaseModel):
    """A single actionable step inside an ExecutionPlan."""

    id: str
    title: str
    description: str
    dependencies: list[str] = Field(default_factory=list)
    required_tools: list[str] = Field(default_factory=list)
    acceptance_criteria: list[str] = Field(default_factory=list)


class ExecutionPlan(BaseModel):
    """Structured execution plan produced by PlannerAgent."""

    objective: str
    summary: str
    assumptions: list[str] = Field(default_factory=list)
    tasks: list[PlanTask] = Field(min_length=1)
    dependencies: list[str] = Field(default_factory=list)
    required_tools: list[str] = Field(default_factory=list)
    risks: list[str] = Field(default_factory=list)
    acceptance_criteria: list[str] = Field(default_factory=list)


class LookupReview(BaseModel):
    """Structured feasibility and risk review produced by LookupAgent."""

    verdict: Literal["approved", "revision_required", "blocked"]
    missing_requirements: list[str] = Field(default_factory=list)
    risks: list[str] = Field(default_factory=list)
    unverified_assumptions: list[str] = Field(default_factory=list)
    suggestions: list[str] = Field(default_factory=list)


class ModelSelectionMetadata(BaseModel):
    """Metadata describing which provider and model served a pipeline stage."""

    stage: Literal["planner", "lookup"]
    provider: str
    model: str
    shared_model: bool = False
    fallback_used: bool = False


class PipelineResult(BaseModel):
    """Final result returned by TaskOrchestrationPipeline."""

    task_id: str
    status: str
    plan: ExecutionPlan | None = None
    review: LookupReview | None = None
    revision_count: int = 0
    model_usage: list[ModelSelectionMetadata] = Field(default_factory=list)
    error: str | None = None
