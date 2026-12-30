"""Composition root and background worker runtime for Phase 3.2A orchestration."""

from __future__ import annotations

import asyncio
import inspect
import logging
import uuid
from dataclasses import dataclass, field
from typing import Any

from agent_runtime.agents.lookup import LookupAgent
from agent_runtime.agents.planner import PlannerAgent
from agent_runtime.agents.schemas import ExecutionPlan
from agent_runtime.api_client.backend_client import BackendClient
from agent_runtime.config import AgentRuntimeSettings, redact_secrets
from agent_runtime.governance.permissions import PermissionManager, RateLimiter
from agent_runtime.integrations.github_delivery import GitHubDeliveryManager
from agent_runtime.integrations.n8n import N8nClient
from agent_runtime.integrations.outbox_dispatcher import OutboxDispatcher
from agent_runtime.integrations.plane import PlaneClient
from agent_runtime.model_router.router import ModelRouter
from agent_runtime.orchestration.dag import DependencyGraphEngine
from agent_runtime.orchestration.executor import ExecutionOrchestrator
from agent_runtime.orchestration.multi_repo import MultiRepoCoordinator
from agent_runtime.orchestration.pipeline import TaskOrchestrationPipeline
from agent_runtime.orchestration.queue import DurableTaskQueue
from agent_runtime.orchestration.store import ExecutionStore
from agent_runtime.qa.verifier import IndependentQAAgent
from agent_runtime.workers.registry import WorkerRegistry
from telegram.handlers import TelegramHandlers

logger = logging.getLogger(__name__)

_TERMINAL_SUCCESS_STATUSES = frozenset({"succeeded", "completed", "cancelled"})


async def _maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


