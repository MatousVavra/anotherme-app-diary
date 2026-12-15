"""The Core transcription adapter: stored audio out, transcript fields back.

The transport is in memory; no test reaches Core or a speech provider.
"""

from __future__ import annotations

from pathlib import Path

import httpx2
import pytest

from diary_app.core_client import DiaryCore
from diary_app.transcription import (
    CoreTranscriptionProvider,
    FakeTranscriptionProvider,
    TranscriptionError,
    UnavailableTranscriptionProvider,
    provider_from_env,
)

from conftest import make_config

pytestmark = pytest.mark.anyio


class FakeCore:
    def __init__(self, *, answer: httpx2.Response | None = None) -> None:
        self.uploads: list[httpx2.Request] = []
        self.answer = answer

    def handler(self, request: httpx2.Request) -> httpx2.Response:
        self.uploads.append(request)
        if self.answer is not None:
            return self.answer
        return httpx2.Response(
            200,
            json={"text": "spoken words", "language": "en", "duration_seconds": 3.0},
        )

    def diary_core(self, config: object) -> DiaryCore:
        self.factory_kwargs: list[dict[str, object]] = []

        def factory(**kwargs: object) -> httpx2.AsyncClient:
            self.factory_kwargs.append(kwargs)
            return httpx2.AsyncClient(
                transport=httpx2.MockTransport(self.handler), **kwargs  # type: ignore[arg-type]
            )

        return DiaryCore(config, client_factory=factory)  # type: ignore[arg-type]


async def test_the_core_provider_uploads_the_stored_audio(tmp_path: Path) -> None:
    fake = FakeCore()
    audio = tmp_path / "clip.webm"
    audio.write_bytes(b"webm-bytes")

    result = await CoreTranscriptionProvider(fake.diary_core(make_config(tmp_path))).transcribe(
        audio, "anotherme-transcription"
    )

    assert result == {"text": "spoken words", "language": "en", "duration_seconds": 3.0}
    request = fake.uploads[0]
    assert request.url.path == "/internal/v1/audio/transcriptions"
    assert request.headers["authorization"].startswith("Bearer ")
    assert b"webm-bytes" in request.content
    assert b"anotherme-transcription" in request.content
    # A long transcription outlives the ordinary 30 s read; the upload must not give up early.
    assert fake.factory_kwargs[0]["timeout"].read == 300.0  # type: ignore[union-attr]


async def test_a_core_refusal_is_an_unavailable_transcription(tmp_path: Path) -> None:
    fake = FakeCore(answer=httpx2.Response(409, json={"detail": {"code": "SPEECH_NOT_CONFIGURED"}}))
    audio = tmp_path / "clip.webm"
    audio.write_bytes(b"webm-bytes")

    with pytest.raises(TranscriptionError) as caught:
        await CoreTranscriptionProvider(fake.diary_core(make_config(tmp_path))).transcribe(
            audio, "anotherme-transcription"
        )

    assert caught.value.code == "TRANSCRIPTION_UNAVAILABLE"


def test_the_fake_transcript_needs_the_schema_declared_names(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("DIARY_FAKE_TRANSCRIPT", "DIARY_ALLOW_FAKE_TRANSCRIPT"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("ANOTHERME_DIARY_FAKE_TRANSCRIPT", "aliased")
    monkeypatch.setenv("ANOTHERME_DIARY_ALLOW_FAKE_TRANSCRIPT", "1")
    assert isinstance(provider_from_env(None), UnavailableTranscriptionProvider)
    monkeypatch.setenv("DIARY_FAKE_TRANSCRIPT", "declared")
    monkeypatch.setenv("DIARY_ALLOW_FAKE_TRANSCRIPT", "1")
    assert isinstance(provider_from_env(None), FakeTranscriptionProvider)
