"""Safe, secret-redacted message formatters for Telegram responses."""

from __future__ import annotations

import re
from typing import Any

from agent_runtime.agents.schemas import PipelineResult
from agent_runtime.config import AgentRuntimeSettings, redact_secrets

_MAX_TELEGRAM_MESSAGE_LENGTH = 4096

_VERDICT_LABELS = {
    "approved": "Approved",
    "revision_required": "Revision Required",
    "blocked": "Blocked",
}

_TOKEN_PATTERNS = (
    re.compile(r"(Bearer\s+)[A-Za-z0-9._\-]+", re.IGNORECASE),
    re.compile(r"\bsk-or-[A-Za-z0-9_\-]+\b"),
    re.compile(r"\b\d{6,}:[A-Za-z0-9_\-]{20,}\b"),
    re.compile(
        r"(?i)\b((?:api_?key|secret|token|password|passwd|auth_?token)\s*[=:]\s*)(\S+)"
    ),
)

_PROGRESS_EVENT_LABELS = {
    "task_started": "TASK STARTED",
    "environment_allocated": "ENVIRONMENT ALLOCATED",
    "worker_started": "WORKER STARTED",
    "progress_updated": "PROGRESS UPDATED",
    "failure_detected": "FAILURE DETECTED",
    "recovery_initiated": "RECOVERY INITIATED",
    "verification_started": "VERIFICATION STARTED",
    "task_completed": "TASK COMPLETED",
    "approval_required": "APPROVAL REQUIRED",
}


def _as_dict(item: Any) -> dict[str, Any]:
    if isinstance(item, dict):
        return item
    if hasattr(item, "model_dump"):
        return item.model_dump()
    return vars(item) if hasattr(item, "__dict__") else {}


def _sanitize(text: str, settings: AgentRuntimeSettings | None = None) -> str:
    """Redact configured secrets and common token patterns from outgoing text."""
    cleaned = redact_secrets(text, settings)
    for pattern in _TOKEN_PATTERNS:
        if pattern.groups:
            cleaned = pattern.sub(r"\1[REDACTED]", cleaned)
        else:
            cleaned = pattern.sub("[REDACTED]", cleaned)
    return cleaned


def _truncate_for_telegram(text: str, max_length: int = _MAX_TELEGRAM_MESSAGE_LENGTH) -> str:
    if len(text) <= max_length:
        return text
    suffix = "\n...[truncated]"
    return text[: max_length - len(suffix)] + suffix