@dataclass
class ApplicationRuntime:
    """Single composition root holding runtime components and background loops."""

    settings: AgentRuntimeSettings
    backend_client: BackendClient
    pipeline: TaskOrchestrationPipeline
    store: ExecutionStore
    orchestrator: ExecutionOrchestrator
    task_queue: DurableTaskQueue
    multi_repo: MultiRepoCoordinator
    qa_agent: IndependentQAAgent
    github_delivery: GitHubDeliveryManager
    outbox_dispatcher: OutboxDispatcher
    telegram_handlers: TelegramHandlers
    worker_registry: WorkerRegistry
    rate_limiter: RateLimiter
    permission_manager: PermissionManager
    plane_client: PlaneClient | None = None
    n8n_client: N8nClient | None = None
    worker_id: str = field(default_factory=lambda: f"worker-{uuid.uuid4().hex[:8]}")

    _stop_event: asyncio.Event | None = field(default=None, init=False, repr=False)
    _worker_task: asyncio.Task[None] | None = field(default=None, init=False, repr=False)
    _outbox_task: asyncio.Task[None] | None = field(default=None, init=False, repr=False)
    _in_flight_tasks: set[asyncio.Task[None]] = field(
        default_factory=set, init=False, repr=False
    )
    _started: bool = field(default=False, init=False, repr=False)

    async def start(self) -> None:
        """Recover expired leases and start background worker & outbox loops."""
        if self._started:
            return

        self.store.init_db()
        self.task_queue.init_db()

        recovered_tasks = self.task_queue.recover_expired_leases()
        recovered_outbox = self.task_queue.recover_expired_outbox_leases()
        if recovered_tasks or recovered_outbox:
            logger.info(
                "Recovered expired leases on startup: tasks=%d outbox=%d",
                recovered_tasks,
                recovered_outbox,
            )

        self._stop_event = asyncio.Event()
        self._started = True
        self._worker_task = asyncio.create_task(
            self._worker_loop(), name=f"{self.worker_id}-queue-loop"
        )
        self._outbox_task = asyncio.create_task(
            self._outbox_loop(), name=f"{self.worker_id}-outbox-loop"
        )
        logger.info("ApplicationRuntime started (worker_id=%s)", self.worker_id)

    async def stop(self, timeout: float = 10.0) -> None:
        """Stop claiming new work, wait for in-flight tasks, and close resources."""
        if self._stop_event is not None:
            self._stop_event.set()

        loop_tasks = [
            t for t in (self._worker_task, self._outbox_task) if t is not None and not t.done()
        ]
        if loop_tasks:
            done, pending = await asyncio.wait(loop_tasks, timeout=timeout)
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)

        in_flight = [t for t in self._in_flight_tasks if not t.done()]
        if in_flight:
            done, pending = await asyncio.wait(in_flight, timeout=timeout)
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)

        self._worker_task = None
        self._outbox_task = None
        self._started = False

        await self._close_resources()
        logger.info("ApplicationRuntime stopped (worker_id=%s)", self.worker_id)

    async def _close_resources(self) -> None:
        for client in (self.plane_client, self.n8n_client, self.backend_client):
            if client is not None and hasattr(client, "aclose"):
                try:
                    await _maybe_await(client.aclose())
                except Exception as exc:
                    logger.warning(
                        "Error closing client %s: %s",
                        type(client).__name__,
                        redact_secrets(str(exc), self.settings),
                    )
        for resource in (self.store, self.task_queue):
            if resource is not None and hasattr(resource, "close"):
                try:
                    resource.close()
                except Exception as exc:
                    logger.warning(
                        "Error closing %s: %s",
                        type(resource).__name__,
                        redact_secrets(str(exc), self.settings),
                    )

    async def process_next_task(self) -> bool:
        """Claim and execute at most one queued task; return True if a task was processed."""
        claimed = self.task_queue.claim_next_task(
            self.worker_id,
            lease_sec=self.settings.queue_lease_seconds,
        )
        if claimed is None:
            return False

        await self._execute_claimed_task(claimed)
        return True

    async def _execute_claimed_task(self, claimed: Any) -> None:
        task_id = claimed.task_id
        claim_token = claimed.claim_token
        payload = claimed.payload if isinstance(claimed.payload, dict) else {}
        owner_user_id = str(
            payload.get("owner_user_id")
            or payload.get("external_user_id")
            or "system"
        )
        raw_plan = payload.get("plan")
        plan: ExecutionPlan | None = None
        if isinstance(raw_plan, ExecutionPlan):
            plan = raw_plan
        elif isinstance(raw_plan, dict):
            try:
                plan = ExecutionPlan.model_validate(raw_plan)
            except Exception:
                plan = None

        heartbeat_task: asyncio.Task[None] | None = None
        try:
            if claim_token:
                self.task_queue.mark_task_running(task_id, claim_token)
                heartbeat_task = asyncio.create_task(
                    self._lease_heartbeat_loop(task_id, claim_token),
                    name=f"{self.worker_id}-lease-{task_id}",
                )

            try:
                result = await self.orchestrator.start_execution(
                    task_id=task_id,
                    owner_user_id=owner_user_id,
                    plan=plan,
                )
            finally:
                if heartbeat_task is not None:
                    heartbeat_task.cancel()
                    await asyncio.gather(heartbeat_task, return_exceptions=True)
            status = str(
                result.get("status", "") if isinstance(result, dict) else ""
            ).strip().lower()

            if status in _TERMINAL_SUCCESS_STATUSES:
                self._enqueue_terminal_outbox(task_id, status, result)
                if claim_token:
                    self.task_queue.ack_task(task_id, claim_token)
            else:
                error_detail = (
                    str(result.get("error") or f"Execution ended with status={status}")
                    if isinstance(result, dict)
                    else f"Execution ended with status={status}"
                )
                safe_error = redact_secrets(error_detail, self.settings)
                self._enqueue_terminal_outbox(task_id, status or "failed", {"error": safe_error})
                if claim_token:
                    self.task_queue.nack_task(task_id, claim_token, error=safe_error)
        except Exception as exc:
            safe_error = redact_secrets(str(exc), self.settings)
            logger.exception("Worker execution failed for task_id=%s: %s", task_id, safe_error)
            if claim_token:
                try:
                    self.task_queue.nack_task(task_id, claim_token, error=safe_error)
                except Exception as nack_exc:
                    logger.warning(
                        "Failed to nack task_id=%s: %s",
                        task_id,
                        redact_secrets(str(nack_exc), self.settings),
                    )

    async def _lease_heartbeat_loop(
        self,
        task_id: str,
        claim_token: str,
    ) -> None:
        """Periodically renew the queue lease while a claimed task is executing."""
        lease_sec = max(0.1, float(self.settings.queue_lease_seconds))
        interval = max(0.05, min(lease_sec / 3.0, 10.0))
        while True:
            await asyncio.sleep(interval)
            renewed = self.task_queue.renew_lease(
                task_id,
                claim_token,
                lease_sec=lease_sec,
            )
            if not renewed:
                logger.warning(
                    "Lost lease ownership during heartbeat for task_id=%s",
                    task_id,
                )
                return

    def _enqueue_terminal_outbox(
        self,
        task_id: str,
        status: str,
        result: Any,
    ) -> None:
        event_type = "task_completed" if status in {"succeeded", "completed"} else "task_failed"
        payload = {
            "task_id": task_id,
            "status": status,
            "summary": result.get("summary") if isinstance(result, dict) else None,
        }
        try:
            self.task_queue.enqueue_outbox_event(
                destination="all",
                event_type=event_type,
                task_id=task_id,
                idempotency_key=f"outbox:{event_type}:{task_id}:{status}",
                payload=payload,
                max_attempts=max(1, self.settings.outbox_max_retries),
            )
        except Exception as exc:
            logger.warning(
                "Failed to enqueue terminal outbox event for task_id=%s: %s",
                task_id,
                redact_secrets(str(exc), self.settings),
            )

    async def _worker_loop(self) -> None:
        assert self._stop_event is not None
        semaphore = asyncio.Semaphore(max(1, self.settings.max_concurrent_runs))
        poll_interval = max(0.05, self.settings.queue_poll_interval_sec)

        while not self._stop_event.is_set():
            try:
                await semaphore.acquire()
                if self._stop_event.is_set():
                    semaphore.release()
                    break

                claimed = self.task_queue.claim_next_task(
                    self.worker_id,
                    lease_sec=self.settings.queue_lease_seconds,
                )
                if claimed is None:
                    semaphore.release()
                    await self._wait_or_stop(poll_interval)
                    continue

                async def _run_and_release(item: Any) -> None:
                    try:
                        await self._execute_claimed_task(item)
                    finally:
                        semaphore.release()

                task = asyncio.create_task(
                    _run_and_release(claimed),
                    name=f"{self.worker_id}-task-{claimed.task_id}",
                )
                self._in_flight_tasks.add(task)
                task.add_done_callback(self._in_flight_tasks.discard)
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.warning(
                    "Worker loop error: %s",
                    redact_secrets(str(exc), self.settings),
                )
                await self._wait_or_stop(poll_interval)

    async def _outbox_loop(self) -> None:
        assert self._stop_event is not None
        poll_interval = max(0.05, self.settings.queue_poll_interval_sec)

        while not self._stop_event.is_set():
            try:
                await self.outbox_dispatcher.dispatch_once()
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.warning(
                    "Outbox loop error: %s",
                    redact_secrets(str(exc), self.settings),
                )
            await self._wait_or_stop(poll_interval)

    async def _wait_or_stop(self, seconds: float) -> None:
        if self._stop_event is None:
            await asyncio.sleep(seconds)
            return
        try:
            await asyncio.wait_for(self._stop_event.wait(), timeout=seconds)
        except asyncio.TimeoutError:
            pass


