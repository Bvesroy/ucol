"""Lookup/review agent for validating ExecutionPlan quality and risks."""

from __future__ import annotations

import json
import logging
import re
from typing import Any, Protocol, runtime_checkable

from pydantic import ValidationError

from agent_runtime.agents.prompts import (
    build_lookup_correction_messages,
    build_lookup_messages,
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


class LookupError(Exception):
    """Raised when the lookup/review agent fails to produce a valid LookupReview."""


@runtime_checkable
class LookupSearchTool(Protocol):
    """Protocol for optional search tools used to ground lookup reviews."""

    async def search(self, query: str) -> list[dict[str, Any]]:
        """Run a search query and return structured result records."""
        ...


class NullLookupSearchTool:
    """Phase 1 no-op search tool returning an empty result list."""

    async def search(self, query: str) -> list[dict[str, Any]]:
        """Return no results; live external search is deferred to a later phase."""
        return []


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


class LookupAgent:
    """Agent responsible for reviewing an ExecutionPlan for gaps and risks."""

    def __init__(
        self,
        router: ModelRouter,
        search_tool: LookupSearchTool | None = None,
        max_correction_attempts: int = 1,
    ) -> None:
        if max_correction_attempts < 0:
            raise ValueError("max_correction_attempts must be >= 0")
        self._router = router
        self._search_tool: LookupSearchTool = search_tool or NullLookupSearchTool()
        self._max_correction_attempts = max_correction_attempts

    async def review_plan(
        self,
        user_request: str,
        plan: ExecutionPlan,
    ) -> tuple[LookupReview, ModelSelectionMetadata]:
        """Review an ExecutionPlan and return a validated LookupReview."""
        search_results = await self._search_tool.search(user_request)
        messages = build_lookup_messages(
            user_request=user_request,
            plan=plan,
            search_results=search_results or None,
        )
        json_schema = LookupReview.model_json_schema()

        try:
            response, metadata = await self._router.generate(
                stage="lookup",
                messages=messages,
                json_schema=json_schema,
            )
        except ProviderError as exc:
            raise LookupError(f"Lookup model request failed: {exc}") from exc

        raw_output = response.content
        try:
            review = LookupReview.model_validate_json(_extract_json_payload(raw_output))
            return review, metadata
        except (ValidationError, json.JSONDecodeError) as exc:
            last_error: Exception = exc

        for attempt in range(1, self._max_correction_attempts + 1):
            logger.warning(
                "Lookup output failed schema validation (attempt %d/%d): %s",
                attempt,
                self._max_correction_attempts,
                last_error,
            )
            correction_messages = build_lookup_correction_messages(
                user_request=user_request,
                invalid_output=raw_output,
                validation_error=str(last_error),
            )
            try:
                response, metadata = await self._router.generate(
                    stage="lookup",
                    messages=correction_messages,
                    json_schema=json_schema,
                )
            except ProviderError as exc:
                raise LookupError(
                    f"Lookup correction model request failed: {exc}"
                ) from exc

            raw_output = response.content
            try:
                review = LookupReview.model_validate_json(
                    _extract_json_payload(raw_output)
                )
                return review, metadata
            except (ValidationError, json.JSONDecodeError) as exc:
                last_error = exc

        raise LookupError(
            f"Lookup output failed validation after {self._max_correction_attempts} "
            f"correction attempt(s): {last_error}"
        ) from last_error
