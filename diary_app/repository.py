"""Parameterized SQL access to the Diary-owned SQLite file.

The FTS index is maintained here: ordinary search reads only ``entry_fts`` and the
explicit private search reads only ``private_entry_fts``, so a private transcript can
never be returned by an ordinary query.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

from anotherme_app_sdk import AppDatabase

from .models import DiaryEntry, ExtractedItem, TranscriptRevision

_COLUMNS = (
    "id",
    "title",
    "recorded_at",
    "timezone",
    "duration_seconds",
    "language",
    "audio_path",
    "audio_retained",
    "transcript",
    "transcript_revision",
    "processing_state",
    "source_filename",
    "source_mime",
    "source_bytes",
    "source_sha256",
    "transcription_model",
    "error_code",
    "extraction_state",
    "extraction_revision",
    "extraction_model",
    "extraction_error",
    "is_private",
    "last_external_disclosure_at",
    "created_at",
    "updated_at",
)
_TIME_COLUMNS = {
    "recorded_at",
    "last_external_disclosure_at",
    "created_at",
    "updated_at",
}
_SOURCE_COLUMNS = {
    "source_filename": "original_filename",
    "source_mime": "mime",
    "source_bytes": "bytes",
    "source_sha256": "sha256",
}
#: What a targeted update may name: stored columns, never the id or the folded source fields.
_UPDATABLE = set(_COLUMNS) - {"id", *_SOURCE_COLUMNS}


def _iso(value: datetime | None) -> str | None:
    return None if value is None else value.astimezone(UTC).isoformat()


def _column_value(column: str, value: Any) -> Any:
    """Model-level value to the stored form: ISO text for instants, 0/1 for flags."""
    if column in _TIME_COLUMNS:
        return _iso(value)
    if column in {"audio_retained", "is_private"}:
        return 1 if value else 0
    return value


def _to_row(entry: DiaryEntry) -> dict[str, Any]:
    data = entry.model_dump(mode="json")
    source = data["source"]
    row: dict[str, Any] = {}
    for column in _COLUMNS:
        if column in _TIME_COLUMNS:
            row[column] = _iso(getattr(entry, column))
        elif column in _SOURCE_COLUMNS:
            row[column] = (
                None if source is None else source[_SOURCE_COLUMNS[column]]
            )
        elif column in {"audio_retained", "is_private"}:
            row[column] = 1 if data[column] else 0
        else:
            row[column] = data[column]
    return row


def _from_row(row: Any) -> DiaryEntry:
    data: dict[str, Any] = {}
    source: dict[str, Any] = {}
    for column in _COLUMNS:
        value = row[column]
        if column in _TIME_COLUMNS:
            data[column] = None if value is None else datetime.fromisoformat(value)
        elif column in _SOURCE_COLUMNS:
            source[_SOURCE_COLUMNS[column]] = value
        elif column in {"audio_retained", "is_private"}:
            data[column] = bool(value)
        else:
            data[column] = value
    data["source"] = source if source.get("sha256") else None
    return DiaryEntry.model_validate(data)


class DiaryRepository:
    def __init__(self, db: AppDatabase) -> None:
        self.db = db

    # -- entries -------------------------------------------------------------------------

    async def insert_entry(self, entry: DiaryEntry) -> None:
        row = _to_row(entry)
        columns = ", ".join(row)
        placeholders = ", ".join("?" for _ in row)
        await self.db.execute(
            f"INSERT INTO diary_entries ({columns}) VALUES ({placeholders})",
            tuple(row.values()),
        )
        await self.index_entry(entry)

    async def update_entry(self, entry: DiaryEntry) -> None:
        row = _to_row(entry)
        assignments = ", ".join(f"{column} = ?" for column in row if column != "id")
        values = tuple(value for column, value in row.items() if column != "id")
        await self.db.execute(
            f"UPDATE diary_entries SET {assignments} WHERE id = ?",
            (*values, str(entry.id)),
        )
        await self.index_entry(entry)

    async def update_fields(self, entry_id: UUID, values: dict[str, Any]) -> DiaryEntry | None:
        """Write only the named columns; a concurrent writer's other columns survive.

        Values are model-level: a datetime for an instant column, a bool for a flag column.
        """
        if not values or any(column not in _UPDATABLE for column in values):
            raise ValueError("only stored entry columns can be updated")
        assignments = ", ".join(f"{column} = ?" for column in values)
        await self.db.execute(
            f"UPDATE diary_entries SET {assignments} WHERE id = ?",
            (*(_column_value(column, value) for column, value in values.items()), str(entry_id)),
        )
        entry = await self.get_entry(entry_id)
        if entry is not None:
            await self.index_entry(entry)
        return entry

    async def set_user_transcript(
        self, entry_id: UUID, *, text: str, model: str | None, now: datetime
    ) -> DiaryEntry | None:
        """The user's edit as one statement: the revision increments in the database.

        A concurrent transcription commit cannot be overwritten by a snapshot read, and the
        processing state is derived from the row as it is now, not from the caller's copy.
        """
        await self.db.execute(
            "UPDATE diary_entries SET transcript = ?, "
            "transcript_revision = transcript_revision + 1, "
            "processing_state = CASE WHEN is_private = 1 THEN 'private' ELSE 'ready' END, "
            "transcription_model = COALESCE(?, transcription_model), "
            "error_code = NULL, updated_at = ? WHERE id = ?",
            (text, model, _iso(now), str(entry_id)),
        )
        entry = await self.get_entry(entry_id)
        if entry is not None:
            await self.index_entry(entry)
        return entry

    async def get_entry(self, entry_id: UUID) -> DiaryEntry | None:
        row = await self.db.fetch_one(
            "SELECT * FROM diary_entries WHERE id = ?", (str(entry_id),)
        )
        return None if row is None else _from_row(row)

    async def delete_entry(self, entry_id: UUID) -> None:
        await self.db.execute("DELETE FROM diary_entries WHERE id = ?", (str(entry_id),))
        await self.unindex_entry(entry_id)

    async def list_entries(
        self,
        *,
        private: bool,
        state: str | None,
        limit: int,
        offset: int,
    ) -> tuple[list[DiaryEntry], int]:
        clause = "is_private = ?"
        params: list[Any] = [1 if private else 0]
        if state is not None:
            clause += " AND processing_state = ?"
            params.append(state)
        rows = await self.db.fetch_all(
            f"SELECT * FROM diary_entries WHERE {clause} "
            "ORDER BY recorded_at DESC, id LIMIT ? OFFSET ?",
            (*params, limit, offset),
        )
        total = await self.db.fetch_one(
            f"SELECT COUNT(*) AS n FROM diary_entries WHERE {clause}", tuple(params)
        )
        return [_from_row(row) for row in rows], int(total["n"]) if total else 0

    async def entries_by_ids(self, ids: list[UUID]) -> list[DiaryEntry]:
        if not ids:
            return []
        placeholders = ", ".join("?" for _ in ids)
        rows = await self.db.fetch_all(
            f"SELECT * FROM diary_entries WHERE id IN ({placeholders})",
            tuple(str(entry_id) for entry_id in ids),
        )
        found = {entry.id: entry for entry in (_from_row(row) for row in rows)}
        return [found[item] for item in ids if item in found]

    # -- transcript revisions ------------------------------------------------------------

    async def insert_revision(self, revision: TranscriptRevision) -> None:
        await self.db.execute(
            "INSERT INTO transcript_revisions (id, entry_id, text, actor, model, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (
                str(revision.id),
                str(revision.entry_id),
                revision.text,
                revision.actor,
                revision.model,
                _iso(revision.created_at),
            ),
        )

    async def list_revisions(self, entry_id: UUID) -> list[TranscriptRevision]:
        rows = await self.db.fetch_all(
            "SELECT * FROM transcript_revisions WHERE entry_id = ? "
            "ORDER BY created_at, id",
            (str(entry_id),),
        )
        return [
            TranscriptRevision(
                id=UUID(row["id"]),
                entry_id=UUID(row["entry_id"]),
                text=row["text"],
                actor=row["actor"],
                model=row["model"],
                created_at=datetime.fromisoformat(row["created_at"]),
            )
            for row in rows
        ]

    # -- extracted items -----------------------------------------------------------------

    async def get_item(self, item_id: UUID) -> ExtractedItem | None:
        row = await self.db.fetch_one(
            "SELECT * FROM extracted_items WHERE id = ?", (str(item_id),)
        )
        return None if row is None else _item_from_row(row)

    async def insert_item(self, item: ExtractedItem) -> None:
        await self.db.execute(
            "INSERT INTO extracted_items (id, entry_id, kind, text, normalized_json, "
            "source_passage, passage_start, passage_end, confidence, state, revision, "
            "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                str(item.id),
                str(item.entry_id),
                item.kind,
                item.text,
                json.dumps(item.normalized, ensure_ascii=False),
                item.source_passage,
                item.passage_start,
                item.passage_end,
                item.confidence,
                item.state,
                item.revision,
                _iso(item.created_at),
                _iso(item.updated_at),
            ),
        )

    async def update_item(self, item: ExtractedItem) -> None:
        await self.db.execute(
            "UPDATE extracted_items SET text = ?, normalized_json = ?, state = ?, "
            "revision = ?, updated_at = ? WHERE id = ?",
            (
                item.text,
                json.dumps(item.normalized, ensure_ascii=False),
                item.state,
                item.revision,
                _iso(item.updated_at),
                str(item.id),
            ),
        )

    async def list_items(
        self,
        *,
        entry_id: UUID | None = None,
        state: str | None = None,
        private: bool = False,
    ) -> list[ExtractedItem]:
        clause = (
            "(extracted_items.state = 'private' OR diary_entries.is_private = 1)"
            if private
            else "extracted_items.state != 'private' AND diary_entries.is_private = 0"
        )
        params: list[Any] = []
        if entry_id is not None:
            clause += " AND extracted_items.entry_id = ?"
            params.append(str(entry_id))
        if state is not None:
            clause += " AND extracted_items.state = ?"
            params.append(state)
        rows = await self.db.fetch_all(
            "SELECT extracted_items.* FROM extracted_items "
            "JOIN diary_entries ON diary_entries.id = extracted_items.entry_id "
            f"WHERE {clause} ORDER BY extracted_items.created_at, extracted_items.id",
            tuple(params),
        )
        return [_item_from_row(row) for row in rows]

    # -- transcription jobs --------------------------------------------------------------

    async def get_job(self, job_id: str) -> Any:
        return await self.db.fetch_one(
            "SELECT * FROM transcription_jobs WHERE id = ?", (job_id,)
        )

    async def get_job_by_key(self, job_key: str) -> Any:
        return await self.db.fetch_one(
            "SELECT * FROM transcription_jobs WHERE job_key = ?", (job_key,)
        )

    async def latest_job_for_entry(self, entry_id: UUID) -> Any:
        return await self.db.fetch_one(
            "SELECT * FROM transcription_jobs WHERE entry_id = ? "
            "ORDER BY created_at DESC, id DESC LIMIT 1",
            (str(entry_id),),
        )

    async def insert_job(
        self,
        *,
        entry_id: UUID,
        revision: int,
        model: str,
        job_key: str,
        now: datetime,
    ) -> None:
        await self.db.execute(
            "INSERT INTO transcription_jobs "
            "(id, entry_id, revision, model, job_key, state, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, 'queued', ?, ?)",
            (str(uuid4()), str(entry_id), revision, model, job_key, _iso(now), _iso(now)),
        )

    async def requeue_job(self, job_id: str, now: datetime) -> None:
        await self.db.execute(
            "UPDATE transcription_jobs SET state = 'queued', lease_expires_at = NULL, "
            "error_code = NULL, attempts = attempts + 1, updated_at = ? WHERE id = ?",
            (_iso(now), job_id),
        )

    async def cancel_jobs_for_entry(self, entry_id: UUID, now: datetime) -> int:
        cursor = await self.db.execute(
            "UPDATE transcription_jobs SET state = 'cancelled', lease_expires_at = NULL, "
            "updated_at = ? WHERE entry_id = ? AND state IN ('queued', 'leased')",
            (_iso(now), str(entry_id)),
        )
        return cursor.rowcount

    async def recover_leased_jobs(
        self, now: datetime, code: str = "TRANSCRIPTION_OUTCOME_UNKNOWN"
    ) -> int:
        """Fail every previous worker's lease without repeating uncertain provider work."""
        timestamp = _iso(now)
        async with self.db.transaction() as connection:
            await connection.execute(
                "UPDATE diary_entries SET processing_state = 'failed', error_code = ?, "
                "updated_at = ? WHERE id IN "
                "(SELECT entry_id FROM transcription_jobs WHERE state = 'leased')",
                (code, timestamp),
            )
            cursor = await connection.execute(
                "UPDATE transcription_jobs SET state = 'failed', lease_expires_at = NULL, "
                "error_code = ?, updated_at = ? WHERE state = 'leased'",
                (code, timestamp),
            )
            recovered = cursor.rowcount
            await cursor.close()
            return recovered

    async def lease_next_job(self, *, now: datetime, lease_seconds: int) -> Any:
        async with self.db.transaction() as connection:
            cursor = await connection.execute(
                "SELECT * FROM transcription_jobs WHERE state = 'queued' "
                "ORDER BY created_at, id LIMIT 1"
            )
            job = await cursor.fetchone()
            await cursor.close()
            if job is None:
                return None
            await connection.execute(
                "UPDATE transcription_jobs SET state = 'leased', attempts = attempts + 1, "
                "lease_expires_at = ?, updated_at = ? WHERE id = ?",
                (_iso(now + timedelta(seconds=lease_seconds)), _iso(now), job["id"]),
            )
            return dict(job)

    async def finish_job(self, job_id: str, state: str, now: datetime) -> None:
        await self.db.execute(
            "UPDATE transcription_jobs SET state = ?, lease_expires_at = NULL, "
            "updated_at = ? WHERE id = ?",
            (state, _iso(now), job_id),
        )

    async def fail_job(self, job_id: str, code: str, now: datetime) -> None:
        await self.db.execute(
            "UPDATE transcription_jobs SET state = 'failed', lease_expires_at = NULL, "
            "error_code = ?, updated_at = ? WHERE id = ?",
            (code, _iso(now), job_id),
        )

    async def fail_entry(self, entry_id: UUID, code: str, now: datetime) -> None:
        await self.db.execute(
            "UPDATE diary_entries SET processing_state = "
            "CASE WHEN is_private = 1 THEN 'private' ELSE 'failed' END, "
            "error_code = ?, updated_at = ? WHERE id = ?",
            (code, _iso(now), str(entry_id)),
        )

    async def claim_external_disclosure(
        self, entry_id: UUID, now: datetime, *, job: Any | None = None
    ) -> bool:
        """Atomically recheck privacy and, for transcription, the leased job's current revision."""
        job_gate = ""
        params: tuple[Any, ...] = (_iso(now), _iso(now), str(entry_id))
        if job is not None:
            job_gate = (
                " AND EXISTS (SELECT 1 FROM transcription_jobs AS claimed_job "
                "WHERE claimed_job.id = ? AND claimed_job.entry_id = diary_entries.id "
                "AND claimed_job.state = 'leased' AND claimed_job.revision = ? "
                "AND claimed_job.revision = diary_entries.transcript_revision + 1)"
            )
            params += (str(job["id"]), int(job["revision"]))
        cursor = await self.db.execute(
            "UPDATE diary_entries SET last_external_disclosure_at = ?, updated_at = ? "
            "WHERE id = ? AND is_private = 0" + job_gate,
            params,
        )
        return cursor.rowcount == 1

    async def apply_transcript(
        self,
        entry: DiaryEntry,
        *,
        revision: int,
        text: str,
        model: str,
        language: str | None,
        duration_seconds: float | None,
        disclosed_at: datetime,
        now: datetime,
    ) -> DiaryEntry:
        updated = entry.model_copy(
            update={
                "transcript": text,
                "transcript_revision": revision,
                "processing_state": "private" if entry.is_private else "ready",
                "transcription_model": model,
                "language": language or entry.language,
                "duration_seconds": (
                    duration_seconds
                    if duration_seconds is not None
                    else entry.duration_seconds
                ),
                "last_external_disclosure_at": disclosed_at,
                "error_code": None,
                "updated_at": now,
            }
        )
        await self.update_entry(updated)
        await self.insert_revision(
            TranscriptRevision(
                id=uuid4(),
                entry_id=entry.id,
                text=text,
                actor="transcription",
                model=model,
                created_at=now,
            )
        )
        return updated

    # -- full-text search -----------------------------------------------------------------

    async def index_entry(self, entry: DiaryEntry) -> None:
        await self.db.execute(
            "DELETE FROM entry_fts WHERE entry_id = ?", (str(entry.id),)
        )
        await self.db.execute(
            "DELETE FROM private_entry_fts WHERE entry_id = ?", (str(entry.id),)
        )
        table = "private_entry_fts" if entry.is_private else "entry_fts"
        await self.db.execute(
            f"INSERT INTO {table} (entry_id, title, transcript) VALUES (?, ?, ?)",
            (str(entry.id), entry.title, entry.transcript),
        )

    async def unindex_entry(self, entry_id: UUID) -> None:
        for table in ("entry_fts", "private_entry_fts"):
            await self.db.execute(
                f"DELETE FROM {table} WHERE entry_id = ?", (str(entry_id),)
            )

    async def search(self, q: str, *, private: bool) -> list[Any]:
        table = "private_entry_fts" if private else "entry_fts"
        match = '"' + q.replace('"', '""') + '"'
        return await self.db.fetch_all(
            f"SELECT entry_id, snippet({table}, 2, '', '', '…', 24) AS snippet "
            f"FROM {table} WHERE {table} MATCH ? ORDER BY rank LIMIT 200",
            (match,),
        )


def _item_from_row(row: Any) -> ExtractedItem:
    return ExtractedItem(
        id=UUID(row["id"]),
        entry_id=UUID(row["entry_id"]),
        kind=row["kind"],
        text=row["text"],
        normalized=json.loads(row["normalized_json"]),
        source_passage=row["source_passage"],
        passage_start=row["passage_start"],
        passage_end=row["passage_end"],
        confidence=row["confidence"],
        state=row["state"],
        revision=row["revision"],
        created_at=datetime.fromisoformat(row["created_at"]),
        updated_at=datetime.fromisoformat(row["updated_at"]),
    )
