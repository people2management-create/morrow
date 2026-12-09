"""FastAPI application factory and route registration."""

from __future__ import annotations

import os
import asyncio
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app import config, database
from app.routers import (
    admin,
    auth,
    browser,
    calendar,
    chat,
    channels,
    conversations,
    documents,
    integrations,
    local_calendar,
    memories,
    memory_topics,
    mcp,
    push,
    schedules,
    subagents,
    system,
    tasks,
    vault,
)


class SecurityHeadersMiddleware:
    """Add response headers at ASGI send time without buffering streaming bodies."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "")
        if path.startswith("/api/"):
            csp_header = (
                b"content-security-policy",
                b"default-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'",
            )
        else:
            # Keep interactive FastAPI docs working while collecting CSP reports.
            csp_header = (
                b"content-security-policy-report-only",
                b"default-src 'self'; base-uri 'self'; object-src 'none'; frame-ancestors 'none'",
            )
        security_headers = [
            (b"x-content-type-options", b"nosniff"),
            (b"referrer-policy", b"strict-origin-when-cross-origin"),
            (b"x-frame-options", b"DENY"),
            csp_header,
        ]

        async def send_with_security_headers(message):
            if message["type"] == "http.response.start":
                existing = {key.lower() for key, _ in message.get("headers", [])}
                message["headers"] = list(message.get("headers", [])) + [
                    (key, value) for key, value in security_headers if key not in existing
                ]
            await send(message)

        await self.app(scope, receive, send_with_security_headers)


def _configure_morrow_logging() -> None:
    logger = logging.getLogger("morrow")
    if logger.handlers:
        return
    configured_level = logging.getLevelName(os.getenv("LOG_LEVEL", "INFO").strip().upper())
    level = configured_level if isinstance(configured_level, int) else logging.INFO
    handler = logging.StreamHandler()
    handler.setLevel(level)
    logger.addHandler(handler)
    logger.setLevel(level)
    logger.propagate = False


@asynccontextmanager
async def lifespan(application: FastAPI):
    _configure_morrow_logging()
    database.init_db()
    config.UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    config.GENERATED_DIR.mkdir(parents=True, exist_ok=True)
    from app.services.rag import (
        reindex_pending_documents,
        start_backfill_scheduler,
        stop_backfill_scheduler,
        vector_store_available,
    )

    scheduler_started = start_backfill_scheduler()
    from app.services.scheduler import start_scheduler, stop_scheduler
    schedule_started = start_scheduler()
    from app.services.background_tasks import recover_stale_tasks, resume_queued_tasks

    recover_stale_tasks(startup=True)
    resumed_tasks = resume_queued_tasks()
    if resumed_tasks:
        logging.getLogger("morrow.background_tasks").info(
            "resumed %s queued background task(s)", resumed_tasks
        )
    vector_available = vector_store_available()
    max_distance = config.rag_vector_max_distance()
    logging.getLogger("morrow.rag").info(
        "RAG startup: vector_store_available=%s embeddings_configured=%s max_distance=%s",
        vector_available,
        bool(config.embeddings_api_base()),
        "off" if max_distance is None else max_distance,
    )
    # Existing documents are backfilled without delaying API startup.
    task = asyncio.create_task(asyncio.to_thread(reindex_pending_documents))
    application.state.document_reindex_task = task
    application.state.rag_backfill_scheduler_started = scheduler_started
    try:
        yield
    finally:
        stop_backfill_scheduler()
        stop_scheduler()
        if not task.done():
            await task


def create_app() -> FastAPI:
    application = FastAPI(
        title="Personal Agent MVP API",
        version="0.1.0",
        lifespan=lifespan,
    )
    application.add_middleware(
        CORSMiddleware,
        allow_origins=os.getenv(
            "CORS_ORIGINS",
            "http://localhost:3000,http://127.0.0.1:3000",
        ).split(","),
        allow_credentials=True,
        allow_methods=["GET", "POST", "PATCH", "PUT", "DELETE", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type", "X-CSRF-Token"],
    )
    application.add_middleware(SecurityHeadersMiddleware)
    for route_module in (
        admin,
        auth,
        browser,
        calendar,
        chat,
        channels,
        conversations,
        documents,
        integrations,
        local_calendar,
        memories,
        memory_topics,
        mcp,
        push,
        schedules,
        subagents,
        system,
        vault,
        tasks,
    ):
        application.include_router(route_module.router)
    application.include_router(__import__("app.routers.voice", fromlist=["router"]).router)
    return application


app = create_app()

__all__ = ["app", "create_app"]