def _dedupe_preserve_order(items: list[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for item in items:
        normalized = item.strip()
        if normalized and normalized not in seen:
            seen.add(normalized)
            result.append(normalized)
    return result


def format_pipeline_result(
    result: PipelineResult,
    settings: AgentRuntimeSettings | None = None,
) -> str:
    """Format a PipelineResult into the user-facing Telegram summary."""
    task_id = result.task_id.strip() if result.task_id else "N/A"
    is_ready = result.status.strip().upper() in {"PLANNED", "PLAN READY"}
    status_label = "PLAN READY" if is_ready else "FAILED"

    objective = result.plan.objective if result.plan is not None else "N/A"

    if result.plan is not None and result.plan.tasks:
        plan_lines = [
            f"{idx}. {step.title}: {step.description}"
            for idx, step in enumerate(result.plan.tasks, start=1)
        ]
    else:
        plan_lines = ["1. No execution plan generated."]

    if result.review is not None:
        verdict_text = _VERDICT_LABELS.get(
            result.review.verdict, result.review.verdict.title()
        )
        review_parts = [verdict_text]
        if result.revision_count:
            review_parts.append(f"revisions: {result.revision_count}")
        if result.review.missing_requirements:
            review_parts.append(
                f"missing: {', '.join(result.review.missing_requirements)}"
            )
        review_text = " | ".join(review_parts)
    else:
        review_text = "N/A"

    combined_risks: list[str] = []
    if result.plan is not None:
        combined_risks.extend(result.plan.risks)
    if result.review is not None:
        combined_risks.extend(result.review.risks)
    unique_risks = _dedupe_preserve_order(combined_risks)
    risk_lines = (
        [f"- {risk}" for risk in unique_risks]
        if unique_risks
        else ["- None identified."]
    )

    if is_ready:
        next_line = (
            f"Review the execution plan above. Use /status {task_id} to inspect task details."
            if task_id != "N/A"
            else "Review the execution plan above."
        )
    else:
        error_detail = result.error or "Pipeline failed before a plan could be finalized."
        if task_id != "N/A":
            next_line = (
                f"Error: {error_detail}. Use /status {task_id} to inspect task details."
            )
        else:
            next_line = f"Error: {error_detail}."

    lines = [
        f"TASK: {task_id}",
        f"STATUS: {status_label}",
        f"OBJECTIVE: {objective}",
        "EXECUTION PLAN:",
        *plan_lines,
        f"LOOKUP REVIEW: {review_text}",
        "RISKS:",
        *risk_lines,
        f"NEXT: {next_line}",
    ]

    return _truncate_for_telegram(_sanitize("\n".join(lines), settings))


def format_task_status(
    task: dict[str, Any],
    settings: AgentRuntimeSettings | None = None,
) -> str:
    """Format a backend task record for `/status <task_id>`."""
    task_id = str(task.get("id") or task.get("task_id") or "N/A")
    status = str(task.get("status") or "UNKNOWN")
    title = str(task.get("title") or task.get("raw_input") or "Untitled task")
    error = task.get("error_message") or task.get("error")
    updated_at = task.get("updated_at") or task.get("created_at")

    lines = [
        f"TASK: {task_id}",
        f"STATUS: {status}",
        f"TITLE: {title}",
    ]

    if updated_at:
        lines.append(f"UPDATED: {updated_at}")

    plan = task.get("plan")
    if isinstance(plan, dict) and plan.get("objective"):
        lines.append(f"OBJECTIVE: {plan['objective']}")

    if error:
        lines.append(f"ERROR: {error}")

    return _truncate_for_telegram(_sanitize("\n".join(lines), settings))


def format_recent_tasks(
    tasks: list[dict[str, Any]],
    settings: AgentRuntimeSettings | None = None,
) -> str:
    """Format a list of recent backend tasks for `/recent`."""
    if not tasks:
        return "No recent tasks found."

    lines = ["RECENT TASKS:"]
    for idx, task in enumerate(tasks, start=1):
        task_id = str(task.get("id") or task.get("task_id") or "N/A")
        status = str(task.get("status") or "UNKNOWN")
        title = str(task.get("title") or task.get("raw_input") or "Untitled task")
        if len(title) > 80:
            title = title[:77] + "..."
        lines.append(f"{idx}. [{status}] {task_id} - {title}")

    lines.append("Use /status <task_id> to inspect a task.")
    return _truncate_for_telegram(_sanitize("\n".join(lines), settings))


def format_error_message(
    task_id: str | None,
    error: str,
    settings: AgentRuntimeSettings | None = None,
) -> str:
    """Format a safe error response without exposing secrets or tokens."""
    lines = []
    if task_id:
        lines.append(f"TASK: {task_id}")
    lines.append("STATUS: FAILED")
    lines.append(f"ERROR: {error or 'Unexpected error.'}")
    if task_id:
        lines.append(f"NEXT: Use /status {task_id} to inspect task details.")

    return _truncate_for_telegram(_sanitize("\n".join(lines), settings))


def format_execution_status(
    execution: dict[str, Any],
    settings: AgentRuntimeSettings | None = None,
) -> str:
    """Format Phase 2 execution status, subtasks, and pending approval gates."""
    data = _as_dict(execution)
    task_id = str(data.get("task_id") or data.get("id") or "N/A")
    status = str(data.get("status") or "UNKNOWN")
    lines = [
        f"TASK: {task_id}",
        f"EXECUTION STATUS: {status}",
    ]

    updated_at = data.get("updated_at")
    if updated_at:
        lines.append(f"UPDATED: {updated_at}")

    replan_count = data.get("replan_count")
    if replan_count is not None:
        lines.append(f"REPLANS: {replan_count}")

    subtasks = data.get("subtasks") or []
    if subtasks:
        lines.append("SUBTASKS:")
        for idx, raw_subtask in enumerate(subtasks, start=1):
            sub = _as_dict(raw_subtask)
            sub_id = str(sub.get("subtask_id") or sub.get("id") or f"sub-{idx}")
            sub_status = str(sub.get("status") or "unknown")
            title = str(sub.get("title") or sub.get("description") or "Untitled")
            worker_id = sub.get("assigned_worker_id")
            worker_suffix = f" (worker={worker_id})" if worker_id else ""
            lines.append(f"{idx}. [{sub_status}] {sub_id}: {title}{worker_suffix}")

    approvals = data.get("pending_approvals") or data.get("approvals") or []
    if approvals:
        lines.append("PENDING APPROVALS:")
        for gate in approvals:
            g = _as_dict(gate)
            gate_id = str(g.get("gate_id") or g.get("id") or "N/A")
            sub_id = str(g.get("subtask_id") or "N/A")
            op_class = str(g.get("operation_class") or "privileged")
            lines.append(
                f"- {gate_id} (subtask={sub_id}, op={op_class}) -> /approve {gate_id} yes|no"
            )

    error = data.get("error") or data.get("error_message")
    if error:
        lines.append(f"ERROR: {error}")

    return _truncate_for_telegram(_sanitize("\n".join(lines), settings))


def format_tasks_list(
    tasks: list[dict[str, Any]],
    settings: AgentRuntimeSettings | None = None,
) -> str:
    """Format a list of tasks for `/tasks`."""
    if not tasks:
        return "No tasks found."

    lines = ["TASKS:"]
    for idx, raw_task in enumerate(tasks, start=1):
        task = _as_dict(raw_task)
        task_id = str(task.get("id") or task.get("task_id") or "N/A")
        status = str(task.get("status") or "UNKNOWN")
        title = str(
            task.get("title") or task.get("input_text") or task.get("raw_input") or "Untitled task"
        )
        if len(title) > 80:
            title = title[:77] + "..."
        lines.append(f"{idx}. [{status}] {task_id} - {title}")

    lines.append("Use /status <task_id> or /execute <task_id>.")
    return _truncate_for_telegram(_sanitize("\n".join(lines), settings))


def format_workers_list(
    workers: list[Any],
    settings: AgentRuntimeSettings | None = None,
) -> str:
    """Format registered execution workers for `/workers`."""
    if not workers:
        return "No workers registered."

    lines = ["WORKERS:"]
    for idx, raw_worker in enumerate(workers, start=1):
        w = _as_dict(raw_worker)
        worker_id = str(w.get("worker_id") or w.get("id") or "N/A")
        worker_type = str(w.get("worker_type") or "unknown")
        health = str(w.get("health_status") or "unknown")
        current_session = w.get("current_session_id")
        available = w.get("available", True)
        if current_session:
            state = f"busy({current_session})"
        elif available:
            state = "available"
        else:
            state = "unavailable"
        lines.append(f"{idx}. {worker_id} ({worker_type}) | health={health} | {state}")

    return _truncate_for_telegram(_sanitize("\n".join(lines), settings))


def format_sandboxes_list(
    sandboxes: list[Any],
    settings: AgentRuntimeSettings | None = None,
) -> str:
    """Format available execution sandboxes for `/sandboxes`."""
    if not sandboxes:
        return "No sandboxes available."

    lines = ["SANDBOXES:"]
    for idx, raw_sb in enumerate(sandboxes, start=1):
        sb = _as_dict(raw_sb)
        sid = str(sb.get("profile_id") or sb.get("sandbox_id") or sb.get("id") or "N/A")
        provider = str(sb.get("provider") or "unknown")
        health = str(sb.get("health_status") or sb.get("status") or "unknown")
        os_name = str(sb.get("os") or "linux")
        cpu = sb.get("cpu_cores", "?")
        ram = sb.get("ram_mb", "?")
        net = str(sb.get("network_policy") or "none")
        lines.append(
            f"{idx}. {sid} ({provider}) | health={health} | {os_name} {cpu}c/{ram}MB | net={net}"
        )

    return _truncate_for_telegram(_sanitize("\n".join(lines), settings))


def format_execution_logs(
    task_id: str,
    logs: Any,
    settings: AgentRuntimeSettings | None = None,
) -> str:
    """Format redacted execution logs for `/logs <task_id>`."""
    lines = [f"TASK: {task_id}", "EXECUTION LOGS:"]

    if not logs:
        lines.append("No execution logs available.")
    elif isinstance(logs, str):
        lines.append(logs)
    elif isinstance(logs, list):
        for entry in logs:
            if isinstance(entry, dict):
                ts = entry.get("timestamp") or entry.get("created_at") or ""
                msg = entry.get("message") or entry.get("line") or str(entry)
                prefix = f"[{ts}] " if ts else ""
                lines.append(f"{prefix}{msg}")
            else:
                lines.append(str(entry))
    elif isinstance(logs, dict):
        if "logs" in logs and isinstance(logs["logs"], (str, list)):
            inner = logs["logs"]
            if isinstance(inner, str):
                lines.append(inner or "No execution logs available.")
            else:
                for entry in inner:
                    lines.append(str(entry))
        else:
            for key, val in logs.items():
                lines.append(f"[{key}]")
                lines.append(str(val))
    else:
        lines.append(str(logs))

    return _truncate_for_telegram(_sanitize("\n".join(lines), settings))


def format_execution_artifacts(
    task_id: str,
    artifacts: list[Any],
    settings: AgentRuntimeSettings | None = None,
) -> str:
    """Format execution artifacts for `/artifacts <task_id>`."""
    lines = [f"TASK: {task_id}"]
    if not artifacts:
        lines.append("No artifacts found.")
        return _truncate_for_telegram(_sanitize("\n".join(lines), settings))

    lines.append("ARTIFACTS:")
    for idx, raw_art in enumerate(artifacts, start=1):
        art = _as_dict(raw_art)
        path = str(art.get("path") or art.get("artifact_id") or "unknown")
        size = art.get("size_bytes", 0)
        ctype = str(art.get("content_type") or "application/octet-stream")
        sha = str(art.get("sha256") or "")
        sha_short = f" sha256={sha[:12]}" if sha else ""
        lines.append(f"{idx}. {path} ({size} bytes, {ctype}{sha_short})")
        preview = art.get("preview")
        if preview:
            lines.append(f"   preview: {preview}")

    return _truncate_for_telegram(_sanitize("\n".join(lines), settings))


def format_progress_notification(
    event_type: str,
    payload: dict[str, Any] | None = None,
    settings: AgentRuntimeSettings | None = None,
) -> str:
    """Format a Phase 2 execution progress notification for Telegram."""
    data = _as_dict(payload) if payload is not None else {}
    label = _PROGRESS_EVENT_LABELS.get(event_type, event_type.upper())
    lines = [f"EVENT: {label}"]

    for field, display in (
        ("task_id", "TASK"),
        ("subtask_id", "SUBTASK"),
        ("session_id", "SESSION"),
        ("worker_id", "WORKER"),
        ("sandbox_id", "SANDBOX"),
        ("gate_id", "GATE"),
        ("status", "STATUS"),
        ("progress", "PROGRESS"),
        ("message", "DETAIL"),
        ("reason", "REASON"),
        ("error", "ERROR"),
    ):
        value = data.get(field)
        if value is not None and value != "":
            lines.append(f"{display}: {value}")

    if event_type == "approval_required" and data.get("gate_id"):
        lines.append(f"NEXT: Use /approve {data['gate_id']} yes|no")

    return _truncate_for_telegram(_sanitize("\n".join(lines), settings))


def format_repositories_list(
    repos: list[Any],
    settings: AgentRuntimeSettings | None = None,
) -> str:
    """Format approved repositories for `/repos`."""
    if not repos:
        return "No repositories found."

    lines = ["REPOSITORIES:"]
    for idx, raw_repo in enumerate(repos, start=1):
        r = _as_dict(raw_repo)
        repo_id = str(r.get("repo_id") or r.get("id") or "N/A")
        name = str(r.get("name") or repo_id)
        host = str(r.get("host") or "github.com")
        default_branch = str(r.get("default_branch") or "main")
        active = r.get("active", True)
        requires_approval = r.get("requires_publish_approval", True)
        status_str = "active" if active else "inactive"
        approval_str = "approval_required" if requires_approval else "no_approval"
        lines.append(
            f"{idx}. {repo_id} ({name}) | host={host} | default={default_branch} | {status_str} | {approval_str}"
        )

    return _truncate_for_telegram(_sanitize("\n".join(lines), settings))


def format_workspaces_list(
    workspaces: list[Any],
    settings: AgentRuntimeSettings | None = None,
) -> str:
    """Format allocated workspaces for `/workspaces`."""
    if not workspaces:
        return "No workspaces found."

    lines = ["WORKSPACES:"]
    for idx, raw_ws in enumerate(workspaces, start=1):
        ws = _as_dict(raw_ws)
        ws_id = str(ws.get("workspace_id") or ws.get("id") or "N/A")
        task_id = str(ws.get("task_id") or "N/A")
        repo_id = str(ws.get("repo_id") or "N/A")
        branch = str(ws.get("working_branch") or ws.get("branch") or "N/A")
        status = str(ws.get("status") or "unknown")
        head = str(ws.get("head_commit") or "")
        head_short = f" | head={head[:10]}" if head else ""
        lines.append(
            f"{idx}. [{status}] {ws_id} | repo={repo_id} | branch={branch} | task={task_id}{head_short}"
        )

    return _truncate_for_telegram(_sanitize("\n".join(lines), settings))


def format_publish_result(
    result: Any,
    settings: AgentRuntimeSettings | None = None,
) -> str:
    """Format a workspace publish result, explicitly noting auto-merge is disabled."""
    data = _as_dict(result)
    ws_id = str(data.get("workspace_id") or "N/A")
    task_id = data.get("task_id")
    repo_id = str(data.get("repo_id") or "N/A")
    branch = str(data.get("branch") or data.get("working_branch") or "N/A")
    commit_sha = str(data.get("commit_sha") or "N/A")
    remote_ref = str(data.get("remote_ref") or "N/A")
    status = str(data.get("status") or "unknown")

    lines: list[str] = []
    if task_id:
        lines.append(f"TASK: {task_id}")
    lines.extend(
        [
            f"WORKSPACE: {ws_id}",
            f"REPO: {repo_id}",
            f"BRANCH: {branch}",
            f"COMMIT: {commit_sha}",
            f"REMOTE REF: {remote_ref}",
            f"PUBLISH STATUS: {status}",
        ]
    )
    if data.get("pr_url"):
        lines.append(f"PR: {data['pr_url']}")
    if data.get("message"):
        lines.append(f"DETAIL: {data['message']}")
    if data.get("error"):
        lines.append(f"ERROR: {data['error']}")
    lines.append(
        "NOTE: Auto-merge is disabled. PR requires human review and manual merge."
    )

    return _truncate_for_telegram(_sanitize("\n".join(lines), settings))


def format_publish_preview(
    task_id: str,
    workspaces: list[dict[str, Any]],
    *,
    confirmation_id: str | None = None,
    expires_at: str | None = None,
    settings: AgentRuntimeSettings | None = None,
) -> str:
    """Format workspace details and publish eligibility for explicit user confirmation."""
    lines = [f"PUBLISH PREVIEW FOR TASK: {task_id}", "WORKSPACES:"]
    if not workspaces:
        lines.append("- No workspaces found.")
    else:
        for idx, raw_ws in enumerate(workspaces, start=1):
            ws = _as_dict(raw_ws)
            ws_id = str(ws.get("workspace_id") or ws.get("id") or "N/A")
            repo_id = str(ws.get("repo_id") or "N/A")
            repo_name = str(ws.get("repo_name") or repo_id)
            branch = str(ws.get("branch") or ws.get("working_branch") or "N/A")
            commit_sha = str(ws.get("commit_sha") or ws.get("head_commit") or "N/A")
            status = str(ws.get("status") or "unknown")
            eligible = bool(ws.get("eligible", False))
            reason = str(ws.get("eligibility_reason") or "").strip()
            elig_label = "ELIGIBLE" if eligible else (f"INELIGIBLE ({reason})" if reason else "INELIGIBLE")
            lines.append(
                f"{idx}. repo={repo_name} ({repo_id}) | workspace={ws_id} | "
                f"branch={branch} | head_commit={commit_sha} | status={status} | {elig_label}"
            )

    if confirmation_id:
        lines.append(f"CONFIRMATION ID: {confirmation_id}")
        if expires_at:
            lines.append(f"EXPIRES AT: {expires_at}")
        lines.append(
            f"NEXT: Tap Confirm below or run /publish confirm {confirmation_id}"
        )
        lines.append(
            "NOTE: Auto-merge is disabled. Published branches require human PR review."
        )
    else:
        lines.append("NEXT: No eligible workspaces available to publish.")

    return _truncate_for_telegram(_sanitize("\n".join(lines), settings))


def format_publish_results(
    task_id: str,
    results: list[Any],
    settings: AgentRuntimeSettings | None = None,
) -> str:
    """Format one or more workspace publish results."""
    if not results:
        return format_error_message(task_id, "No publish results returned.", settings)
    if len(results) == 1:
        item = _as_dict(results[0])
        if "task_id" not in item:
            item = {**item, "task_id": task_id}
        return format_publish_result(item, settings)

    lines = [f"TASK: {task_id}", f"PUBLISHED WORKSPACES ({len(results)}):"]
    for idx, raw in enumerate(results, start=1):
        data = _as_dict(raw)
        ws_id = str(data.get("workspace_id") or "N/A")
        repo_id = str(data.get("repo_id") or "N/A")
        branch = str(data.get("branch") or data.get("working_branch") or "N/A")
        commit_sha = str(data.get("commit_sha") or "N/A")
        remote_ref = str(data.get("remote_ref") or "N/A")
        status = str(data.get("status") or "unknown")
        pr_url = data.get("pr_url")
        pr_suffix = f" | pr={pr_url}" if pr_url else ""
        lines.append(
            f"{idx}. [{status}] workspace={ws_id} | repo={repo_id} | branch={branch} | "
            f"commit={commit_sha} | remote={remote_ref}{pr_suffix}"
        )
    lines.append(
        "NOTE: Auto-merge is disabled. PR requires human review and manual merge."
    )
    return _truncate_for_telegram(_sanitize("\n".join(lines), settings))


def format_publish_preview(
    task_id: str,
    candidates: list[dict[str, Any]],
    *,
    confirmation_id: str | None = None,
    expires_in_sec: int | None = None,
    settings: AgentRuntimeSettings | None = None,
) -> str:
    """Format workspace publish candidates and confirmation details for `/publish`."""
    if not candidates:
        return format_error_message(
            task_id, f"No workspaces found for task {task_id}.", settings
        )

    lines = [
        f"PUBLISH APPROVAL REQUIRED — TASK: {task_id}",
        f"Workspaces ({len(candidates)}):",
    ]
    for idx, c in enumerate(candidates, start=1):
        repo_id = str(c.get("repo_id") or "N/A")
        repo_name = str(c.get("repo_name") or repo_id)
        ws_id = str(c.get("workspace_id") or "N/A")
        branch = str(c.get("branch") or "N/A")
        commit_sha = str(c.get("commit_sha") or "N/A")
        status = str(c.get("status") or "unknown")
        eligible = bool(c.get("eligible", False))
        reason = str(c.get("eligibility_reason") or ("eligible" if eligible else "ineligible"))
        elig_label = "ELIGIBLE" if eligible else f"INELIGIBLE ({reason})"
        lines.append(
            f"{idx}. repo={repo_id} ({repo_name}) | ws={ws_id} | "
            f"branch={branch} | sha={commit_sha} | status={status} | {elig_label}"
        )

    if confirmation_id:
        ttl_note = f" (expires in {expires_in_sec}s)" if expires_in_sec else ""
        lines.append(f"CONFIRMATION ID: {confirmation_id}{ttl_note}")
        lines.append(
            f"Use the inline buttons below or /publish confirm {confirmation_id} to proceed."
        )
    else:
        lines.append("Select a workspace below to request publish confirmation.")

    lines.append("NOTE: Auto-merge is disabled. Publishing pushes branch only.")
    return _truncate_for_telegram(_sanitize("\n".join(lines), settings))


def format_queue_status(
    queue_stats: dict[str, Any] | None,
    outbox_stats: dict[str, Any] | None,
    settings: AgentRuntimeSettings | None = None,
) -> str:
    """Format durable task queue and outbox statistics for `/queue`."""
    q = _as_dict(queue_stats) if queue_stats is not None else {}
    o = _as_dict(outbox_stats) if outbox_stats is not None else {}

    lines = ["TASK QUEUE:"]
    if q:
        standard_keys = ("queued", "in_flight", "completed", "dead_letter")
        for key in standard_keys:
            lines.append(f"- {key}: {q.get(key, 0)}")
        for key, val in q.items():
            if key not in standard_keys:
                lines.append(f"- {key}: {val}")
    else:
        lines.append("- Unavailable")

    lines.append("OUTBOX:")
    if o:
        for key, val in o.items():
            lines.append(f"- {key}: {val}")
    else:
        lines.append("- Unavailable")

    return _truncate_for_telegram(_sanitize("\n".join(lines), settings))
