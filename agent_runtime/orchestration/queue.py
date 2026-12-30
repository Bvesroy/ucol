"""Durable SQLite task queue and transactional outbox for Phase 3 orchestration."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
import threading
from typing import Any
import uuid


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _format_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="microseconds")


def _utc_now_iso() -> str:
    return _format_utc(_utc_now())


def _normalize_now_iso(now: datetime | str | None) -> str:
    if now is None:
        return _utc_now_iso()
    if isinstance(now, datetime):
        return _format_utc(now)
    return str(now)


def _serialize_payload(payload: dict[str, Any] | str | None) -> str:
    if payload is None:
        return "{}"
    if isinstance(payload, str):
        return payload
    return json.dumps(payload)


def _deserialize_payload(payload_json: str | None) -> dict[str, Any]:
    if not payload_json:
        return {}
    try:
        parsed = json.loads(payload_json)
        return parsed if isinstance(parsed, dict) else {"value": parsed}
    except (TypeError, json.JSONDecodeError):
        return {}


@dataclass
class QueuedTask:
    """Typed representation of a claimed or queued task in task_queue."""

    queue_id: str
    task_id: str
    subtask_id: str
    priority: int
    status: str
    attempt_count: int
    max_attempts: int
    idempotency_key: str | None
    payload: dict[str, Any]
    claimed_by: str | None
    claim_token: str | None
    claimed_at: str | None
    lease_until: str | None
    next_retry_at: str | None
    last_error: str | None
    available_at: str
    created_at: str
    updated_at: str


@dataclass
class OutboxEventRecord:
    """Typed representation of an event in integration_outbox."""

    event_id: str
    destination: str
    event_type: str
    task_id: str
    idempotency_key: str | None
    payload: dict[str, Any]
    status: str
    claimed_by: str | None
    claim_token: str | None
    claimed_at: str | None
    lease_until: str | None
    attempt_count: int
    max_attempts: int
    next_retry_at: str | None
    last_error: str | None
    created_at: str
    updated_at: str
    delivered_at: str | None

    @property
    def outbox_id(self) -> str:
        return self.event_id


class DurableTaskQueue:
    """Thread-safe, crash-safe SQLite-backed durable task queue and transactional outbox."""

    def __init__(self, db_path: str | Path = "agent_runtime.db") -> None:
        self._db_path = str(db_path)
        self._lock = threading.RLock()

        if self._db_path != ":memory:":
            parent = Path(self._db_path).parent
            if str(parent) not in {"", "."}:
                parent.mkdir(parents=True, exist_ok=True)

        self._conn = sqlite3.connect(
            self._db_path,
            timeout=5.0,
            check_same_thread=False,
            isolation_level=None,
        )
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA foreign_keys = ON")
            self._conn.execute("PRAGMA busy_timeout = 5000")
            if self._db_path != ":memory:":
                self._conn.execute("PRAGMA journal_mode = WAL")
                self._conn.execute("PRAGMA synchronous = NORMAL")

    def close(self) -> None:
        """Close the underlying SQLite connection."""
        with self._lock:
            self._conn.close()

    def __enter__(self) -> DurableTaskQueue:
        self.init_db()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def _ensure_column(self, table: str, column: str, definition: str) -> None:
        cols = {
            str(row["name"])
            for row in self._conn.execute(f"PRAGMA table_info({table})").fetchall()
        }
        if column not in cols:
            self._conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")

    def init_db(self) -> None:
        """Create task_queue, integration_outbox, and outbox_events tables and indexes."""
        with self._lock:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS task_queue (
                    queue_id TEXT PRIMARY KEY,
                    task_id TEXT NOT NULL,
                    subtask_id TEXT NOT NULL DEFAULT '',
                    priority INTEGER NOT NULL DEFAULT 100,
                    status TEXT NOT NULL DEFAULT 'pending'
                        CHECK (status IN ('pending', 'queued', 'claimed', 'running', 'in_flight', 'completed', 'dead_letter')),
                    claimed_by TEXT,
                    claim_token TEXT,
                    claimed_at TEXT,
                    lease_until TEXT,
                    attempt_count INTEGER NOT NULL DEFAULT 0,
                    max_attempts INTEGER NOT NULL DEFAULT 3,
                    next_retry_at TEXT,
                    idempotency_key TEXT UNIQUE,
                    payload_json TEXT NOT NULL DEFAULT '{}',
                    last_error TEXT,
                    available_at TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS integration_outbox (
                    event_id TEXT PRIMARY KEY,
                    destination TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    task_id TEXT NOT NULL,
                    idempotency_key TEXT UNIQUE,
                    payload_json TEXT NOT NULL DEFAULT '{}',
                    status TEXT NOT NULL DEFAULT 'pending'
                        CHECK (status IN ('pending', 'claimed', 'delivered', 'dead_letter')),
                    claimed_by TEXT,
                    claim_token TEXT,
                    claimed_at TEXT,
                    lease_until TEXT,
                    attempt_count INTEGER NOT NULL DEFAULT 0,
                    max_attempts INTEGER NOT NULL DEFAULT 5,
                    next_retry_at TEXT,
                    last_error TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    delivered_at TEXT
                );

                CREATE TABLE IF NOT EXISTS outbox_events (
                    outbox_id TEXT PRIMARY KEY,
                    destination TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    task_id TEXT NOT NULL,
                    idempotency_key TEXT UNIQUE,
                    payload_json TEXT NOT NULL DEFAULT '{}',
                    status TEXT NOT NULL DEFAULT 'pending'
                        CHECK (status IN ('pending', 'in_flight', 'delivered', 'failed')),
                    retry_count INTEGER NOT NULL DEFAULT 0,
                    last_error TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    delivered_at TEXT
                );
                """
            )
            # Migrate pre-existing task_queue tables if needed.
            self._ensure_column("task_queue", "claimed_by", "TEXT")
            self._ensure_column("task_queue", "claim_token", "TEXT")
            self._ensure_column("task_queue", "claimed_at", "TEXT")
            self._ensure_column("task_queue", "lease_until", "TEXT")
            self._ensure_column("task_queue", "max_attempts", "INTEGER NOT NULL DEFAULT 3")
            self._ensure_column("task_queue", "next_retry_at", "TEXT")

            self._conn.executescript(
                """
                CREATE INDEX IF NOT EXISTS idx_task_queue_ready
                    ON task_queue (status, available_at, priority, created_at);
                CREATE INDEX IF NOT EXISTS idx_task_queue_lease
                    ON task_queue (status, lease_until);
                CREATE INDEX IF NOT EXISTS idx_task_queue_task_id
                    ON task_queue (task_id);
                CREATE INDEX IF NOT EXISTS idx_integration_outbox_ready
                    ON integration_outbox (status, next_retry_at, created_at);
                CREATE INDEX IF NOT EXISTS idx_integration_outbox_lease
                    ON integration_outbox (status, lease_until);
                CREATE INDEX IF NOT EXISTS idx_integration_outbox_task_id
                    ON integration_outbox (task_id);
                CREATE INDEX IF NOT EXISTS idx_outbox_events_status
                    ON outbox_events (status, created_at);
                CREATE INDEX IF NOT EXISTS idx_outbox_events_task_id
                    ON outbox_events (task_id);
                """
            )

    def _row_to_queue_item(self, row: sqlite3.Row) -> dict[str, Any]:
        data = dict(row)
        data["payload"] = _deserialize_payload(data.get("payload_json"))
        return data

    def _row_to_queued_task(self, row: sqlite3.Row) -> QueuedTask:
        return QueuedTask(
            queue_id=str(row["queue_id"]),
            task_id=str(row["task_id"]),
            subtask_id=str(row["subtask_id"]),
            priority=int(row["priority"]),
            status=str(row["status"]),
            attempt_count=int(row["attempt_count"]),
            max_attempts=int(row["max_attempts"]) if row["max_attempts"] is not None else 3,
            idempotency_key=row["idempotency_key"],
            payload=_deserialize_payload(row["payload_json"]),
            claimed_by=row["claimed_by"],
            claim_token=row["claim_token"],
            claimed_at=row["claimed_at"],
            lease_until=row["lease_until"],
            next_retry_at=row["next_retry_at"],
            last_error=row["last_error"],
            available_at=str(row["available_at"]),
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
        )

    def _row_to_outbox_item(self, row: sqlite3.Row) -> dict[str, Any]:
        data = dict(row)
        data["payload"] = _deserialize_payload(data.get("payload_json"))
        return data

    def _row_to_outbox_record(self, row: sqlite3.Row) -> OutboxEventRecord:
        return OutboxEventRecord(
            event_id=str(row["event_id"]),
            destination=str(row["destination"]),
            event_type=str(row["event_type"]),
            task_id=str(row["task_id"]),
            idempotency_key=row["idempotency_key"],
            payload=_deserialize_payload(row["payload_json"]),
            status=str(row["status"]),
            claimed_by=row["claimed_by"],
            claim_token=row["claim_token"],
            claimed_at=row["claimed_at"],
            lease_until=row["lease_until"],
            attempt_count=int(row["attempt_count"]),
            max_attempts=int(row["max_attempts"]) if row["max_attempts"] is not None else 5,
            next_retry_at=row["next_retry_at"],
            last_error=row["last_error"],
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
            delivered_at=row["delivered_at"],
        )

    # ------------------------------------------------------------------
    # Task Queue (Mission B lease-based + Phase 3 backward-compatible)
    # ------------------------------------------------------------------

    def enqueue(
        self,
        task_id: str,
        subtask_id: str = "",
        priority: int = 100,
        idempotency_key: str = "",
        payload: dict[str, Any] | str | None = None,
        max_attempts: int = 3,
    ) -> str:
        """Enqueue a task item idempotently on non-empty idempotency_key and return queue_id."""
        now = _utc_now_iso()
        norm_key = idempotency_key or None
        payload_json = _serialize_payload(payload)
        bounded_max_attempts = max(1, int(max_attempts))

        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                if norm_key is not None:
                    existing = self._conn.execute(
                        "SELECT queue_id FROM task_queue WHERE idempotency_key = ?",
                        (norm_key,),
                    ).fetchone()
                    if existing is not None:
                        self._conn.execute("COMMIT")
                        return str(existing["queue_id"])

                queue_id = f"q-{uuid.uuid4().hex[:16]}"
                self._conn.execute(
                    """
                    INSERT INTO task_queue (
                        queue_id, task_id, subtask_id, priority, status,
                        attempt_count, max_attempts, idempotency_key, payload_json,
                        last_error, available_at, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, 'queued', 0, ?, ?, ?, NULL, ?, ?, ?)
                    """,
                    (
                        queue_id,
                        task_id,
                        subtask_id,
                        int(priority),
                        bounded_max_attempts,
                        norm_key,
                        payload_json,
                        now,
                        now,
                        now,
                    ),
                )
                self._conn.execute("COMMIT")
                return queue_id
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def claim_next_task(
        self,
        worker_id: str,
        lease_sec: float = 60.0,
    ) -> QueuedTask | None:
        """Atomically claim the next ready task with a worker lease using BEGIN IMMEDIATE."""
        now_dt = _utc_now()
        now_iso = _format_utc(now_dt)
        lease_until_iso = _format_utc(now_dt + timedelta(seconds=max(0.0, float(lease_sec))))
        claim_token = uuid.uuid4().hex

        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._conn.execute(
                    """
                    SELECT * FROM task_queue
                    WHERE status IN ('pending', 'queued')
                      AND available_at <= ?
                      AND (next_retry_at IS NULL OR next_retry_at <= ?)
                    ORDER BY priority ASC, created_at ASC
                    LIMIT 1
                    """,
                    (now_iso, now_iso),
                ).fetchone()

                if row is None:
                    self._conn.execute("COMMIT")
                    return None

                self._conn.execute(
                    """
                    UPDATE task_queue
                    SET status = 'claimed',
                        claimed_by = ?,
                        claim_token = ?,
                        claimed_at = ?,
                        lease_until = ?,
                        updated_at = ?
                    WHERE queue_id = ?
                    """,
                    (
                        worker_id,
                        claim_token,
                        now_iso,
                        lease_until_iso,
                        now_iso,
                        row["queue_id"],
                    ),
                )
                claimed = self._conn.execute(
                    "SELECT * FROM task_queue WHERE queue_id = ?",
                    (row["queue_id"],),
                ).fetchone()
                self._conn.execute("COMMIT")
                assert claimed is not None
                return self._row_to_queued_task(claimed)
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    claim_next = claim_next_task

    def mark_task_running(self, task_id: str, claim_token: str) -> bool:
        """Transition a claimed task to running if claim_token matches."""
        if not claim_token:
            return False
        now_iso = _utc_now_iso()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                cur = self._conn.execute(
                    """
                    UPDATE task_queue
                    SET status = 'running', updated_at = ?
                    WHERE (queue_id = ? OR task_id = ?)
                      AND claim_token = ?
                      AND status IN ('claimed', 'running')
                    """,
                    (now_iso, task_id, task_id, claim_token),
                )
                self._conn.execute("COMMIT")
                return cur.rowcount > 0
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def renew_lease(
        self,
        task_id: str,
        claim_token: str,
        lease_sec: float = 60.0,
    ) -> bool:
        """Extend lease_until only if claim_token matches an active claimed/running task."""
        if not claim_token:
            return False
        now_dt = _utc_now()
        now_iso = _format_utc(now_dt)
        lease_until_iso = _format_utc(now_dt + timedelta(seconds=max(0.0, float(lease_sec))))
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                cur = self._conn.execute(
                    """
                    UPDATE task_queue
                    SET lease_until = ?, updated_at = ?
                    WHERE (queue_id = ? OR task_id = ?)
                      AND claim_token = ?
                      AND status IN ('claimed', 'running', 'in_flight')
                    """,
                    (lease_until_iso, now_iso, task_id, task_id, claim_token),
                )
                self._conn.execute("COMMIT")
                return cur.rowcount > 0
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def ack_task(self, task_id: str, claim_token: str) -> bool:
        """Conditionally acknowledge task completion only if claim_token matches."""
        if not claim_token:
            return False
        now_iso = _utc_now_iso()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                cur = self._conn.execute(
                    """
                    UPDATE task_queue
                    SET status = 'completed',
                        lease_until = NULL,
                        updated_at = ?
                    WHERE (queue_id = ? OR task_id = ?)
                      AND claim_token = ?
                      AND status IN ('claimed', 'running', 'in_flight')
                    """,
                    (now_iso, task_id, task_id, claim_token),
                )
                self._conn.execute("COMMIT")
                return cur.rowcount > 0
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def nack_task(
        self,
        task_id: str,
        claim_token: str,
        error: str,
        backoff_sec: float | None = None,
    ) -> str:
        """Conditionally nack a task; returns 'requeued', 'dead_letter', or 'not_owner'."""
        if not claim_token:
            return "not_owner"
        now_dt = _utc_now()
        now_iso = _format_utc(now_dt)

        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._conn.execute(
                    """
                    SELECT * FROM task_queue
                    WHERE (queue_id = ? OR task_id = ?)
                      AND claim_token = ?
                      AND status IN ('claimed', 'running', 'in_flight')
                    LIMIT 1
                    """,
                    (task_id, task_id, claim_token),
                ).fetchone()

                if row is None:
                    self._conn.execute("COMMIT")
                    return "not_owner"

                new_attempt = int(row["attempt_count"]) + 1
                max_attempts = int(row["max_attempts"]) if row["max_attempts"] is not None else 3

                if new_attempt >= max_attempts:
                    new_status = "dead_letter"
                    next_retry_at = None
                    available_at = row["available_at"]
                    outcome = "dead_letter"
                else:
                    new_status = "pending"
                    delay_sec = (
                        max(0.0, float(backoff_sec))
                        if backoff_sec is not None
                        else float(2 ** (new_attempt - 1))
                    )
                    next_retry_at = _format_utc(now_dt + timedelta(seconds=delay_sec))
                    available_at = next_retry_at
                    outcome = "requeued"

                self._conn.execute(
                    """
                    UPDATE task_queue
                    SET status = ?,
                        attempt_count = ?,
                        last_error = ?,
                        next_retry_at = ?,
                        available_at = ?,
                        claimed_by = NULL,
                        claim_token = NULL,
                        claimed_at = NULL,
                        lease_until = NULL,
                        updated_at = ?
                    WHERE queue_id = ?
                    """,
                    (
                        new_status,
                        new_attempt,
                        str(error),
                        next_retry_at,
                        available_at,
                        now_iso,
                        row["queue_id"],
                    ),
                )
                self._conn.execute("COMMIT")
                return outcome
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def recover_expired_leases(self, now: datetime | str | None = None) -> int:
        """Recover only tasks whose lease_until < now; never resets active leases."""
        cutoff_iso = _normalize_now_iso(now)
        updated_iso = _utc_now_iso()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                cur = self._conn.execute(
                    """
                    UPDATE task_queue
                    SET status = 'pending',
                        claimed_by = NULL,
                        claim_token = NULL,
                        claimed_at = NULL,
                        lease_until = NULL,
                        next_retry_at = NULL,
                        available_at = ?,
                        updated_at = ?
                    WHERE status IN ('claimed', 'running', 'in_flight')
                      AND lease_until IS NOT NULL
                      AND lease_until < ?
                    """,
                    (updated_iso, updated_iso, cutoff_iso),
                )
                self._conn.execute("COMMIT")
                return int(cur.rowcount)
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def dequeue_ready(self, limit: int = 1) -> list[dict[str, Any]]:
        """Atomically claim ready queued items ordered by priority ASC, created_at ASC."""
        if limit <= 0:
            return []

        now = _utc_now_iso()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                rows = self._conn.execute(
                    """
                    SELECT * FROM task_queue
                    WHERE status IN ('pending', 'queued')
                      AND available_at <= ?
                      AND (next_retry_at IS NULL OR next_retry_at <= ?)
                    ORDER BY priority ASC, created_at ASC
                    LIMIT ?
                    """,
                    (now, now, int(limit)),
                ).fetchall()

                if not rows:
                    self._conn.execute("COMMIT")
                    return []

                queue_ids = [row["queue_id"] for row in rows]
                placeholders = ",".join("?" for _ in queue_ids)
                self._conn.execute(
                    f"""
                    UPDATE task_queue
                    SET status = 'in_flight', updated_at = ?
                    WHERE queue_id IN ({placeholders})
                    """,
                    (now, *queue_ids),
                )
                claimed = self._conn.execute(
                    f"""
                    SELECT * FROM task_queue
                    WHERE queue_id IN ({placeholders})
                    ORDER BY priority ASC, created_at ASC
                    """,
                    tuple(queue_ids),
                ).fetchall()
                self._conn.execute("COMMIT")
                return [self._row_to_queue_item(r) for r in claimed]
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def ack(self, queue_id: str) -> None:
        """Mark a queued/in_flight item as completed."""
        now = _utc_now_iso()
        with self._lock:
            cur = self._conn.execute(
                """
                UPDATE task_queue
                SET status = 'completed', lease_until = NULL, updated_at = ?
                WHERE queue_id = ?
                """,
                (now, queue_id),
            )
            if cur.rowcount == 0:
                raise KeyError(f"Queue item not found: {queue_id}")

    def nack_with_backoff(
        self,
        queue_id: str,
        error: str,
        base_delay_sec: float = 1.0,
        max_attempts: int = 3,
    ) -> dict[str, Any]:
        """Increment attempt_count and requeue with exponential backoff, or move to dead_letter."""
        now_dt = _utc_now()
        now = _format_utc(now_dt)

        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._conn.execute(
                    "SELECT * FROM task_queue WHERE queue_id = ?",
                    (queue_id,),
                ).fetchone()
                if row is None:
                    self._conn.execute("COMMIT")
                    raise KeyError(f"Queue item not found: {queue_id}")

                new_attempt = int(row["attempt_count"]) + 1
                if new_attempt >= int(max_attempts):
                    new_status = "dead_letter"
                    available_at = row["available_at"]
                else:
                    new_status = "queued"
                    delay_sec = max(0.0, float(base_delay_sec)) * (2 ** (new_attempt - 1))
                    available_at = _format_utc(now_dt + timedelta(seconds=delay_sec))

                self._conn.execute(
                    """
                    UPDATE task_queue
                    SET status = ?,
                        attempt_count = ?,
                        last_error = ?,
                        available_at = ?,
                        claimed_by = NULL,
                        claim_token = NULL,
                        claimed_at = NULL,
                        lease_until = NULL,
                        updated_at = ?
                    WHERE queue_id = ?
                    """,
                    (new_status, new_attempt, str(error), available_at, now, queue_id),
                )
                updated = self._conn.execute(
                    "SELECT * FROM task_queue WHERE queue_id = ?",
                    (queue_id,),
                ).fetchone()
                self._conn.execute("COMMIT")
                assert updated is not None
                return self._row_to_queue_item(updated)
            except KeyError:
                raise
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def recover_in_flight(self) -> int:
        """Reset all in_flight items back to queued for crash recovery."""
        now = _utc_now_iso()
        with self._lock:
            cur = self._conn.execute(
                """
                UPDATE task_queue
                SET status = 'queued',
                    claimed_by = NULL,
                    claim_token = NULL,
                    claimed_at = NULL,
                    lease_until = NULL,
                    available_at = ?,
                    updated_at = ?
                WHERE status IN ('in_flight', 'claimed', 'running')
                """,
                (now, now),
            )
            return int(cur.rowcount)

    def get_queue_stats(self) -> dict[str, int]:
        """Return item counts grouped by queue status."""
        stats = {
            "queued": 0,
            "in_flight": 0,
            "completed": 0,
            "dead_letter": 0,
        }
        with self._lock:
            rows = self._conn.execute(
                "SELECT status, COUNT(*) AS cnt FROM task_queue GROUP BY status"
            ).fetchall()
            for row in rows:
                status = str(row["status"])
                cnt = int(row["cnt"])
                if status in {"pending", "queued"}:
                    stats["queued"] += cnt
                elif status in {"claimed", "running", "in_flight"}:
                    stats["in_flight"] += cnt
                elif status in stats:
                    stats[status] += cnt
            return stats

    # ------------------------------------------------------------------
    # Integration Outbox (Mission B lease-based)
    # ------------------------------------------------------------------

    def enqueue_outbox_event(
        self,
        destination: str,
        event_type: str,
        task_id: str,
        idempotency_key: str = "",
        payload: dict[str, Any] | str | None = None,
        max_attempts: int = 5,
    ) -> str:
        """Insert an integration_outbox event idempotently on non-empty idempotency_key."""
        now = _utc_now_iso()
        norm_key = idempotency_key or None
        payload_json = _serialize_payload(payload)
        bounded_max_attempts = max(1, int(max_attempts))

        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                if norm_key is not None:
                    existing = self._conn.execute(
                        "SELECT event_id FROM integration_outbox WHERE idempotency_key = ?",
                        (norm_key,),
                    ).fetchone()
                    if existing is not None:
                        self._conn.execute("COMMIT")
                        return str(existing["event_id"])

                event_id = f"obx-{uuid.uuid4().hex[:16]}"
                self._conn.execute(
                    """
                    INSERT INTO integration_outbox (
                        event_id, destination, event_type, task_id,
                        idempotency_key, payload_json, status,
                        attempt_count, max_attempts, last_error,
                        created_at, updated_at, delivered_at
                    ) VALUES (?, ?, ?, ?, ?, ?, 'pending', 0, ?, NULL, ?, ?, NULL)
                    """,
                    (
                        event_id,
                        destination,
                        event_type,
                        task_id,
                        norm_key,
                        payload_json,
                        bounded_max_attempts,
                        now,
                        now,
                    ),
                )
                self._conn.execute("COMMIT")
                return event_id
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def claim_next_outbox_event(
        self,
        worker_id: str,
        lease_sec: float = 30.0,
    ) -> OutboxEventRecord | None:
        """Atomically claim the next ready outbox event with a worker lease."""
        now_dt = _utc_now()
        now_iso = _format_utc(now_dt)
        lease_until_iso = _format_utc(now_dt + timedelta(seconds=max(0.0, float(lease_sec))))
        claim_token = uuid.uuid4().hex

        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._conn.execute(
                    """
                    SELECT * FROM integration_outbox
                    WHERE status = 'pending'
                      AND (next_retry_at IS NULL OR next_retry_at <= ?)
                    ORDER BY created_at ASC
                    LIMIT 1
                    """,
                    (now_iso,),
                ).fetchone()

                if row is None:
                    self._conn.execute("COMMIT")
                    return None

                self._conn.execute(
                    """
                    UPDATE integration_outbox
                    SET status = 'claimed',
                        claimed_by = ?,
                        claim_token = ?,
                        claimed_at = ?,
                        lease_until = ?,
                        updated_at = ?
                    WHERE event_id = ?
                    """,
                    (
                        worker_id,
                        claim_token,
                        now_iso,
                        lease_until_iso,
                        now_iso,
                        row["event_id"],
                    ),
                )
                claimed = self._conn.execute(
                    "SELECT * FROM integration_outbox WHERE event_id = ?",
                    (row["event_id"],),
                ).fetchone()
                self._conn.execute("COMMIT")
                assert claimed is not None
                return self._row_to_outbox_record(claimed)
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def renew_outbox_lease(
        self,
        event_id: str,
        claim_token: str,
        lease_sec: float = 30.0,
    ) -> bool:
        """Extend outbox event lease_until only if claim_token matches."""
        if not claim_token:
            return False
        now_dt = _utc_now()
        now_iso = _format_utc(now_dt)
        lease_until_iso = _format_utc(now_dt + timedelta(seconds=max(0.0, float(lease_sec))))
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                cur = self._conn.execute(
                    """
                    UPDATE integration_outbox
                    SET lease_until = ?, updated_at = ?
                    WHERE event_id = ?
                      AND claim_token = ?
                      AND status = 'claimed'
                    """,
                    (lease_until_iso, now_iso, event_id, claim_token),
                )
                self._conn.execute("COMMIT")
                return cur.rowcount > 0
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def ack_outbox_event(self, event_id: str, claim_token: str) -> bool:
        """Conditionally mark an outbox event delivered only if claim_token matches."""
        if not claim_token:
            return False
        now_iso = _utc_now_iso()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                cur = self._conn.execute(
                    """
                    UPDATE integration_outbox
                    SET status = 'delivered',
                        delivered_at = ?,
                        lease_until = NULL,
                        updated_at = ?
                    WHERE event_id = ?
                      AND claim_token = ?
                      AND status = 'claimed'
                    """,
                    (now_iso, now_iso, event_id, claim_token),
                )
                self._conn.execute("COMMIT")
                return cur.rowcount > 0
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def nack_outbox_event(
        self,
        event_id: str,
        claim_token: str,
        error: str,
        backoff_sec: float | None = None,
    ) -> str:
        """Conditionally nack an outbox event; returns 'requeued', 'dead_letter', or 'not_owner'."""
        if not claim_token:
            return "not_owner"
        now_dt = _utc_now()
        now_iso = _format_utc(now_dt)

        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._conn.execute(
                    """
                    SELECT * FROM integration_outbox
                    WHERE event_id = ?
                      AND claim_token = ?
                      AND status = 'claimed'
                    """,
                    (event_id, claim_token),
                ).fetchone()

                if row is None:
                    self._conn.execute("COMMIT")
                    return "not_owner"

                new_attempt = int(row["attempt_count"]) + 1
                max_attempts = int(row["max_attempts"]) if row["max_attempts"] is not None else 5

                if new_attempt >= max_attempts:
                    new_status = "dead_letter"
                    next_retry_at = None
                    outcome = "dead_letter"
                else:
                    new_status = "pending"
                    delay_sec = (
                        max(0.0, float(backoff_sec))
                        if backoff_sec is not None
                        else float(2 ** (new_attempt - 1))
                    )
                    next_retry_at = _format_utc(now_dt + timedelta(seconds=delay_sec))
                    outcome = "requeued"

                self._conn.execute(
                    """
                    UPDATE integration_outbox
                    SET status = ?,
                        attempt_count = ?,
                        last_error = ?,
                        next_retry_at = ?,
                        claimed_by = NULL,
                        claim_token = NULL,
                        claimed_at = NULL,
                        lease_until = NULL,
                        updated_at = ?
                    WHERE event_id = ?
                    """,
                    (
                        new_status,
                        new_attempt,
                        str(error),
                        next_retry_at,
                        now_iso,
                        event_id,
                    ),
                )
                self._conn.execute("COMMIT")
                return outcome
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def recover_expired_outbox_leases(self, now: datetime | str | None = None) -> int:
        """Recover only outbox events whose lease_until < now."""
        cutoff_iso = _normalize_now_iso(now)
        updated_iso = _utc_now_iso()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                cur = self._conn.execute(
                    """
                    UPDATE integration_outbox
                    SET status = 'pending',
                        claimed_by = NULL,
                        claim_token = NULL,
                        claimed_at = NULL,
                        lease_until = NULL,
                        next_retry_at = NULL,
                        updated_at = ?
                    WHERE status = 'claimed'
                      AND lease_until IS NOT NULL
                      AND lease_until < ?
                    """,
                    (updated_iso, cutoff_iso),
                )
                self._conn.execute("COMMIT")
                return int(cur.rowcount)
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def get_integration_outbox_stats(self) -> dict[str, int]:
        """Return integration_outbox event counts grouped by status."""
        stats = {
            "pending": 0,
            "claimed": 0,
            "delivered": 0,
            "dead_letter": 0,
        }
        with self._lock:
            rows = self._conn.execute(
                "SELECT status, COUNT(*) AS cnt FROM integration_outbox GROUP BY status"
            ).fetchall()
            for row in rows:
                status = str(row["status"])
                if status in stats:
                    stats[status] = int(row["cnt"])
            return stats

    # ------------------------------------------------------------------
    # Legacy Outbox Events (Phase 3 backward-compatible)
    # ------------------------------------------------------------------

    def enqueue_outbox(
        self,
        destination: str,
        event_type: str,
        task_id: str,
        idempotency_key: str = "",
        payload: dict[str, Any] | str | None = None,
    ) -> str:
        """Insert a transactional outbox event idempotently on non-empty idempotency_key."""
        now = _utc_now_iso()
        norm_key = idempotency_key or None
        payload_json = _serialize_payload(payload)

        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                if norm_key is not None:
                    existing = self._conn.execute(
                        "SELECT outbox_id FROM outbox_events WHERE idempotency_key = ?",
                        (norm_key,),
                    ).fetchone()
                    if existing is not None:
                        self._conn.execute("COMMIT")
                        return str(existing["outbox_id"])

                outbox_id = f"obx-{uuid.uuid4().hex[:16]}"
                self._conn.execute(
                    """
                    INSERT INTO outbox_events (
                        outbox_id, destination, event_type, task_id,
                        idempotency_key, payload_json, status, retry_count,
                        last_error, created_at, updated_at, delivered_at
                    ) VALUES (?, ?, ?, ?, ?, ?, 'pending', 0, NULL, ?, ?, NULL)
                    """,
                    (
                        outbox_id,
                        destination,
                        event_type,
                        task_id,
                        norm_key,
                        payload_json,
                        now,
                        now,
                    ),
                )
                self._conn.execute("COMMIT")
                return outbox_id
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def claim_pending_outbox(self, limit: int = 20) -> list[dict[str, Any]]:
        """Atomically claim pending outbox events for delivery."""
        if limit <= 0:
            return []

        now = _utc_now_iso()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                rows = self._conn.execute(
                    """
                    SELECT * FROM outbox_events
                    WHERE status = 'pending'
                    ORDER BY created_at ASC
                    LIMIT ?
                    """,
                    (int(limit),),
                ).fetchall()

                if not rows:
                    self._conn.execute("COMMIT")
                    return []

                outbox_ids = [row["outbox_id"] for row in rows]
                placeholders = ",".join("?" for _ in outbox_ids)
                self._conn.execute(
                    f"""
                    UPDATE outbox_events
                    SET status = 'in_flight', updated_at = ?
                    WHERE outbox_id IN ({placeholders})
                    """,
                    (now, *outbox_ids),
                )
                claimed = self._conn.execute(
                    f"""
                    SELECT * FROM outbox_events
                    WHERE outbox_id IN ({placeholders})
                    ORDER BY created_at ASC
                    """,
                    tuple(outbox_ids),
                ).fetchall()
                self._conn.execute("COMMIT")
                return [self._row_to_outbox_item(r) for r in claimed]
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def mark_outbox_delivered(self, outbox_id: str) -> None:
        """Mark an outbox event as delivered."""
        now = _utc_now_iso()
        with self._lock:
            cur = self._conn.execute(
                """
                UPDATE outbox_events
                SET status = 'delivered', delivered_at = ?, updated_at = ?
                WHERE outbox_id = ?
                """,
                (now, now, outbox_id),
            )
            if cur.rowcount == 0:
                raise KeyError(f"Outbox event not found: {outbox_id}")

    def mark_outbox_failed(
        self,
        outbox_id: str,
        error: str,
        max_retries: int = 3,
    ) -> dict[str, Any]:
        """Increment retry_count and either return event to pending or mark as failed."""
        now = _utc_now_iso()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._conn.execute(
                    "SELECT * FROM outbox_events WHERE outbox_id = ?",
                    (outbox_id,),
                ).fetchone()
                if row is None:
                    self._conn.execute("COMMIT")
                    raise KeyError(f"Outbox event not found: {outbox_id}")

                new_retry = int(row["retry_count"]) + 1
                new_status = "failed" if new_retry >= int(max_retries) else "pending"

                self._conn.execute(
                    """
                    UPDATE outbox_events
                    SET status = ?, retry_count = ?, last_error = ?, updated_at = ?
                    WHERE outbox_id = ?
                    """,
                    (new_status, new_retry, str(error), now, outbox_id),
                )
                updated = self._conn.execute(
                    "SELECT * FROM outbox_events WHERE outbox_id = ?",
                    (outbox_id,),
                ).fetchone()
                self._conn.execute("COMMIT")
                assert updated is not None
                return self._row_to_outbox_item(updated)
            except KeyError:
                raise
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def get_outbox_stats(self) -> dict[str, int]:
        """Return outbox event counts grouped by status."""
        stats = {
            "pending": 0,
            "in_flight": 0,
            "delivered": 0,
            "failed": 0,
        }
        with self._lock:
            rows = self._conn.execute(
                "SELECT status, COUNT(*) AS cnt FROM outbox_events GROUP BY status"
            ).fetchall()
            for row in rows:
                status = str(row["status"])
                if status in stats:
                    stats[status] = int(row["cnt"])
            return stats
