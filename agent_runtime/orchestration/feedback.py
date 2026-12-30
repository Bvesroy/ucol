"""Bounded planner feedback loop for replanning after execution or QA failures."""

from __future__ import annotations

import json
import logging
from typing import Any

from agent_runtime.agents.lookup import LookupAgent
from agent_runtime.agents.planner import PlannerAgent
from agent_runtime.agents.schemas import ExecutionPlan, LookupReview, PlanTask
from agent_runtime.config import AgentRuntimeSettings, redact_secrets
from agent_runtime.execution.schemas import SubtaskNode

logger = logging.getLogger(__name__)


class ReplanLimitExceededError(Exception):
    """Raised when max_replan_cycles has been reached or exceeded."""


class PlannerFeedbackLoop:
    """Coordinates bounded replanning with PlannerAgent and LookupAgent after failure."""

    def __init__(
        self,
        planner: PlannerAgent,
        lookup: LookupAgent,
        settings: AgentRuntimeSettings | None = None,
    ) -> None:
        self._planner = planner
        self._lookup = lookup
        self._settings = settings

    async def replan_after_failure(
        self,
        user_request: str,
        original_plan: ExecutionPlan,
        failed_subtask: SubtaskNode,
        completed_subtasks: list[SubtaskNode],
        error_summary: str,
        redacted_logs: dict[str, Any] | str,
        max_replan_cycles: int = 2,
        current_replan_count: int = 0,
    ) -> tuple[ExecutionPlan, LookupReview]:
        """Replan around a failed subtask while preserving completed subtasks."""
        if max_replan_cycles < 0:
            raise ValueError("max_replan_cycles must be >= 0")
        if current_replan_count >= max_replan_cycles:
            raise ReplanLimitExceededError(
                f"Replan cycle limit reached ({current_replan_count}/{max_replan_cycles})."
            )

        safe_error = self._redact(error_summary)
        safe_logs = self._format_logs(redacted_logs)
        completed_ids = [s.subtask_id for s in completed_subtasks]

        revision_feedback = LookupReview(
            verdict="revision_required",
            missing_requirements=[
                (
                    f"Recover from failure in subtask '{failed_subtask.subtask_id}' "
                    f"({failed_subtask.title}): {safe_error}"
                ),
                *[
                    f"Ensure acceptance criterion is met: {c}"
                    for c in failed_subtask.acceptance_criteria
                ],
            ],
            risks=[
                (
                    f"Failed subtask={failed_subtask.subtask_id}, "
                    f"operation_class={failed_subtask.operation_class}, "
                    f"attempts={failed_subtask.attempt_count}"
                ),
                f"Redacted failure logs: {safe_logs}",
            ],
            unverified_assumptions=[
                (
                    f"Original approach for '{failed_subtask.subtask_id}' failed; "
                    f"completed subtasks {completed_ids} must be preserved."
                )
            ],
            suggestions=[
                (
                    f"Preserve completed subtasks {completed_ids} unchanged and "
                    f"revise '{failed_subtask.subtask_id}' and its downstream tasks."
                )
            ],
        )

        planner_request = (
            f"{user_request}\n\n"
            f"REPLAN CONTEXT (cycle {current_replan_count + 1}/{max_replan_cycles}):\n"
            f"- Completed subtasks to PRESERVE: {completed_ids}\n"
            f"- Failed subtask: {failed_subtask.subtask_id} ({failed_subtask.title})\n"
            f"- Error summary: {safe_error}\n"
            f"- Redacted logs:\n{safe_logs}"
        )

        new_plan, _ = await self._planner.create_plan(
            user_request=planner_request,
            revision_feedback=revision_feedback,
            previous_plan=original_plan,
        )

        merged_plan = self._preserve_completed_subtasks(
            original_plan=original_plan,
            new_plan=new_plan,
            completed_subtasks=completed_subtasks,
        )

        review, _ = await self._lookup.review_plan(
            user_request=user_request,
            plan=merged_plan,
        )
        return merged_plan, review

    def _redact(self, text: str) -> str:
        if self._settings is None:
            return text
        return redact_secrets(text, self._settings)

    def _format_logs(self, redacted_logs: dict[str, Any] | str) -> str:
        if isinstance(redacted_logs, str):
            raw = redacted_logs
        else:
            raw = json.dumps(redacted_logs, indent=2, default=str)
        truncated = raw[:4000]
        return self._redact(truncated)

    @staticmethod
    def _preserve_completed_subtasks(
        *,
        original_plan: ExecutionPlan,
        new_plan: ExecutionPlan,
        completed_subtasks: list[SubtaskNode],
    ) -> ExecutionPlan:
        """Ensure completed subtasks remain represented in the revised ExecutionPlan."""
        if not completed_subtasks:
            return new_plan

        original_by_id = {task.id: task for task in original_plan.tasks}
        new_ids = {task.id for task in new_plan.tasks}
        preserved: list[PlanTask] = []

        for comp in completed_subtasks:
            if comp.subtask_id in new_ids:
                continue
            orig_task = original_by_id.get(comp.subtask_id)
            if orig_task is not None:
                preserved.append(orig_task)
            else:
                preserved.append(
                    PlanTask(
                        id=comp.subtask_id,
                        title=comp.title,
                        description=comp.description or comp.title,
                        dependencies=list(comp.dependencies),
                        required_tools=list(comp.required_tools),
                        acceptance_criteria=list(comp.acceptance_criteria),
                    )
                )

        if not preserved:
            return new_plan

        return new_plan.model_copy(update={"tasks": [*preserved, *new_plan.tasks]})
