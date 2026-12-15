from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from pathlib import Path

import pytest
from anotherme_app_sdk import AppDatabase, Config, load_migrations
from diary_app.main import MIGRATIONS_DIR, build_app
from diary_app.transcription import TranscriptionError
from httpx import ASGITransport, AsyncClient

pytestmark = pytest.mark.anyio

#: What Core's reverse proxy adds after stripping any browser-supplied copy.
PROXY_HEADERS = {"x-anotherme-core-token": "proxy-token-not-secret"}


class FakeTranscriptionProvider:
    """In-memory transcriber that records every call; the external boundary in tests."""

    def __init__(
        self, text: str = "Transcribed words", language: str = "en", duration: float = 12.5
    ) -> None:
        self.text = text
        self.language = language
        self.duration = duration
        self.calls: list[tuple[str, str]] = []
        self.fail = False

    async def transcribe(self, audio_path: Path, model: str) -> dict:
        self.calls.append((str(audio_path), model))
        if self.fail:
            raise TranscriptionError("PROVIDER_FAILED")
        return {
            "text": self.text,
            "language": self.language,
            "duration_seconds": self.duration,
        }


@dataclass
class Diary:
    client: AsyncClient
    db: AppDatabase
    app: object
    transcriber: FakeTranscriptionProvider
    worker: object


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def make_config(tmp_path: Path) -> Config:
    return Config(
        app_id="io.anotherme.diary",
        core_url="http://core:8000",
        app_token="app-token-not-secret",
        proxy_token="proxy-token-not-secret",
        root_path="/apps/io.anotherme.diary/",
        data_dir=tmp_path,
    )


@pytest.fixture
async def diary(tmp_path: Path) -> AsyncIterator[Diary]:
    transcriber = FakeTranscriptionProvider()
    database = AppDatabase(tmp_path / "diary.db")
    app = build_app(
        config=make_config(tmp_path),
        db=database,
        static_dir=None,
        transcription_provider=transcriber,
        worker_enabled=False,
    )
    async with app.router.lifespan_context(app):
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://diary",
            headers=PROXY_HEADERS,
        ) as client:
            yield Diary(
                client=client,
                db=database,
                app=app,
                transcriber=transcriber,
                worker=app.state.diary_worker,
            )
    await database.close()


@pytest.fixture
async def client(diary: Diary) -> AsyncClient:
    return diary.client


@pytest.fixture
async def diary_factory(
    tmp_path: Path,
) -> AsyncIterator[Callable[..., object]]:
    running: list[tuple[AsyncClient, AppDatabase]] = []

    async def make(name: str, **kwargs: object) -> tuple[AsyncClient, object]:
        directory = tmp_path / name
        directory.mkdir()
        database = AppDatabase(directory / "diary.db")
        app = build_app(
            config=make_config(directory),
            db=database,
            static_dir=None,
            worker_enabled=False,
            **kwargs,
        )
        await database.migrate(load_migrations(MIGRATIONS_DIR))
        client = AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://diary",
            headers=PROXY_HEADERS,
        )
        await client.__aenter__()
        running.append((client, database))
        return client, app

    yield make
    for client, database in running:
        await client.__aexit__(None, None, None)
        await database.close()


def wav_bytes(payload: bytes = b"\x00" * 64) -> bytes:
    return b"RIFF" + (36 + len(payload)).to_bytes(4, "little") + b"WAVEfmt " + payload
