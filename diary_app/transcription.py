"""The transcription boundary.

A provider is the only thing that may leave the process for audio. Nothing here reports
success it did not observe: with no configured service, transcription is explicitly
unavailable and the person enters the transcript manually. The fake provider is only for
development/test and requires an explicit opt-in in addition to its text.
"""

from __future__ import annotations

import asyncio
import os
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Callable, Protocol
from uuid import UUID

from .audio import ALLOWED_AUDIO
from .core_client import DiaryCore, HandoffError


class TranscriptionError(Exception):
    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(message or code)
        self.code = code
        self.message = message or code


class TranscriptionProvider(Protocol):
    async def transcribe(self, audio_path: Path, model: str) -> dict[str, Any]: ...


class UnavailableTranscriptionProvider:
    """The honest adapter while the platform has no transcription service."""

    async def transcribe(self, audio_path: Path, model: str) -> dict[str, Any]:
        raise TranscriptionError(
            "TRANSCRIPTION_UNAVAILABLE",
            "No transcription service is configured; enter the transcript manually",
        )


class FakeTranscriptionProvider:
    """Deterministic development/test provider; never chosen without an explicit opt-in."""

    def __init__(self, text: str, language: str = "en") -> None:
        self.text = text
        self.language = language

    async def transcribe(self, audio_path: Path, model: str) -> dict[str, Any]:
        return {
            "text": self.text,
            "language": self.language,
            "duration_seconds": None,
        }


class CoreTranscriptionProvider:
    """The real adapter: the stored recording goes to Core, whose configured model does the work.

    Core owns the provider key and the engine choice; this process only knows that an
    OpenAI-compatible transcription endpoint answered.
    """

    def __init__(self, core: DiaryCore) -> None:
        self.core = core

    async def transcribe(self, audio_path: Path, model: str) -> dict[str, Any]:
        suffix = audio_path.suffix.lstrip(".").lower()
        mime = next(
            (mime for mime, (extension, _) in ALLOWED_AUDIO.items() if extension == suffix), ""
        )
        if mime == "":
            raise TranscriptionError(
                "AUDIO_UNSUPPORTED", "The stored recording has no known audio type"
            )
        content = await asyncio.to_thread(audio_path.read_bytes)
        try:
            result = await self.core.transcribe_audio(
                filename=audio_path.name,
                content=content,
                content_type=mime,
                model=model,
            )
        except HandoffError as error:
            raise TranscriptionError(
                "TRANSCRIPTION_UNAVAILABLE"
                if error.code != "INVALID_RESPONSE"
                else "TRANSCRIPTION_FAILED",
                error.message,
            ) from error
        return {
            "text": result.get("text"),
            "language": result.get("language"),
            "duration_seconds": result.get("duration_seconds"),
        }


def provider_from_env(core: DiaryCore | None = None) -> TranscriptionProvider:
    fake_text = os.environ.get("DIARY_FAKE_TRANSCRIPT")
    allowed = os.environ.get("DIARY_ALLOW_FAKE_TRANSCRIPT")
    if fake_text and allowed == "1":
        return FakeTranscriptionProvider(fake_text)
    if core is not None:
        return CoreTranscriptionProvider(core)
    return UnavailableTranscriptionProvider()


