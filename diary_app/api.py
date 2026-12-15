"""HTTP surface: entries, transcripts, jobs, privacy, extractions, exports and internals."""

from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path
from typing import Iterator
from uuid import UUID

from anotherme_app_sdk import AppDatabase, Config
from fastapi import (
    APIRouter,
    File,
    Form,
    HTTPException,
    Query,
    Request,
    Response,
    UploadFile,
    status,
)
from fastapi.responses import PlainTextResponse, StreamingResponse

from .models import (
    EntryPatch,
    ExtractionEdit,
    HandoffRequest,
    PrivacyUpdate,
    TranscriptUpdate,
)
from .service import DiaryService

DIARY_VERSION = "0.1.0"
_CHUNK = 64 * 1024
_RANGE = re.compile(r"\Abytes=(\d*)-(\d*)\Z")


def build_router(
    service: DiaryService, config: Config, db: AppDatabase
) -> APIRouter:
    router = APIRouter()

    @router.post("/api/v1/entries", status_code=status.HTTP_201_CREATED)
    async def create_entry(
        title: str = Form("Untitled"),
        recorded_at: datetime | None = Form(None),
        timezone: str = Form("UTC"),
        private: bool = Form(False),
        transcript: str | None = Form(None),
        audio_retained: bool = Form(True),
        audio: UploadFile | None = File(None),
    ) -> object:
        return await service.create_entry(
            title=title,
            recorded_at=recorded_at,
            timezone=timezone,
            private=private,
            transcript=transcript,
            upload=audio,
            audio_retained=audio_retained,
        )

    @router.get("/api/v1/entries")
    async def list_entries(
        q: str | None = Query(default=None, max_length=200),
        private: bool = False,
        state: str | None = Query(default=None, max_length=30),
        limit: int = Query(default=50, ge=1, le=200),
        offset: int = Query(default=0, ge=0),
    ) -> dict:
        return await service.list_entries(
            q=q, private=private, state=state, limit=limit, offset=offset
        )

    @router.get("/api/v1/search")
    async def search(q: str = Query(min_length=1, max_length=200)) -> dict:
        found = await service.list_entries(q=q, limit=10)
        return {
            "items": [
                {
                    "id": item["id"],
                    "title": item["title"],
                    "detail": item.get("snippet") or "",
                }
                for item in found["items"]
            ]
        }

    @router.get("/api/v1/private/search")
    async def private_search(
        q: str = Query(min_length=1, max_length=200),
        limit: int = Query(default=50, ge=1, le=200),
        offset: int = Query(default=0, ge=0),
    ) -> dict:
        return await service.private_search(q, limit=limit, offset=offset)

    @router.get("/api/v1/entries/{entry_id}")
    async def get_entry(entry_id: UUID) -> object:
        return await service.get_entry(entry_id)

    @router.patch("/api/v1/entries/{entry_id}")
    async def patch_entry(entry_id: UUID, payload: EntryPatch) -> object:
        return await service.patch_entry(entry_id, payload)

    @router.delete("/api/v1/entries/{entry_id}", status_code=status.HTTP_204_NO_CONTENT)
    async def delete_entry(entry_id: UUID) -> Response:
        await service.delete_entry(entry_id)
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    @router.post("/api/v1/entries/{entry_id}/transcript")
    async def update_transcript(entry_id: UUID, payload: TranscriptUpdate) -> object:
        return await service.update_transcript(entry_id, payload)

    @router.get("/api/v1/entries/{entry_id}/revisions")
    async def list_revisions(entry_id: UUID) -> dict:
        return await service.list_revisions(entry_id)

    @router.post(
        "/api/v1/entries/{entry_id}/retranscribe",
        status_code=status.HTTP_202_ACCEPTED,
    )
    async def retranscribe(entry_id: UUID, request: Request) -> dict:
        model = await _optional_model(request)
        return await service.enqueue_transcription(entry_id, model)

    @router.post(
        "/api/v1/entries/{entry_id}/retry", status_code=status.HTTP_202_ACCEPTED
    )
    async def retry(entry_id: UUID) -> dict:
        return await service.retry_transcription(entry_id)

    @router.post("/api/v1/entries/{entry_id}/privacy")
    async def privacy(entry_id: UUID, payload: PrivacyUpdate) -> dict:
        return await service.set_privacy(entry_id, payload)

    @router.get("/api/v1/entries/{entry_id}/audio")
    async def entry_audio(entry_id: UUID, request: Request) -> Response:
        entry = await service.get_entry(entry_id)
        path = service.audio_file(entry)
        if path is None or not path.exists():
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="Audio not found"
            )
        size = path.stat().st_size
        media = entry.source.mime if entry.source is not None else "application/octet-stream"
        start, end = 0, size - 1
        status_code = status.HTTP_200_OK
        headers = {"Accept-Ranges": "bytes"}
        requested = request.headers.get("range")
        if requested:
            parsed = _parse_range(requested, size)
            if parsed is None:
                raise HTTPException(
                    status_code=status.HTTP_416_REQUESTED_RANGE_NOT_SATISFIABLE,
                    detail="Invalid range",
                    headers={"Content-Range": f"bytes */{size}"},
                )
            start, end = parsed
            status_code = status.HTTP_206_PARTIAL_CONTENT
            headers["Content-Range"] = f"bytes {start}-{end}/{size}"
        headers["Content-Length"] = str(end - start + 1)
        return StreamingResponse(
            _file_chunks(path, start, end - start + 1),
            status_code=status_code,
            media_type=media,
            headers=headers,
        )

    @router.get("/api/v1/extractions")
    async def list_extractions(
        entry_id: UUID | None = None,
        state: str | None = Query(default=None, max_length=30),
        private: bool = False,
    ) -> dict:
        return await service.list_extractions(
            entry_id=entry_id, state=state, private=private
        )

    @router.post("/api/v1/extractions/{item_id}/accept")
    async def accept_extraction(item_id: UUID) -> object:
        return await service.transition_extraction(item_id, "accept")

    @router.post("/api/v1/extractions/{item_id}/edit")
    async def edit_extraction(item_id: UUID, payload: ExtractionEdit) -> object:
        return await service.transition_extraction(item_id, "edit", payload)

    @router.post("/api/v1/extractions/{item_id}/reject")
    async def reject_extraction(item_id: UUID) -> object:
        return await service.transition_extraction(item_id, "reject")

    @router.post("/api/v1/extractions/{item_id}/private")
    async def private_extraction(item_id: UUID) -> object:
        return await service.transition_extraction(item_id, "private")

    @router.post("/api/v1/entries/{entry_id}/extract")
    async def extract(entry_id: UUID) -> dict:
        return await service.extract_entry(entry_id)

    @router.post("/api/v1/entries/{entry_id}/handoff")
    async def handoff(entry_id: UUID, payload: HandoffRequest) -> dict:
        return await service.handoff(entry_id, payload.item_ids)

    @router.get("/api/v1/runs/{run_id}")
    async def core_run(run_id: UUID) -> dict:
        return await service.get_core_run(run_id)

    @router.get("/api/v1/export.json")
    async def export_json() -> dict:
        return await service.export_json()

    @router.get("/api/v1/private/export.json")
    async def private_export_json() -> dict:
        """Explicit private-area export; the ordinary export never includes private entries."""
        return await service.export_json(include_private=True)

    @router.get("/api/v1/export.txt")
    async def export_txt() -> PlainTextResponse:
        return PlainTextResponse(await service.export_txt())

    @router.get("/internal/config")
    async def internal_config() -> dict:
        return {
            "app_id": config.app_id,
            "diary_version": DIARY_VERSION,
            "root_path": config.root_path,
            "data_dir": str(config.data_dir),
        }

    @router.get("/internal/migrations")
    async def internal_migrations() -> dict:
        return {"applied": await db.applied_versions()}

    return router


