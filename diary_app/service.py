"""Diary domain rules: privacy boundaries, ingestion, transcripts and provenance.

Privacy is enforced where data would leave the process, not only in the UI: a private
entry is refused external transcription, moved to the private FTS index, and excluded
from ordinary lists and exports. Marking an entry private later cannot retract an earlier
disclosure, so the timestamp is retained and reported.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Callable
from uuid import UUID, uuid4

from fastapi import UploadFile
from pydantic import ValidationError

from .audio import MAX_AUDIO_BYTES, AudioError, store_upload
from .core_client import DiaryCore, HandoffError
from .extraction import CoreExtractionProvider, ExtractionError
from .models import (
    AudioSource,
    DiaryEntry,
    EntryPatch,
    ExtractedItem,
    ExtractionEdit,
    HandoffRequest,
    PrivacyUpdate,
    TranscriptRevision,
    TranscriptUpdate,
)
from .repository import DiaryRepository

DEFAULT_TRANSCRIPTION_MODEL = "anotherme-transcription"


class DiaryError(Exception):
    """A domain failure with an HTTP status and a safe, structured detail."""

    def __init__(
        self, status_code: int, code: str, message: str, **extra: Any
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.extra = extra

    def detail(self) -> dict[str, Any]:
        return {"code": self.code, "message": self.message, **self.extra}


def _safe_validation(error: ValidationError, status_code: int = 422) -> DiaryError:
    errors = [
        {"loc": list(item["loc"]), "type": item["type"]}
        for item in error.errors(include_url=False, include_input=False)
    ]
    return DiaryError(
        status_code, "INVALID", "The submitted entry is invalid", errors=errors
    )


def _disclosure_warning(entry: DiaryEntry) -> str | None:
    if entry.last_external_disclosure_at is None:
        return None
    return (
        "This entry was processed externally at "
        f"{entry.last_external_disclosure_at.isoformat()} before it was made private; "
        "that disclosure cannot be retracted."
    )


class DiaryService:
    def __init__(
        self,
        repository: DiaryRepository,
        *,
        data_dir: Path,
        max_audio_bytes: int = MAX_AUDIO_BYTES,
        transcription_model: str = DEFAULT_TRANSCRIPTION_MODEL,
        extraction_provider: CoreExtractionProvider | None = None,
        core: DiaryCore | None = None,
        handoff_allowed_tools: list[dict[str, str]] | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.repository = repository
        self.data_dir = Path(data_dir)
        self.audio_dir = self.data_dir / "audio"
        self.max_audio_bytes = max_audio_bytes
        self.transcription_model = transcription_model
        self.extraction_provider = extraction_provider
        self.core = core
        self.handoff_allowed_tools = list(handoff_allowed_tools or [])
        self.clock = clock or (lambda: datetime.now(UTC))

    # -- storage helpers -----------------------------------------------------------------

    def audio_file(self, entry: DiaryEntry) -> Path | None:
        if not entry.audio_path:
            return None
        name = Path(entry.audio_path).name
        if name != entry.audio_path:
            raise DiaryError(500, "CORRUPT_STATE", "The stored audio path is invalid")
        path = (self.audio_dir / name).resolve()
        if path.parent != self.audio_dir.resolve():
            raise DiaryError(500, "CORRUPT_STATE", "The stored audio path escapes its directory")
        return path

    async def get_entry(self, entry_id: UUID) -> DiaryEntry:
        entry = await self.repository.get_entry(entry_id)
        if entry is None:
            raise DiaryError(404, "NOT_FOUND", "Entry not found")
        return entry

    async def get_public_entry(self, entry_id: UUID) -> DiaryEntry:
        """An entry only if it is not private; a private id is indistinguishable from a miss."""
        entry = await self.get_entry(entry_id)
        if entry.is_private:
            raise DiaryError(404, "NOT_FOUND", "Entry not found")
        return entry

    # -- ingestion -----------------------------------------------------------------------

    async def create_entry(
        self,
        *,
        title: str,
        recorded_at: datetime | None,
        timezone: str,
        private: bool,
        transcript: str | None,
        upload: UploadFile | None,
        audio_retained: bool,
    ) -> DiaryEntry:
        text = (transcript or "").strip()
        if upload is None and not text:
            raise DiaryError(
                422, "EMPTY_ENTRY", "Provide audio or a transcript"
            )
        now = self.clock()
        stored = None
        if upload is not None:
            try:
                stored = await store_upload(
                    upload, self.audio_dir, max_bytes=self.max_audio_bytes
                )
            except AudioError as error:
                raise DiaryError(
                    413 if error.code == "AUDIO_TOO_LARGE" else 422,
                    error.code,
                    error.message,
                ) from None
        revision = 1 if text else 0
        # No job will use the recording: the worker discards it only after transcribing.
        discard_upload = stored is not None and not audio_retained and (bool(text) or private)
        if private:
            processing = "private"
        elif text:
            processing = "ready"
        elif stored is not None:
            processing = "uploaded"
        else:
            processing = "needs_transcript"
        try:
            entry = DiaryEntry(
                id=uuid4(),
                title=(title or "").strip() or "Untitled",
                recorded_at=recorded_at or now,
                timezone=timezone,
                audio_path=stored.name if stored is not None else None,
                audio_retained=audio_retained,
                transcript=text,
                transcript_revision=revision,
                processing_state=processing,
                source=(
                    AudioSource(
                        original_filename=(upload.filename or "audio")[:255]
                        if upload is not None
                        else "audio",
                        mime=stored.mime,
                        bytes=stored.bytes,
                        sha256=stored.sha256,
                    )
                    if stored is not None
                    else None
                ),
                is_private=private,
                created_at=now,
                updated_at=now,
            )
        except ValidationError as error:
            if stored is not None:
                (self.audio_dir / stored.name).unlink(missing_ok=True)
            raise _safe_validation(error) from None
        if discard_upload:
            entry = entry.model_copy(update={"audio_path": None})
        try:
            async with self.repository.db.transaction():
                await self.repository.insert_entry(entry)
                if revision:
                    await self.repository.insert_revision(
                        TranscriptRevision(
                            id=uuid4(),
                            entry_id=entry.id,
                            text=text,
                            actor="user",
                            created_at=now,
                        )
                    )
        except BaseException:
            if stored is not None:
                (self.audio_dir / stored.name).unlink(missing_ok=True)
            raise
        if discard_upload and stored is not None:
            # Unlinked only after the row commits, like a retention patch.
            (self.audio_dir / stored.name).unlink(missing_ok=True)
        return entry

    async def list_entries(
        self,
        *,
        q: str | None = None,
        private: bool = False,
        state: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, Any]:
        if q:
            rows = await self.repository.search(q, private=private)
            snippets = {row["entry_id"]: row["snippet"] for row in rows}
            entries = [
                entry
                for entry in await self.repository.entries_by_ids(
                    [UUID(row["entry_id"]) for row in rows]
                )
                if entry.is_private == private
                and (state is None or entry.processing_state == state)
            ]
            items = [
                {**entry.model_dump(mode="json"), "snippet": snippets[str(entry.id)]}
                for entry in entries
            ]
            return {
                "items": items[offset : offset + limit],
                "total": len(items),
                "limit": limit,
                "offset": offset,
            }
        entries, total = await self.repository.list_entries(
            private=private, state=state, limit=limit, offset=offset
        )
        return {
            "items": entries,
            "total": total,
            "limit": limit,
            "offset": offset,
        }

    async def private_search(
        self, q: str, *, limit: int = 50, offset: int = 0
    ) -> dict[str, Any]:
        if not q.strip():
            raise DiaryError(422, "INVALID_QUERY", "A search query is required")
        rows = await self.repository.search(q, private=True)
        entries = {
            entry.id: entry
            for entry in await self.repository.entries_by_ids(
                [UUID(row["entry_id"]) for row in rows]
            )
        }
        items = []
        for row in rows:
            entry = entries.get(UUID(row["entry_id"]))
            if entry is None or not entry.is_private:
                continue
            items.append(
                {
                    "id": str(entry.id),
                    "title": entry.title,
                    "recorded_at": entry.recorded_at,
                    "processing_state": entry.processing_state,
                    "snippet": row["snippet"],
                }
            )
        return {
            "items": items[offset : offset + limit],
            "total": len(items),
            "limit": limit,
            "offset": offset,
        }

    async def patch_entry(self, entry_id: UUID, patch: EntryPatch) -> DiaryEntry:
        entry = await self.get_entry(entry_id)
        update = patch.model_dump(exclude_unset=True)
        now = self.clock()
        # The file is removed only after the row is written: a refused patch must change nothing.
        discard_audio = update.get("audio_retained") is False and entry.audio_path is not None
        data = entry.model_dump()
        data.update(update)
        data["updated_at"] = now
        if discard_audio:
            data["audio_path"] = None
        try:
            updated = DiaryEntry.model_validate(data)
        except ValidationError as error:
            raise _safe_validation(error) from None
        changed = {key: getattr(updated, key) for key in update}
        changed["updated_at"] = now
        if discard_audio:
            changed["audio_path"] = None
        async with self.repository.db.transaction():
            if discard_audio:
                # The recording is gone: a queued job would only fail later and leave the entry queued.
                await self.repository.cancel_jobs_for_entry(entry.id, now)
            stored = await self.repository.update_fields(entry.id, changed)
            if discard_audio and stored is not None:
                # Inside the write transaction, so this is the row as it will be, not a snapshot.
                stored = await self.repository.update_fields(
                    entry.id,
                    {
                        "processing_state": (
                            "private"
                            if stored.is_private
                            else ("ready" if stored.transcript_revision else "needs_transcript")
                        )
                    },
                )
        if stored is None:
            raise DiaryError(404, "NOT_FOUND", "Entry not found")
        if discard_audio:
            path = self.audio_file(entry)
            if path is not None:
                path.unlink(missing_ok=True)
        return stored

    async def delete_entry(self, entry_id: UUID) -> None:
        entry = await self.get_entry(entry_id)
        await self.repository.delete_entry(entry.id)
        path = self.audio_file(entry)
        if path is not None:
            path.unlink(missing_ok=True)

    # -- transcripts ---------------------------------------------------------------------

    async def update_transcript(
        self, entry_id: UUID, payload: TranscriptUpdate
    ) -> DiaryEntry:
        entry = await self.get_entry(entry_id)
        now = self.clock()
        text = payload.text.strip()
        async with self.repository.db.transaction():
            stored = await self.repository.set_user_transcript(
                entry.id, text=text, model=payload.model, now=now
            )
            if stored is None:
                # The entry is gone; raising here rolls the transaction back before the revision
                # insert can violate its foreign key.
                raise DiaryError(404, "NOT_FOUND", "Entry not found")
            await self.repository.cancel_jobs_for_entry(entry.id, now)
            await self.repository.insert_revision(
                TranscriptRevision(
                    id=uuid4(),
                    entry_id=entry.id,
                    text=text,
                    actor="user",
                    model=payload.model,
                    created_at=now,
                )
            )
        return stored

    async def list_revisions(self, entry_id: UUID) -> dict[str, Any]:
        entry = await self.get_entry(entry_id)
        revisions = await self.repository.list_revisions(entry.id)
        return {"items": revisions, "total": len(revisions)}

    # -- transcription jobs --------------------------------------------------------------

    async def enqueue_transcription(
        self, entry_id: UUID, model: str | None = None
    ) -> dict[str, Any]:
        entry = await self.get_entry(entry_id)
        if entry.is_private:
            raise DiaryError(
                409,
                "PRIVATE_ENTRY",
                "Private entries are never processed externally",
            )
        if entry.audio_path is None:
            raise DiaryError(422, "NO_AUDIO", "The entry has no audio to transcribe")
        chosen = (model or self.transcription_model).strip()
        revision = entry.transcript_revision + 1
        job_key = hashlib.sha256(
            f"{entry.id}:{revision}:{chosen}".encode()
        ).hexdigest()
        existing = await self.repository.get_job_by_key(job_key)
        if existing is not None:
            if existing["state"] in {"failed", "cancelled"}:
                now = self.clock()
                async with self.repository.db.transaction():
                    await self.repository.cancel_jobs_for_entry(entry.id, now)
                    await self.repository.requeue_job(existing["id"], now)
                    await self.repository.update_fields(
                        entry.id,
                        {
                            "processing_state": "queued",
                            "error_code": None,
                            "updated_at": now,
                        },
                    )
                return {"job_key": job_key, "state": "queued"}
            return {"job_key": job_key, "state": existing["state"]}
        now = self.clock()
        try:
            async with self.repository.db.transaction():
                await self.repository.cancel_jobs_for_entry(entry.id, now)
                await self.repository.insert_job(
                    entry_id=entry.id,
                    revision=revision,
                    model=chosen,
                    job_key=job_key,
                    now=now,
                )
                await self.repository.update_fields(
                    entry.id,
                    {
                        "processing_state": "queued",
                        "error_code": None,
                        "updated_at": now,
                    },
                )
        except sqlite3.IntegrityError:
            # A concurrent request inserted the same job key first: its job is this job.
            existing = await self.repository.get_job_by_key(job_key)
            if existing is None:
                raise
            return {"job_key": job_key, "state": existing["state"]}
        return {"job_key": job_key, "state": "queued"}

    async def retry_transcription(self, entry_id: UUID) -> dict[str, Any]:
        entry = await self.get_entry(entry_id)
        if entry.is_private:
            raise DiaryError(
                409, "PRIVATE_ENTRY", "Private entries are never processed externally"
            )
        job = await self.repository.latest_job_for_entry(entry.id)
        now = self.clock()
        current = entry.transcript_revision + 1
        # A job for an older revision would be discarded after the provider call: never
        # requeue it, because that would pay again and leave the entry queued forever.
        if job is not None and int(job["revision"]) == current:
            if job["state"] in {"failed", "cancelled"}:
                await self.repository.requeue_job(job["id"], now)
                await self.repository.update_fields(
                    entry.id,
                    {
                        "processing_state": "queued",
                        "error_code": None,
                        "updated_at": now,
                    },
                )
                return {"job_key": job["job_key"], "state": "queued"}
            if job["state"] in {"queued", "leased"}:
                return {"job_key": job["job_key"], "state": job["state"]}
        # Older queued or leased jobs would still be leased, paid for and then discarded: retire
        # them before the fresh job exists.
        await self.repository.cancel_jobs_for_entry(entry.id, now)
        return await self.enqueue_transcription(entry_id)

    # -- privacy -------------------------------------------------------------------------

    async def set_privacy(
        self, entry_id: UUID, payload: PrivacyUpdate
    ) -> dict[str, Any]:
        entry = await self.get_entry(entry_id)
        now = self.clock()
        if payload.private == entry.is_private:
            return {
                "entry": entry,
                "warning": _disclosure_warning(entry) if entry.is_private else None,
            }
        if payload.private:
            warning = _disclosure_warning(entry)
            async with self.repository.db.transaction():
                stored = await self.repository.update_fields(
                    entry.id,
                    {
                        "is_private": True,
                        "processing_state": "private",
                        "updated_at": now,
                    },
                )
                await self.repository.cancel_jobs_for_entry(entry.id, now)
        else:
            warning = None
            state = (
                "ready"
                if entry.transcript_revision
                else ("uploaded" if entry.audio_path else "needs_transcript")
            )
            stored = await self.repository.update_fields(
                entry.id,
                {
                    "is_private": False,
                    "processing_state": state,
                    "error_code": None,
                    "updated_at": now,
                },
            )
        return {"entry": stored if stored is not None else entry, "warning": warning}

    # -- extracted items -----------------------------------------------------------------

    async def list_extractions(
        self,
        *,
        entry_id: UUID | None = None,
        state: str | None = None,
        private: bool = False,
    ) -> dict[str, Any]:
        items = await self.repository.list_items(
            entry_id=entry_id, state=state, private=private
        )
        return {"items": items, "total": len(items)}

    async def transition_extraction(
        self, item_id: UUID, action: str, payload: ExtractionEdit | None = None
    ) -> ExtractedItem:
        item = await self.repository.get_item(item_id)
        if item is None:
            raise DiaryError(404, "NOT_FOUND", "Extracted item not found")
        if item.state == "private" and action != "private":
            raise DiaryError(
                409, "PRIVATE_ITEM", "A private item stays in the private area"
            )
        now = self.clock()
        data = item.model_dump()
        if action == "accept":
            data["state"] = "accepted"
        elif action == "edit":
            if payload is None:
                raise DiaryError(422, "INVALID", "Edit fields are required")
            if payload.text is not None:
                data["text"] = payload.text
            if payload.normalized is not None:
                data["normalized"] = payload.normalized
            data["state"] = "edited"
        elif action == "reject":
            data["state"] = "rejected"
        elif action == "private":
            data["state"] = "private"
        else:
            raise DiaryError(404, "NOT_FOUND", "Unknown extraction action")
        data["revision"] = item.revision + 1
        data["updated_at"] = now
        updated = ExtractedItem.model_validate(data)
        await self.repository.update_item(updated)
        return updated

    # -- extraction and Core handoff -----------------------------------------------------

    async def extract_entry(self, entry_id: UUID) -> dict[str, Any]:
        entry = await self.get_entry(entry_id)
        if entry.is_private:
            raise DiaryError(
                409, "PRIVATE_ENTRY", "Private entries are never sent to external services"
            )
        if not entry.transcript.strip():
            raise DiaryError(
                422, "NO_TRANSCRIPT", "The entry has no transcript to extract from"
            )
        if self.extraction_provider is None:
            raise DiaryError(
                409, "EXTRACTION_NOT_CONFIGURED", "No extraction model is configured"
            )
        if (
            entry.extraction_state == "proposed"
            and entry.extraction_revision == entry.transcript_revision
        ):
            items = await self.repository.list_items(entry_id=entry.id)
            return {"items": items, "extraction_state": "proposed", "cached": True}
        now = self.clock()
        # The transcript is about to leave the process: the claim records it and re-checks privacy
        # in one statement, even if the entry became private after the read above.
        if not await self.repository.claim_external_disclosure(entry.id, now):
            raise DiaryError(
                409, "PRIVATE_ENTRY", "Private entries are never sent to external services"
            )
        revision = entry.transcript_revision
        try:
            parsed = await self.extraction_provider.extract(entry.transcript)
        except ExtractionError as error:
            await self.repository.update_fields(
                entry.id,
                {
                    "extraction_state": "failed",
                    "extraction_error": error.code,
                    "updated_at": now,
                },
            )
            raise DiaryError(
                502,
                "EXTRACTION_FAILED",
                "Extraction failed; the transcript is unchanged and extraction can be retried",
            ) from None
        # The entry may have been made private while the model was answering.
        fresh = await self.repository.get_entry(entry.id)
        if fresh is None or fresh.is_private:
            raise DiaryError(
                409, "PRIVATE_ENTRY", "The entry is private; the extraction was discarded"
            )
        async with self.repository.db.transaction():
            # Re-read under the write lock: an edit committed between the read above and this
            # transaction would otherwise stamp old proposals with the new revision.
            current = await self.repository.get_entry(fresh.id)
            if current is None or current.transcript_revision != revision:
                raise DiaryError(
                    409,
                    "TRANSCRIPT_CHANGED",
                    "The transcript changed while extraction ran; run extraction again",
                )
            # A new extraction supersedes the previous revision's proposals; they are
            # retired rather than silently kept with stale offsets.
            await self.repository.db.execute(
                "UPDATE extracted_items SET state = 'rejected', "
                "revision = revision + 1, updated_at = ? "
                "WHERE entry_id = ? AND state = 'proposed'",
                (now.isoformat(), str(fresh.id)),
            )
            for parsed_item in parsed:
                await self.repository.insert_item(
                    ExtractedItem(
                        id=uuid4(),
                        entry_id=fresh.id,
                        kind=parsed_item.kind,
                        text=parsed_item.text,
                        normalized=parsed_item.normalized,
                        source_passage=parsed_item.source_passage,
                        passage_start=parsed_item.passage_start,
                        passage_end=parsed_item.passage_end,
                        confidence=parsed_item.confidence,
                        state="proposed",
                        revision=1,
                        created_at=now,
                        updated_at=now,
                    )
                )
            await self.repository.update_fields(
                fresh.id,
                {
                    "extraction_state": "proposed",
                    "extraction_revision": fresh.transcript_revision,
                    "extraction_model": self.extraction_provider.model,
                    "extraction_error": None,
                    "updated_at": now,
                },
            )
        items = await self.repository.list_items(entry_id=entry.id)
        return {"items": items, "extraction_state": "proposed", "cached": False}

    async def handoff(self, entry_id: UUID, item_ids: list[UUID]) -> dict[str, Any]:
        entry = await self.get_entry(entry_id)
        if entry.is_private:
            raise DiaryError(
                409, "PRIVATE_ENTRY", "Private entries are never sent to Core chat"
            )
        if not item_ids:
            raise DiaryError(422, "NO_ITEMS", "Choose at least one accepted item")
        if self.core is None:
            raise DiaryError(409, "CORE_NOT_CONFIGURED", "Core chat is not configured")
        items = []
        for item_id in item_ids:
            item = await self.repository.get_item(item_id)
            if item is None or item.entry_id != entry.id:
                raise DiaryError(404, "NOT_FOUND", "Extracted item not found")
            if item.state != "accepted":
                raise DiaryError(
                    409, "ITEM_NOT_ACCEPTED", "Only accepted items can be handed off"
                )
            items.append(item)
        tools = [dict(tool) for tool in self.handoff_allowed_tools]
        source = (
            f"Diary entry {entry.id}: "
            + " | ".join(item.source_passage for item in items)
        )[:2000]
        prompt = (
            "The user accepted these diary items and explicitly asked to act on them:\n"
            + "\n".join(f"- {item.kind}: {item.text}" for item in items)
        )
        key = hashlib.sha256(
            (
                f"{entry.id}:"
                # The revision too: an edited item keeps its id but is a different request.
                + ",".join(sorted(f"{item.id}:{item.revision}" for item in items))
                + ":"
                + json.dumps(tools, sort_keys=True)
            ).encode()
        ).hexdigest()
        # Last privacy check immediately before anything leaves the process.
        fresh_entry = await self.repository.get_entry(entry.id)
        if fresh_entry is None or fresh_entry.is_private:
            raise DiaryError(
                409, "PRIVATE_ENTRY", "Private entries are never sent to Core chat"
            )
        for item in items:
            fresh_item = await self.repository.get_item(item.id)
            if fresh_item is None or fresh_item.state != "accepted":
                raise DiaryError(
                    409, "ITEM_NOT_ACCEPTED", "Only accepted items can be handed off"
                )
        # The last gate: one statement re-checks privacy and records the disclosure, so a toggle
        # after the reads above still stops the handoff instead of being overwritten.
        if not await self.repository.claim_external_disclosure(entry.id, self.clock()):
            raise DiaryError(
                409, "PRIVATE_ENTRY", "Private entries are never sent to Core chat"
            )
        try:
            view = await self.core.run_chat(
                prompt=prompt,
                idempotency_key=key,
                source=source,
                allowed_tools=tools,
            )
        except HandoffError:
            raise DiaryError(
                502, "CORE_UNAVAILABLE", "Core could not start the chat run"
            ) from None
        return {
            "run_id": view.get("run_id"),
            "status": view.get("status"),
            "content": view.get("content", ""),
            "allowed_tools": tools,
            "source": source,
        }

    async def get_core_run(self, run_id: UUID) -> dict[str, Any]:
        if self.core is None:
            raise DiaryError(409, "CORE_NOT_CONFIGURED", "Core chat is not configured")
        try:
            return await self.core.get_run(str(run_id))
        except HandoffError:
            raise DiaryError(
                502, "CORE_UNAVAILABLE", "Core could not read the chat run"
            ) from None

    # -- export --------------------------------------------------------------------------

    async def _all_entries(self) -> list[DiaryEntry]:
        entries: list[DiaryEntry] = []
        for private in (False, True):
            offset = 0
            while True:
                page, _total = await self.repository.list_entries(
                    private=private, state=None, limit=200, offset=offset
                )
                entries.extend(page)
                if len(page) < 200:
                    break
                offset += 200
        return entries

    async def export_json(self, *, include_private: bool = False) -> dict[str, Any]:
        entries = [
            entry
            for entry in await self._all_entries()
            if include_private or not entry.is_private
        ]
        return {
            "version": 1,
            "exported_at": self.clock().isoformat(),
            "entries": [entry.model_dump(mode="json") for entry in entries],
        }

    async def export_txt(self) -> str:
        entries = [entry for entry in await self._all_entries() if not entry.is_private]
        return "\n\n".join(
            f"[{entry.id}] {entry.title}\n{entry.recorded_at.isoformat()}\n{entry.transcript}"
            for entry in entries
        )