class TranscriptionWorker:
    """Leases one queued (or expired-lease) job, transcribes it, applies the result once."""

    def __init__(
        self,
        repository: Any,
        provider: TranscriptionProvider,
        audio_dir: Path,
        *,
        clock: Callable[[], datetime] | None = None,
        lease_seconds: int = 60,
        poll_seconds: float = 2.0,
    ) -> None:
        self.repository = repository
        self.provider = provider
        self.audio_dir = audio_dir
        self.clock = clock or (lambda: datetime.now(UTC))
        self.lease_seconds = lease_seconds
        self.poll_seconds = poll_seconds
        self._task: asyncio.Task[None] | None = None

    @property
    def is_running(self) -> bool:
        return self._task is not None and not self._task.done()

    async def start(self) -> None:
        if not self.is_running:
            self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

    async def _loop(self) -> None:
        while True:
            try:
                processed = await self.run_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                processed = 0
            await asyncio.sleep(0 if processed else self.poll_seconds)

    async def run_once(self) -> int:
        now = self.clock()
        job = await self.repository.lease_next_job(now=now, lease_seconds=self.lease_seconds)
        if job is None:
            return 0
        entry = await self.repository.get_entry(UUID(job["entry_id"]))
        # The lease may have raced a privacy change: never call out for a private entry.
        if entry is not None and entry.is_private:
            await self.repository.finish_job(job["id"], "cancelled", now)
            return 1
        audio = (
            self.audio_dir / entry.audio_path
            if entry is not None and entry.audio_path
            else None
        )
        if entry is None:
            await self.repository.fail_job(job["id"], "AUDIO_MISSING", now)
            return 1
        if audio is None or not audio.exists():
            await self._fail(job, entry, "AUDIO_MISSING")
            return 1
        # The recording is about to leave the process: claim records it even if the call fails,
        # because an uncertain outcome may already have been disclosed. The claim also re-checks
        # privacy in the same statement, so a toggle after the read above still stops the call.
        if not await self.repository.claim_external_disclosure(entry.id, now):
            await self.repository.finish_job(job["id"], "cancelled", now)
            return 1
        try:
            result = await self.provider.transcribe(audio, str(job["model"]))
        except TranscriptionError as error:
            await self._fail(job, entry, error.code)
            return 1
        except Exception:
            await self._fail(job, entry, "TRANSCRIPTION_FAILED")
            return 1
        await self._complete(job, entry, result)
        return 1

    async def _fail(self, job: Any, entry: Any, code: str) -> None:
        now = self.clock()
        await self.repository.fail_job(job["id"], code, now)
        await self.repository.fail_entry(entry.id, code, now)

    async def _complete(self, job: Any, entry: Any, result: dict[str, Any]) -> None:
        now = self.clock()
        # Unlinked only after the transaction commits: a failed write must not lose the audio.
        discard_audio: str | None = None
        async with self.repository.db.transaction():
            fresh_job = await self.repository.get_job(job["id"])
            if fresh_job is None or fresh_job["state"] != "leased":
                return
            fresh_entry = await self.repository.get_entry(entry.id)
            if fresh_entry is None:
                await self.repository.finish_job(job["id"], "done", now)
                return
            revision = int(job["revision"])
            if fresh_entry.transcript_revision >= revision:
                # The result is stale. Clear a queue left by the job that produced it.
                if fresh_entry.processing_state == "queued":
                    await self.repository.update_entry(
                        fresh_entry.model_copy(
                            update={
                                "processing_state": (
                                    "private" if fresh_entry.is_private else "ready"
                                ),
                                "error_code": None,
                                "updated_at": now,
                            }
                        )
                    )
                await self.repository.finish_job(job["id"], "done", now)
                return
            text = str(result.get("text") or "").strip()
            if not text:
                await self.repository.fail_job(job["id"], "EMPTY_TRANSCRIPT", now)
                await self.repository.fail_entry(entry.id, "EMPTY_TRANSCRIPT", now)
                return
            updated = await self.repository.apply_transcript(
                fresh_entry,
                revision=revision,
                text=text,
                model=str(job["model"]),
                language=result.get("language"),
                duration_seconds=result.get("duration_seconds"),
                disclosed_at=now,
                now=now,
            )
            if not updated.audio_retained and updated.audio_path:
                # The user asked not to keep the recording; the transcript is what stays.
                discard_audio = updated.audio_path
                await self.repository.update_entry(
                    updated.model_copy(update={"audio_path": None})
                )
            await self.repository.finish_job(job["id"], "done", now)
        if discard_audio is not None:
            (self.audio_dir / discard_audio).unlink(missing_ok=True)