def build_application_runtime(
    settings: AgentRuntimeSettings,
    *,
    backend_client: BackendClient | None = None,
    pipeline: TaskOrchestrationPipeline | None = None,
    store: ExecutionStore | None = None,
    orchestrator: ExecutionOrchestrator | None = None,
    task_queue: DurableTaskQueue | None = None,
    multi_repo: MultiRepoCoordinator | None = None,
    qa_agent: IndependentQAAgent | None = None,
    github_delivery: GitHubDeliveryManager | None = None,
    outbox_dispatcher: OutboxDispatcher | None = None,
    worker_registry: WorkerRegistry | None = None,
    rate_limiter: RateLimiter | None = None,
    permission_manager: PermissionManager | None = None,
    plane_client: PlaneClient | None = None,
    n8n_client: N8nClient | None = None,
    worker_id: str | None = None,
) -> ApplicationRuntime:
    """Construct and wire the complete Phase 3.2A ApplicationRuntime."""
    resolved_backend = backend_client or BackendClient(
        base_url=settings.backend_url,
        internal_api_token=settings.internal_api_token,
        timeout=settings.request_timeout_seconds,
        max_retries=settings.max_retries,
    )
    resolved_store = store or ExecutionStore(settings.orchestrator_db_path)
    resolved_store.init_db()

    resolved_queue = task_queue or DurableTaskQueue(settings.queue_db_path)
    resolved_queue.init_db()

    resolved_permission_manager = permission_manager or PermissionManager()
    resolved_rate_limiter = rate_limiter or RateLimiter(
        rate_limit_per_minute=settings.rate_limit_per_minute
    )
    resolved_worker_registry = worker_registry or WorkerRegistry()
    resolved_multi_repo = multi_repo or MultiRepoCoordinator()
    resolved_qa = qa_agent or IndependentQAAgent()
    resolved_github_delivery = github_delivery or GitHubDeliveryManager(
        permission_manager=resolved_permission_manager
    )

    resolved_plane = plane_client
    if resolved_plane is None and (settings.plane_enabled or (settings.plane_api_url and settings.plane_api_token)):
        resolved_plane = PlaneClient(
            base_url=settings.plane_api_url,
            api_token=settings.plane_api_token,
            workspace_slug=settings.plane_workspace_slug,
            project_id=settings.plane_project_id,
            settings=settings,
        )

    resolved_n8n = n8n_client
    if resolved_n8n is None and (settings.n8n_enabled or settings.n8n_webhook_url):
        resolved_n8n = N8nClient(
            webhook_url=settings.n8n_webhook_url,
            api_key=settings.n8n_api_key,
            settings=settings,
        )

    resolved_outbox = outbox_dispatcher or OutboxDispatcher(
        queue=resolved_queue,
        plane_client=resolved_plane,
        n8n_client=resolved_n8n,
        lease_sec=settings.outbox_lease_seconds,
        settings=settings,
    )

    if orchestrator is not None:
        resolved_orchestrator = orchestrator
    else:
        orch_kwargs: dict[str, Any] = {
            "settings": settings,
            "backend_client": resolved_backend,
            "store": resolved_store,
            "dag_engine": DependencyGraphEngine(),
            "worker_registry": resolved_worker_registry,
            "permission_manager": resolved_permission_manager,
            "qa_agent": resolved_qa,
        }
        sig_params = inspect.signature(ExecutionOrchestrator.__init__).parameters
        if "multi_repo" in sig_params:
            orch_kwargs["multi_repo"] = resolved_multi_repo
        resolved_orchestrator = ExecutionOrchestrator(**orch_kwargs)

    if pipeline is not None:
        resolved_pipeline = pipeline
    else:
        router = ModelRouter(settings)
        planner = PlannerAgent(
            router=router,
            max_correction_attempts=settings.max_json_correction_attempts,
        )
        lookup = LookupAgent(
            router=router,
            max_correction_attempts=settings.max_json_correction_attempts,
        )
        resolved_pipeline = TaskOrchestrationPipeline(
            settings=settings,
            backend_client=resolved_backend,
            planner=planner,
            lookup=lookup,
            queue=resolved_queue,
        )

    resolved_handlers = TelegramHandlers(
        settings=settings,
        backend_client=resolved_backend,
        pipeline=resolved_pipeline,
        orchestrator=resolved_orchestrator,
        worker_registry=resolved_worker_registry,
        store=resolved_store,
        rate_limiter=resolved_rate_limiter,
        task_queue=resolved_queue,
        github_delivery=resolved_github_delivery,
        permission_manager=resolved_permission_manager,
    )

    runtime_kwargs: dict[str, Any] = {
        "settings": settings,
        "backend_client": resolved_backend,
        "pipeline": resolved_pipeline,
        "store": resolved_store,
        "orchestrator": resolved_orchestrator,
        "task_queue": resolved_queue,
        "multi_repo": resolved_multi_repo,
        "qa_agent": resolved_qa,
        "github_delivery": resolved_github_delivery,
        "outbox_dispatcher": resolved_outbox,
        "telegram_handlers": resolved_handlers,
        "worker_registry": resolved_worker_registry,
        "rate_limiter": resolved_rate_limiter,
        "permission_manager": resolved_permission_manager,
        "plane_client": resolved_plane,
        "n8n_client": resolved_n8n,
    }
    if worker_id is not None:
        runtime_kwargs["worker_id"] = worker_id

    return ApplicationRuntime(**runtime_kwargs)
