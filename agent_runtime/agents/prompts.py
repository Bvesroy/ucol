"""Prompt builders for PlannerAgent and LookupAgent (Phase 1 planning & review)."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

from agent_runtime.agents.schemas import ExecutionPlan, LookupReview

if TYPE_CHECKING:
    from agent_runtime.model_router.providers import ChatMessage


def build_planner_system_prompt() -> str:
    """Build the system prompt for PlannerAgent enforcing strict JSON and Phase 1 boundaries."""
    schema_json = json.dumps(ExecutionPlan.model_json_schema(), indent=2)
    return (
        "You are PlannerAgent, a careful technical planning assistant.\n"
        "Your job is to convert a user request into a clear, structured, actionable execution plan.\n\n"
        "PHASE 1 BOUNDARIES:\n"
        "- Do NOT execute shell commands, access files, or claim that any code or commands were run.\n"
        "- Produce a plan only. State any assumptions explicitly.\n"
        "- Output ONLY valid JSON matching the ExecutionPlan schema below. "
        "Do not include markdown fences, prose, or extra keys outside the JSON object.\n\n"
        f"ExecutionPlan JSON Schema:\n{schema_json}"
    )


def build_planner_user_prompt(
    user_request: str,
    *,
    revision_feedback: LookupReview | None = None,
    previous_plan: ExecutionPlan | None = None,
) -> str:
    """Build the user prompt for PlannerAgent (initial plan or revision after LookupReview)."""
    if revision_feedback is None and previous_plan is None:
        return (
            "Create an ExecutionPlan for the following user request.\n"
            "Return ONLY valid JSON matching the ExecutionPlan schema.\n\n"
            f"USER REQUEST:\n{user_request}"
        )

    parts = [
        "Revise the ExecutionPlan to address the LookupAgent review feedback.",
        "Return ONLY valid JSON matching the ExecutionPlan schema.",
        f"\nUSER REQUEST:\n{user_request}",
    ]
    if previous_plan is not None:
        parts.append(f"\nPREVIOUS PLAN (JSON):\n{previous_plan.model_dump_json(indent=2)}")
    if revision_feedback is not None:
        parts.append(
            f"\nLOOKUP REVIEW FEEDBACK (JSON):\n{revision_feedback.model_dump_json(indent=2)}"
        )
    return "\n".join(parts)


def build_planner_correction_prompt(raw_output: str, validation_error: str) -> str:
    """Build a bounded JSON-correction prompt when PlannerAgent output fails validation."""
    schema_json = json.dumps(ExecutionPlan.model_json_schema(), indent=2)
    return (
        "Your previous response was not valid ExecutionPlan JSON.\n"
        f"Validation error:\n{validation_error}\n\n"
        f"Previous output:\n{raw_output}\n\n"
        "Fix the output and return ONLY valid JSON matching the ExecutionPlan schema. "
        "No markdown fences or commentary.\n\n"
        f"ExecutionPlan JSON Schema:\n{schema_json}"
    )


def build_lookup_system_prompt() -> str:
    """Build the system prompt for LookupAgent enforcing strict JSON and no fabricated live facts."""
    schema_json = json.dumps(LookupReview.model_json_schema(), indent=2)
    return (
        "You are LookupAgent, an independent plan reviewer and risk analyst.\n"
        "Your job is to evaluate a proposed ExecutionPlan against the user's request for completeness, "
        "feasibility, missing requirements, risks, and unverified assumptions.\n\n"
        "PHASE 1 BOUNDARIES:\n"
        "- You do NOT have live web search, shell access, or external verification tools in Phase 1.\n"
        "- NEVER pretend or claim to have verified live external facts, URLs, package versions, "
        "API statuses, or runtime state. Flag any external or unconfirmed claims in `unverified_assumptions`.\n"
        "- Do NOT execute shell commands or modify any state.\n"
        "- Choose `verdict` from: \"approved\", \"revision_required\", or \"blocked\".\n"
        "  Use \"approved\" when the plan is clear, complete, and actionable.\n"
        "  Use \"revision_required\" when gaps, ambiguities, or missing steps can be fixed by revising the plan.\n"
        "  Use \"blocked\" when the request or plan has a fundamental blocker or unsafe/impossible requirement.\n"
        "- Output ONLY valid JSON matching the LookupReview schema below. "
        "Do not include markdown fences, prose, or extra keys outside the JSON object.\n\n"
        f"LookupReview JSON Schema:\n{schema_json}"
    )


def build_lookup_user_prompt(user_request: str, plan: ExecutionPlan) -> str:
    """Build the user prompt for LookupAgent to review a proposed ExecutionPlan."""
    return (
        "Review the following ExecutionPlan against the original user request.\n"
        "Remember: do NOT claim to have verified live external facts; list any unconfirmed "
        "external dependencies or assumptions under `unverified_assumptions`.\n"
        "Return ONLY valid JSON matching the LookupReview schema.\n\n"
        f"USER REQUEST:\n{user_request}\n\n"
        f"PROPOSED EXECUTION PLAN (JSON):\n{plan.model_dump_json(indent=2)}"
    )


def build_lookup_correction_prompt(raw_output: str, validation_error: str) -> str:
    """Build a bounded JSON-correction prompt when LookupAgent output fails validation."""
    schema_json = json.dumps(LookupReview.model_json_schema(), indent=2)
    return (
        "Your previous response was not valid LookupReview JSON.\n"
        f"Validation error:\n{validation_error}\n\n"
        f"Previous output:\n{raw_output}\n\n"
        "Fix the output and return ONLY valid JSON matching the LookupReview schema. "
        "No markdown fences or commentary.\n\n"
        f"LookupReview JSON Schema:\n{schema_json}"
    )


def build_planner_messages(
    user_request: str,
    revision_feedback: LookupReview | None = None,
    previous_plan: ExecutionPlan | None = None,
) -> list[ChatMessage]:
    """Build ChatMessage list for PlannerAgent (initial or revision)."""
    from agent_runtime.model_router.providers import ChatMessage

    return [
        ChatMessage(role="system", content=build_planner_system_prompt()),
        ChatMessage(
            role="user",
            content=build_planner_user_prompt(
                user_request,
                revision_feedback=revision_feedback,
                previous_plan=previous_plan,
            ),
        ),
    ]


def build_planner_correction_messages(
    user_request: str,
    invalid_output: str,
    validation_error: str,
) -> list[ChatMessage]:
    """Build ChatMessage list for PlannerAgent JSON correction."""
    from agent_runtime.model_router.providers import ChatMessage

    user_content = (
        f"Original user request:\n{user_request}\n\n"
        + build_planner_correction_prompt(invalid_output, validation_error)
    )
    return [
        ChatMessage(role="system", content=build_planner_system_prompt()),
        ChatMessage(role="user", content=user_content),
    ]


def build_lookup_messages(
    user_request: str,
    plan: ExecutionPlan,
    search_results: list[dict[str, Any]] | None = None,
) -> list[ChatMessage]:
    """Build ChatMessage list for LookupAgent review."""
    from agent_runtime.model_router.providers import ChatMessage

    user_content = build_lookup_user_prompt(user_request, plan)
    if search_results:
        user_content += (
            "\n\nSUPPLEMENTAL SEARCH RESULTS (JSON):\n"
            + json.dumps(search_results, indent=2)
        )
    return [
        ChatMessage(role="system", content=build_lookup_system_prompt()),
        ChatMessage(role="user", content=user_content),
    ]


def build_lookup_correction_messages(
    user_request: str,
    invalid_output: str,
    validation_error: str,
) -> list[ChatMessage]:
    """Build ChatMessage list for LookupAgent JSON correction."""
    from agent_runtime.model_router.providers import ChatMessage

    user_content = (
        f"Original user request:\n{user_request}\n\n"
        + build_lookup_correction_prompt(invalid_output, validation_error)
    )
    return [
        ChatMessage(role="system", content=build_lookup_system_prompt()),
        ChatMessage(role="user", content=user_content),
    ]