_MAX_OPTIONAL_BODY_BYTES = 4096


async def _optional_model(request: Request) -> str | None:
    # The only body this route accepts is a small optional {"model": ...}; a chunked upload has
    # no Content-Length, so the total is counted while reading instead of after buffering it.
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > _MAX_OPTIONAL_BODY_BYTES:
            raise HTTPException(
                status_code=status.HTTP_413_CONTENT_TOO_LARGE,
                detail="The request body is too large",
            )
    if not body:
        return None
    try:
        import json

        document = json.loads(bytes(body))
    except ValueError:
        return None
    model = document.get("model") if isinstance(document, dict) else None
    return str(model)[:200] if model else None


def _parse_range(value: str, size: int) -> tuple[int, int] | None:
    match = _RANGE.fullmatch(value.strip())
    if match is None or size <= 0:
        return None
    raw_start, raw_end = match.groups()
    if not raw_start and not raw_end:
        return None
    if not raw_start:
        length = int(raw_end)
        if length <= 0:
            return None
        return max(size - length, 0), size - 1
    start = int(raw_start)
    end = int(raw_end) if raw_end else size - 1
    if start >= size or end < start:
        return None
    return start, min(end, size - 1)


def _file_chunks(path: Path, start: int, length: int) -> Iterator[bytes]:
    remaining = length
    with path.open("rb") as handle:
        handle.seek(start)
        while remaining > 0:
            chunk = handle.read(min(_CHUNK, remaining))
            if not chunk:
                break
            remaining -= len(chunk)
            yield chunk
