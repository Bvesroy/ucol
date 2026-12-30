"""Planner agent for generating structured ExecutionPlan outputs."""

from __future__ import annotations

import json
import logging
import re

from pydantic import ValidationError

from agent_runtime.agents.prompts import (
    build_planner_correction_messages,
    build_planner_messages,
)
from agent_runtime.agents.schemas import (
    ExecutionPlan,
    LookupReview,
    ModelSelectionMetadata,
)
from agent_runtime.model_router.providers import ProviderError
from agent_runtime.model_router.router import ModelRouter

logger = logging.getLogger(__name__)

_JSON_FENCE_RE = re.compile(
    r"```(?:json)?\s*\n?(.*?)\n?```",
    re.DOTALL | re.IGNORECASE,
)


class PlannerError(Exception):
    """Raised when the planner agent fails to produce a valid ExecutionPlan."""


def _extract_json_payload(raw_text: str) -> str:
    """Strip markdown JSON fences and surrounding prose when present."""
    text = raw_text.strip()
    match = _JSON_FENCE_RE.search(text)
    if match:
        return match.group(1).strip()

    first_brace = text.find("{")
    last_brace = text.rfind("}")
    if first_brace != -1 and last_brace > first_brace:
        return text[first_brace : last_brace + 1]
    return text


class PlannerAgent:
    """Agent responsible for converting a user request into an ExecutionPlan."""

    def __init__(
        self,
        router: ModelRouter,
        max_correction_attempts: int = 1,
    ) -> None:
        if max_correction_attempts < 0:
            raise ValueError("max_correction_attempts must be >= 0")
        self._router = router
        self._max_correction_attempts = max_correction_attempts

    async def create_plan(
        self,
        user_request: str,
        revision_feedback: LookupReview | None = None,
        previous_plan: ExecutionPlan | None = None,
    ) -> tuple[ExecutionPlan, ModelSelectionMetadata]:
        """Generate and validate an ExecutionPlan for the given user request."""
        messages = build_planner_messages(
            user_request=user_request,
            revision_feedback=revision_feedback,
            previous_plan=previous_plan,
        )
        json_schema = ExecutionPlan.model_json_schema()

        try:
            response, metadata = await self._router.generate(
                stage="planner",
                messages=messages,
                json_schema=json_schema,
            )
        except ProviderError as exc:
            raise PlannerError(f"Planner model request failed: {exc}") from exc

        raw_output = response.content
        try:
            plan = ExecutionPlan.model_validate_json(_extract_json_payload(raw_output))
            return plan, metadata
        except (ValidationError, json.JSONDecodeError) as exc:
            last_error: Exception = exc

        for attempt in range(1, self._max_correction_attempts + 1):
            logger.warning(
                "Planner output failed schema validation (attempt %d/%d): %s",
                attempt,
                self._max_correction_attempts,
                last_error,
            )
            correction_messages = build_planner_correction_messages(
                user_request=user_request,
                invalid_output=raw_output,
                validation_error=str(last_error),
            )
            try:
                response, metadata = await self._router.generate(
                    stage="planner",
                    messages=correction_messages,
                    json_schema=json_schema,
                )
            except ProviderError as exc:
                raise PlannerError(
                    f"Planner correction model request failed: {exc}"
                ) from exc

            raw_output = response.content
            try:
                plan = ExecutionPlan.model_validate_json(
                    _extract_json_payload(raw_output)
                )
                return plan, metadata
            except (ValidationError, json.JSONDecodeError) as exc:
                last_error = exc

        raise PlannerError(
            f"Planner output failed validation after {self._max_correction_attempts} "
            f"correction attempt(s): {last_error}"
        ) from last_error
