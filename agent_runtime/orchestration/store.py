"""SQLite-backed persistent execution store for Phase 2 orchestration."""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
import threading
from typing import Any, Literal

from agent_runtime.agents.schemas import ExecutionPlan
from agent_runtime.execution.schemas import OperationClass, SubtaskNode, SubtaskStatus
from agent_runtime.orchestration.dag import DependencyGraphEngine


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _serialize_plan(plan: ExecutionPlan | dict[str, Any] | str) -> str:
    if isinstance(plan, ExecutionPlan):
        return plan.model_dump_json()
    if isinstance(plan, dict):
        return json.dumps(plan)
    return plan


class ExecutionStore:
    """Thread-safe SQLite store for execution runs, subtasks, approvals, audits, and polls."""

    def __init__(self, db_path: str | Path = "agent_runtime.db") -> None:
        self._db_path = str(db_path)
        self._lock = threading.RLock()

        if self._db_path != ":memory:":
            parent = Path(self._db_path).parent
            if str(parent) not in {"", "."}:
                parent.mkdir(parents=True, exist_ok=True)

        self._conn = sqlite3.connect(self._db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA foreign_keys = ON")
            if self._db_path != ":memory:":
                self._conn.execute("PRAGMA journal_mode = WAL")

    def close(self) -> None:
        """Close the underlying SQLite connection."""
        with self._lock:
            self._conn.close()

    def __enter__(self) -> ExecutionStore:
        self.init_db()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def init_db(self) -> None:
        """Create required tables and indexes if they do not exist."""
        with self._lock:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS execution_runs (
                    task_id TEXT PRIMARY KEY,
                    plan_json TEXT NOT NULL,
                    status TEXT NOT NULL,
                    owner_user_id TEXT,
                    replan_count INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    idempotency_key TEXT UNIQUE
                );

                CREATE TABLE IF NOT EXISTS subtasks (
                    subtask_id TEXT NOT NULL,
                    task_id TEXT NOT NULL,
                    node_json TEXT NOT NULL,
                    status TEXT NOT NULL,
                    assigned_worker_id TEXT,
                    sandbox_id TEXT,
                    session_id TEXT,
                    checkpoint_id TEXT,
                    attempt_count INTEGER NOT NULL DEFAULT 0,
                    idempotency_key TEXT,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (task_id, subtask_id)
                );

                CREATE TABLE IF NOT EXISTS execution_audit_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    task_id TEXT NOT NULL,
                    subtask_id TEXT,
                    actor TEXT NOT NULL,
                    action TEXT NOT NULL,
                    details_json TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS approval_gates (
                    gate_id TEXT PRIMARY KEY,
                    task_id TEXT NOT NULL,
                    subtask_id TEXT,
                    operation_class TEXT NOT NULL,
                    requested_permissions_json TEXT NOT NULL DEFAULT '{}',
                    status TEXT NOT NULL DEFAULT 'pending'
                        CHECK (status IN ('pending', 'approved', 'rejected')),
                    decided_by TEXT,
                    decided_at TEXT
                );

                CREATE TABLE IF NOT EXISTS telegram_polls (
                    poll_id TEXT PRIMARY KEY,
                    chat_id TEXT NOT NULL,
                    task_id TEXT NOT NULL,
                    subtask_id TEXT,
                    poll_type TEXT NOT NULL,
                    options_json TEXT NOT NULL DEFAULT '[]',
                    selected_option TEXT,
                    created_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_subtasks_task_id
                    ON subtasks (task_id);
                CREATE INDEX IF NOT EXISTS idx_subtasks_status
                    ON subtasks (task_id, status);
                CREATE INDEX IF NOT EXISTS idx_audit_task_id
                    ON execution_audit_log (task_id, id);
                CREATE INDEX IF NOT EXISTS idx_approval_gates_status
                    ON approval_gates (status, task_id);
                CREATE INDEX IF NOT EXISTS idx_telegram_polls_task_id
                    ON telegram_polls (task_id);
                """
            )
            self._conn.commit()

    def _row_to_run(self, row: sqlite3.Row) -> dict[str, Any]:
        data = dict(row)
        try:
            data["plan"] = json.loads(data["plan_json"])
        except (TypeError, json.JSONDecodeError):
            data["plan"] = None
        return data

    def _row_to_gate(self, row: sqlite3.Row) -> dict[str, Any]:
        data = dict(row)
        try:
            data["requested_permissions"] = json.loads(
                data["requested_permissions_json"]
            )
        except (TypeError, json.JSONDecodeError):
            data["requested_permissions"] = {}
        return data

    def _row_to_poll(self, row: sqlite3.Row) -> dict[str, Any]:
        data = dict(row)
        try:
            data["options"] = json.loads(data["options_json"])
        except (TypeError, json.JSONDecodeError):
            data["options"] = []
        return data

    def get_run(self, task_id: str) -> dict[str, Any] | None:
        """Fetch an execution run by task_id."""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM execution_runs WHERE task_id = ?",
                (task_id,),
            ).fetchone()
            return self._row_to_run(row) if row is not None else None

    def create_or_get_run(
        self,
        task_id: str,
        plan: ExecutionPlan | dict[str, Any] | str,
        status: str = "pending",
        owner_user_id: str | None = None,
        replan_count: int = 0,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Create a new execution run or return the existing one matching idempotency_key or task_id."""
        now = _utc_now_iso()
        plan_json = _serialize_plan(plan)

        with self._lock:
            if idempotency_key is not None:
                existing = self._conn.execute(
                    "SELECT * FROM execution_runs WHERE idempotency_key = ?",
                    (idempotency_key,),
                ).fetchone()
                if existing is not None:
                    return self._row_to_run(existing)

            existing_by_id = self._conn.execute(
                "SELECT * FROM execution_runs WHERE task_id = ?",
                (task_id,),
            ).fetchone()
            if existing_by_id is not None:
                return self._row_to_run(existing_by_id)

            self._conn.execute(
                """
                INSERT INTO execution_runs (
                    task_id, plan_json, status, owner_user_id, replan_count,
                    created_at, updated_at, idempotency_key
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    task_id,
                    plan_json,
                    status,
                    owner_user_id,
                    replan_count,
                    now,
                    now,
                    idempotency_key,
                ),
            )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT * FROM execution_runs WHERE task_id = ?",
                (task_id,),
            ).fetchone()
            assert row is not None
            return self._row_to_run(row)

    def update_run_status(
        self,
        task_id: str,
        status: str,
        replan_count: int | None = None,
        plan: ExecutionPlan | dict[str, Any] | str | None = None,
    ) -> dict[str, Any]:
        """Update status (and optionally replan_count or plan_json) for an execution run."""
        now = _utc_now_iso()
        with self._lock:
            existing = self._conn.execute(
                "SELECT * FROM execution_runs WHERE task_id = ?",
                (task_id,),
            ).fetchone()
            if existing is None:
                raise KeyError(f"Execution run not found: {task_id}")

            new_replan = (
                replan_count if replan_count is not None else existing["replan_count"]
            )
            new_plan_json = (
                _serialize_plan(plan) if plan is not None else existing["plan_json"]
            )

            self._conn.execute(
                """
                UPDATE execution_runs
                SET status = ?, replan_count = ?, plan_json = ?, updated_at = ?
                WHERE task_id = ?
                """,
                (status, new_replan, new_plan_json, now, task_id),
            )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT * FROM execution_runs WHERE task_id = ?",
                (task_id,),
            ).fetchone()
            assert row is not None
            return self._row_to_run(row)

    def upsert_subtasks(
        self, task_id: str, nodes: list[SubtaskNode]
    ) -> list[SubtaskNode]:
        """Insert or update SubtaskNode records for a task."""
        now = _utc_now_iso()
        updated_nodes: list[SubtaskNode] = []
        with self._lock:
            for node in nodes:
                normalized = (
                    node
                    if node.task_id == task_id
                    else node.model_copy(update={"task_id": task_id})
                )
                self._conn.execute(
                    """
                    INSERT INTO subtasks (
                        subtask_id, task_id, node_json, status,
                        assigned_worker_id, sandbox_id, session_id,
                        checkpoint_id, attempt_count, idempotency_key, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(task_id, subtask_id) DO UPDATE SET
                        node_json = excluded.node_json,
                        status = excluded.status,
                        assigned_worker_id = excluded.assigned_worker_id,
                        sandbox_id = excluded.sandbox_id,
                        session_id = excluded.session_id,
                        checkpoint_id = excluded.checkpoint_id,
                        attempt_count = excluded.attempt_count,
                        idempotency_key = excluded.idempotency_key,
                        updated_at = excluded.updated_at
                    """,
                    (
                        normalized.subtask_id,
                        task_id,
                        normalized.model_dump_json(),
                        normalized.status,
                        normalized.assigned_worker_id,
                        normalized.sandbox_id,
                        normalized.session_id,
                        normalized.checkpoint_id,
                        normalized.attempt_count,
                        normalized.idempotency_key,
                        now,
                    ),
                )
                updated_nodes.append(normalized)
            self._conn.commit()
        return updated_nodes

    def get_subtask(
        self, task_id: str, subtask_id: str | None = None
    ) -> SubtaskNode | None:
        """Fetch a SubtaskNode by (task_id, subtask_id) or by subtask_id alone."""
        with self._lock:
            if subtask_id is None:
                row = self._conn.execute(
                    "SELECT node_json FROM subtasks WHERE subtask_id = ? LIMIT 1",
                    (task_id,),
                ).fetchone()
            else:
                row = self._conn.execute(
                    "SELECT node_json FROM subtasks WHERE task_id = ? AND subtask_id = ?",
                    (task_id, subtask_id),
                ).fetchone()
            if row is None:
                return None
            return SubtaskNode.model_validate_json(row["node_json"])

    def list_subtasks(self, task_id: str) -> list[SubtaskNode]:
        """List all SubtaskNode records for a task in insertion order."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT node_json FROM subtasks WHERE task_id = ? ORDER BY rowid ASC",
                (task_id,),
            ).fetchall()
            return [SubtaskNode.model_validate_json(r["node_json"]) for r in rows]

    def get_ready_subtasks(
        self,
        task_id: str,
        max_concurrent: int = 4,
        context: dict[str, Any] | None = None,
    ) -> list[SubtaskNode]:
        """Return subtasks whose dependencies are completed, respecting concurrency limit."""
        nodes = self.list_subtasks(task_id)
        completed_ids = {n.subtask_id for n in nodes if n.status == "completed"}
        running_ids = {n.subtask_id for n in nodes if n.status == "running"}
        return DependencyGraphEngine.get_eligible_subtasks(
            nodes=nodes,
            completed_ids=completed_ids,
            running_ids=running_ids,
            max_concurrent=max_concurrent,
            context=context,
        )

    def update_subtask_status(
        self,
        task_id: str,
        subtask_id: str,
        status: SubtaskStatus,
        assigned_worker_id: str | None = None,
        sandbox_id: str | None = None,
        session_id: str | None = None,
        checkpoint_id: str | None = None,
        attempt_count: int | None = None,
        error: str | None = None,
    ) -> SubtaskNode:
        """Update status and optional execution metadata for a subtask."""
        now = _utc_now_iso()
        with self._lock:
            existing = self.get_subtask(task_id, subtask_id)
            if existing is None:
                raise KeyError(
                    f"Subtask not found: task_id={task_id}, subtask_id={subtask_id}"
                )

            updates: dict[str, Any] = {"status": status}
            if assigned_worker_id is not None:
                updates["assigned_worker_id"] = assigned_worker_id
            if sandbox_id is not None:
                updates["sandbox_id"] = sandbox_id
            if session_id is not None:
                updates["session_id"] = session_id
            if checkpoint_id is not None:
                updates["checkpoint_id"] = checkpoint_id
            if attempt_count is not None:
                updates["attempt_count"] = attempt_count
            if error is not None:
                updates["error"] = error

            updated = existing.model_copy(update=updates)
            self._conn.execute(
                """
                UPDATE subtasks
                SET node_json = ?,
                    status = ?,
                    assigned_worker_id = ?,
                    sandbox_id = ?,
                    session_id = ?,
                    checkpoint_id = ?,
                    attempt_count = ?,
                    updated_at = ?
                WHERE task_id = ? AND subtask_id = ?
                """,
                (
                    updated.model_dump_json(),
                    updated.status,
                    updated.assigned_worker_id,
                    updated.sandbox_id,
                    updated.session_id,
                    updated.checkpoint_id,
                    updated.attempt_count,
                    now,
                    task_id,
                    subtask_id,
                ),
            )
            self._conn.commit()
            return updated

    def save_checkpoint(
        self, task_id: str, subtask_id: str, checkpoint_id: str
    ) -> SubtaskNode:
        """Persist a checkpoint_id for a subtask."""
        now = _utc_now_iso()
        with self._lock:
            existing = self.get_subtask(task_id, subtask_id)
            if existing is None:
                raise KeyError(
                    f"Subtask not found: task_id={task_id}, subtask_id={subtask_id}"
                )
            updated = existing.model_copy(update={"checkpoint_id": checkpoint_id})
            self._conn.execute(
                """
                UPDATE subtasks
                SET node_json = ?, checkpoint_id = ?, updated_at = ?
                WHERE task_id = ? AND subtask_id = ?
                """,
                (updated.model_dump_json(), checkpoint_id, now, task_id, subtask_id),
            )
            self._conn.commit()
            return updated

    def create_approval_gate(
        self,
        gate_id: str,
        task_id: str,
        subtask_id: str | None,
        operation_class: OperationClass,
        requested_permissions: dict[str, Any] | list[Any] | None = None,
    ) -> dict[str, Any]:
        """Create a pending human approval gate."""
        perms_json = json.dumps(
            requested_permissions if requested_permissions is not None else {}
        )
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO approval_gates (
                    gate_id, task_id, subtask_id, operation_class,
                    requested_permissions_json, status, decided_by, decided_at
                ) VALUES (?, ?, ?, ?, ?, 'pending', NULL, NULL)
                """,
                (gate_id, task_id, subtask_id, operation_class, perms_json),
            )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT * FROM approval_gates WHERE gate_id = ?",
                (gate_id,),
            ).fetchone()
            assert row is not None
            return self._row_to_gate(row)

    def resolve_approval_gate(
        self,
        gate_id: str,
        status: Literal["approved", "rejected"],
        decided_by: str,
    ) -> dict[str, Any]:
        """Resolve an approval gate as approved or rejected."""
        if status not in ("approved", "rejected"):
            raise ValueError(f"Invalid approval status: {status}")

        now = _utc_now_iso()
        with self._lock:
            existing = self._conn.execute(
                "SELECT * FROM approval_gates WHERE gate_id = ?",
                (gate_id,),
            ).fetchone()
            if existing is None:
                raise KeyError(f"Approval gate not found: {gate_id}")

            self._conn.execute(
                """
                UPDATE approval_gates
                SET status = ?, decided_by = ?, decided_at = ?
                WHERE gate_id = ?
                """,
                (status, decided_by, now, gate_id),
            )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT * FROM approval_gates WHERE gate_id = ?",
                (gate_id,),
            ).fetchone()
            assert row is not None
            return self._row_to_gate(row)

    def list_pending_approvals(
        self, task_id: str | None = None
    ) -> list[dict[str, Any]]:
        """List all pending approval gates, optionally filtered by task_id."""
        with self._lock:
            if task_id is None:
                rows = self._conn.execute(
                    "SELECT * FROM approval_gates WHERE status = 'pending' ORDER BY rowid ASC"
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """
                    SELECT * FROM approval_gates
                    WHERE status = 'pending' AND task_id = ?
                    ORDER BY rowid ASC
                    """,
                    (task_id,),
                ).fetchall()
            return [self._row_to_gate(r) for r in rows]

    def record_audit(
        self,
        task_id: str,
        actor: str,
        action: str,
        subtask_id: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> int:
        """Append an entry to execution_audit_log and return its row id."""
        now = _utc_now_iso()
        details_json = json.dumps(details if details is not None else {})
        with self._lock:
            cursor = self._conn.execute(
                """
                INSERT INTO execution_audit_log (
                    task_id, subtask_id, actor, action, details_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (task_id, subtask_id, actor, action, details_json, now),
            )
            self._conn.commit()
            assert cursor.lastrowid is not None
            return int(cursor.lastrowid)

    def get_audit_log(self, task_id: str) -> list[dict[str, Any]]:
        """Return ordered audit log entries for a task."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM execution_audit_log WHERE task_id = ? ORDER BY id ASC",
                (task_id,),
            ).fetchall()
            entries: list[dict[str, Any]] = []
            for row in rows:
                entry = dict(row)
                try:
                    entry["details"] = json.loads(entry["details_json"])
                except (TypeError, json.JSONDecodeError):
                    entry["details"] = {}
                entries.append(entry)
            return entries

    def save_telegram_poll(
        self,
        poll_id: str,
        chat_id: str | int,
        task_id: str,
        poll_type: str,
        options: list[str],
        subtask_id: str | None = None,
    ) -> dict[str, Any]:
        """Persist a Telegram poll associated with a task or subtask."""
        now = _utc_now_iso()
        options_json = json.dumps(options)
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO telegram_polls (
                    poll_id, chat_id, task_id, subtask_id,
                    poll_type, options_json, selected_option, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, NULL, ?)
                ON CONFLICT(poll_id) DO UPDATE SET
                    chat_id = excluded.chat_id,
                    task_id = excluded.task_id,
                    subtask_id = excluded.subtask_id,
                    poll_type = excluded.poll_type,
                    options_json = excluded.options_json
                """,
                (poll_id, str(chat_id), task_id, subtask_id, poll_type, options_json, now),
            )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT * FROM telegram_polls WHERE poll_id = ?",
                (poll_id,),
            ).fetchone()
            assert row is not None
            return self._row_to_poll(row)

    def get_telegram_poll(self, poll_id: str) -> dict[str, Any] | None:
        """Fetch a Telegram poll by poll_id."""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM telegram_polls WHERE poll_id = ?",
                (poll_id,),
            ).fetchone()
            return self._row_to_poll(row) if row is not None else None

    def resolve_telegram_poll(
        self, poll_id: str, selected_option: str
    ) -> dict[str, Any]:
        """Record the user's selected option for a Telegram poll."""
        with self._lock:
            existing = self._conn.execute(
                "SELECT * FROM telegram_polls WHERE poll_id = ?",
                (poll_id,),
            ).fetchone()
            if existing is None:
                raise KeyError(f"Telegram poll not found: {poll_id}")

            self._conn.execute(
                "UPDATE telegram_polls SET selected_option = ? WHERE poll_id = ?",
                (selected_option, poll_id),
            )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT * FROM telegram_polls WHERE poll_id = ?",
                (poll_id,),
            ).fetchone()
            assert row is not None
            return self._row_to_poll(row)
