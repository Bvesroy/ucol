"""Telegram bot application builder and polling entrypoint."""

from __future__ import annotations

import logging
from typing import Any

from telegram.ext import (
    Application,
    ApplicationBuilder,
    CommandHandler,
    MessageHandler,
    PollAnswerHandler,
    filters,
)

from agent_runtime.agents.lookup import LookupAgent
from agent_runtime.agents.planner import PlannerAgent
from agent_runtime.api_client.backend_client import BackendClient
from agent_runtime.config import AgentRuntimeSettings, configure_logging, load_settings
from agent_runtime.model_router.router import ModelRouter
from agent_runtime.orchestration.pipeline import TaskOrchestrationPipeline
from telegram.handlers import TelegramHandlers

logger = logging.getLogger(__name__)


def build_application(
    settings: AgentRuntimeSettings,
    *,
    backend_client: BackendClient | None = None,
    pipeline: TaskOrchestrationPipeline | None = None,
    orchestrator: Any | None = None,
    worker_registry: Any | None = None,
    store: Any | None = None,
    rate_limiter: Any | None = None,
    task_queue: Any | None = None,
    github_delivery: Any | None = None,
) -> Application:
    """Build and configure the python-telegram-bot v20+ Application."""
    if not settings.telegram_bot_token:
        raise ValueError("TELEGRAM_BOT_TOKEN must be configured to start the Telegram bot.")

    resolved_backend_client = backend_client or BackendClient(settings)
    if pipeline is None:
        router = ModelRouter(settings)
        planner = PlannerAgent(router=router, settings=settings)
        lookup = LookupAgent(router=router, settings=settings)
        resolved_pipeline = TaskOrchestrationPipeline(
            settings=settings,
            backend_client=resolved_backend_client,
            planner=planner,
            lookup=lookup,
        )
    else:
        resolved_pipeline = pipeline

    handlers = TelegramHandlers(
        settings=settings,
        backend_client=resolved_backend_client,
        pipeline=resolved_pipeline,
        orchestrator=orchestrator,
        worker_registry=worker_registry,
        store=store,
        rate_limiter=rate_limiter,
        task_queue=task_queue,
        github_delivery=github_delivery,
    )

    async def _post_shutdown(_application: Application) -> None:
        await resolved_backend_client.aclose()

    application = (
        ApplicationBuilder()
        .token(settings.telegram_bot_token)
        .post_shutdown(_post_shutdown)
        .build()
    )

    # Phase 1 handlers
    application.add_handler(CommandHandler("start", handlers.start_command))
    application.add_handler(CommandHandler("help", handlers.help_command))
    application.add_handler(CommandHandler("status", handlers.status_command))
    application.add_handler(CommandHandler("recent", handlers.recent_command))

    # Phase 2 execution control handlers
    application.add_handler(CommandHandler("execute", handlers.execute_command))
    application.add_handler(CommandHandler("tasks", handlers.tasks_command))
    application.add_handler(CommandHandler("workers", handlers.workers_command))
    application.add_handler(CommandHandler("sandboxes", handlers.sandboxes_command))
    application.add_handler(CommandHandler("logs", handlers.logs_command))
    application.add_handler(CommandHandler("artifacts", handlers.artifacts_command))
    application.add_handler(CommandHandler("cancel", handlers.cancel_command))
    application.add_handler(CommandHandler("approve", handlers.approve_command))
    application.add_handler(CommandHandler("retry", handlers.retry_command))
    application.add_handler(PollAnswerHandler(handlers.poll_answer_handler))

    # Phase 3 multi-repo, queue, and GitHub publish handlers
    application.add_handler(CommandHandler("repos", handlers.repos_command))
    application.add_handler(CommandHandler("workspaces", handlers.workspaces_command))
    application.add_handler(CommandHandler("publish", handlers.publish_command))
    application.add_handler(CommandHandler("queue", handlers.queue_command))

    application.add_handler(
        MessageHandler(filters.TEXT & ~filters.COMMAND, handlers.text_message_handler)
    )
    application.add_handler(
        MessageHandler(filters.VOICE | filters.AUDIO, handlers.voice_message_handler)
    )

    return application


def main() -> None:
    """Load settings, configure logging, and start Telegram long polling."""
    settings = load_settings()
    configure_logging(settings=settings)
    logger.info("Starting Telegram gateway bot")
    application = build_application(settings)
    application.run_polling()


if __name__ == "__main__":
    main()
