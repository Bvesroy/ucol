"""Outbox-connected dispatcher for Plane and n8n external integrations."""

from __future__ import annotations

import inspect
import json
import logging
from typing import Any

from agent_runtime.config import AgentRuntimeSettings, redact_secrets
from agent_runtime.integrations.n8n import N8nClient, N8nClientError
from agent_runtime.integrations.plane import PlaneClient, PlaneClientError

logger = logging.getLogger(__name__)


def _extract_field(item: Any, *keys: str, default: Any = None) -> Any:
    for key in keys:
        if isinstance(item, dict) and key in item and item[key] is not None:
            return item[key]
        if hasattr(item, key):
            val = getattr(item, key)
            if val is not None:
                return val
    return default


def _parse_payload(raw_payload: Any) -> dict[str, Any]:
    if isinstance(raw_payload, dict):
        return dict(raw_payload)
    if isinstance(raw_payload, str) and raw_payload.strip():
        try:
            parsed = json.loads(raw_payload)
            if isinstance(parsed, dict):
                return parsed
            return {"data": parsed}
        except ValueError:
            return {"raw": raw_payload}
    return {}


class OutboxDispatcher:
    """Claims durable outbox events and dispatches them to configured Plane/n8n clients."""

    def __init__(
        self,
        queue: Any,
        *,
        plane_client: PlaneClient | None = None,
        n8n_client: N8nClient | None = None,
        worker_id: str = "outbox-dispatcher",
        lease_sec: float = 30.0,
        settings: AgentRuntimeSettings | None = None,
    ) -> None:
        self._queue = queue
        self._plane_client = plane_client
        self._n8n_client = n8n_client
        self.worker_id = worker_id
        self.lease_sec = lease_sec
        self._settings = settings

    @property
    def destination_status(self) -> dict[str, str]:
        """Return configured vs disabled status for each integration destination."""
        return self.get_destination_status()

    def get_destination_status(self) -> dict[str, str]:
        """Report whether each outbox destination is configured or disabled."""
        plane_ok = bool(
            self._plane_client is not None
            and getattr(self._plane_client, "is_configured", False)
        )
        n8n_ok = bool(
            self._n8n_client is not None
            and getattr(self._n8n_client, "is_configured", False)
        )
        return {
            "plane": "configured" if plane_ok else "disabled",
            "n8n": "configured" if n8n_ok else "disabled",
        }

    def _redact(self, text: str) -> str:
        redacted = redact_secrets(text, self._settings)
        if self._plane_client is not None and hasattr(self._plane_client, "_redact"):
            redacted = self._plane_client._redact(redacted)
        if self._n8n_client is not None and hasattr(self._n8n_client, "_redact"):
            redacted = self._n8n_client._redact(redacted)
        return redacted

    async def _maybe_await(self, value: Any) -> Any:
        if inspect.isawaitable(value):
            return await value
        return value

    async def _dispatch_to_plane(
        self,
        *,
        event_type: str,
        task_id: str,
        payload: dict[str, Any],
        idempotency_key: str,
    ) -> dict[str, Any]:
        assert self._plane_client is not None
        issue_id = payload.get("issue_id") or payload.get("plane_issue_id")
        project_id = payload.get("project_id")
        metadata = payload.get("metadata") if isinstance(payload.get("metadata"), dict) else None

        if event_type in {"issue.comment", "watchdog.alert"} and issue_id:
            comment = str(
                payload.get("comment") or payload.get("message") or f"[{event_type}] {task_id}"
            )
            return await self._plane_client.add_comment(
                issue_id=str(issue_id),
                comment=comment,
                project_id=project_id,
                metadata=metadata,
                idempotency_key=idempotency_key,
            )

        if event_type in {"task.completed", "task.failed", "task.cancelled", "task.status"} or (
            "status" in payload and event_type not in {"task.started", "task.created"}
        ):
            status = str(payload.get("status") or event_type.split(".")[-1])
            summary = str(payload.get("summary") or payload.get("error") or "")
            return await self._plane_client.sync_task_status(
                task_id=task_id,
                status=status,
                issue_id=str(issue_id) if issue_id else None,
                project_id=project_id,
                summary=summary,
                metadata=metadata,
                idempotency_key=idempotency_key,
            )

        title = str(payload.get("title") or f"UCOL Task {task_id}")
        description = str(payload.get("description") or payload.get("summary") or "")
        state = payload.get("state") or payload.get("status")
        labels = payload.get("labels") if isinstance(payload.get("labels"), list) else None
        return await self._plane_client.create_or_update_issue(
            task_id=task_id,
            title=title,
            description=description,
            state=str(state) if state is not None else None,
            issue_id=str(issue_id) if issue_id else None,
            project_id=project_id,
            labels=labels,
            metadata=metadata,
            idempotency_key=idempotency_key,
        )

    async def _dispatch_to_n8n(
        self,
        *,
        event_type: str,
        task_id: str,
        payload: dict[str, Any],
        idempotency_key: str,
    ) -> dict[str, Any]:
        assert self._n8n_client is not None
        enriched_payload = dict(payload)
        if task_id and "task_id" not in enriched_payload:
            enriched_payload["task_id"] = task_id
        return await self._n8n_client.trigger_workflow(
            event_type,
            enriched_payload,
            idempotency_key=idempotency_key,
        )

    async def dispatch_once(self, *, max_events: int = 10) -> dict[str, Any]:
        """Claim and dispatch up to max_events pending outbox events."""
        claimed = 0
        delivered = 0
        failed = 0
        disabled = 0

        for _ in range(max(0, max_events)):
            event = await self._maybe_await(
                self._queue.claim_next_outbox_event(
                    self.worker_id, lease_sec=self.lease_sec
                )
            )
            if event is None:
                break

            claimed += 1
            event_id = str(_extract_field(event, "event_id", "outbox_id", default=""))
            claim_token = str(_extract_field(event, "claim_token", default=""))
            destination = str(_extract_field(event, "destination", default="")).strip().lower()
            event_type = str(_extract_field(event, "event_type", default="task.event"))
            task_id = str(_extract_field(event, "task_id", default=""))
            idempotency_key = str(
                _extract_field(event, "idempotency_key", default="")
                or f"obx-{event_id}"
            )
            raw_payload = _extract_field(event, "payload", "payload_json", default={})
            payload = _parse_payload(raw_payload)

            if destination == "plane":
                if self._plane_client is None or not self._plane_client.is_configured:
                    disabled += 1
                    await self._safe_nack(
                        event_id, claim_token, "Destination 'plane' is disabled"
                    )
                    continue
                try:
                    await self._dispatch_to_plane(
                        event_type=event_type,
                        task_id=task_id,
                        payload=payload,
                        idempotency_key=idempotency_key,
                    )
                    await self._safe_ack(event_id, claim_token)
                    delivered += 1
                except (PlaneClientError, Exception) as exc:
                    failed += 1
                    safe_err = self._redact(str(exc))
                    logger.warning(
                        "OutboxDispatcher failed plane event_id=%s: %s",
                        event_id,
                        safe_err,
                    )
                    await self._safe_nack(event_id, claim_token, safe_err)

            elif destination == "n8n":
                if self._n8n_client is None or not self._n8n_client.is_configured:
                    disabled += 1
                    await self._safe_nack(
                        event_id, claim_token, "Destination 'n8n' is disabled"
                    )
                    continue
                try:
                    await self._dispatch_to_n8n(
                        event_type=event_type,
                        task_id=task_id,
                        payload=payload,
                        idempotency_key=idempotency_key,
                    )
                    await self._safe_ack(event_id, claim_token)
                    delivered += 1
                except (N8nClientError, Exception) as exc:
                    failed += 1
                    safe_err = self._redact(str(exc))
                    logger.warning(
                        "OutboxDispatcher failed n8n event_id=%s: %s",
                        event_id,
                        safe_err,
                    )
                    await self._safe_nack(event_id, claim_token, safe_err)

            else:
                failed += 1
                await self._safe_nack(
                    event_id,
                    claim_token,
                    f"Unknown outbox destination: {destination!r}",
                )

        return {
            "claimed": claimed,
            "delivered": delivered,
            "failed": failed,
            "disabled": disabled,
            "destinations": self.get_destination_status(),
        }

    async def _safe_ack(self, event_id: str, claim_token: str) -> None:
        try:
            await self._maybe_await(
                self._queue.ack_outbox_event(event_id, claim_token)
            )
        except Exception as exc:
            logger.warning(
                "Failed to ack outbox event_id=%s: %s", event_id, self._redact(str(exc))
            )

    async def _safe_nack(self, event_id: str, claim_token: str, error: str) -> None:
        try:
            await self._maybe_await(
                self._queue.nack_outbox_event(event_id, claim_token, error)
            )
        except Exception as exc:
            logger.warning(
                "Failed to nack outbox event_id=%s: %s", event_id, self._redact(str(exc))
            )
