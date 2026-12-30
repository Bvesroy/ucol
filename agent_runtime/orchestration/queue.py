"""Durable SQLite task queue and transactional outbox for Phase 3 orchestration."""

from __future__ import annotations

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


class DurableTaskQueue:
    """Thread-safe SQLite-backed durable task queue and transactional outbox."""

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

    def __enter__(self) -> DurableTaskQueue:
        self.init_db()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def init_db(self) -> None:
        """Create task_queue and outbox_events tables and indexes if they do not exist."""
        with self._lock:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS task_queue (
                    queue_id TEXT PRIMARY KEY,
                    task_id TEXT NOT NULL,
                    subtask_id TEXT NOT NULL DEFAULT '',
                    priority INTEGER NOT NULL DEFAULT 100,
                    status TEXT NOT NULL DEFAULT 'queued'
                        CHECK (status IN ('queued', 'in_flight', 'completed', 'dead_letter')),
                    attempt_count INTEGER NOT NULL DEFAULT 0,
                    idempotency_key TEXT UNIQUE,
                    payload_json TEXT NOT NULL DEFAULT '{}',
                    last_error TEXT,
                    available_at TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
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

                CREATE INDEX IF NOT EXISTS idx_task_queue_ready
                    ON task_queue (status, available_at, priority, created_at);
                CREATE INDEX IF NOT EXISTS idx_task_queue_task_id
                    ON task_queue (task_id);
                CREATE INDEX IF NOT EXISTS idx_outbox_events_status
                    ON outbox_events (status, created_at);
                CREATE INDEX IF NOT EXISTS idx_outbox_events_task_id
                    ON outbox_events (task_id);
                """
            )
            self._conn.commit()

    def _row_to_queue_item(self, row: sqlite3.Row) -> dict[str, Any]:
        data = dict(row)
        data["payload"] = _deserialize_payload(data.get("payload_json"))
        return data

    def _row_to_outbox_item(self, row: sqlite3.Row) -> dict[str, Any]:
        data = dict(row)
        data["payload"] = _deserialize_payload(data.get("payload_json"))
        return data

    def enqueue(
        self,
        task_id: str,
        subtask_id: str = "",
        priority: int = 100,
        idempotency_key: str = "",
        payload: dict[str, Any] | str | None = None,
    ) -> str:
        """Enqueue a task item idempotently on non-empty idempotency_key and return queue_id."""
        now = _utc_now_iso()
        norm_key = idempotency_key or None
        payload_json = _serialize_payload(payload)

        with self._lock:
            if norm_key is not None:
                existing = self._conn.execute(
                    "SELECT queue_id FROM task_queue WHERE idempotency_key = ?",
                    (norm_key,),
                ).fetchone()
                if existing is not None:
                    return str(existing["queue_id"])

            queue_id = f"q-{uuid.uuid4().hex[:16]}"
            self._conn.execute(
                """
                INSERT INTO task_queue (
                    queue_id, task_id, subtask_id, priority, status,
                    attempt_count, idempotency_key, payload_json,
                    last_error, available_at, created_at, updated_at
                ) VALUES (?, ?, ?, ?, 'queued', 0, ?, ?, NULL, ?, ?, ?)
                """,
                (
                    queue_id,
                    task_id,
                    subtask_id,
                    int(priority),
                    norm_key,
                    payload_json,
                    now,
                    now,
                    now,
                ),
            )
            self._conn.commit()
            return queue_id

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
                    WHERE status = 'queued' AND available_at <= ?
                    ORDER BY priority ASC, created_at ASC
                    LIMIT ?
                    """,
                    (now, int(limit)),
                ).fetchall()

                if not rows:
                    self._conn.commit()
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
                self._conn.commit()
                return [self._row_to_queue_item(r) for r in claimed]
            except Exception:
                self._conn.rollback()
                raise

    def ack(self, queue_id: str) -> None:
        """Mark a queued/in_flight item as completed."""
        now = _utc_now_iso()
        with self._lock:
            cur = self._conn.execute(
                """
                UPDATE task_queue
                SET status = 'completed', updated_at = ?
                WHERE queue_id = ?
                """,
                (now, queue_id),
            )
            if cur.rowcount == 0:
                raise KeyError(f"Queue item not found: {queue_id}")
            self._conn.commit()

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
            row = self._conn.execute(
                "SELECT * FROM task_queue WHERE queue_id = ?",
                (queue_id,),
            ).fetchone()
            if row is None:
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
                    updated_at = ?
                WHERE queue_id = ?
                """,
                (new_status, new_attempt, str(error), available_at, now, queue_id),
            )
            self._conn.commit()
            updated = self._conn.execute(
                "SELECT * FROM task_queue WHERE queue_id = ?",
                (queue_id,),
            ).fetchone()
            assert updated is not None
            return self._row_to_queue_item(updated)

    def recover_in_flight(self) -> int:
        """Reset all in_flight items back to queued for crash recovery."""
        now = _utc_now_iso()
        with self._lock:
            cur = self._conn.execute(
                """
                UPDATE task_queue
                SET status = 'queued', available_at = ?, updated_at = ?
                WHERE status = 'in_flight'
                """,
                (now, now),
            )
            self._conn.commit()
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
                if status in stats:
                    stats[status] = int(row["cnt"])
            return stats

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
            if norm_key is not None:
                existing = self._conn.execute(
                    "SELECT outbox_id FROM outbox_events WHERE idempotency_key = ?",
                    (norm_key,),
                ).fetchone()
                if existing is not None:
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
            self._conn.commit()
            return outbox_id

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
                    self._conn.commit()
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
                self._conn.commit()
                return [self._row_to_outbox_item(r) for r in claimed]
            except Exception:
                self._conn.rollback()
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
            self._conn.commit()

    def mark_outbox_failed(
        self,
        outbox_id: str,
        error: str,
        max_retries: int = 3,
    ) -> dict[str, Any]:
        """Increment retry_count and either return event to pending or mark as failed."""
        now = _utc_now_iso()
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM outbox_events WHERE outbox_id = ?",
                (outbox_id,),
            ).fetchone()
            if row is None:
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
            self._conn.commit()
            updated = self._conn.execute(
                "SELECT * FROM outbox_events WHERE outbox_id = ?",
                (outbox_id,),
            ).fetchone()
            assert updated is not None
            return self._row_to_outbox_item(updated)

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
