"""Async orchestration pipeline coordinating task lifecycle, planner, and lookup."""

from __future__ import annotations

import logging
from typing import Any

from agent_runtime.agents.lookup import LookupAgent, LookupError
from agent_runtime.agents.planner import PlannerAgent, PlannerError
from agent_runtime.agents.schemas import (
    ExecutionPlan,
    LookupReview,
    ModelSelectionMetadata,
    PipelineResult,
)
from agent_runtime.api_client.backend_client import BackendClient, BackendClientError
from agent_runtime.config import AgentRuntimeSettings, redact_secrets
from agent_runtime.orchestration.queue import DurableTaskQueue

logger = logging.getLogger(__name__)


class TaskOrchestrationPipeline:
    """Coordinates backend task lifecycle with PlannerAgent and LookupAgent."""

    def __init__(
        self,
        settings: AgentRuntimeSettings,
        backend_client: BackendClient,
        planner: PlannerAgent,
        lookup: LookupAgent,
        queue: DurableTaskQueue | None = None,
    ) -> None:
        self._settings = settings
        self._backend_client = backend_client
        self._planner = planner
        self._lookup = lookup
        self._queue = queue

    async def run(
        self,
        *,
        external_user_id: str,
        user_request: str,
        idempotency_key: str,
        metadata: dict[str, Any] | None = None,
    ) -> PipelineResult:
        """Execute the full planning and review pipeline for a user request."""
        source = "telegram"
        if metadata and isinstance(metadata.get("source"), str) and metadata["source"].strip():
            source = metadata["source"].strip()

        try:
            created_task = await self._backend_client.create_task(
                external_user_id=external_user_id,
                input_text=user_request,
                idempotency_key=idempotency_key,
                source=source,
            )
            raw_task_id = created_task.get("id") or created_task.get("task_id")
            if not raw_task_id:
                raise ValueError("Backend create_task response missing task id")
            task_id = str(raw_task_id)
        except Exception as exc:
            error_message = redact_secrets(f"Failed to create task: {exc}", self._settings)
            logger.error("Task creation failed: %s", error_message)
            return PipelineResult(
                task_id="",
                status="failed",
                error=error_message,
            )

        plan: ExecutionPlan | None = None
        review: LookupReview | None = None
        revision_count = 0
        model_usage: list[ModelSelectionMetadata] = []

        try:
            await self._backend_client.transition_task(task_id, "planning")

            plan, planner_meta = await self._planner.create_plan(user_request)
            model_usage.append(planner_meta)
            await self._safe_record_event(
                task_id,
                "plan_created",
                message=f"Initial plan generated ({len(plan.tasks)} tasks)",
                data={
                    "task_count": len(plan.tasks),
                    "provider": planner_meta.provider,
                    "model": planner_meta.model,
                },
            )

            await self._backend_client.transition_task(task_id, "reviewing")

            review, lookup_meta = await self._lookup.review_plan(user_request, plan)
            model_usage.append(lookup_meta)

            max_revisions = max(0, self._settings.max_revision_cycles)
            while review.verdict == "revision_required" and revision_count < max_revisions:
                revision_count += 1
                await self._safe_record_event(
                    task_id,
                    "plan_revision",
                    message=(
                        f"Revision cycle {revision_count}/{max_revisions} "
                        "triggered by lookup review"
                    ),
                    data={
                        "revision_count": revision_count,
                        "missing_requirements": review.missing_requirements,
                        "risks": review.risks,
                        "suggestions": review.suggestions,
                    },
                )

                plan, planner_meta = await self._planner.create_plan(
                    user_request,
                    revision_feedback=review,
                    previous_plan=plan,
                )
                model_usage.append(planner_meta)

                review, lookup_meta = await self._lookup.review_plan(user_request, plan)
                model_usage.append(lookup_meta)

            if review.verdict == "approved":
                saved_task = await self._backend_client.save_plan(
                    task_id,
                    {
                        "plan": plan.model_dump(),
                        "review": review.model_dump(),
                    },
                )
                saved_status = (
                    str(saved_task.get("status", "")).strip().lower()
                    if isinstance(saved_task, dict)
                    else ""
                )
                if saved_status != "planned":
                    await self._backend_client.transition_task(task_id, "planned")

                if self._queue is not None:
                    self._queue.enqueue(
                        task_id=task_id,
                        subtask_id="",
                        priority=100,
                        idempotency_key=f"exec-queue:{task_id}",
                        payload={
                            "task_id": task_id,
                            "owner_user_id": external_user_id,
                            "plan": plan.model_dump(),
                            "metadata": metadata or {},
                        },
                        max_attempts=max(1, self._settings.max_execution_retries + 1),
                    )
                    self._queue.enqueue_outbox_event(
                        destination="all",
                        event_type="task_planned",
                        task_id=task_id,
                        idempotency_key=f"outbox:task_planned:{task_id}",
                        payload={
                            "task_id": task_id,
                            "status": "planned",
                            "objective": plan.objective,
                            "external_user_id": external_user_id,
                        },
                        max_attempts=max(1, self._settings.outbox_max_retries),
                    )
                    await self._safe_record_event(
                        task_id,
                        "task_enqueued",
                        message="Approved plan enqueued for durable execution",
                        data={"queue_idempotency_key": f"exec-queue:{task_id}"},
                    )

                return PipelineResult(
                    task_id=task_id,
                    status="planned",
                    plan=plan,
                    review=review,
                    revision_count=revision_count,
                    model_usage=model_usage,
                )

            if review.verdict == "blocked":
                return await self._fail_and_return(
                    task_id,
                    error_code="PLAN_BLOCKED",
                    error_message=self._format_review_failure(
                        "Plan blocked by lookup review",
                        review,
                    ),
                    plan=plan,
                    review=review,
                    revision_count=revision_count,
                    model_usage=model_usage,
                )

            return await self._fail_and_return(
                task_id,
                error_code="MAX_REVISIONS_EXCEEDED",
                error_message=self._format_review_failure(
                    f"Plan still requires revision after {revision_count} cycle(s)",
                    review,
                ),
                plan=plan,
                review=review,
                revision_count=revision_count,
                model_usage=model_usage,
            )

        except PlannerError as exc:
            return await self._fail_and_return(
                task_id,
                error_code="PLANNER_ERROR",
                error_message=str(exc),
                plan=plan,
                review=review,
                revision_count=revision_count,
                model_usage=model_usage,
            )
        except LookupError as exc:
            return await self._fail_and_return(
                task_id,
                error_code="LOOKUP_ERROR",
                error_message=str(exc),
                plan=plan,
                review=review,
                revision_count=revision_count,
                model_usage=model_usage,
            )
        except BackendClientError as exc:
            return await self._fail_and_return(
                task_id,
                error_code="BACKEND_ERROR",
                error_message=str(exc),
                plan=plan,
                review=review,
                revision_count=revision_count,
                model_usage=model_usage,
            )
        except Exception as exc:
            logger.exception("Unexpected error in orchestration pipeline for task_id=%s", task_id)
            return await self._fail_and_return(
                task_id,
                error_code="PIPELINE_ERROR",
                error_message=str(exc),
                plan=plan,
                review=review,
                revision_count=revision_count,
                model_usage=model_usage,
            )

    async def _safe_record_event(
        self,
        task_id: str,
        event_type: str,
        *,
        message: str,
        data: dict[str, Any] | None = None,
    ) -> None:
        """Record an audit event without aborting the pipeline on event-log errors."""
        try:
            await self._backend_client.record_event(
                task_id,
                event_type,
                message=message,
                data=data,
            )
        except Exception as exc:
            logger.warning(
                "Failed to record event %s for task_id=%s: %s",
                event_type,
                task_id,
                redact_secrets(str(exc), self._settings),
            )

    async def _fail_and_return(
        self,
        task_id: str,
        *,
        error_code: str,
        error_message: str,
        plan: ExecutionPlan | None = None,
        review: LookupReview | None = None,
        revision_count: int = 0,
        model_usage: list[ModelSelectionMetadata] | None = None,
    ) -> PipelineResult:
        """Mark the backend task as failed (swallowing secondary errors) and return FAILED result."""
        safe_error = redact_secrets(error_message, self._settings)
        try:
            await self._backend_client.fail_task(
                task_id,
                error_code=error_code,
                error_message=safe_error,
            )
        except Exception as fail_exc:
            logger.warning(
                "Secondary fail_task call failed for task_id=%s: %s",
                task_id,
                redact_secrets(str(fail_exc), self._settings),
            )

        return PipelineResult(
            task_id=task_id,
            status="failed",
            plan=plan,
            review=review,
            revision_count=revision_count,
            model_usage=list(model_usage or []),
            error=safe_error,
        )

    @staticmethod
    def _format_review_failure(prefix: str, review: LookupReview) -> str:
        """Build a concise human-readable failure message from LookupReview details."""
        details = review.missing_requirements or review.risks or review.suggestions
        if not details:
            return prefix
        return f"{prefix}: {'; '.join(details[:3])}"
