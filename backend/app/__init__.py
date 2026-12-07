"""FastAPI application factory and route registration."""

from __future__ import annotations

import os
import asyncio
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app import config, database
from app.routers import auth, calendar, chat, conversations, documents, integrations, memories, system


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


@asynccontextmanager
async def lifespan(application: FastAPI):
    database.init_db()
    config.UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    config.GENERATED_DIR.mkdir(parents=True, exist_ok=True)
    from app.services.rag import reindex_pending_documents

    # Existing documents are backfilled without delaying API startup.
    task = asyncio.create_task(asyncio.to_thread(reindex_pending_documents))
    application.state.document_reindex_task = task
    try:
        yield
    finally:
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
        auth,
        calendar,
        chat,
        conversations,
        documents,
        integrations,
        memories,
        system,
    ):
        application.include_router(route_module.router)
    return application


app = create_app()

__all__ = ["app", "create_app"]
