"""Composition root: build the Diary FastAPI app around the shared SDK shell."""

from __future__ import annotations

import json
import os
from contextlib import asynccontextmanager
from pathlib import Path

from anotherme_app_sdk import (
    AppDatabase,
    Config,
    CoreClient,
    create_app as sdk_create_app,
    load_migrations,
    ui_config_router,
)
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from .api import build_router
from .audio import MAX_AUDIO_BYTES
from .core_client import DiaryCore
from .extraction import CoreExtractionProvider
from .mcp_tools import create_diary_mcp
from .repository import DiaryRepository
from .service import DiaryError, DiaryService
from .transcription import (
    TranscriptionProvider,
    TranscriptionWorker,
    provider_from_env,
)

DEFAULT_STATIC_DIR = Path("/app/static")
MIGRATIONS_DIR = Path(__file__).resolve().parent.parent / "migrations"
VIEWS = ("entries", "private")


def _diary_error_handler(_request: Request, exc: DiaryError) -> JSONResponse:
    return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail()})


def _env_handoff_tools() -> list[dict[str, str]]:
    raw = os.environ.get("DIARY_HANDOFF_ALLOWED_TOOLS")
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
    except ValueError:
        return []
    if not isinstance(parsed, list):
        return []
    tools: list[dict[str, str]] = []
    for item in parsed[:16]:
        if (
            isinstance(item, dict)
            and isinstance(item.get("app_id"), str)
            and isinstance(item.get("tool_name"), str)
        ):
            tools.append({"app_id": item["app_id"], "tool_name": item["tool_name"]})
    return tools


def _default_extraction_provider(config: Config) -> CoreExtractionProvider | None:
    model = os.environ.get("DIARY_EXTRACTION_MODEL")
    if not model:
        return None
    return CoreExtractionProvider(CoreClient(config), model=model)


def build_app(
    *,
    config: Config | None = None,
    db: AppDatabase | None = None,
    static_dir: str | Path | None = DEFAULT_STATIC_DIR,
    transcription_provider: TranscriptionProvider | None = None,
    worker_enabled: bool = True,
    poll_seconds: float = 2.0,
    max_audio_bytes: int = MAX_AUDIO_BYTES,
    extraction_provider: CoreExtractionProvider | None = None,
    core: DiaryCore | None = None,
    handoff_allowed_tools: list[dict[str, str]] | None = None,
) -> FastAPI:
    resolved = config if config is not None else Config.from_env()
    database = db if db is not None else AppDatabase(resolved.data_dir / "diary.db")
    repository = DiaryRepository(database)
    diary_core = core if core is not None else DiaryCore(resolved)
    extraction = (
        extraction_provider
        if extraction_provider is not None
        else _default_extraction_provider(resolved)
    )
    service = DiaryService(
        repository,
        data_dir=resolved.data_dir,
        max_audio_bytes=max_audio_bytes,
        extraction_provider=extraction,
        core=diary_core,
        handoff_allowed_tools=(
            handoff_allowed_tools
            if handoff_allowed_tools is not None
            else _env_handoff_tools()
        ),
    )
    provider = (
        transcription_provider
        if transcription_provider is not None
        else provider_from_env(diary_core)
    )
    worker = TranscriptionWorker(
        repository,
        provider,
        resolved.data_dir / "audio",
        poll_seconds=poll_seconds,
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        await database.migrate(load_migrations(MIGRATIONS_DIR))
        if worker_enabled:
            await worker.start()
        try:
            yield
        finally:
            await worker.stop()

    app = sdk_create_app(
        "AnotherMe Diary",
        config=resolved,
        routes=(
            build_router(service, resolved, database),
            ui_config_router(resolved, VIEWS),
        ),
        mcp_factory=lambda: create_diary_mcp(service),
        db=database,
        lifespan=lifespan,
        static_dir=static_dir,
    )
    app.state.diary_worker = worker
    app.state.diary_service = service
    app.add_exception_handler(DiaryError, _diary_error_handler)
    return app


def create_app() -> FastAPI:
    """Uvicorn factory used by the production image."""
    return build_app()
