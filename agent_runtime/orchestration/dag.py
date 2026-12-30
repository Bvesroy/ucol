"""Dependency graph engine for Phase 2 subtask decomposition and scheduling."""

from __future__ import annotations

from collections import deque
import re
from typing import Any

from agent_runtime.agents.schemas import ExecutionPlan
from agent_runtime.execution.schemas import SubtaskNode

_COMPARISON_RE = re.compile(r"^\s*([A-Za-z0-9_.-]+)\s*(==|!=)\s*(.+?)\s*$")
_APPROVAL_OPERATION_CLASSES = frozenset(
    {"privileged", "destructive", "external_side_effect"}
)


def _strip_quotes(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
        return value[1:-1]
    return value


def _normalize_scalar(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if value is None:
        return "none"
    return str(value).strip()


class DependencyGraphEngine:
    """Decomposes execution plans into validated DAGs and schedules eligible subtasks."""

    @staticmethod
    def decompose_plan(task_id: str, plan: ExecutionPlan) -> list[SubtaskNode]:
        """Convert an ExecutionPlan into validated SubtaskNode instances."""
        nodes = [
            SubtaskNode(
                subtask_id=plan_task.id,
                task_id=task_id,
                title=plan_task.title,
                description=plan_task.description,
                dependencies=list(plan_task.dependencies),
                required_tools=list(plan_task.required_tools),
                acceptance_criteria=list(plan_task.acceptance_criteria),
                repo_id=str(getattr(plan_task, "repo_id", "") or ""),
                workspace_id=str(getattr(plan_task, "workspace_id", "") or ""),
            )
            for plan_task in plan.tasks
        ]
        DependencyGraphEngine.validate_dag(nodes)
        return nodes

    @staticmethod
    def validate_dag(nodes: list[SubtaskNode]) -> None:
        """Validate uniqueness, dependency existence, and acyclicity of a subtask DAG."""
        node_ids: set[str] = set()
        for node in nodes:
            if node.subtask_id in node_ids:
                raise ValueError(f"Duplicate subtask_id in DAG: {node.subtask_id}")
            node_ids.add(node.subtask_id)

        in_degree: dict[str, int] = {node.subtask_id: 0 for node in nodes}
        dependents: dict[str, list[str]] = {node.subtask_id: [] for node in nodes}

        for node in nodes:
            for dep_id in node.dependencies:
                if dep_id not in node_ids:
                    raise ValueError(
                        f"Subtask '{node.subtask_id}' depends on missing subtask '{dep_id}'"
                    )
                if dep_id == node.subtask_id:
                    raise ValueError(
                        f"Subtask '{node.subtask_id}' cannot depend on itself"
                    )
                in_degree[node.subtask_id] += 1
                dependents[dep_id].append(node.subtask_id)

        queue = deque(
            node.subtask_id for node in nodes if in_degree[node.subtask_id] == 0
        )
        visited = 0
        while queue:
            current = queue.popleft()
            visited += 1
            for dep_of in dependents[current]:
                in_degree[dep_of] -= 1
                if in_degree[dep_of] == 0:
                    queue.append(dep_of)

        if visited != len(nodes):
            raise ValueError("Cycle detected in subtask dependency graph")

    @staticmethod
    def requires_manual_approval(node: SubtaskNode) -> bool:
        """Return True if a subtask requires a manual approval checkpoint."""
        return (
            node.status == "awaiting_approval"
            or node.operation_class in _APPROVAL_OPERATION_CLASSES
        )

    @staticmethod
    def evaluate_condition(
        condition_expr: str | None,
        nodes_by_id: dict[str, SubtaskNode] | None = None,
        context: dict[str, Any] | None = None,
    ) -> bool:
        """Safely evaluate a simple key/value or status condition without eval()."""
        if condition_expr is None or not condition_expr.strip():
            return True

        expr = condition_expr.strip()

        # Support 'or' / '||' at lowest precedence
        or_parts = re.split(r"\s+(?:or|\|\|)\s+", expr, flags=re.IGNORECASE)
        if len(or_parts) > 1:
            return any(
                DependencyGraphEngine.evaluate_condition(part, nodes_by_id, context)
                for part in or_parts
            )

        # Support 'and' / '&&'
        and_parts = re.split(r"\s+(?:and|&&)\s+", expr, flags=re.IGNORECASE)
        if len(and_parts) > 1:
            return all(
                DependencyGraphEngine.evaluate_condition(part, nodes_by_id, context)
                for part in and_parts
            )

        # Support leading negation: 'not <expr>' or '!<expr>'
        if expr.lower().startswith("not "):
            return not DependencyGraphEngine.evaluate_condition(
                expr[4:], nodes_by_id, context
            )
        if expr.startswith("!"):
            return not DependencyGraphEngine.evaluate_condition(
                expr[1:], nodes_by_id, context
            )

        lowered = expr.lower()
        if lowered == "true":
            return True
        if lowered == "false":
            return False

        nodes_map = nodes_by_id or {}
        ctx = context or {}

        match = _COMPARISON_RE.match(expr)
        if match:
            lhs, op, rhs_raw = match.groups()
            rhs = _strip_quotes(rhs_raw)
            lhs_val = DependencyGraphEngine._resolve_operand(lhs, nodes_map, ctx)
            if lhs_val is None:
                return False if op == "==" else True
            lhs_str = _normalize_scalar(lhs_val)
            return lhs_str == rhs if op == "==" else lhs_str != rhs

        # Bare key or <subtask_id>.status truthy lookup
        resolved = DependencyGraphEngine._resolve_operand(expr, nodes_map, ctx)
        if isinstance(resolved, str):
            return resolved.strip().lower() not in {"", "false", "0", "none", "null"}
        return bool(resolved)

    @staticmethod
    def _resolve_operand(
        key: str,
        nodes_by_id: dict[str, SubtaskNode],
        context: dict[str, Any],
    ) -> Any:
        if key in context:
            return context[key]

        if "." in key:
            prefix, attr = key.split(".", 1)
            if prefix in nodes_by_id and attr == "status":
                return nodes_by_id[prefix].status
            nested = context.get(prefix)
            if isinstance(nested, dict) and attr in nested:
                return nested[attr]

        return None

    @staticmethod
    def get_eligible_subtasks(
        nodes: list[SubtaskNode],
        completed_ids: set[str],
        running_ids: set[str],
        max_concurrent: int = 4,
        context: dict[str, Any] | None = None,
    ) -> list[SubtaskNode]:
        """Return subtasks ready to run, respecting dependencies, conditions, approvals, and concurrency."""
        if max_concurrent <= 0:
            return []

        available_slots = max_concurrent - len(running_ids)
        if available_slots <= 0:
            return []

        nodes_by_id: dict[str, SubtaskNode] = {}
        for node in nodes:
            if node.subtask_id in completed_ids and node.status != "completed":
                nodes_by_id[node.subtask_id] = node.model_copy(
                    update={"status": "completed"}
                )
            elif node.subtask_id in running_ids and node.status != "running":
                nodes_by_id[node.subtask_id] = node.model_copy(
                    update={"status": "running"}
                )
            else:
                nodes_by_id[node.subtask_id] = node
        eligible: list[SubtaskNode] = []
        active_writable_workspaces: set[str] = {
            nodes_by_id[rid].workspace_id
            for rid in running_ids
            if rid in nodes_by_id
            and nodes_by_id[rid].workspace_id
            and nodes_by_id[rid].operation_class != "read_only"
        }
        active_writable_repos_no_ws: set[str] = {
            nodes_by_id[rid].repo_id
            for rid in running_ids
            if rid in nodes_by_id
            and nodes_by_id[rid].repo_id
            and not nodes_by_id[rid].workspace_id
            and nodes_by_id[rid].operation_class != "read_only"
        }

        for node in nodes:
            if node.subtask_id in completed_ids or node.subtask_id in running_ids:
                continue
            if node.status not in ("pending", "ready"):
                continue
            if not all(dep_id in completed_ids for dep_id in node.dependencies):
                continue
            if not DependencyGraphEngine.evaluate_condition(
                node.condition_expr, nodes_by_id=nodes_by_id, context=context
            ):
                continue

            is_writable = node.operation_class != "read_only"
            if is_writable and node.workspace_id:
                if node.workspace_id in active_writable_workspaces:
                    continue
            elif is_writable and node.repo_id:
                if node.repo_id in active_writable_repos_no_ws:
                    continue

            eligible.append(node)
            if is_writable and node.workspace_id:
                active_writable_workspaces.add(node.workspace_id)
            elif is_writable and node.repo_id:
                active_writable_repos_no_ws.add(node.repo_id)
            if len(eligible) >= available_slots:
                break

        return eligible

    @staticmethod
    def topological_waves(nodes: list[SubtaskNode]) -> list[list[SubtaskNode]]:
        """Group subtasks into sequential topological execution waves (parallel within each wave)."""
        DependencyGraphEngine.validate_dag(nodes)
        if not nodes:
            return []

        order_index = {node.subtask_id: idx for idx, node in enumerate(nodes)}
        nodes_by_id = {node.subtask_id: node for node in nodes}
        in_degree: dict[str, int] = {
            node.subtask_id: len(node.dependencies) for node in nodes
        }
        dependents: dict[str, list[str]] = {node.subtask_id: [] for node in nodes}
        for node in nodes:
            for dep_id in node.dependencies:
                dependents[dep_id].append(node.subtask_id)

        current_wave_ids = [
            node.subtask_id for node in nodes if in_degree[node.subtask_id] == 0
        ]
        waves: list[list[SubtaskNode]] = []

        while current_wave_ids:
            waves.append([nodes_by_id[sid] for sid in current_wave_ids])
            next_wave_ids: list[str] = []
            for sid in current_wave_ids:
                for dep_of in dependents[sid]:
                    in_degree[dep_of] -= 1
                    if in_degree[dep_of] == 0:
                        next_wave_ids.append(dep_of)
            next_wave_ids.sort(key=lambda sid: order_index[sid])
            current_wave_ids = next_wave_ids

        return waves
