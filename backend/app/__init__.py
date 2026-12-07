"""FastAPI application factory and route registration."""

from __future__ import annotations

import os
import asyncio
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app import config, database
from app.routers import auth, calendar, chat, conversations, documents, integrations, memories, system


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
        allow_credentials=False,
        allow_methods=["GET", "POST", "PATCH", "PUT", "DELETE", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type"],
    )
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
